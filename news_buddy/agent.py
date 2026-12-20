"""LangGraph-based news curation pipeline."""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph
from langgraph.checkpoint.memory import MemorySaver
from tenacity import retry, stop_after_attempt, wait_exponential

from news_buddy import extract as _extract
from news_buddy import feeds as _feeds
from news_buddy import state as _state
from news_buddy.llm import get_sub_model
from news_buddy.paths import resource_path, runtime_root
from news_buddy.rubric import RubricMiddleware

_PROMPTS = resource_path("prompts")
_DB = runtime_root() / "state.db"
_IMAGE_PLANNER_MARKERS = (
    "<!-- article-planner-directive:start -->",
    "<!-- article-planner-directive:end -->",
)

_IMAGE_FIELD_MARKERS = (
    "<!-- image-fields:start -->",
    "<!-- image-fields:end -->",
)

_IMAGE_BRIEF_KEYS = ("image_prompt", "image_layout", "image_labels", "image_alt")


# ── Typed state ───────────────────────────────────────────────────────────────

class DigestState(TypedDict):
    config: dict
    date_str: str
    dry_run: bool
    force: bool
    test_run: bool
    verbose: bool
    raw_items: list[dict]       # all fetched articles
    unseen_items: list[dict]    # after dedup
    enriched_items: list[dict]  # after extract + summarize
    digest: str                 # final markdown
    output_path: str            # written file path
    html_path: str              # written HTML file path
    total_tokens: int           # cumulative LLM tokens used this run
    rubric_failures: int        # articles whose summary failed the rubric
    images_ready: int           # articles with a generated or fallback image
    image_failures: int         # remote image generations that failed


# ── Helpers ───────────────────────────────────────────────────────────────────

def _log(state: DigestState, msg: str) -> None:
    if state.get("verbose"):
        print(msg, file=sys.stderr)


def _rag_enabled() -> bool:
    value = os.getenv("NEWS_BUDDY_RAG_ENABLED", "true").strip().lower()
    return value not in {"0", "false", "no", "off"}


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    reraise=True,
)
def _invoke_with_retry(llm, messages, middleware: "SummarizationMiddleware | None" = None):
    """Call the LLM with exponential-backoff retry for transient API errors (429, 503)."""
    if middleware:
        messages = middleware.before_invoke(messages)
    resp = llm.invoke(messages)
    if middleware:
        middleware.after_invoke(resp)
    return resp


class SummarizationMiddleware:
    """Middleware that compresses the article body before each LLM call if the
    input exceeds the token budget — mirrors what LangChain's SummarizationMiddleware
    does for agent message histories, adapted for this single-turn pipeline.

    Hooks:
      before_invoke — trims the body inside the HumanMessage payload if needed.
      after_invoke  — logs token usage when the budget was exceeded.
    """

    def __init__(self, token_budget: int = 800) -> None:
        # ~4 chars per token is a reasonable approximation for English text
        self._budget_chars = token_budget * 4
        self._compressed = False

    def before_invoke(self, messages: list) -> list:
        self._compressed = False
        total_chars = sum(len(m.content) for m in messages)
        if total_chars <= self._budget_chars:
            return messages

        result = []
        for msg in messages:
            if isinstance(msg, HumanMessage):
                msg = self._compress_payload(msg, total_chars)
            result.append(msg)
        return result

    def after_invoke(self, response) -> None:
        if self._compressed:
            usage = getattr(response, "usage_metadata", None) or {}
            tokens = (usage.get("input_tokens", 0) or 0) + (usage.get("output_tokens", 0) or 0)
            print(f"  [summarization-middleware] body compressed → {tokens} tokens used",
                  file=sys.stderr)

    def _compress_payload(self, msg: HumanMessage, total_chars: int) -> HumanMessage:
        try:
            payload = json.loads(msg.content)
            body = payload.get("body", "")
            overhead = total_chars - len(body)          # chars used by everything else
            allowed_body = max(200, self._budget_chars - overhead)
            if len(body) <= allowed_body:
                return msg
            payload["body"] = body[:allowed_body]
            self._compressed = True
            return HumanMessage(content=json.dumps(payload))
        except (json.JSONDecodeError, KeyError):
            return msg


