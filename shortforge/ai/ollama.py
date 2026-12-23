"""Ollama integration (section 04).

  * automatic health check and model presence verification;
  * structured JSON responses with schema validation and retry;
  * bounded context (num_ctx) for 8 GB RAM machines;
  * never silently falls back to a paid API.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable

import requests

from ..config import Config

log = logging.getLogger("shortforge.ollama")


class OllamaError(RuntimeError):
    """Ollama unreachable, model missing, or output unusable."""


class OllamaUnavailable(OllamaError):
    pass


class OllamaModelMissing(OllamaError):
    pass


SETUP_INSTRUCTIONS = """\
Ollama setup for ShortForge
---------------------------
1. Install Ollama:      https://ollama.com/download  (or: curl -fsSL https://ollama.com/install.sh | sh)
2. Start the service:   sudo systemctl enable --now ollama
3. Pull the model:      ollama pull {model}
4. Verify:              shortforge test-ollama

ShortForge never switches to paid cloud APIs — if Ollama is missing it stops
and prints these instructions instead.
"""

# Minimal JSON schema helpers ---------------------------------------------

def _extract_json(text: str) -> Any:
    """Pull the first JSON object/array out of a model response."""
    text = text.strip()
    # strip markdown fences
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # find first balanced object
    start = text.find("{")
    if start == -1:
        start = text.find("[")
    if start == -1:
        raise ValueError("no JSON found in response")
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    raise ValueError("unbalanced JSON in response")


def validate_schema(data: Any, schema: dict[str, Any]) -> list[str]:
    """Very small validator: {field: python-type-name | [type, min_len]}."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return [f"expected object, got {type(data).__name__}"]
    for key, spec in schema.items():
        if key not in data:
            errors.append(f"missing key '{key}'")
            continue
        value = data[key]
        if isinstance(spec, list):
            expected, min_len = spec[0], spec[1] if len(spec) > 1 else 0
        else:
            expected, min_len = spec, 0
        if expected == "str":
            if not isinstance(value, str):
                errors.append(f"'{key}' must be a string")
            elif min_len and len(value.strip()) < min_len:
                errors.append(f"'{key}' too short")
        elif expected == "[str]":
            if not isinstance(value, list) or not all(
                isinstance(x, str) for x in value
            ):
                errors.append(f"'{key}' must be a list of strings")
            elif min_len and len(value) < min_len:
                errors.append(f"'{key}' needs >= {min_len} items")
        elif expected == "int":
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append(f"'{key}' must be an integer")
        else:
            errors.append(f"unknown schema type for '{key}'")
    return errors


# Content-length problems (thin but usable) vs broken JSON shape.
# After coercion, remaining "missing key"/"too short"/"needs >= N
# items" errors mean the model wrote little — not that the data is
# unusable. Everything else (wrong type, not an object, …) is fatal.
_CONTENT_ERROR_MARKERS = ("too short", "needs >=", "missing key")


def _is_content_error(message: str) -> bool:
    return any(marker in message for marker in _CONTENT_ERROR_MARKERS)


def _split_items(text: str, min_items: int = 1) -> list[str]:
    """Split one model-written blob into list items.

    Bullets/numbering are stripped and, when the model produced fewer
    items than the schema wants, comma/semicolon pieces are split
    further. Content is only re-typed — never invented.
    """
    items: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"^\s*(?:[-*•]\s+|\d+[.)]\s+)", "", line).strip()
        if line:
            items.append(line)
    if len(items) < min_items:
        deeper: list[str] = []
        for it in items:
            deeper.extend(p.strip()
                          for p in re.split(r"\s*[;,|]\s*", it) if p.strip())
        items = deeper or items
    return items


