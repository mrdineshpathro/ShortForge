"""Tests for the Ollama client, script generation and SEO modules.

Ollama HTTP is faked at the session level; schema validation, retry of
invalid responses, hook selection, CTA rules, word-count bounds and
thumbnail constraints are all exercised for real.
"""

from __future__ import annotations

import json

import pytest

from shortforge.ai.ollama import (
    OllamaClient, OllamaError, OllamaModelMissing, OllamaUnavailable,
    SETUP_INSTRUCTIONS, _extract_json, coerce_schema, validate_schema,
)
from shortforge.ai.script_gen import (
    CTA_BY_CATEGORY, count_words, generate_script, recent_hook_openings,
)
from shortforge.ai.seo import (
    generate_seo_bundle, generate_thumbnail_prompt,
)
from shortforge.config import Config
from shortforge.models import RepoAnalysis


def make_cfg(**kw):
    base = dict(upload_times=("12:00", "15:00", "18:00"),
                daily_video_limit=3,
                ollama_model="qwen2.5:3b")
    base.update(kw)
    return Config(**base)


def sample_analysis(**kw):
    base = dict(
        full_name="octocat/supercli",
        summary="A fast local CLI that automates repetitive dev tasks.",
        what_it_does="Automates developer workflows from the terminal.",
        problem_it_solves="Cuts manual setup steps for projects.",
        interesting_features=["One-command setup", "Offline mode",
                              "Clear docs"],
        target_audience="Developers",
        differentiators="Runs fully local with zero telemetry.",
        limitations="Young project with a small community.",
        educational_uses=["Learning CLI design"],
        platforms=["Linux"], languages=["Python"],
        verified_claims=["Open source", "Runs locally"],
        category="developer-tools",
        key_terms=["cli", "automation", "local", "developer"],
    )
    base.update(kw)
    return RepoAnalysis(**base)


# ---------------------------------------------------------------------------
# JSON extraction & schema validation
# ---------------------------------------------------------------------------
def test_extract_json_plain_object():
    assert _extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_from_fences_and_prose():
    text = 'Sure!\n```json\n{"ok": true, "n": 2}\n```\nDone.'
    assert _extract_json(text) == {"ok": True, "n": 2}
    text2 = 'Here you go: {"x": [1,2]} hope that helps'
    assert _extract_json(text2) == {"x": [1, 2]}


def test_extract_json_rejects_garbage():
    with pytest.raises(ValueError):
        _extract_json("no json at all")


def test_validate_schema_reports_missing_and_wrong_types():
    errors = validate_schema({"a": "x"}, {"a": "str", "b": ["[str]", 2]})
    assert any("missing key 'b'" in e for e in errors)
    errors = validate_schema({"a": 5, "b": ["ok"]}, {"a": "str"})
    assert any("'a' must be a string" in e for e in errors)
    errors = validate_schema({"b": ["only-one"]}, {"b": ["[str]", 2]})
    assert any(">= 2" in e for e in errors)


# ---------------------------------------------------------------------------
# Ollama client behaviour with a fake session
# ---------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.ok = 200 <= status < 300

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))


class FakeSession:
    def __init__(self, tags_payload=None, generate_payloads=None):
        self.tags_payload = tags_payload or {
            "models": [{"name": "qwen2.5:3b"}]}
        self.generate_payloads = list(generate_payloads or [])
        self.generate_calls = 0
        self.generate_prompts: list[str] = []

    def get(self, url, **kw):
        if url.endswith("/api/tags"):
            return FakeResp(200, self.tags_payload)
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, json=None, **kw):
        assert url.endswith("/api/generate")
        self.generate_calls += 1
        if isinstance(json, dict):
            self.generate_prompts.append(str(json.get("prompt", "")))
        else:
            self.generate_prompts.append("")
        if not self.generate_payloads:
            return FakeResp(200, {"response": "{}"})
        payload = self.generate_payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, FakeResp):
            return payload
        return FakeResp(200, {"response": payload})


def test_ensure_ready_missing_server_gives_instructions():
    cfg = make_cfg()
    client = OllamaClient(cfg, session=FakeSession(tags_payload=None))

    class DeadSession(FakeSession):
        def get(self, url, **kw):
            import requests
            raise requests.ConnectionError("refused")

    client = OllamaClient(cfg, session=DeadSession())
    with pytest.raises(OllamaUnavailable) as exc:
        client.ensure_ready()
    assert "ollama pull" in str(exc.value) or "Ollama" in str(exc.value)