_summarization_middleware = SummarizationMiddleware(token_budget=1800)


def _prompt_section(path: Path, markers: tuple[str, str]) -> str:
    text = path.read_text(encoding="utf-8")
    start_marker, end_marker = markers
    start = text.find(start_marker)
    end = text.find(end_marker, start + len(start_marker))
    if start < 0 or end < 0:
        raise ValueError(f"{path} is missing its directive markers")
    return text[start + len(start_marker):end].strip()


class IncompleteImageBrief(ValueError):
    """The summarizer's editorial image plan cannot be published as-is.

    Carries the parsed item so callers can keep the summary and drop only the
    image plan. The message wording is a contract: ``scripts/eval_sub_model``
    parses it to score brief validity, so do not reword it.
    """

    def __init__(self, errors: list[str], item: dict, tokens: int = 0) -> None:
        super().__init__(
            "summarizer returned an incomplete article image brief: "
            + ", ".join(errors)
        )
        self.errors = errors
        self.item = item
        self.tokens = tokens


def _response_tokens(resp) -> int:
    """Total tokens for one model call (Gemini reports these; others may not)."""
    usage = getattr(resp, "usage_metadata", None) or {}
    return (usage.get("input_tokens", 0) or 0) + (usage.get("output_tokens", 0) or 0)


def _content_text(content) -> str:
    """Text of a chat response's content.

    Gemini can return a list of content blocks (text plus thought-signature
    blocks) instead of a plain string; keep only the text blocks.
    """
    if isinstance(content, list):
        return "".join(
            block if isinstance(block, str) else str(block.get("text", ""))
            for block in content
            if isinstance(block, str)
            or (isinstance(block, dict) and block.get("type") == "text")
        )
    return str(content)


def _parse_json_object(content) -> dict | None:
    """Parse a model JSON response, tolerating markdown fences. None if invalid."""
    text = _content_text(content).strip()
    if text.startswith("```"):
        text = "\n".join(
            line for line in text.splitlines()
            if not line.strip().startswith("```")
        ).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _without_image_brief(item: dict) -> dict:
    """Drop every image field so no half-brief reaches the renderer."""
    return {key: value for key, value in item.items() if not key.startswith("image_")}


def _summarize_one(sub_llm, item: dict, strict: bool = False) -> tuple[dict, int, str]:
    """Summarize a single article. Returns (enriched item dict, tokens used, body)."""
    body = _extract.extract_body(item["url"]) or item.get("rss_summary", "")
    system = (_PROMPTS / "summarizer.md").read_text()
    system += "\n\nEditorial image contract:\n" + _prompt_section(
        _PROMPTS / "image_style.md",
        _IMAGE_PLANNER_MARKERS,
    )
    if strict:
        system += (
            "\n\nIMPORTANT: Your previous summary did not prepare the reader. "
            "Rewrite it as 70-110 words in 3 sentences: identify the named "
            "subject and development, add concrete explanatory context, then "
            "state the supported practical consequence. Use specific companies, "
            "technologies, evidence, or numbers from the source. Do not use an "
            "unnamed pronoun or phrases such as 'a new development' or "
            "'it was announced'."
        )
    payload = json.dumps({"title": item["title"], "url": item["url"], "body": body[:2600]})
    resp = _invoke_with_retry(
        sub_llm,
        [SystemMessage(content=system), HumanMessage(content=payload)],
        middleware=_summarization_middleware,
    )
    tokens = _response_tokens(resp)
    data = _parse_json_object(resp.content)
    if data is None:
        data = {"summary": item["title"], "tags": ["world"], "importance": 2}
    from news_buddy.image_generator import _article_brief_errors

    enriched = {
        **item,
        "summary": data.get("summary", item["title"]),
        "tags": data.get("tags", []),
        "importance": data.get("importance", 3),
        "image_prompt": data.get("image_prompt", ""),
        "image_layout": data.get("image_layout", ""),
        "image_labels": data.get("image_labels", []),
        "image_alt": data.get("image_alt", ""),
    }
    brief_errors = _article_brief_errors(data)
    if brief_errors:
        raise IncompleteImageBrief(brief_errors, enriched, tokens)
    return enriched, tokens, body


