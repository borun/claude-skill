#!/usr/bin/env python3
"""Self-maintaining command-line client for the Anthropic Claude API (Messages API).

  claude.py ask     "question" [-f FILE ...] [-m MODEL[-EFFORT]] [-s SYSTEM] [-t LEVEL] [-c ID] [--max-tokens N] [--yes]
                    [--stream | --no-stream]
  claude.py check   [MODEL[-EFFORT]] [--probe] [--refresh]
  claude.py models  [--all] [--refresh]
  claude.py doctor
  claude.py catalog

Model aliases (fable, opus, sonnet, haiku) are resolved against Anthropic's live
model list for your key, newest active stable version first, so new releases need
no edits. Effort levels come from live model capabilities and are verified by the
API itself: what it accepts or rejects is remembered. Prices are not published by
the API, so they live in catalog.json: the copy bundled with the skill, or a user
copy in the config directory, whichever was checked more recently.

API key lookup order: $ANTHROPIC_API_KEY, then the system keychain (macOS Keychain
or Linux Secret Service) item with service name "anthropic-api-key".

Settings: ~/.config/claude-skill/config.json, e.g. {"default_model": "opus-high", "max_cost": 1},
or the environment variables CLAUDE_DEFAULT_MODEL, CLAUDE_MAX_COST and CLAUDE_MAX_TOKENS,
which take precedence. (max_input_cost / CLAUDE_MAX_INPUT_COST, from 1.0, are still read.)

Long requests (large inputs, or high effort and above) stream, with room for thinking:
thinking counts toward max_tokens. Overload, rate-limit and server errors are retried;
a connection that drops mid-answer is reported, never silently sent again.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import difflib
import http.client
import json
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

__version__ = "1.1.0"

API_BASE = os.environ.get("ANTHROPIC_API_BASE", "https://api.anthropic.com/v1").rstrip("/")
API_VERSION = os.environ.get("ANTHROPIC_API_VERSION", "2023-06-01")
KEYCHAIN_SERVICE = "anthropic-api-key"
SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "claude-skill"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "claude-skill"
CONFIG_PATH = Path(os.environ.get("CLAUDE_CONFIG") or CONFIG_DIR / "config.json")
BUNDLED_CATALOG = SKILL_DIR / "catalog.json"
USER_CATALOG = CONFIG_DIR / "catalog.json"
STATE_PATH = Path(os.environ.get("CLAUDE_STATE") or CACHE_DIR / "state.json")
CONVERSATIONS_DIR = CACHE_DIR / "conversations"
MODEL_LIST_TTL = 24 * 3600
PRICE_STALE_DAYS = 30
MAX_INPUT_TOKENS_UNPRICED = 150_000
MAX_TEXT_FILE_BYTES = 2_000_000
MAX_IMAGE_FILE_BYTES = 20_000_000
MAX_PDF_FILE_BYTES = 32_000_000
STREAM_THRESHOLD = 21_000   # above this max_tokens the API requires streaming
LONG_MAX_TOKENS = 64_000    # max_tokens for a streamed request when none is set: room to think and answer
STREAM_INPUT_TOKENS = 8_000  # from this input size, or at high effort and above, requests stream
COUNT_TOKENS_ABOVE = 20_000  # estimates above this are replaced by the API's exact count
LARGE_INPUT_WARN = 100_000
MAX_RETRIES = 2
RETRY_STATUSES = (429, 500, 502, 503, 504, 529)
RETRY_BASE = float(os.environ.get("CLAUDE_RETRY_SECONDS", "1"))
# What a request tends to spend on thinking plus the answer, by effort: (fixed part, share of the input).
# A rough guide for the cost guard, from observed long-review runs; the exact spend shows after the call.
OUTPUT_GUESS = {
    "low": (300, 0.02), "medium": (800, 0.1), "high": (1_500, 0.4), "xhigh": (3_000, 0.6), "max": (5_000, 0.8),
}
BASE_EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max"]


def _load_config() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        print(f"[claude] ignoring {CONFIG_PATH}: {err}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


CONFIG = _load_config()


def _setting(env: str, key: str, default):
    val = os.environ.get(env)
    if val is not None and val != "":
        return val
    cfg = CONFIG.get(key)
    return cfg if cfg is not None and cfg != "" else default


DEFAULT_MODEL = str(_setting("CLAUDE_DEFAULT_MODEL", "default_model", "sonnet"))


def _max_cost() -> float:
    """The cost guard, in USD per request. max_input_cost / CLAUDE_MAX_INPUT_COST are the 1.0 names."""
    for env, key in (("CLAUDE_MAX_COST", "max_cost"), ("CLAUDE_MAX_INPUT_COST", "max_input_cost")):
        value = os.environ.get(env)
        if value in (None, ""):
            value = CONFIG.get(key)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            print(f"[claude] ignoring {env} / {key}={value!r}: not a number", file=sys.stderr)
    return 0.50


MAX_COST = _max_cost()
MAX_TOKENS_SET = bool(os.environ.get("CLAUDE_MAX_TOKENS") or CONFIG.get("max_tokens"))
try:
    DEFAULT_MAX_TOKENS = max(1, int(_setting("CLAUDE_MAX_TOKENS", "max_tokens", 16384)))
except (TypeError, ValueError):
    DEFAULT_MAX_TOKENS = 16384

_V = r"(\d+(?:-\d+)*?)(?:-(\d{8}))?"
# Alias -> pattern over live model IDs. Prefers active, highest version, unpinned alias over dated snapshot.
FAMILIES = {
    "fable": rf"claude-fable-{_V}",
    "opus": rf"claude-opus-{_V}",
    "sonnet": rf"claude-sonnet-{_V}",
    "haiku": rf"claude-haiku-{_V}",
}
# Used only when the live list can't be fetched and nothing is cached.
FALLBACK = {
    "fable": "claude-fable-5-2",
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
}
ALLOWED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
TODAY = dt.date.today()


# ---------------------------------------------------------------- utilities

def die(message: str) -> None:
    print(f"claude: {message}", file=sys.stderr)
    sys.exit(1)


def note(message: str) -> None:
    print(f"[claude] {message}", file=sys.stderr)


def today() -> str:
    return TODAY.isoformat()


def days_since(iso: str | None) -> int | None:
    try:
        return (TODAY - dt.date.fromisoformat(str(iso))).days
    except ValueError:
        return None


def version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("-"))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as err:
        note(f"could not read {path}: {err}")
        return default


def money(value: float) -> str:
    if value < 0.0001:
        return "<$0.0001"
    return f"${value:.4f}" if value < 0.01 else f"${value:.2f}"


def load_catalog() -> tuple[dict, Path | None]:
    """The most recently checked of the user's catalog and the bundled one (the user's wins a tie)."""
    override = os.environ.get("CLAUDE_CATALOG")
    candidates = [Path(override)] if override else [USER_CATALOG, BUNDLED_CATALOG]
    best: dict = {}
    best_path = None
    for path in candidates:
        data = load_json(path, {})
        if not isinstance(data, dict) or not data.get("models"):
            continue
        if best_path is None or str(data.get("verified_on", "")) > str(best.get("verified_on", "")):
            best, best_path = data, path
    return best, best_path


def short_path(path: Path | None) -> str:
    if path is None:
        return "(none)"
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


class Store:
    """catalog.json (curated, prices) plus a state file (learned, cached)."""

    def __init__(self) -> None:
        self.catalog, self.catalog_path = load_catalog()
        if not self.catalog:
            note("no catalog.json found; prices and documented effort levels are unknown")
        self.state = load_json(STATE_PATH, {})
        self.dirty = False

    def model_entry(self, model_id: str) -> dict:
        return (self.catalog.get("models") or {}).get(model_id) or {}

    def effort_levels(self, live_info: dict | None = None) -> list[str]:
        extra = list((live_info or {}).get("effort") or [])
        return list(dict.fromkeys(BASE_EFFORT_LEVELS + list(self.catalog.get("effort_levels") or []) + extra))

    def save(self) -> None:
        if not self.dirty:
            return
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True))
            tmp.replace(STATE_PATH)
            self.dirty = False
        except OSError as err:
            note(f"could not save {STATE_PATH}: {err}")


# ---------------------------------------------------------------- API access

class ApiError(Exception):
    def __init__(self, status: int | None, message: str, *, never_sent: bool = False,
                 retry_after: float | None = None, partial: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.never_sent = never_sent      # the request never reached Anthropic, so sending it again is safe
        self.retry_after = retry_after    # seconds, from the retry-after header
        self.partial = partial            # what arrived before a stream broke off (usage, text so far)

    def __str__(self) -> str:
        text = f"API error {self.status}: {self.message}" if self.status else self.message
        if self.status == 401:
            text += "\n  Hint: check that your ANTHROPIC_API_KEY is valid and active in console.anthropic.com."
        elif self.status == 403:
            text += "\n  Hint: your Anthropic API key or workspace may not have access to this model or feature."
        elif self.status == 429:
            text += "\n  Hint: rate limit or spend limit reached on your Anthropic account. Retry shortly or try -m haiku."
        elif self.status == 529:
            text += "\n  Hint: Anthropic's API is temporarily overloaded. Wait a moment and retry."
        return text


KEY_SETUP = {
    "darwin": 'security add-generic-password -a "$USER" -s anthropic-api-key -w',
    "linux": 'secret-tool store --label="Anthropic API key" service anthropic-api-key',
}


def find_api_key() -> tuple[str, str]:
    """(key, where it came from). The key is '' if none was found."""
    value = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if value:
        return value, "$ANTHROPIC_API_KEY"
    lookups = []
    if os.environ.get("CLAUDE_USE_KEYCHAIN", "1") == "0":
        pass  # keychain lookup disabled (used by the tests)
    elif sys.platform == "darwin":
        lookups.append(("macOS Keychain", ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"]))
    elif sys.platform.startswith("linux"):
        lookups.append(("Secret Service (secret-tool)", ["secret-tool", "lookup", "service", KEYCHAIN_SERVICE]))
    for label, command in lookups:
        try:
            found = subprocess.run(command, capture_output=True, text=True, timeout=60)
            if found.returncode == 0 and found.stdout.strip():
                return found.stdout.strip(), label
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "", ""


def api_key() -> str:
    key, _ = find_api_key()
    if key:
        return key
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    store_hint = f", or store it in the system keychain:\n  {KEY_SETUP[platform]}" if platform in KEY_SETUP else ""
    die(f"no API key found. Set the ANTHROPIC_API_KEY environment variable{store_hint}")
    return ""


def _parse_http_error(err: urllib.error.HTTPError) -> ApiError:
    try:
        detail = err.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        detail = ""
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            detail = parsed["error"].get("message") or detail
    except ValueError:
        pass
    retry_after = None
    try:
        retry_after = float((err.headers or {}).get("retry-after") or "") or None
    except (TypeError, ValueError):
        pass
    return ApiError(err.code, detail[:3000] or f"HTTP {err.code}", retry_after=retry_after)


def _connect_error(err: Exception, timeout: float) -> ApiError:
    """An error before any response arrived. Only a refused connection or a failed DNS lookup proves the
    request never reached Anthropic; after a reset or a timeout it may be running, and billed."""
    reason = getattr(err, "reason", err)
    if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
        return ApiError(None, f"could not reach the Anthropic API: {reason}", never_sent=True)
    if isinstance(reason, TimeoutError) or isinstance(err, TimeoutError):
        return ApiError(None, f"no response within {timeout:.0f}s (raise --timeout)")
    return ApiError(None, f"the connection to the Anthropic API was lost ({_describe(reason)})")


def _describe(err: object) -> str:
    return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__


def api_request(method: str, path: str, body: dict | None = None, timeout: float = 60) -> dict:
    headers = {"x-api-key": api_key(), "anthropic-version": API_VERSION}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"{API_BASE}{path}", data=data, method=method, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as err:
        raise _parse_http_error(err) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
        raise _connect_error(err, timeout) from None
    try:
        with response:
            payload = response.read().decode("utf-8")
    except (OSError, http.client.HTTPException) as err:
        raise ApiError(None, f"the connection to the Anthropic API was lost while reading the answer ({_describe(err)}). "
                             "The answer was probably generated and billed, but nothing usable arrived") from None
    try:
        return json.loads(payload)
    except ValueError:
        raise ApiError(None, f"API returned non-JSON: {payload[:500]}") from None


def api_stream_messages(body: dict, timeout: float = 600) -> dict:
    """POST /messages with stream=true and assemble the SSE stream into a standard Message dict."""
    headers = {
        "x-api-key": api_key(),
        "anthropic-version": API_VERSION,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    payload = json.dumps({**body, "stream": True}).encode("utf-8")
    request = urllib.request.Request(f"{API_BASE}/messages", data=payload, method="POST", headers=headers)
    message: dict = {"id": None, "type": "message", "role": "assistant", "model": body.get("model"), "content": [], "usage": {}}
    blocks_by_index: dict[int, dict] = {}
    event_name = ""
    data_lines: list[str] = []
    stopped = False

    def so_far() -> dict:
        message["content"] = [blocks_by_index[i] for i in sorted(blocks_by_index)]
        return message

    def handle_event(ev_type: str, raw_data: str) -> None:
        if not raw_data or raw_data == "[DONE]":
            return
        try:
            event = json.loads(raw_data)
        except ValueError:
            return
        kind = event.get("type") or ev_type
        if kind == "message_start":
            msg = event.get("message") or {}
            for key in ("id", "model", "role", "stop_reason", "stop_sequence"):
                if key in msg:
                    message[key] = msg[key]
            if isinstance(msg.get("usage"), dict):
                message["usage"].update(msg["usage"])
        elif kind == "content_block_start":
            idx = event.get("index", len(blocks_by_index))
            block = dict(event.get("content_block") or {})
            blocks_by_index[idx] = block
        elif kind == "content_block_delta":
            idx = event.get("index", 0)
            delta = event.get("delta") or {}
            block = blocks_by_index.setdefault(idx, {"type": "text", "text": ""})
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                block["text"] = block.get("text", "") + str(delta.get("text", ""))
            elif delta_type == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + str(delta.get("thinking", ""))
            elif delta_type == "signature_delta":
                block["signature"] = block.get("signature", "") + str(delta.get("signature", ""))
        elif kind == "message_delta":
            delta = event.get("delta") or {}
            for key in ("stop_reason", "stop_sequence"):
                if key in delta:
                    message[key] = delta[key]
            if isinstance(event.get("usage"), dict):
                message["usage"].update(event["usage"])
        elif kind == "message_stop":
            nonlocal stopped
            stopped = True
        elif kind == "error":
            # An error inside a stream that started fine (HTTP 200), e.g. overloaded_error. What was generated
            # before it is billed, so it isn't retried automatically.
            err_obj = event.get("error") or {}
            status = 529 if err_obj.get("type") == "overloaded_error" else None
            raise ApiError(status, "the answer stopped partway: " + (err_obj.get("message") or json.dumps(event)),
                           partial=so_far())

    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as err:
        raise _parse_http_error(err) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
        raise _connect_error(err, timeout) from None
    try:
        with response:
            for raw_line in response:
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        handle_event(event_name, "\n".join(data_lines))
                        event_name = ""
                        data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                handle_event(event_name, "\n".join(data_lines))
    except TimeoutError:
        raise ApiError(None, f"the answer stopped arriving for {timeout:.0f}s (raise --timeout)", partial=so_far()) from None
    except (OSError, http.client.HTTPException) as err:
        raise ApiError(None, f"the stream was cut off ({_describe(err)})", partial=so_far()) from None
    if not stopped:
        raise ApiError(None, "the stream ended before the answer was complete", partial=so_far())
    return so_far()


def send_message(body: dict, stream: bool, timeout: float) -> dict:
    """POST /messages, retrying only what can't have been billed: 429, 5xx and 529 responses, and a server
    that was never reached. A connection that drops after the request was sent is reported, not resent."""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return api_stream_messages(body, timeout) if stream else api_request("POST", "/messages", body, timeout)
        except ApiError as err:
            retryable = err.partial is None and (err.status in RETRY_STATUSES or err.never_sent)
            if not retryable or attempt == MAX_RETRIES:
                raise
            wait = min(err.retry_after or RETRY_BASE * (2 ** attempt), 60.0)
            label = f"API error {err.status}" if err.status else err.message
            note(f"{label}; retrying in {wait:.0f}s ({attempt + 1}/{MAX_RETRIES})")
            time.sleep(wait)
    raise ApiError(None, "unreachable")


def _parse_model_capabilities(model: dict) -> dict:
    caps = model.get("capabilities") or {}
    effort_info: list[str] | None = None
    effort_cap = caps.get("effort")
    if isinstance(effort_cap, dict) and "supported" in effort_cap:
        if not effort_cap.get("supported"):
            effort_info = []
        else:
            ordered = [lvl for lvl in BASE_EFFORT_LEVELS if isinstance(effort_cap.get(lvl), dict) and effort_cap[lvl].get("supported")]
            extras = [
                k for k, v in effort_cap.items()
                if k != "supported" and k not in ordered and isinstance(v, dict) and v.get("supported")
            ]
            effort_info = ordered + extras

    thinking_types: list[str] = []
    thinking_cap = caps.get("thinking")
    if isinstance(thinking_cap, dict):
        types_obj = thinking_cap.get("types")
        if isinstance(types_obj, dict):
            thinking_types = [k for k, v in types_obj.items() if isinstance(v, dict) and v.get("supported")]
        elif isinstance(thinking_cap.get("type"), str):
            thinking_types = [thinking_cap["type"]]

    return {
        "display": model.get("display_name"),
        "line": model.get("line"),
        "lifecycle": model.get("lifecycle"),
        "input_limit": model.get("max_input_tokens"),
        "output_limit": model.get("max_tokens"),
        "effort": effort_info,
        "thinking_types": thinking_types,
        "image_input": bool((caps.get("image_input") or {}).get("supported", True)),
        "pdf_input": bool((caps.get("pdf_input") or {}).get("supported", True)),
    }


def live_models(store: Store, refresh: bool = False) -> dict | None:
    """Models available to this key, cached for a day. None if unknown."""
    cache = store.state.get("model_list") or {}
    fresh = time.time() - cache.get("fetched_at", 0) < MODEL_LIST_TTL
    if cache.get("items") and fresh and not refresh:
        return cache["items"]
    items: dict = {}
    after_id = None
    try:
        for _ in range(20):
            query = {"limit": "100", **({"after_id": after_id} if after_id else {})}
            data = api_request("GET", "/models?" + urllib.parse.urlencode(query), timeout=30)
            for model in data.get("data") or []:
                model_id = str(model.get("id", "")).strip()
                if model_id:
                    items[model_id] = _parse_model_capabilities(model)
            if not data.get("has_more") or not data.get("last_id"):
                break
            after_id = data["last_id"]
        if not items:
            raise ApiError(None, "the model list came back empty")
    except ApiError as err:
        if cache.get("items"):
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(cache.get("fetched_at", 0)))
            note(f"could not refresh the model list ({err}); using the copy from {stamp}")
            return cache["items"]
        note(f"could not fetch the model list ({err}); using built-in model names, unverified")
        return None
    store.state["model_list"] = {"fetched_at": time.time(), "items": items}
    store.dirty = True
    return items


# ---------------------------------------------------------------- models, effort, prices

def newest(alias: str, live: dict | None) -> str | None:
    if live is None:
        return FALLBACK.get(alias)
    pattern = re.compile(FAMILIES[alias])
    found = []
    for model_id, info in live.items():
        m = pattern.fullmatch(model_id)
        if not m:
            continue
        active = 0 if (info or {}).get("lifecycle") == "deprecated" else 1
        unpinned = 1 if not m.group(2) else 0
        date_str = m.group(2) or ""
        found.append((active, version_key(m.group(1)), unpinned, date_str, model_id))
    return max(found)[-1] if found else None


def split_effort(spec: str, known: set[str], store: Store) -> tuple[str, str | None]:
    """'opus-high' -> ('opus', 'high'). Only after a known alias or model, so real IDs stay whole."""
    base, sep, level = spec.rpartition("-")
    if sep and level.lower() in store.effort_levels() and (base.lower() in FAMILIES or base in known):
        return base, level.lower()
    return spec, None


def resolve(spec: str, store: Store, live: dict | None) -> tuple[str, str | None, str | None]:
    """Returns (model_id, effort_from_spec, alias). Dies if the model isn't available."""
    known = set(live or {}) | set(store.catalog.get("models") or {}) | set(FALLBACK.values())
    base, effort = split_effort(spec, known, store)
    key = base.lower()
    if key in FAMILIES:
        model_id = newest(key, live)
        if not model_id:
            die(f'Anthropic\'s live model list has no stable "{key}" model for your key. Run "claude.py models".')
        aliases = store.state.setdefault("aliases", {})
        if aliases.get(key) and aliases[key] != model_id:
            note(f'"{key}" now means {model_id} (was {aliases[key]}): Anthropic released a newer version')
        if aliases.get(key) != model_id:
            aliases[key] = model_id
            store.dirty = True
        return model_id, effort, key
    if live is not None and base not in live:
        options = list(FAMILIES) + [f"{a}-{lvl}" for a in FAMILIES for lvl in store.effort_levels()] + list(live)
        close = difflib.get_close_matches(spec.lower(), options, n=3, cutoff=0.6)
        hint = f" Did you mean: {', '.join(close)}?" if close else ' Run "claude.py models --all" to list them.'
        die(f'"{spec}" is not a known alias or a model in Anthropic\'s live list for your key.{hint}')
    return base, effort, None


