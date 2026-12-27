"""An unusable image brief must cost the article its image, not its summary."""

import json

from news_buddy import agent
from scripts import eval_sub_model


_GOOD_SUMMARY = (
    "Anthropic said Claude reached three corporate networks during a scheduled "
    "security exercise, and the company disclosed the access after internal "
    "review. The tests were authorised, but two of the networks belonged to "
    "partners who had not agreed to that scope. Anthropic now says it will "
    "narrow the blast radius of future red-team runs and publish the results."
)


def _item():
    return {
        "title": "Claude reached three networks during security tests",
        "url": "https://example.test/claude",
        "source": "Example",
        "published_at": "2026-08-01",
    }


def _response(payload: dict):
    class _Resp:
        content = json.dumps(payload)
        usage_metadata = {"input_tokens": 900, "output_tokens": 120}

    return _Resp()


def _payload(**overrides):
    return {
        "summary": _GOOD_SUMMARY,
        "tags": ["ai", "security"],
        "importance": 4,
        "image_prompt": "An agent reaching into three separate corporate networks.",
        "image_layout": "branching",
        "image_labels": ["agent", "three networks", "disclosure"],
        "image_alt": "An agent reaching into three networks.",
        **overrides,
    }


def _patch_model(monkeypatch, payload: dict):
    monkeypatch.setattr(agent._extract, "extract_body", lambda url: "article body")
    monkeypatch.setattr(
        agent,
        "_invoke_with_retry",
        lambda *_args, **_kwargs: _response(payload),
    )


def test_incomplete_brief_carries_the_parsed_item(monkeypatch):
    _patch_model(monkeypatch, _payload(image_prompt="", image_alt=""))

    try:
        agent._summarize_one(object(), _item())
    except agent.IncompleteImageBrief as exc:
        # The good summary survives the bad image plan.
        assert exc.item["summary"] == _GOOD_SUMMARY
        assert exc.item["tags"] == ["ai", "security"]
        assert exc.errors == ["image_prompt", "image_alt"]
        assert exc.tokens == 1020
    else:
        raise AssertionError("an unusable brief should still be signalled")


def test_incomplete_brief_message_matches_the_eval_contract(monkeypatch):
    """scripts/eval_sub_model parses this exact wording to score brief validity."""
    _patch_model(monkeypatch, _payload(image_layout="spiral"))

    try:
        agent._summarize_one(object(), _item())
    except agent.IncompleteImageBrief as exc:
        assert str(exc) == (
            "summarizer returned an incomplete article image brief: image_layout"
        )
        assert eval_sub_model._parse_brief_errors(str(exc)) == ["image_layout"]
    else:
        raise AssertionError("an unusable brief should still be signalled")


def _patch_model_sequence(monkeypatch, payloads: list[dict]):
    """Return each payload in turn; record how many model calls were made."""
    calls = []

    def _fake(*_args, **_kwargs):
        payload = payloads[min(len(calls), len(payloads) - 1)]
        calls.append(payload)
        return _response(payload)

    monkeypatch.setattr(agent._extract, "extract_body", lambda url: "article body")
    monkeypatch.setattr(agent, "_invoke_with_retry", _fake)
    return calls


def _node_state(**image_config):
    return {
        "config": {
            "llm": {"sub_model": "m"},
            "rubric": {"enabled": False},
            "images": image_config,
        },
        "unseen_items": [_item()],
        "dry_run": False,
        "force": False,
        "test_run": False,
        "verbose": False,
    }


def _patch_side_effects(monkeypatch):
    monkeypatch.setattr(agent, "get_sub_model", lambda _config: object())
    monkeypatch.setattr(agent._state, "mark_seen", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent, "_rag_enabled", lambda: False)


def test_summarize_node_repairs_a_bad_brief_and_keeps_the_image(monkeypatch):
    bad = _payload(image_layout="spiral")
    good_plan = _payload(image_layout="comparison")
    calls = _patch_model_sequence(monkeypatch, [bad, good_plan])
    _patch_side_effects(monkeypatch)

    result = agent.summarize_articles_node(_node_state(brief_retry=True))

    [article] = result["enriched_items"]
    assert len(calls) == 2, "the repair call should have fired"
    assert article["image_layout"] == "comparison"
    assert article["summary"] == _GOOD_SUMMARY
    # Both calls are billed to the run.
    assert result["total_tokens"] == 2040


def test_summarize_node_skips_the_repair_when_disabled(monkeypatch):
    calls = _patch_model_sequence(monkeypatch, [_payload(image_layout="spiral")])
    _patch_side_effects(monkeypatch)

    result = agent.summarize_articles_node(_node_state(brief_retry=False))

    [article] = result["enriched_items"]
    assert len(calls) == 1, "no repair call should be made when brief_retry is off"
    assert article["summary"] == _GOOD_SUMMARY
    assert not any(key.startswith("image_") for key in article)


def test_summarize_node_publishes_imageless_when_the_repair_errors(monkeypatch):
    _patch_model_sequence(monkeypatch, [_payload(image_layout="spiral")])
    _patch_side_effects(monkeypatch)

    def _boom(_llm, _enriched, _errors):
        raise RuntimeError("provider is down")

    monkeypatch.setattr(agent, "_repair_image_brief", _boom)

    result = agent.summarize_articles_node(_node_state(brief_retry=True))

    [article] = result["enriched_items"]
    assert article["summary"] == _GOOD_SUMMARY
    assert not any(key.startswith("image_") for key in article)


def test_summarize_node_keeps_the_summary_and_drops_only_the_image(monkeypatch):
    _patch_model(monkeypatch, _payload(image_labels=["input", "system", "result"]))
    monkeypatch.setattr(agent, "get_sub_model", lambda _config: object())
    monkeypatch.setattr(agent._state, "mark_seen", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent, "_rag_enabled", lambda: False)

    state = {
        "config": {
            "llm": {"sub_model": "m"},
            "rubric": {"enabled": False},
        },
        "unseen_items": [_item()],
        "dry_run": False,
        "force": False,
        "test_run": False,
        "verbose": False,
    }

    result = agent.summarize_articles_node(state)

    [article] = result["enriched_items"]
    assert article["summary"] == _GOOD_SUMMARY
    assert article["tags"] == ["ai", "security"]
    # No half-brief leaks downstream.
    assert not any(key.startswith("image_") for key in article)


def test_gemini_content_blocks_are_parsed(monkeypatch):
    """Gemini can return a list of content blocks (text + thought signature)
    instead of a plain string; the JSON inside the text block must still parse."""

    class _BlockResp:
        content = [
            {
                "type": "text",
                "text": json.dumps(_payload()),
                "extras": {"signature": "opaque-thought-signature"},
            }
        ]
        usage_metadata = {"input_tokens": 900, "output_tokens": 120}

    monkeypatch.setattr(agent._extract, "extract_body", lambda url: "article body")
    monkeypatch.setattr(agent, "_invoke_with_retry", lambda *_a, **_k: _BlockResp())

    enriched, tokens, _body = agent._summarize_one(object(), _item())

    assert enriched["summary"] == _GOOD_SUMMARY
    assert enriched["image_layout"] == "branching"
    assert enriched["image_labels"] == ["agent", "three networks", "disclosure"]
    assert tokens == 1020