def _repair_image_brief(sub_llm, enriched: dict, errors: list[str]) -> tuple[dict, int]:
    """Ask the model to fix only the image plan, keeping the accepted summary.

    Returns ``(repaired_item, tokens)``. Raises ``IncompleteImageBrief`` again if
    the second attempt is still unpublishable, so the caller falls back to
    publishing the article without an image.
    """
    from news_buddy.image_generator import _article_brief_errors, describe_brief_errors

    system = (_PROMPTS / "image_repair.md").read_text()
    system += "\n\nField definitions:\n" + _prompt_section(
        _PROMPTS / "summarizer.md",
        _IMAGE_FIELD_MARKERS,
    )
    system += "\n\nEditorial image contract:\n" + _prompt_section(
        _PROMPTS / "image_style.md",
        _IMAGE_PLANNER_MARKERS,
    )
    payload = json.dumps(
        {
            "title": enriched["title"],
            "summary": enriched.get("summary", ""),
            "rejected": {key: enriched.get(key) for key in _IMAGE_BRIEF_KEYS},
            "problems": describe_brief_errors(errors),
        }
    )
    resp = _invoke_with_retry(
        sub_llm,
        [SystemMessage(content=system), HumanMessage(content=payload)],
    )
    tokens = _response_tokens(resp)
    data = _parse_json_object(resp.content) or {}
    repaired = {**enriched, **{key: data[key] for key in _IMAGE_BRIEF_KEYS if key in data}}

    remaining = _article_brief_errors(repaired)
    if remaining:
        raise IncompleteImageBrief(remaining, repaired, tokens)
    return repaired, tokens