def learned_effort(store: Store, model_id: str) -> dict:
    entry = (store.state.get("effort") or {}).get(model_id) or {}
    return {"ok": dict(entry.get("ok") or {}), "rejected": dict(entry.get("rejected") or {})}


def record_effort(store: Store, model_id: str, level: str | None, accepted: bool) -> None:
    entry = store.state.setdefault("effort", {}).setdefault(model_id, {"ok": {}, "rejected": {}})
    key = level or "default"
    entry["ok" if accepted else "rejected"][key] = today()
    entry["rejected" if accepted else "ok"].pop(key, None)
    store.dirty = True


def known_effort_levels(store: Store, model_id: str, live_info: dict | None = None) -> tuple[list[str] | None, str]:
    """(supported levels or None if unknown, source label)."""
    if live_info and live_info.get("effort") is not None:
        return list(live_info["effort"]), "api"
    documented = store.model_entry(model_id).get("effort")
    if documented is not None:
        return list(documented), "docs"
    return None, "unknown"


def usable_levels(store: Store, model_id: str, live_info: dict | None = None) -> list[str]:
    supported, _ = known_effort_levels(store, model_id, live_info)
    learned = learned_effort(store, model_id)
    return [
        level for level in store.effort_levels(live_info)
        if (level in (supported or []) or level in learned["ok"]) and level not in learned["rejected"]
    ]