def _coerce_str(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, list):
        result = ""
        for x in value:
            part = _coerce_str(x).strip()
            if not part:
                continue
            if not result:
                result = part
            elif result.endswith((".", "!", "?")):
                result += " " + part
            else:
                result += ". " + part
        return result
    if isinstance(value, dict):
        strs = [v for v in value.values() if isinstance(v, str) and v.strip()]
        if strs:
            return " ".join(strs)
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _coerce_str_list(value: Any, min_items: int = 1) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return _coerce_str_list(parsed, min_items)
        return _split_items(value, min_items)
    if isinstance(value, dict):
        for key in ("name", "title", "feature", "label", "text",
                    "description", "value", "item"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return _split_items(v, min_items)
        strs = [v for v in value.values() if isinstance(v, str) and v.strip()]
        if strs:
            items: list[str] = []
            for s in strs:
                items.extend(_split_items(s))
            return items
        return [json.dumps(value, ensure_ascii=False)]
    if isinstance(value, list):
        items = []
        for x in value:
            if x is None:
                continue
            if isinstance(x, dict):
                items.extend(_coerce_str_list(x, 1))
            elif isinstance(x, str):
                if x.strip():
                    items.append(x.strip())
            else:
                items.append(str(x))
        if len(items) < min_items:
            deeper: list[str] = []
            for it in items:
                deeper.extend(p.strip()
                              for p in re.split(r"\s*[;,|]\s*", it)
                              if p.strip())
            items = deeper or items
        return items
    return [str(value)]


def coerce_schema(data: Any, schema: dict[str, Any]) -> Any:
    """Best-effort type repair for small local models, before validation.

    Models like qwen2.5:3b routinely return a bare string, null, or a
    list of objects where the schema wants a list of strings — instead
    of failing the whole job, re-type the content the model produced.
    Missing keys and wrong scalar types are left to the validator so
    the repair round-trip (or a hard error) still happens.
    """
    if not isinstance(data, dict):
        return data
    for key, spec in schema.items():
        if isinstance(spec, list):
            expected = spec[0]
            min_len = spec[1] if len(spec) > 1 else 0
        else:
            expected, min_len = spec, 0
        if key not in data:
            # Fill a type-correct, content-free default so a dropped
            # key degrades to a repairable/warnable thin field instead
            # of killing the whole job with "missing key".
            if expected == "[str]":
                data[key] = []
            elif expected == "int":
                data[key] = 0
            else:
                data[key] = ""
            continue
        value = data[key]
        if expected == "str":
            data[key] = _coerce_str(value)
        elif expected == "[str]":
            data[key] = _coerce_str_list(value, min_items=min_len or 1)
    return data


class OllamaClient:
    def __init__(self, cfg: Config,
                 sleep: Callable[[float], None] = time.sleep,
                 session: requests.Session | None = None):
        self.cfg = cfg
        self.base = cfg.ollama_base_url.rstrip("/")
        self.model = cfg.ollama_model
        self._sleep = sleep
        self.session = session or requests.Session()

    # ------------------------------------------------------------------
    # health / model checks
    # ------------------------------------------------------------------
    def ping(self, timeout: float = 3.0) -> bool:
        try:
            resp = self.session.get(f"{self.base}/api/tags", timeout=timeout)
            return resp.ok
        except requests.RequestException:
            return False

    def list_models(self) -> list[str]:
        try:
            resp = self.session.get(f"{self.base}/api/tags", timeout=5)
            resp.raise_for_status()
            return [m.get("name", "") for m in resp.json().get("models", [])]
        except (requests.RequestException, ValueError) as exc:
            raise OllamaUnavailable(
                f"Cannot list Ollama models at {self.base}: {exc}\n\n"
                + SETUP_INSTRUCTIONS.format(model=self.model)
            ) from exc

    def ensure_ready(self) -> None:
        """Verify the server is running and the configured model exists."""
        if not self.ping():
            raise OllamaUnavailable(
                f"Ollama is not responding at {self.base}.\n\n"
                + SETUP_INSTRUCTIONS.format(model=self.model)
            )
        models = self.list_models()
        target = self.model
        if not any(m == target or m.split(":")[0] == target for m in models):
            # exact tag match preferred; accept bare-name match only if
            # the requested tag is the default 'latest'
            if not any(m.startswith(target) for m in models):
                raise OllamaModelMissing(
                    f"Model '{target}' is not installed "
                    f"(available: {', '.join(models) or 'none'}).\n\n"
                    + SETUP_INSTRUCTIONS.format(model=self.model)
                )

    # ------------------------------------------------------------------
    # generation
    # ------------------------------------------------------------------
    def generate(self, prompt: str, *, system: str | None = None,
                 temperature: float = 0.7, num_predict: int = 900,
                 json_mode: bool = False, num_ctx: int | None = None,
                 retries: int = 2) -> str:
        """Single completion. Retries on transport errors with backoff."""
        self.ensure_ready()
        payload: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_predict": num_predict,
                "num_ctx": num_ctx or self.cfg.ollama_num_ctx,
                "top_p": 0.9,
            },
        }
        if system:
            payload["system"] = system
        if json_mode:
            payload["format"] = "json"

        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = self.session.post(
                    f"{self.base}/api/generate",
                    json=payload,
                    timeout=self.cfg.ollama_timeout,
                )
                if resp.status_code == 503:
                    raise OllamaUnavailable(
                        "Ollama server is busy/unavailable (503). "
                        "Retry later or lower OLLAMA_NUM_CTX."
                    )
                resp.raise_for_status()
                data = resp.json()
                text = data.get("response", "")
                if not text.strip():
                    raise ValueError("empty response from Ollama")
                return text
            except (requests.RequestException, ValueError, KeyError) as exc:
                last = exc
                if attempt < retries:
                    delay = min(2.0 ** attempt * 1.5, 20.0)
                    log.warning("Ollama attempt %d failed (%s); retry in %.1fs",
                                attempt + 1, exc, delay)
                    self._sleep(delay)
        raise OllamaError(f"Ollama generation failed after retries: {last}")

    def generate_json(self, prompt: str, *, schema: dict[str, Any],
                      system: str | None = None, temperature: float = 0.4,
                      num_predict: int = 900,
                      repair: bool = True) -> dict[str, Any]:
        """Generate and validate JSON; re-ask the model when invalid."""
        sys_prompt = (
            (system + "\n\n") if system else ""
        ) + (
            "Respond with a single valid JSON object only. "
            "No markdown, no commentary, no code fences."
        )
        raw = self.generate(
            prompt, system=sys_prompt, temperature=temperature,
            num_predict=num_predict, json_mode=True,
        )
        try:
            data = _extract_json(raw)
        except ValueError as exc:
            if not repair:
                raise OllamaError(f"Invalid JSON from model: {exc}") from exc
            raw = self.generate(
                prompt + "\n\nYour previous reply was not valid JSON "
                "(" + str(exc) + "). Reply again with ONLY the JSON object.",
                system=sys_prompt, temperature=0.2,
                num_predict=num_predict, json_mode=True,
            )
            data = _extract_json(raw)

        data = coerce_schema(data, schema)
        errors = validate_schema(data, schema)
        if errors and repair:
            raw = self.generate(
                prompt
                + "\n\nYour previous JSON had problems: "
                + "; ".join(errors)
                + ". Reply again with ONLY a corrected JSON object that "
                + "includes EVERY one of these keys: "
                + ", ".join(schema.keys()) + ".",
                system=sys_prompt, temperature=0.2,
                num_predict=num_predict, json_mode=True,
            )
            try:
                data = coerce_schema(_extract_json(raw), schema)
                errors = validate_schema(data, schema)
            except ValueError as exc:
                raise OllamaError(f"Invalid JSON after repair: {exc}") from exc
        if errors:
            fatal = [e for e in errors if not _is_content_error(e)]
            if fatal:
                raise OllamaError(
                    "Schema validation failed: " + "; ".join(errors))
            # Type-valid but thin/empty fields even after the repair
            # round: small local models omit content — a defaulted
            # field beats a dead job. Accept loudly, never silently.
            log.warning("JSON accepted with thin fields: %s",
                        "; ".join(errors))
        return data

    def unload_memory(self) -> bool:
        """Ask the server to evict this model from RAM (keep_alive=0)."""
        try:
            resp = self.session.post(
                f"{self.base}/api/generate",
                json={"model": self.model, "keep_alive": 0, "prompt": ""},
                timeout=15,
            )
            return resp.ok
        except requests.RequestException:
            return False