def _write_digest(output_dir: Path, date_str: str, markdown: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"{date_str}.md"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(markdown, encoding="utf-8")
    tmp.replace(target)
    return target


# ── Nodes ─────────────────────────────────────────────────────────────────────

def fetch_feeds_node(state: DigestState) -> dict:
    """Fetch all RSS feeds in parallel."""
    config = state["config"]
    feeds = config["feeds"]
    lookback = config.get("lookback_hours", 24)
    max_items = config.get("max_items_per_feed", 10)

    if state["dry_run"]:
        _log(state, "[dry-run] fetch_feeds — skipping network calls")
        return {"raw_items": []}

    raw_items: list[dict] = []

    def _fetch(feed: dict) -> list[dict]:
        _log(state, f"Fetching {feed['name']} …")
        try:
            items = _feeds.fetch_feed_items(
                url=feed["url"],
                source_name=feed["name"],
                lookback_hours=lookback,
                max_items=max_items,
            )
            _log(state, f"  {len(items)} items from {feed['name']}")
            return items
        except Exception as e:
            print(f"[warn] {feed['name']} failed: {e}", file=sys.stderr)
            return []

    with ThreadPoolExecutor(max_workers=len(feeds)) as ex:
        futures = [ex.submit(_fetch, feed) for feed in feeds]
        for future in as_completed(futures):
            raw_items.extend(future.result())

    _log(state, f"Fetched {len(raw_items)} total items across {len(feeds)} feeds")
    return {"raw_items": raw_items}


def _is_ai_item(item: dict, keywords: list[str]) -> bool:
    text = (item.get("title", "") + " " + item.get("rss_summary", "")).lower()
    return any(kw in text for kw in keywords)


def _filter_ai_items(items: list[dict], config: dict) -> list[dict]:
    keywords = config.get("ai_keywords", [])
    if not keywords:
        return items
    kw_lower = [k.lower() for k in keywords]
    trusted_sources = set(config.get("trusted_ai_sources", []))
    return [
        it for it in items
        if it.get("source") in trusted_sources or _is_ai_item(it, kw_lower)
    ]


def filter_ai_node(state: DigestState) -> dict:
    """Keep only articles that mention AI-related keywords in title or summary."""
    before = len(state["raw_items"])
    filtered = _filter_ai_items(state["raw_items"], state["config"])
    _log(state, f"AI filter: {before} → {len(filtered)} articles "
                f"(kept articles matching {len(state['config'].get('ai_keywords', []))} keywords)")
    return {"raw_items": filtered}


def _filter_unseen(state: DigestState, items: list[dict]) -> list[dict]:
    if state["force"] or state["test_run"] or state["dry_run"]:
        return items
    return _state.filter_unseen(_DB, items)


def _dedupe_by_url(items: list[dict]) -> list[dict]:
    deduped: list[dict] = []
    seen: set[str] = set()
    for item in items:
        url = item.get("url")
        if not url or url in seen:
            continue
        deduped.append(item)
        seen.add(url)
    return deduped


def _fetch_ai_candidates(state: DigestState, lookback: int, max_items: int) -> list[dict]:
    config = state["config"]
    feeds = config["feeds"]
    raw_items: list[dict] = []

    def _fetch(feed: dict) -> list[dict]:
        _log(state, f"Backfill fetching {feed['name']} ({lookback}h) …")
        try:
            return _feeds.fetch_feed_items(
                url=feed["url"],
                source_name=feed["name"],
                lookback_hours=lookback,
                max_items=max_items,
            )
        except Exception as e:
            print(f"[warn] backfill {feed['name']} failed: {e}", file=sys.stderr)
            return []

    with ThreadPoolExecutor(max_workers=len(feeds)) as ex:
        futures = [ex.submit(_fetch, feed) for feed in feeds]
        for future in as_completed(futures):
            raw_items.extend(future.result())

    filtered = _dedupe_by_url(_filter_ai_items(raw_items, config))
    _log(state, f"Backfill {lookback}h: {len(raw_items)} fetched → "
                f"{len(filtered)} AI")
    return filtered


def _fetch_backfill_candidates(state: DigestState, lookback: int, max_items: int) -> list[dict]:
    filtered = _fetch_ai_candidates(state, lookback, max_items)
    unseen = _filter_unseen(state, filtered)
    _log(state, f"Backfill {lookback}h: {len(unseen)} unseen after dedup")
    return unseen


def _top_up_icymi(state: DigestState, items: list[dict], target: int) -> list[dict]:
    if not state["config"].get("icymi_backfill", False):
        return items
    if state["force"] or state["test_run"] or state["dry_run"]:
        return items
    if len(items) >= target:
        return items

    config = state["config"]
    max_lookback = config.get("max_backfill_lookback_hours", 168)
    backfill_max_items = config.get(
        "backfill_max_items_per_feed",
        max(config.get("max_items_per_feed", 10), 25),
    )
    candidates = _fetch_ai_candidates(state, max_lookback, backfill_max_items)
    used_urls = {it["url"] for it in items}
    added = 0
    for item in candidates:
        url = item["url"]
        if url in used_urls or not _state.is_seen(_DB, url):
            continue
        items.append({**item, "is_icymi": True})
        used_urls.add(url)
        added += 1
        if len(items) >= target:
            break
    _log(state, f"ICYMI backfill added {added}; {len(items)}/{target} target articles")
    return items


def _top_up_min_articles(state: DigestState, unseen: list[dict]) -> list[dict]:
    config = state["config"]
    minimum = config.get("min_articles", 0) or 0
    cap = config.get("max_articles")
    target = min(minimum, cap) if cap is not None else minimum
    if target <= 0 or len(unseen) >= target or state["dry_run"]:
        return unseen

    base_lookback = config.get("lookback_hours", 24)
    max_lookback = config.get("max_backfill_lookback_hours", 168)
    backfill_max_items = config.get(
        "backfill_max_items_per_feed",
        max(config.get("max_items_per_feed", 10), 25),
    )
    seen_urls = {it["url"] for it in unseen}
    lookback = base_lookback

    while len(unseen) < target and lookback < max_lookback:
        lookback = min(lookback * 2, max_lookback)
        candidates = _fetch_backfill_candidates(state, lookback, backfill_max_items)
        added = 0
        for item in candidates:
            url = item["url"]
            if url in seen_urls:
                continue
            unseen.append(item)
            seen_urls.add(url)
            added += 1
            if len(unseen) >= target:
                break
        _log(state, f"Backfill added {added}; {len(unseen)}/{target} target articles")
        if added == 0 and lookback == max_lookback:
            break

    if len(unseen) < target:
        _log(state, f"Only {len(unseen)} unseen articles available after backfill "
                    f"(target {target})")
    return _top_up_icymi(state, unseen, target)


def deduplicate_node(state: DigestState) -> dict:
    """Filter out already-seen articles."""
    raw = state["raw_items"]

    if state["force"] or state["test_run"] or state["dry_run"]:
        _log(state, f"Dedup skipped — {len(raw)} items pass through")
        unseen = raw
    else:
        unseen = _state.filter_unseen(_DB, raw)
        _log(state, f"{len(unseen)} new items after dedup (of {len(raw)} fetched)")

    unseen = _top_up_min_articles(state, unseen)

    # Hard cap to protect API quota: never summarize more than max_articles per run.
    cap = state["config"].get("max_articles")
    if cap is not None and len(unseen) > cap:
        unseen = unseen[:cap]
        _log(state, f"Capped to {cap} articles (max_articles)")
    return {"unseen_items": unseen}


def should_summarize(state: DigestState) -> str:
    """Conditional edge: skip summarization if nothing new."""
    if state["unseen_items"]:
        return "summarize_articles"
    return "write_empty"


def summarize_articles_node(state: DigestState) -> dict:
    """Extract full text and summarize each article in parallel."""
    unseen = state["unseen_items"]

    if state["dry_run"]:
        _log(state, f"[dry-run] summarize_articles — returning stubs for {len(unseen)} items")
        enriched = [
            {**it, "summary": it.get("rss_summary") or it["title"],
             "tags": ["world"], "importance": 3}
            for it in unseen
        ]
        return {"enriched_items": enriched}

    sub_llm = get_sub_model(state["config"])
    enriched: list[dict] = []

    rubric_cfg = state["config"].get("rubric", {})
    rubric_enabled = rubric_cfg.get("enabled", True)
    retry_on_failure = rubric_cfg.get("retry_on_failure", True)
    rubric = RubricMiddleware(
        min_length=rubric_cfg.get("min_summary_length", 60),
        min_words=rubric_cfg.get("min_summary_words"),
        importance_penalty=rubric_cfg.get("importance_penalty", 2),
    )
    brief_retry = state["config"].get("images", {}).get("brief_retry", True)

    def _process(item: dict) -> tuple[dict, int, bool]:
        _log(state, f"Summarizing: {item['title'][:70]}")
        rubric_failed = False
        try:
            try:
                enriched_item, tokens, body = _summarize_one(sub_llm, item)
            except IncompleteImageBrief as brief_exc:
                # The image plan is unusable but the summary is not. Try once to
                # repair just the plan; failing that, publish the article
                # without an image rather than losing it entirely.
                enriched_item, tokens = None, brief_exc.tokens
                if brief_retry:
                    _log(state, "  [brief] Repairing the image plan …")
                    try:
                        enriched_item, repair_tokens = _repair_image_brief(
                            sub_llm, brief_exc.item, brief_exc.errors
                        )
                        tokens += repair_tokens
                        _log(state, "  [brief] Repair PASSED")
                    except IncompleteImageBrief as repair_exc:
                        tokens += repair_exc.tokens
                        print(
                            f"[warn] image brief repair still invalid for "
                            f"{item['url']}: {repair_exc}",
                            file=sys.stderr,
                        )
                    except Exception as repair_exc:
                        print(
                            f"[warn] image brief repair failed for "
                            f"{item['url']}: {repair_exc}",
                            file=sys.stderr,
                        )
                if enriched_item is None:
                    print(
                        f"[warn] unusable image brief for {item['url']}: "
                        f"{brief_exc}; publishing this article without an image",
                        file=sys.stderr,
                    )
                    enriched_item = _without_image_brief(brief_exc.item)

            if rubric_enabled:
                enriched_item = rubric.score(enriched_item)
                if not enriched_item["rubric"]["passed"]:
                    rubric_failed = True
                    _log(state, f"  [rubric] FAILED: {item['title'][:60]}")
                    if retry_on_failure:
                        _log(state, "  [rubric] Retrying with strict prompt …")
                        try:
                            enriched_item2, tokens2, body2 = _summarize_one(sub_llm, item, strict=True)
                            enriched_item2 = rubric.score(enriched_item2)
                            tokens += tokens2
                            if enriched_item2["rubric"]["passed"]:
                                enriched_item = enriched_item2
                                rubric_failed = False
                                _log(state, "  [rubric] Retry PASSED")
                        except Exception as e2:
                            print(f"[warn] rubric retry failed for {item['url']}: {e2}", file=sys.stderr)

            if not state["force"] and not state["test_run"]:
                _state.mark_seen(_DB, item)
                if _rag_enabled():
                    try:
                        from news_buddy import rag as _rag

                        _rag.embed_article(
                            url=item["url"],
                            title=item["title"],
                            summary=enriched_item["summary"],
                            tags=enriched_item["tags"],
                            source=item["source"],
                            published_at=item["published_at"],
                        )
                    except Exception as e:
                        print(f"[warn] embed failed for {item['url']}: {e}", file=sys.stderr)
            return enriched_item, tokens, rubric_failed
        except Exception as e:
            print(f"[warn] summarize failed for {item['url']}: {e}", file=sys.stderr)
            return ({**item, "summary": item.get("rss_summary") or item["title"],
                     "tags": ["world"], "importance": 2}, 0, False)

    total_tokens = 0
    rubric_failures = 0
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {ex.submit(_process, item): item for item in unseen}
        for future in as_completed(futures):
            item_result, tokens, failed = future.result()
            enriched.append(item_result)
            total_tokens += tokens
            if failed:
                rubric_failures += 1

    _log(state, f"Summarized {len(enriched)} articles — {total_tokens} tokens used"
                f" — {rubric_failures} rubric failure(s)")
    return {"enriched_items": enriched, "total_tokens": total_tokens, "rubric_failures": rubric_failures}


def generate_article_images_node(state: DigestState) -> dict:
    """Generate cached article explainer diagrams before publication."""
    image_config = state["config"].get("images", {})
    if not image_config.get("enabled", False):
        _log(state, "Article images disabled")
        return {"images_ready": 0, "image_failures": 0}
    if state["dry_run"]:
        _log(state, "[dry-run] generate_article_images — skipping")
        return {"images_ready": 0, "image_failures": 0}
    if state["test_run"] and not image_config.get("generate_in_test_run", False):
        _log(state, "[test-run] generate_article_images — skipping")
        return {"images_ready": 0, "image_failures": 0}

    from news_buddy.image_generator import generate_article_images

    output_dir = Path(state["config"].get("output_dir", "~/news")).expanduser()
    enriched, ready, failures = generate_article_images(
        state.get("enriched_items", []),
        output_dir,
        image_config,
    )
    _log(state, f"Article images ready: {ready} — generation failures: {failures}")
    if failures and image_config.get("require_all", False):
        raise RuntimeError(
            f"{failures} article image generation request(s) failed; "
            "publication requires a real image for every article"
        )
    return {
        "enriched_items": enriched,
        "images_ready": ready,
        "image_failures": failures,
    }


def format_digest_node(state: DigestState) -> dict:
    """Rank articles and build the Markdown digest string."""
    enriched = state["enriched_items"]
    date_str = state["date_str"]
    max_top = state["config"].get("max_top_stories", 5)

    enriched.sort(key=lambda x: x.get("importance", 3), reverse=True)
    top = enriched[:max_top]
    rest = enriched[max_top:]

    lines: list[str] = [f"# News Digest — {date_str}\n"]

    lines.append("## Top Stories\n")
    for it in top:
        lines.append(f"### [{it['title']}]({it['url']})")
        status = " · ICYMI" if it.get("is_icymi") else ""
        lines.append(f"*{it['source']} · {it['published_at'][:10]}{status}*\n")
        lines.append(f"{it['summary']}\n")

    if rest:
        by_tag: dict[str, list[dict]] = {}
        for it in rest:
            tag = (it.get("tags") or ["other"])[0].title()
            by_tag.setdefault(tag, []).append(it)
        for tag, items in sorted(by_tag.items()):
            lines.append(f"\n## {tag}\n")
            for it in items:
                lines.append(f"### [{it['title']}]({it['url']})")
                status = " · ICYMI" if it.get("is_icymi") else ""
                lines.append(f"*{it['source']} · {it['published_at'][:10]}{status}*\n")
                lines.append(f"{it['summary']}\n")

    return {"digest": "\n".join(lines)}


def write_digest_node(state: DigestState) -> dict:
    """Atomically write the digest to ~/news/YYYY-MM-DD.md."""
    if state["dry_run"]:
        _log(state, "[dry-run] write_digest — not writing file")
        return {"output_path": "/tmp/dry-run-digest.md"}

    output_dir = Path(state["config"].get("output_dir", "~/news")).expanduser()
    path = _write_digest(output_dir, state["date_str"], state["digest"])
    _log(state, f"Digest written → {path}")
    return {"output_path": str(path)}


def write_html_node(state: DigestState) -> dict:
    """Generate a styled HTML digest page alongside the Markdown file."""
    if state["dry_run"]:
        _log(state, "[dry-run] write_html — skipping")
        return {"html_path": "/tmp/dry-run-digest.html"}

    from news_buddy.html_writer import write_html
    from news_buddy.archive_writer import write_archive
    from news_buddy.index_writer import write_index, write_manifest
    import re as _re

    output_dir = Path(state["config"].get("output_dir", "~/news")).expanduser()
    date_str = state["date_str"]

    # Discover neighbouring dates for prev/next navigation
    pattern = _re.compile(r"^\d{4}-\d{2}-\d{2}\.html$")
    existing = sorted([p.stem for p in output_dir.glob("*.html") if pattern.match(p.name)])
    try:
        idx = existing.index(date_str)
        prev_date = existing[idx - 1] if idx > 0 else None
        next_date = existing[idx + 1] if idx < len(existing) - 1 else None
    except ValueError:
        # today's file not yet written — it'll be the newest
        prev_date = existing[-1] if existing else None
        next_date = None

    path = write_html(output_dir, date_str, state.get("enriched_items", []),
                      prev_date=prev_date, next_date=next_date)
    _log(state, f"HTML digest written → {path}")

    # Public search index: skip the per-day file on empty-digest days (nothing
    # to search), but always refresh the manifest against whatever's on disk.
    enriched_items = state.get("enriched_items", [])
    if enriched_items:
        write_index(output_dir, date_str, enriched_items)
    write_manifest(output_dir)
    _log(state, "Search index/manifest updated")

    # Regenerate the archive index to include today
    archive_path = write_archive(output_dir)
    _log(state, f"Archive index updated → {archive_path}")

    return {"html_path": str(path)}


def write_empty_node(state: DigestState) -> dict:
    """Write a short digest noting no new stories."""
    date_str = state["date_str"]
    digest = f"# News Digest — {date_str}\n\nNo new articles found.\n"

    if state["dry_run"]:
        _log(state, "[dry-run] write_empty — no new articles")
        return {"digest": digest, "output_path": "/tmp/dry-run-digest.md"}

    output_dir = Path(state["config"].get("output_dir", "~/news")).expanduser()
    path = _write_digest(output_dir, date_str, digest)
    _log(state, f"Empty digest written → {path}")
    return {"digest": digest, "output_path": str(path)}


# ── Graph assembly ────────────────────────────────────────────────────────────

def build_graph(checkpointing: bool = True):
    graph = StateGraph(DigestState)

    graph.add_node("fetch_feeds",        fetch_feeds_node)
    graph.add_node("filter_ai",          filter_ai_node)
    graph.add_node("deduplicate",        deduplicate_node)
    graph.add_node("summarize_articles", summarize_articles_node)
    graph.add_node("generate_article_images", generate_article_images_node)
    graph.add_node("format_digest",      format_digest_node)
    graph.add_node("write_digest",       write_digest_node)
    graph.add_node("write_empty",        write_empty_node)
    graph.add_node("write_html",         write_html_node)

    graph.set_entry_point("fetch_feeds")
    graph.add_edge("fetch_feeds",        "filter_ai")
    graph.add_edge("filter_ai",          "deduplicate")
    graph.add_conditional_edges("deduplicate", should_summarize)
    graph.add_edge("summarize_articles", "generate_article_images")
    graph.add_edge("generate_article_images", "format_digest")
    graph.add_edge("format_digest",      "write_digest")
    graph.add_edge("write_digest",       "write_html")
    graph.add_edge("write_empty",        "write_html")
    graph.add_edge("write_html",         END)

    checkpointer = MemorySaver() if checkpointing else None
    return graph.compile(checkpointer=checkpointer)


# ── Public API ────────────────────────────────────────────────────────────────

def run_pipeline(
    config: dict,
    date_str: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    test_run: bool = False,
    verbose: bool = False,
) -> dict:
    """
    Run the full curation pipeline.

    Returns a structured result dict:
      {
        "digest":       str,   # full Markdown content
        "output_path":  str,   # path of the written file
        "item_count":   int,   # number of articles summarized
        "error":        str | None,  # set if the pipeline crashed
      }
    """
    resolved_date = date_str or date.today().isoformat()
    graph = build_graph()
    try:
        result = graph.invoke(
            {
                "config": config,
                "date_str": resolved_date,
                "dry_run": dry_run,
                "force": force,
                "test_run": test_run,
                "verbose": verbose,
                "raw_items": [],
                "unseen_items": [],
                "enriched_items": [],
                "digest": "",
                "output_path": "",
                "html_path": "",
                "total_tokens": 0,
                "rubric_failures": 0,
                "images_ready": 0,
                "image_failures": 0,
            },
            config={"configurable": {"thread_id": "news-buddy"}},
        )
        return {
            "digest":       result["digest"],
            "output_path":  result["output_path"],
            "html_path":    result.get("html_path", ""),
            "item_count":      len(result.get("enriched_items", [])),
            "total_tokens":    result.get("total_tokens", 0),
            "rubric_failures": result.get("rubric_failures", 0),
            "images_ready":    result.get("images_ready", 0),
            "image_failures":  result.get("image_failures", 0),
            "error":           None,
        }
    except Exception as exc:
        error_msg = f"{type(exc).__name__}: {exc}"
        print(f"[error] Pipeline failed: {error_msg}", file=sys.stderr)
        return {
            "digest":      "",
            "output_path": "",
            "item_count":  0,
            "error":       error_msg,
        }