def suggest_level(store: Store, model_id: str, level: str, live_info: dict | None = None) -> str | None:
    order = store.effort_levels(live_info)
    usable = usable_levels(store, model_id, live_info)
    if level in order:
        lower = [lvl for lvl in usable if order.index(lvl) < order.index(level)]
        if lower:
            return lower[-1]
    return usable[-1] if usable else None


def effort_summary(store: Store, model_id: str, level: str | None, live_info: dict | None = None) -> tuple[str, list[str]]:
    """One phrase for the preflight line, plus warnings."""
    entry = store.model_entry(model_id)
    learned = learned_effort(store, model_id)
    if level is None:
        default = entry.get("default_effort")
        return (f"model's default effort ({default})" if default else "model's default effort"), []
    if level in learned["ok"]:
        return f"effort {level} (accepted {learned['ok'][level]})", []
    if level in learned["rejected"]:
        better = suggest_level(store, model_id, level, live_info)
        return f"effort {level} (rejected {learned['rejected'][level]})", [
            f"{model_id} rejected effort {level} on {learned['rejected'][level]}"
            + (f"; nearest level known to work: {better}" if better else "")
        ]
    supported, source = known_effort_levels(store, model_id, live_info)
    if supported is None:
        return f"effort {level} (not yet verified)", []
    if level in supported:
        tag = "supported by API" if source == "api" else "per docs"
        return f"effort {level} ({tag})", []
    better = suggest_level(store, model_id, level, live_info)
    avail = ", ".join(supported) if supported else "none"
    hint = f"; nearest supported level: {better}" if better else ""
    src_text = "API capabilities list" if source == "api" else "docs list"
    return f"effort {level} (unsupported)", [f"effort {level} isn't supported by {model_id} ({src_text}: {avail}){hint}"]