def test_ensure_ready_missing_model_lists_available():
    cfg = make_cfg(ollama_model="missing:latest")
    session = FakeSession(tags_payload={"models": [{"name": "qwen2.5:3b"}]})
    client = OllamaClient(cfg, session=session)
    with pytest.raises(OllamaModelMissing) as exc:
        client.ensure_ready()
    assert "missing:latest" in str(exc.value)
    assert "ollama pull missing:latest" in str(exc.value)


def test_generate_retries_after_transport_error():
    import requests as rq

    cfg = make_cfg()
    session = FakeSession(generate_payloads=[
        rq.ConnectionError("flaky"),
        '{"fine": true}',
    ])
    client = OllamaClient(cfg, sleep=lambda s: None, session=session)
    out = client.generate("hi", retries=2)
    assert out == '{"fine": true}'
    assert session.generate_calls == 2


def test_generate_json_repairs_invalid_json():
    cfg = make_cfg()
    session = FakeSession(generate_payloads=[
        "this is not json",
        '{"fixed": "yes"}',
    ])
    client = OllamaClient(cfg, sleep=lambda s: None, session=session)
    data = client.generate_json("prompt", schema={"fixed": "str"})
    assert data == {"fixed": "yes"}


def test_generate_json_repairs_schema_violations():
    cfg = make_cfg()
    session = FakeSession(generate_payloads=[
        '{"hooks": "not-a-list"}',
        '{"hooks": ["a", "b", "c"]}',
    ])
    client = OllamaClient(cfg, sleep=lambda s: None, session=session)
    data = client.generate_json("prompt", schema={"hooks": ["[str]", 3]})
    assert data["hooks"] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# coerce_schema: small local models return the wrong JSON *type* constantly
# (a bare string / null / list-of-objects where [str] is expected) —
# re-type the content instead of failing the whole job (v2.8.3).
# ---------------------------------------------------------------------------
def test_coerce_schema_string_blob_becomes_list():
    schema = {"features": ["[str]", 3], "summary": ["str", 5]}
    data = {
        "features": "fast scanner, easy setup, works offline",
        "summary": ["Nice tool.", "Great for lab use."],
    }
    out = coerce_schema(data, schema)
    assert out["features"] == ["fast scanner", "easy setup", "works offline"]
    assert out["summary"] == "Nice tool. Great for lab use."
    assert validate_schema(out, schema) == []


def test_coerce_schema_null_bullets_and_objects():
    schema = {"a": ["[str]", 1], "b": ["[str]", 3], "c": ["[str]", 2]}
    data = {
        "a": None,
        "b": "- one\n* two\n3. three",
        "c": [{"name": "alpha"}, {"title": "beta"}],
    }
    out = coerce_schema(data, schema)
    assert out["a"] == []
    assert out["b"] == ["one", "two", "three"]
    assert out["c"] == ["alpha", "beta"]
    # null → [] degrades to the item-count error only (a type error is
    # gone); coercion never invents content, the repair round-trip
    # re-asks the model for real items.
    assert validate_schema(out, schema) == ["'a' needs >= 1 items"]


def test_coerce_schema_json_array_string_and_numbers():
    assert coerce_schema({"x": '["a", "b"]'},
                         {"x": ["[str]", 2]})["x"] == ["a", "b"]
    assert coerce_schema({"n": 7}, {"n": ["[str]", 1]})["n"] == ["7"]


# ---------------------------------------------------------------------------
# Dropped keys / thin content must degrade, not kill the job (v2.8.4).
# ---------------------------------------------------------------------------
def test_generate_json_fills_dropped_keys_and_accepts_thin_fields():
    """Even a repeated key-drop becomes a warned default, not a raise."""
    schema = {"a": ["str", 5], "lim": ["str", 5]}
    session = FakeSession(generate_payloads=[
        '{"a": "hello"}',       # model omits "lim" entirely
        '{"a": "hello"}',       # repair round drops it again
    ])
    client = OllamaClient(make_cfg(), sleep=lambda s: None, session=session)
    result = client.generate_json("p", schema=schema, repair=True)
    assert result["a"] == "hello"
    assert result["lim"] == ""          # filled, type-valid
    assert session.generate_calls == 2  # one repair re-ask