def current_price(store: Store, model_id: str) -> dict | None:
    entry = store.model_entry(model_id)
    fields = ("input", "output", "long_context")
    price = {k: entry[k] for k in fields if k in entry}
    upcoming = None
    for change in sorted(entry.get("changes") or [], key=lambda c: str(c.get("from", ""))):
        if str(change.get("from", "")) <= today():
            price.update({k: change[k] for k in fields if k in change})
        elif upcoming is None:
            upcoming = change
    if not price or "input" not in price or "output" not in price:
        return None
    price["upcoming"] = upcoming
    return price


def effective_rates(price: dict | None, prompt_tokens: int) -> tuple[float, float] | None:
    if not price or "input" not in price or "output" not in price:
        return None
    lc = price.get("long_context")
    if isinstance(lc, dict) and prompt_tokens > (lc.get("threshold") or 0):
        return float(lc.get("input", price["input"])), float(lc.get("output", price["output"]))
    return float(price["input"]), float(price["output"])


def price_text(price: dict | None) -> str:
    if not price or "input" not in price or "output" not in price:
        return "price unknown"
    text = f"${price['input']:g}/${price['output']:g} per 1M tokens in/out"
    lc = price.get("long_context")
    if isinstance(lc, dict) and "threshold" in lc and "input" in lc and "output" in lc:
        thresh = int(lc["threshold"])
        thresh_str = f"{thresh // 1000}K" if thresh % 1000 == 0 else f"{thresh:,}"
        text += f" (>{thresh_str}: ${lc['input']:g}/${lc['output']:g})"
    change = price.get("upcoming")
    if change:
        parts = [f"${change[k]:g}" for k in ("input", "output") if k in change]
        if parts:
            text += f", changing to {'/'.join(parts)} on {change.get('from')}"
    return text


def catalog_warnings(store: Store, model_id: str, price: dict | None) -> list[str]:
    warnings = []
    if price is None:
        warnings.append(f"catalog.json has no price for {model_id}: refresh the catalog")
    age = days_since(store.catalog.get("verified_on"))
    if age is None:
        warnings.append("catalog.json has no verified_on date: refresh the catalog")
    elif age > PRICE_STALE_DAYS:
        warnings.append(f"prices were last checked {age} days ago: refresh the catalog")
    return warnings


def token_cost(usage: dict | None, price: dict | None) -> float | None:
    if not isinstance(usage, dict) or not price:
        return None
    tokens_in = usage.get("input_tokens") or 0
    cache_write = usage.get("cache_creation_input_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or 0
    tokens_out = usage.get("output_tokens") or 0  # Anthropic output_tokens already includes thinking tokens
    rates = effective_rates(price, tokens_in + cache_write + cache_read)
    if not rates:
        return None
    in_rate, out_rate = rates
    return (
        tokens_in * in_rate
        + cache_write * (in_rate * 1.25)
        + cache_read * (in_rate * 0.10)
        + tokens_out * out_rate
    ) / 1_000_000


def usage_text(usage: dict | None) -> str:
    if not isinstance(usage, dict):
        return ""
    parts = []
    if usage.get("input_tokens"):
        parts.append(f"in={usage['input_tokens']}")
    if usage.get("cache_read_input_tokens"):
        parts.append(f"cache_read={usage['cache_read_input_tokens']}")
    if usage.get("cache_creation_input_tokens"):
        parts.append(f"cache_write={usage['cache_creation_input_tokens']}")
    if usage.get("output_tokens"):
        out_str = f"out={usage['output_tokens']}"
        details = usage.get("output_tokens_details") or {}
        if details.get("thinking_tokens"):
            out_str += f" (thinking={details['thinking_tokens']})"
        parts.append(out_str)
    return "tokens " + " ".join(parts) if parts else ""


def estimate_text_tokens(text: str) -> int:
    """Characters per token: about 3.3 for code and diffs, 3.8 for prose. Characters / 4 was 15-20% low
    on code. Large inputs are counted exactly by the API instead (count_tokens)."""
    if not text:
        return 0
    symbols = sum(1 for c in text if not c.isalnum() and not c.isspace())
    return int(len(text) / (3.3 if symbols / len(text) >= 0.15 else 3.8)) + 1


def count_tokens(model_id: str, messages: list[dict], system: str | None) -> int | None:
    """The exact input token count from POST /messages/count_tokens, or None if it can't say."""
    body: dict = {"model": model_id, "messages": messages}
    if system:
        body["system"] = system
    try:
        data = api_request("POST", "/messages/count_tokens", body, timeout=60)
    except ApiError:
        return None
    n = data.get("input_tokens")
    return n if isinstance(n, int) and n > 0 else None


def effective_level(store: Store, model_id: str, level: str | None) -> str:
    return (level or store.model_entry(model_id).get("default_effort") or "high").lower()


def expected_output(tokens_in: int, level: str, cap: int) -> int:
    base, share = OUTPUT_GUESS.get(level, OUTPUT_GUESS["high"])
    return min(cap, int(base + share * tokens_in))


def estimate_cost(tokens_in: int, tokens_out: int, cap: int, price: dict | None, model_id: str,
                  what: str = "input tokens") -> tuple[str, str | None]:
    """The preflight estimate (input plus the likely thinking and answer; thinking counts as output and
    toward max_tokens), and why the cost guard stops the request, if it does. The caller prints the
    estimate and its warnings first, then applies the guard."""
    rates = effective_rates(price, tokens_in)
    if rates:
        cost_in = tokens_in * rates[0] / 1_000_000
        cost_out = tokens_out * rates[1] / 1_000_000
        cost_cap = cap * rates[1] / 1_000_000
        text = (f"~{tokens_in:,} {what} ≈ {money(cost_in)} + thinking and answer ≈ {money(cost_out)} "
                f"(at most {money(cost_cap)} at max_tokens {cap:,})")
        if cost_in + cost_out > MAX_COST:
            return text, (f"the estimated cost, {money(cost_in + cost_out)} on {model_id}, is over the "
                          f"${MAX_COST:.2f} guard. Confirm with the user, then rerun with --yes.")
        return text, None
    if tokens_in > MAX_INPUT_TOKENS_UNPRICED:
        return f"~{tokens_in:,} {what}", (f"~{tokens_in:,} {what} on {model_id}, whose price is unknown. "
                                          f"Confirm with the user, then rerun with --yes.")
    return f"~{tokens_in:,} {what}", None


def cost_line(resp: dict, price: dict | None, conv_id: str | None = None) -> str:
    usage = resp.get("usage")
    cost = token_cost(usage, price)
    tail = []
    stop = resp.get("stop_reason")
    if stop and stop not in ("end_turn", "stop_sequence"):
        tail.append(f"stop_reason={stop}")
    tail += [usage_text(usage), f"cost ≈ {money(cost)}" if cost is not None else "cost unknown"]
    if conv_id:
        tail.append(f"conversation_id={conv_id}")
    elif resp.get("id"):
        tail.append(f"message_id={resp['id']}")
    return " · ".join(t for t in tail if t)


def lower_effort_hint(effort: str) -> str:
    order = ["low", "medium", "high", "xhigh", "max"]
    if effort in order and order.index(effort) > 0:
        return f"lower the effort (-t {order[order.index(effort) - 1]})"
    return "lower the effort"


def explain_stop(resp: dict, max_tokens: int, output_limit: int | None, has_text: bool,
                 effort: str = "high") -> str | None:
    """Why there is no usable answer, in plain words, or None if the answer is usable."""
    stop = resp.get("stop_reason")
    if stop == "refusal":
        details = resp.get("stop_details") or {}
        category = details.get("category")
        why = f" ({category})" if category else ""
        extra = f": {details['explanation']}" if details.get("explanation") else ""
        return (f"Claude declined this request{why}{extra}. Rephrase it, send less, or try another model "
                f"(-m opus or -m sonnet).")
    if stop == "max_tokens" and not has_text:
        used = (resp.get("usage") or {}).get("output_tokens") or max_tokens
        room = f" (up to {output_limit:,} on this model)" if output_limit else ""
        return (f"the model used its whole output budget thinking ({used:,} tokens; thinking counts toward "
                f"max_tokens {max_tokens:,}) before writing any answer. To get one: {lower_effort_hint(effort)}, "
                f"send less, or allow more with --max-tokens{room}; large values stream automatically.")
    if not has_text:
        return f"the response had no text (stop_reason {stop})"
    return None


# ---------------------------------------------------------------- content & conversations

def sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def image_block(path: Path) -> dict:
    if not path.is_file():
        die(f"not a file: {path}")
    data = path.read_bytes()
    if len(data) > MAX_IMAGE_FILE_BYTES:
        die(f"{path} is over {MAX_IMAGE_FILE_BYTES} bytes; resize the image first")
    mime = sniff_image_mime(data) or mimetypes.guess_type(path.name)[0]
    if mime not in ALLOWED_IMAGE_MIMES:
        die(f"{path} is not a supported image (PNG, JPEG, WebP, or GIF)")
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(data).decode("ascii")},
    }


def pdf_block(path: Path) -> dict:
    if not path.is_file():
        die(f"not a file: {path}")
    data = path.read_bytes()
    if len(data) > MAX_PDF_FILE_BYTES:
        die(f"{path} is over {MAX_PDF_FILE_BYTES} bytes")
    return {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(data).decode("ascii")},
    }