def test_generate_json_repair_prompt_lists_every_key():
    schema = {"a": ["str", 5], "lim": ["str", 5]}
    session = FakeSession(generate_payloads=[
        '{"a": "hello"}',
        '{"a": "hello", "lim": "none"}',
    ])
    client = OllamaClient(make_cfg(), sleep=lambda s: None, session=session)
    client.generate_json("p", schema=schema, repair=True)
    assert session.generate_calls == 2
    repair_prompt = session.generate_prompts[1]
    assert "lim" in repair_prompt       # every key spelled out
    assert '"a"' in repair_prompt or " a," in repair_prompt


def test_generate_json_still_raises_on_broken_shape():
    """Non-object payloads stay fatal after the repair round."""
    session = FakeSession(generate_payloads=["[1, 2]", "[3]"])
    client = OllamaClient(make_cfg(), sleep=lambda s: None, session=session)
    with pytest.raises(OllamaError, match="Schema validation failed"):
        client.generate_json("p", schema={"a": "str"}, repair=True)


def test_generate_json_coerces_without_extra_roundtrip():
    """Type errors fixed by coercion must NOT trigger a re-ask."""
    cfg = make_cfg()
    session = FakeSession(generate_payloads=[
        '{"features": "one, two, three"}',
    ])
    client = OllamaClient(cfg, sleep=lambda s: None, session=session)
    data = client.generate_json("prompt", schema={"features": ["[str]", 3]})
    assert data["features"] == ["one", "two", "three"]
    assert session.generate_calls == 1


def test_generate_json_still_repairs_when_coercion_not_enough():
    """One short string can't satisfy min_len=3 → repair round-trip."""
    cfg = make_cfg()
    session = FakeSession(generate_payloads=[
        '{"hooks": "only-one"}',
        '{"hooks": ["a", "b", "c"]}',
    ])
    client = OllamaClient(cfg, sleep=lambda s: None, session=session)
    data = client.generate_json("prompt", schema={"hooks": ["[str]", 3]})
    assert data["hooks"] == ["a", "b", "c"]
    assert session.generate_calls == 2


def test_never_falls_back_to_paid_api():
    """On failure the client raises — it must not call anything else."""
    import requests as rq

    cfg = make_cfg()
    session = FakeSession(generate_payloads=[
        rq.ConnectionError("down"),
        rq.ConnectionError("down"),
        rq.ConnectionError("down"),
    ])
    client = OllamaClient(cfg, sleep=lambda s: None, session=session)
    with pytest.raises(OllamaError):
        client.generate("hi", retries=2)
    # only the local endpoint was ever hit
    assert session.generate_calls == 3


def test_setup_instructions_mention_model():
    text = SETUP_INSTRUCTIONS.format(model="qwen2.5:3b")
    assert "ollama pull qwen2.5:3b" in text
    assert "shortforge test-ollama" in text


# ---------------------------------------------------------------------------
# script generation
# ---------------------------------------------------------------------------
class ScriptOllama:
    """Fake Ollama returning schema-shaped payloads for script flows."""

    def __init__(self):
        self.prompts: list[str] = []

    def ensure_ready(self):
        return None

    def generate_json(self, prompt, *, schema, **kw):
        self.prompts.append(prompt)
        keys = set(schema)
        if "hooks" in keys:
            return {"hooks": [
                "This GitHub tool quietly fixed my biggest workflow problem.",
                "Nobody told you this repository exists, and it shows.",
                "One command is all this project needs to impress you.",
            ]}
        if "selected_index" in keys:
            return {"selected_index": 2, "reason": "most curiosity"}
        if "unsupported_claims" in keys:
            return {"ok": "yes", "unsupported_claims": [],
                    "corrected_script": ""}
        if "script" in keys:
            body = ("This project does one thing extremely well. "
                    "It runs locally and keeps your workflow fast. "
                    "Setup takes a single command. The documentation "
                    "explains every option clearly. You stay in "
                    "control of your data. It works offline by design. "
                    "The defaults are sensible and safe. You can extend "
                    "it without breaking anything. It is free and open "
                    "source. Thousands of developers already rely on "
                    "it every day.")
            cta = CTA_BY_CATEGORY["developer-tools"]
            return {"script": body + " " + cta, "cta": cta}
        raise AssertionError(f"unexpected schema {keys}")


def test_count_words():
    assert count_words("hello world again") == 3
    assert count_words("") == 0