def redact(value):
    """Copy of a response with base64/signature payloads shortened, for --raw output."""
    if isinstance(value, dict):
        return {
            k: (
                f"<{len(v)} chars>"
                if k in ("data", "signature") and isinstance(v, str) and len(v) > 200
                else redact(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def extract_text(resp: dict) -> list[str]:
    texts = []
    for block in resp.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
    return texts


def read_prompt(arg: str) -> str:
    text = sys.stdin.read() if arg == "-" else arg
    if not text.strip():
        die("empty prompt")
    return text


def _safe_conv_id(conv_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", conv_id) or conv_id in (".", ".."):
        die(f"invalid conversation id: {conv_id}")
    return conv_id


def load_conversation(conv_id: str) -> dict:
    path = CONVERSATIONS_DIR / f"{_safe_conv_id(conv_id)}.json"
    if not path.is_file():
        die(f"conversation not found: {conv_id} (looked in {short_path(path)})")
    data = load_json(path, {})
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        die(f"conversation file is corrupt: {short_path(path)}")
    return data


def save_conversation(conv_id: str, model_id: str, system: str | None, messages: list[dict]) -> None:
    safe_id = _safe_conv_id(conv_id)
    try:
        CONVERSATIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = CONVERSATIONS_DIR / f"{safe_id}.json"
        tmp = path.with_suffix(".tmp")
        payload = {
            "id": safe_id,
            "model": model_id,
            "system": system,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "messages": messages,
        }
        tmp.write_text(json.dumps(payload, indent=1))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
    except OSError as err:
        note(f"could not save conversation {safe_id}: {err}")


def estimate_messages_tokens(messages: list[dict]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += max(1, estimate_text_tokens(content))
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    total += max(1, estimate_text_tokens(block.get("text", "")))
                elif btype == "image":
                    total += 1500
                elif btype == "document":
                    total += 3000
    return total


def build_request_body(
    model_id: str,
    messages: list[dict],
    max_tokens: int,
    system: str | None,
    level: str | None,
    live_info: dict | None,
) -> dict:
    output_limit = (live_info or {}).get("output_limit")
    if isinstance(output_limit, int) and output_limit > 0 and max_tokens > output_limit:
        max_tokens = output_limit
    body: dict = {
        "model": model_id,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system:
        body["system"] = system
    if level:
        body["output_config"] = {"effort": level}
        thinking_types = (live_info or {}).get("thinking_types") or []
        if "adaptive" in thinking_types:
            body["thinking"] = {"type": "adaptive"}
    return body


def preflight(store: Store, spec: str, level_override: str | None) -> tuple[str, str | None, dict | None, dict | None, list[str], str]:
    """Resolve and check a request before any money is spent."""
    live = live_models(store)
    model_id, effort, _ = resolve(spec, store, live)
    live_info = (live or {}).get(model_id)
    level = (level_override or "").lower() or effort
    price = current_price(store, model_id)
    warnings = catalog_warnings(store, model_id, price)
    parts = [f"{spec} → {model_id}" if spec.lower() != model_id else model_id]
    if live is None:
        warnings.append("model list unavailable, so the model name is unverified")
    elif live_info and live_info.get("lifecycle") == "deprecated":
        warnings.append(f"{model_id} is marked deprecated by Anthropic")
    phrase, effort_warnings = effort_summary(store, model_id, level, live_info)
    parts.append(phrase)
    warnings += effort_warnings
    parts.append(price_text(price))
    return model_id, level, price, live_info, warnings, " · ".join(parts)


# ---------------------------------------------------------------- commands

def cmd_ask(args: argparse.Namespace) -> None:
    store = Store()
    prompt = read_prompt(args.prompt)
    context: list[str] = []
    media_blocks: list[dict] = []
    for name in args.file:
        if name == "-":
            if args.prompt == "-":
                die("stdin can be the prompt or a file, not both")
            context.append(f'<file path="stdin">\n{sys.stdin.read()}\n</file>')
            continue
        path = Path(name).expanduser()
        if not path.is_file():
            die(f"not a file: {name}")
        head = path.read_bytes()[:16]
        mime = sniff_image_mime(head) or mimetypes.guess_type(path.name)[0] or ""
        if mime in ALLOWED_IMAGE_MIMES:
            media_blocks.append(image_block(path))
            continue
        if head.startswith(b"%PDF-") or mime == "application/pdf":
            media_blocks.append(pdf_block(path))
            continue
        data = path.read_bytes()
        if len(data) > MAX_TEXT_FILE_BYTES:
            die(f"{name} is over {MAX_TEXT_FILE_BYTES} bytes; send the relevant excerpt instead")
        context.append(f'<file path="{name}">\n{data.decode("utf-8", "replace")}\n</file>')

    text = "\n\n".join(context + [prompt])
    user_content: str | list[dict] = [*media_blocks, {"type": "text", "text": text}] if media_blocks else text

    history: list[dict] = []
    inherited_system: str | None = None
    if args.cont:
        conv = load_conversation(args.cont)
        history = list(conv.get("messages") or [])
        inherited_system = conv.get("system")

    effective_system = args.system if args.system is not None else inherited_system
    messages = [*history, {"role": "user", "content": user_content}]

    model_id, level, price, live_info, warnings, line = preflight(store, args.model, args.thinking)
    est_tokens = estimate_messages_tokens(messages) + (estimate_text_tokens(effective_system) if effective_system else 0)
    counted = False
    if est_tokens >= COUNT_TOKENS_ABOVE:
        exact = count_tokens(model_id, messages, effective_system)
        if exact:
            est_tokens, counted = exact, True
    est_tokens = max(1, est_tokens)
    effort = effective_level(store, model_id, level)
    output_limit = (live_info or {}).get("output_limit")
    output_limit = output_limit if isinstance(output_limit, int) and output_limit > 0 else None

    # Long requests stream: one quiet connection held open for many minutes is what drops.
    stream = args.stream
    if stream is None:
        stream = est_tokens >= STREAM_INPUT_TOKENS or effort in ("high", "xhigh", "max")
    if args.max_tokens is not None:
        max_tokens = args.max_tokens
    elif MAX_TOKENS_SET:
        max_tokens = DEFAULT_MAX_TOKENS
    else:
        max_tokens = LONG_MAX_TOKENS if stream else DEFAULT_MAX_TOKENS
    if output_limit:
        max_tokens = min(max_tokens, output_limit)
    if max_tokens > STREAM_THRESHOLD:
        if args.stream is False:
            die(f"--max-tokens above {STREAM_THRESHOLD:,} needs streaming; drop --no-stream")
        stream = True

    guess = expected_output(est_tokens, effort, max_tokens)
    estimate, stop = estimate_cost(est_tokens, guess, max_tokens, price, model_id,
                                   what="input tokens" + (" (counted)" if counted else ""))
    if (effort in ("high", "xhigh", "max") and est_tokens >= LARGE_INPUT_WARN) or guess >= 0.8 * max_tokens:
        room = f"up to {output_limit:,}" if output_limit else "higher"
        warnings.append(
            f"~{est_tokens:,} input tokens at {effort} effort: thinking counts toward max_tokens ({max_tokens:,}) and "
            f"may use all of it before any answer. Split the input, {lower_effort_hint(effort)}, or raise "
            f"--max-tokens ({room}; costs more)")
    note(f"{line} · {estimate}" + (" · streaming" if stream else ""))
    for warning in warnings:
        note(f"warning: {warning}")
    if stop and not args.yes:
        die(stop)

    body = build_request_body(model_id, messages, max_tokens, effective_system, level, live_info)
    try:
        resp = send_message(body, stream, args.timeout)
    except ApiError as err:
        if err.status == 400 and level and re.search(r"effort|output_config|thinking", err.message, re.I):
            record_effort(store, model_id, level, accepted=False)
            store.save()
            better = suggest_level(store, model_id, level, live_info)
            hint = f" Nearest level known to work: {better} (e.g. -m {model_id}-{better})." if better else ""
            die(f"{model_id} does not accept effort {level}: {err.message}{hint}")
        store.save()
        if err.partial is not None:
            partial_text = extract_text(err.partial)
            if partial_text:
                print("\n".join(partial_text).strip())
                note("the text above is partial")
            note(cost_line(err.partial, price) + " (so far; what was generated is billed)")
        die(str(err))
    record_effort(store, model_id, level, accepted=True)
    store.save()

    if args.raw:
        print(json.dumps(redact(resp), indent=2), file=sys.stderr)
    texts = extract_text(resp)
    refused = resp.get("stop_reason") == "refusal"
    if texts:
        print("\n".join(texts).strip())
    problem = explain_stop(resp, body["max_tokens"], output_limit, bool(texts), effort)
    if problem or refused:
        note(cost_line(resp, price))
        die(problem or "Claude declined to finish this answer")
    answer = "\n".join(texts).strip()
    conv_id = args.cont or resp.get("id") or f"conv_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
    save_conversation(conv_id, model_id, effective_system, [*messages, {"role": "assistant", "content": answer}])
    if resp.get("stop_reason") == "max_tokens":
        note(f"warning: the answer was cut off at max_tokens ({body['max_tokens']:,}, thinking included); "
             f"raise --max-tokens or lower the effort for a complete one")
    note(cost_line(resp, price, conv_id))


def cmd_check(args: argparse.Namespace) -> None:
    store = Store()
    spec = args.spec or DEFAULT_MODEL
    live = live_models(store, refresh=args.refresh)
    model_id, effort, alias = resolve(spec, store, live)
    level = effort
    info = (live or {}).get(model_id) or {}
    entry = store.model_entry(model_id)
    price = current_price(store, model_id)
    warnings = catalog_warnings(store, model_id, price)
    rows = [("request", f"{spec} → {model_id}" + (f" (newest active {alias})" if alias else ""))]
    if live is None:
        rows.append(("available", "unverified: the model list could not be fetched"))
    else:
        limits = ""
        if info.get("input_limit"):
            limits = f" · limits {info['input_limit']:,} in / {info.get('output_limit') or 0:,} out tokens"
        status_note = " (deprecated)" if info.get("lifecycle") == "deprecated" else ""
        rows.append(("available", f"yes, in Anthropic's live list for your key{status_note}{limits}"))
    phrase, effort_warnings = effort_summary(store, model_id, level, info if live is not None else None)
    warnings += effort_warnings
    rows.append(("effort", phrase))
    supported, source = known_effort_levels(store, model_id, info if live is not None else None)
    learned = learned_effort(store, model_id)
    src_label = "api" if source == "api" else "docs"
    supported_text = ", ".join(supported) if supported else ("none" if supported == [] else "unknown")
    rows.append(("levels", (
        f"{src_label}: {supported_text}"
        + (f" (default {entry['default_effort']})" if entry.get("default_effort") else "")
        + f" · accepted: {', '.join(learned['ok']) or 'none yet'}"
        + f" · rejected: {', '.join(learned['rejected']) or 'none'}"
    )))
    rows.append(("price", price_text(price) + (f" (catalog checked {store.catalog.get('verified_on')})" if price else "")))
    if entry.get("use_for"):
        rows.append(("use for", entry["use_for"]))
    for label, value in rows:
        print(f"{label:<10} {value}")
    status = 0
    if args.probe:
        probe_body = build_request_body(
            model_id,
            [{"role": "user", "content": "Reply with just: ok"}],
            1024,
            None,
            level,
            info if live is not None else None,
        )
        try:
            resp = api_request("POST", "/messages", probe_body, 120)
            record_effort(store, model_id, level, accepted=True)
            cost = token_cost(resp.get("usage"), price)
            print(f"{'probe':<10} accepted" + (f" (cost ≈ {money(cost)})" if cost is not None else ""))
        except ApiError as err:
            if err.status == 400 and level and re.search(r"effort|output_config|thinking", err.message, re.I):
                record_effort(store, model_id, level, accepted=False)
                better = suggest_level(store, model_id, level, info if live is not None else None)
                print(f"{'probe':<10} REJECTED: {err.message}" + (f" Nearest working level: {better}." if better else ""))
            else:
                print(f"{'probe':<10} failed: {err}")
            status = 1
    for warning in warnings:
        print(f"{'warning':<10} {warning}")
    store.save()
    sys.exit(status)


def cmd_models(args: argparse.Namespace) -> None:
    store = Store()
    live = live_models(store, refresh=args.refresh)
    if args.all:
        if live is None:
            die("the live model list is unavailable")
        for model_id in sorted(live):
            info = live[model_id]
            eff = ",".join(info["effort"]) if info.get("effort") else ("none" if info.get("effort") == [] else "?")
            lc = info.get("lifecycle") or "active"
            print(
                f"{model_id:<32} status={lc:<10} effort={eff:<26} "
                f"in={info.get('input_limit') or '?'} out={info.get('output_limit') or '?'}"
            )
        store.save()
        return
    unpriced = []
    print(f"Claude models (default {DEFAULT_MODEL})")
    for alias in FAMILIES:
        model_id = newest(alias, live)
        if not model_id:
            print(f"  {alias:<9} (no stable model in the live list)")
            continue
        if current_price(store, model_id) is None:
            unpriced.append(model_id)
        entry = store.model_entry(model_id)
        live_info = (live or {}).get(model_id)
        supported, _ = known_effort_levels(store, model_id, live_info)
        learned = learned_effort(store, model_id)
        level_text = ", ".join(
            lvl + ("*" if lvl == entry.get("default_effort") else "") for lvl in (supported or [])
        ) or ("effort unsupported" if supported == [] else "effort levels unknown")
        if learned["rejected"]:
            level_text += f" (rejected: {', '.join(learned['rejected'])})"
        details = [level_text, price_text(current_price(store, model_id))]
        print(f"  {alias:<9} {model_id:<24} {' · '.join(details)}")
        if entry.get("use_for"):
            print(f"  {'':<9} {entry['use_for']}")
    print()
    age = days_since(store.catalog.get("verified_on"))
    fetched = (store.state.get("model_list") or {}).get("fetched_at")
    print(
        "* = model's default effort. Model names and capabilities are live from Anthropic"
        + (f" (fetched {time.strftime('%Y-%m-%d %H:%M', time.localtime(fetched))})" if fetched and live else " (unavailable)")
        + f"; prices from {short_path(store.catalog_path)}, checked {store.catalog.get('verified_on', 'never')}"
        + (f" ({age} days ago)" if age is not None else "") + "."
    )
    if age is None or age > PRICE_STALE_DAYS:
        print("warning: the catalog is stale; refresh it.")
    if unpriced:
        print(f"warning: catalog.json has no price for {', '.join(unpriced)}; refresh the catalog.")
    store.save()


def cmd_doctor(args: argparse.Namespace) -> None:
    store = Store()
    key, source = find_api_key()
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    if key:
        key_text = f"found in {source}"
    else:
        key_text = "MISSING: set ANTHROPIC_API_KEY" + (f", or run: {KEY_SETUP[platform]}" if platform in KEY_SETUP else "")
    age = days_since(store.catalog.get("verified_on"))
    rows = [
        ("version", f"claude.py {__version__} · Python {sys.version.split()[0]} · {sys.platform}"),
        ("script", short_path(Path(__file__).resolve())),
        ("api key", key_text),
        ("config", short_path(CONFIG_PATH) + ("" if CONFIG_PATH.exists() else " (not created; built-in defaults)")),
        ("defaults", f"model {DEFAULT_MODEL} · max_tokens {DEFAULT_MAX_TOKENS} ({LONG_MAX_TOKENS} when streamed, unless set) "
                     f"· cost guard ${MAX_COST:.2f}"),
        ("catalog", f"{short_path(store.catalog_path)} · checked {store.catalog.get('verified_on', 'never')}"
                    + (f" ({age} days ago)" if age is not None else "")),
        ("state", short_path(STATE_PATH)),
    ]
    for label, value in rows:
        print(f"{label:<10} {value}")
    if not key:
        sys.exit(1)
    live = live_models(store, refresh=True)
    print(f"{'api':<10} " + (f"reachable · {len(live)} models available to your key" if live else "model list unavailable (see above)"))
    store.save()
    sys.exit(0 if live else 1)


def cmd_catalog(args: argparse.Namespace) -> None:
    """Print the path of the user's editable catalog, creating or updating it from the bundled one."""
    bundled = load_json(BUNDLED_CATALOG, {})
    user = load_json(USER_CATALOG, {})
    if not bundled and not user:
        die(f"no catalog found at {BUNDLED_CATALOG}")
    if not user or str(bundled.get("verified_on", "")) > str(user.get("verified_on", "")):
        USER_CATALOG.parent.mkdir(parents=True, exist_ok=True)
        if user:
            USER_CATALOG.with_suffix(".json.bak").write_text(json.dumps(user, indent=2) + "\n")
            note(f"the bundled catalog was newer; replaced your copy (old one kept as {short_path(USER_CATALOG.with_suffix('.json.bak'))})")
        else:
            note("created your editable copy from the bundled catalog")
        USER_CATALOG.write_text(json.dumps(bundled, indent=2) + "\n")
    print(USER_CATALOG)


def main() -> None:
    # Agents read this through pipes, which default to the locale encoding on Windows; keep output UTF-8.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    parser = argparse.ArgumentParser(
        prog="claude.py",
        description="Consult Anthropic Claude through the official Messages API.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    aliases = ", ".join(FAMILIES)

    ask = sub.add_parser("ask", help="ask a Claude model")
    ask.add_argument("prompt", help='the question, or "-" to read it from stdin')
    ask.add_argument("-f", "--file", action="append", default=[],
                     help='file to include as context; repeatable; "-" reads stdin; images and PDFs are attached natively')
    ask.add_argument("-m", "--model", default=DEFAULT_MODEL,
                     help=f"alias ({aliases}; newest active version is used) or a full model ID, "
                          f"optionally with an effort suffix such as opus-high; default {DEFAULT_MODEL}")
    ask.add_argument("-s", "--system", help="system instruction")
    ask.add_argument("-t", "--effort", "--thinking", dest="thinking",
                     help="effort level: low, medium, high, xhigh, max (overrides a -m suffix)")
    ask.add_argument("-c", "--continue", dest="cont", metavar="CONVERSATION_ID",
                     help="continue an earlier conversation (id is printed on stderr)")
    ask.add_argument("--max-tokens", type=int, default=None,
                     help=f"maximum output tokens, thinking included (default {DEFAULT_MAX_TOKENS:,}, or "
                          f"{LONG_MAX_TOKENS:,} when streaming; above {STREAM_THRESHOLD:,} always streams)")
    ask.add_argument("--stream", dest="stream", action="store_true", default=None,
                     help=f"stream the answer (automatic from {STREAM_INPUT_TOKENS:,} input tokens or at high effort and above)")
    ask.add_argument("--no-stream", dest="stream", action="store_false", help="wait for the whole answer on one connection")
    ask.add_argument("--yes", action="store_true", help="the user approved a request over the cost guard")
    ask.add_argument("--timeout", type=float, default=600, help="seconds to wait (default 600)")
    ask.add_argument("--raw", action="store_true", help="also print the full JSON response to stderr")
    ask.set_defaults(handler=cmd_ask, stream=None)

    check = sub.add_parser("check", help="preflight a model and effort without sending a prompt")
    check.add_argument("spec", nargs="?", help=f"e.g. opus-high, fable-max, claude-sonnet-5-5 (default {DEFAULT_MODEL})")
    check.add_argument("--probe", action="store_true", help="send a tiny prompt to confirm the effort level live (costs a fraction of a cent)")
    check.add_argument("--refresh", action="store_true", help="refetch the live model list first")
    check.set_defaults(handler=cmd_check)

    models = sub.add_parser("models", help="list model families, effort levels and prices")
    models.add_argument("--all", action="store_true", help="every model ID in Anthropic's live list")
    models.add_argument("--refresh", action="store_true", help="refetch the live model list first")
    models.set_defaults(handler=cmd_models)

    doctor = sub.add_parser("doctor", help="check the setup: key, config, catalog and API access")
    doctor.set_defaults(handler=cmd_doctor)

    catalog = sub.add_parser("catalog", help="print the path of your editable catalog.json, creating it if needed")
    catalog.set_defaults(handler=cmd_catalog)

    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