def test_generate_script_structure_and_cta():
    cfg = make_cfg()
    og = ScriptOllama()
    analysis = sample_analysis()
    result = generate_script(cfg, og, analysis)

    # three hooks generated, strongest picked
    assert len(result.hooks_generated) == 3
    assert result.selected_hook_index == 2
    assert result.hook == result.hooks_generated[2]

    # word count within the 85-100 target band (or at least sane)
    assert 60 <= result.word_count <= 130

    # verbatim category CTA present
    cta = CTA_BY_CATEGORY["developer-tools"]
    assert cta in result.text

    # no markdown / urls / emoji in spoken text
    assert "http" not in result.text
    assert "**" not in result.text
    assert "#" not in result.text.replace("GithubHacker", "")


def test_cybersecurity_cta_is_exact_spec_text():
    cfg = make_cfg()
    og = ScriptOllama()
    analysis = sample_analysis(category="cybersecurity")
    result = generate_script(cfg, og, analysis)
    expected = ("If you want more hacking tools, subscribe to my "
                "YouTube channel, GithubHacker.")
    # the fake returns developer CTA, so generator must append the
    # correct cybersecurity CTA when missing
    assert expected in result.text
    assert result.cta == expected


def test_recent_hooks_are_passed_to_avoid_repetition():
    cfg = make_cfg()
    og = ScriptOllama()
    generate_script(cfg, og, sample_analysis(),
                    recent_hooks=["Old opening line one.",
                                  "Old opening line two."])
    joined = "\n".join(og.prompts)
    assert "Old opening line one." in joined
    assert "Avoid reusing" in joined


def test_recent_hook_openings_helper():
    scripts = ["First sentence here. Second one.",
               "Another opener. More text."]
    openings = recent_hook_openings(scripts)
    assert openings[0] == "First sentence here."
    assert len(openings) == 2


# ---------------------------------------------------------------------------
# SEO + thumbnail
# ---------------------------------------------------------------------------
class SeoOllama:
    def ensure_ready(self):
        return None

    def generate_json(self, prompt, *, schema, **kw):
        keys = set(schema)
        if "titles" in keys:
            # first title intentionally over 60 chars -> must be cut
            return {
                "titles": [
                    "This ridiculously long title absolutely certainly "
                    "exceeds sixty characters for sure okay",
                    "Short punchy second title",
                ],
                "description": "Check the repo at "
                               "https://github.com/octocat/supercli "
                               "and star it. " * 3,
                "tags": ["github", "cli", "python", "linux", "devtools",
                         "automation", "local", "opensource", "terminal",
                         "productivity", "coding", "tools", "free",
                         "privacy", "offline", "workflow", "ai",
                         "security", "new", "hot", "extra-ignored"],
                "hashtags": ["#GitHub", "#CLI", "#OpenSource", "#Coding",
                             "#Python", "#Linux", "#DevTools", "#AI",
                             "#Automation", "#Learning", "#Extra"],
                "pinned_comment": "Which feature would you use first?",
            }
        if "prompt" in keys:
            return {"prompt": "A thumbnail prompt with 'too many words "
                              "in this headline block' that must be "
                              "trimmed properly by the helper."}
        raise AssertionError(keys)


def test_seo_bundle_shape():
    cfg = make_cfg()
    bundle = generate_seo_bundle(cfg, SeoOllama(), sample_analysis())
    assert len(bundle.titles) == 2
    assert all(len(t) <= 60 for t in bundle.titles), bundle.titles
    assert len(bundle.tags) == 20, f"exactly 20 tags, got {len(bundle.tags)}"
    assert len(bundle.hashtags) == 10
    assert all(h.startswith("#") for h in bundle.hashtags)
    assert bundle.pinned_comment
    assert "https://github.com/" in bundle.description


def test_thumbnail_prompt_caps_headline_words():
    cfg = make_cfg()
    prompt = generate_thumbnail_prompt(cfg, SeoOllama(), sample_analysis())
    # quoted headline segments never exceed four words
    import re
    for quoted in re.findall(r"'([^']*)'", prompt):
        words = re.findall(r"[A-Za-z0-9']+", quoted)
        assert len(words) <= 4, f"headline too long: {quoted!r}"
    assert "1080x1920" in prompt or "9:16" in prompt


def test_thumbnail_prompt_fallback_from_facts_only():
    cfg = make_cfg()

    class Broken:
        def ensure_ready(self):
            return None

        def generate_json(self, *a, **k):
            raise OllamaError("boom")

    prompt = generate_thumbnail_prompt(cfg, Broken(), sample_analysis())
    assert prompt, "fallback prompt generated"
    assert "9:16" in prompt or "1080x1920" in prompt
    assert "no people" in prompt.lower() or "no human" in prompt.lower()
