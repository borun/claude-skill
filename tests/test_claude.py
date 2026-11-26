"""Offline tests for skills/claude/scripts/claude.py.

They run the script as a subprocess against a local fake of the Anthropic API,
so they need no API key, no network, and cost nothing:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import datetime as dt
import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "claude" / "scripts" / "claude.py"
BUNDLED_CATALOG = ROOT / "skills" / "claude" / "catalog.json"
KEY = "sk-ant-dummy-local-test"


def _model_record(
    model_id: str,
    line: str,
    *,
    lifecycle: str = "active",
    effort_levels: list[str] | None = None,
    adaptive: bool = True,
    max_input: int = 1000000,
    max_out: int = 128000,
) -> dict:
    if effort_levels is None:
        effort_levels = ["low", "medium", "high", "xhigh", "max"]
    effort_cap: dict = {"supported": bool(effort_levels)}
    for lvl in ("low", "medium", "high", "xhigh", "max"):
        effort_cap[lvl] = {"supported": lvl in effort_levels}
    return {
        "type": "model",
        "id": model_id,
        "display_name": model_id,
        "line": line,
        "lifecycle": lifecycle,
        "max_input_tokens": max_input,
        "max_tokens": max_out,
        "capabilities": {
            "effort": effort_cap,
            "image_input": {"supported": True},
            "pdf_input": {"supported": True},
            "thinking": {
                "supported": True,
                "types": {
                    "adaptive": {"supported": adaptive},
                    "enabled": {"supported": not adaptive},
                    "disabled": {"supported": True},
                },
            },
        },
    }


DEFAULT_MODELS = [
    _model_record("claude-fable-5-2", "fable"),
    _model_record("claude-fable-5-1", "fable"),
    _model_record("claude-opus-5-5", "opus"),
    _model_record("claude-opus-5-5-20261001", "opus"),
    _model_record("claude-opus-5", "opus"),
    _model_record("claude-opus-4-6", "opus", effort_levels=["low", "medium", "high", "max"]),
    _model_record("claude-opus-4-5-20251101", "opus", lifecycle="deprecated", effort_levels=["low", "medium", "high"], adaptive=False, max_input=200000, max_out=64000),
    _model_record("claude-sonnet-5-5", "sonnet"),
    _model_record("claude-sonnet-5", "sonnet"),
    _model_record("claude-sonnet-4-6", "sonnet", effort_levels=["low", "medium", "high", "max"]),
    _model_record("claude-haiku-5-5", "haiku"),
    _model_record("claude-haiku-4-5-20251001", "haiku", effort_levels=[], adaptive=False, max_input=200000, max_out=64000),
    _model_record("claude-opus-6-preview", "opus"),
]


class FakeAnthropic(http.server.BaseHTTPRequestHandler):
    """Answers like the Anthropic API: GET /v1/models and POST /v1/messages (JSON + SSE)."""

    models: list[dict] = list(DEFAULT_MODELS)
    models_down = False
    forced_status: int | None = None
    requests: list[dict] = []
    msg_counter = 0

    def log_message(self, *args):
        pass

    def reply(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorised(self) -> bool:
        if self.headers.get("x-api-key") == KEY and self.headers.get("anthropic-version"):
            return True
        self.reply(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
        return False

    def do_GET(self):
        if not self.authorised():
            return
        if FakeAnthropic.models_down:
            return self.reply(500, {"type": "error", "error": {"message": "internal"}})
        ids = [m["id"] for m in FakeAnthropic.models]
        self.reply(200, {
            "data": FakeAnthropic.models,
            "has_more": False,
            "first_id": ids[0] if ids else None,
            "last_id": ids[-1] if ids else None,
        })

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAnthropic.requests.append(body)
        if not self.authorised():
            return
        if FakeAnthropic.forced_status:
            return self.reply(FakeAnthropic.forced_status, {"type": "error", "error": {"message": "rate limit exceeded"}})
        model = body["model"]
        level = (body.get("output_config") or {}).get("effort")
        if model == "claude-opus-4-6" and level == "xhigh":
            return self.reply(400, {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "output_config.effort 'xhigh' is not supported for claude-opus-4-6."},
            })
        if body.get("max_tokens", 0) > 21333 and not body.get("stream"):
            return self.reply(400, {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "Streaming is required when max_tokens is greater than 21,333."},
            })

        FakeAnthropic.msg_counter += 1
        msg_id = f"msg_test_{FakeAnthropic.msg_counter}"
        answer = f"answer from {model} at {level or 'default'} (turns={len(body['messages'])})"

        if body.get("stream"):
            events = [
                ("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id, "type": "message", "role": "assistant", "model": model,
                        "content": [], "stop_reason": None,
                        "usage": {"input_tokens": 1000, "output_tokens": 0},
                    },
                }),
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "reasoning..."}}),
                ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": answer[:12]}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": answer[12:]}}),
                ("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 1000, "output_tokens_details": {"thinking_tokens": 800}},
                }),
                ("message_stop", {"type": "message_stop"}),
            ]
            chunks = []
            for ev, data in events:
                chunks.append(f"event: {ev}\ndata: {json.dumps(data)}\n\n")
            raw = "".join(chunks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self.reply(200, {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "internal reasoning"},
                {"type": "text", "text": answer},
            ],
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 1000,
                "output_tokens_details": {"thinking_tokens": 800},
            },
        })


class ClaudeScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeAnthropic.models = list(DEFAULT_MODELS)
        FakeAnthropic.models_down = False
        FakeAnthropic.forced_status = None
        FakeAnthropic.requests = []
        FakeAnthropic.msg_counter = 0
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("CLAUDE_", "ANTHROPIC_", "XDG_"))
        }
        self.env.update({
            "ANTHROPIC_API_BASE": self.base,
            "ANTHROPIC_API_KEY": KEY,
            "CLAUDE_USE_KEYCHAIN": "0",
            "XDG_CONFIG_HOME": str(self.tmp / "config"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_script(self, *args: str, stdin: str | None = None, env: dict | None = None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True,
            text=True, encoding="utf-8", cwd=self.tmp, env={**self.env, **(env or {})},
        )

    def assertOk(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)

    # -- model resolution -------------------------------------------------

    def test_models_lists_newest_active_unpinned_versions(self):
        result = self.run_script("models")
        self.assertOk(result)
        self.assertIn("claude-fable-5-2", result.stdout)
        self.assertIn("claude-opus-5-5", result.stdout)
        self.assertNotIn("claude-opus-5-5-20261001", result.stdout)  # unpinned wins
        self.assertNotIn("claude-opus-6-preview", result.stdout)     # preview excluded
        self.assertIn("claude-sonnet-5-5", result.stdout)
        self.assertIn("claude-haiku-5-5", result.stdout)

    def test_builtin_default_is_sonnet(self):
        result = self.run_script("ask", "hi")
        self.assertOk(result)
        self.assertIn("answer from claude-sonnet-5-5 at default", result.stdout)

    def test_config_file_sets_default(self):
        config = self.tmp / "config" / "claude-skill" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"default_model": "opus-high"}))
        self.assertIn("claude-opus-5-5 at high", self.run_script("ask", "hi").stdout)
        override = self.run_script("ask", "hi", env={"CLAUDE_DEFAULT_MODEL": "haiku"})
        self.assertIn("claude-haiku-5-5 at default", override.stdout)

    def test_effort_suffix_and_flag(self):
        self.assertIn("claude-opus-5-5 at high", self.run_script("ask", "x", "-m", "opus-high").stdout)
        self.assertEqual(FakeAnthropic.requests[-1]["thinking"], {"type": "adaptive"})
        self.assertEqual(FakeAnthropic.requests[-1]["output_config"], {"effort": "high"})

        self.assertIn("claude-opus-5-5 at low", self.run_script("ask", "x", "-m", "opus-high", "-t", "low").stdout)
        self.assertIn("claude-opus-5-5 at max", self.run_script("ask", "x", "-m", "claude-opus-5-5-max").stdout)

    def test_non_adaptive_model_omits_adaptive_thinking(self):
        result = self.run_script("ask", "x", "-m", "claude-opus-4-5-20251101-high")
        self.assertOk(result)
        self.assertEqual(FakeAnthropic.requests[-1]["output_config"], {"effort": "high"})
        self.assertNotIn("thinking", FakeAnthropic.requests[-1])

    def test_typo_gets_suggestions(self):
        result = self.run_script("ask", "x", "-m", "opsu-high")
        self.assertEqual(result.returncode, 1)
        self.assertIn("opus-high", result.stderr)
        self.assertEqual(FakeAnthropic.requests, [])

    def test_new_release_is_picked_up_and_flagged(self):
        self.assertOk(self.run_script("ask", "x", "-m", "opus"))
        FakeAnthropic.models.insert(0, _model_record("claude-opus-5-6", "opus"))
        self.assertOk(self.run_script("models", "--refresh"))
        result = self.run_script("ask", "x", "-m", "opus")
        self.assertOk(result)
        self.assertIn("answer from claude-opus-5-6", result.stdout)
        self.assertIn('"opus" now means claude-opus-5-6 (was claude-opus-5-5)', result.stderr)
        self.assertIn("no price for claude-opus-5-6", result.stderr)

    def test_model_list_outage_uses_cache_then_builtin_names(self):
        self.assertOk(self.run_script("models"))
        FakeAnthropic.models_down = True
        cached = self.run_script("models", "--refresh")
        self.assertOk(cached)
        self.assertIn("using the copy from", cached.stderr)
        fresh = self.run_script("ask", "x", "-m", "fable", env={"XDG_CACHE_HOME": str(self.tmp / "empty")})
        self.assertOk(fresh)
        self.assertIn("using built-in model names", fresh.stderr)

    # -- effort learning ----------------------------------------------------

    def test_rejected_effort_is_learned_with_suggestion(self):
        result = self.run_script("ask", "x", "-m", "claude-opus-4-6-xhigh")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Nearest level known to work: high", result.stderr)
        check = self.run_script("check", "claude-opus-4-6-xhigh")
        self.assertIn("rejected: xhigh", check.stdout)
        probe = self.run_script("check", "claude-opus-4-6-xhigh", "--probe")
        self.assertEqual(probe.returncode, 1)
        self.assertIn("REJECTED", probe.stdout)

    # -- money --------------------------------------------------------------

    def test_cost_guard_needs_yes(self):
        (self.tmp / "big.txt").write_text("a" * 600_000)  # ~150k tokens * $4/M = $0.60 > $0.50
        blocked = self.run_script("ask", "summarise", "-f", "big.txt", "-m", "opus")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("--yes", blocked.stderr)
        self.assertEqual(FakeAnthropic.requests, [])
        self.assertOk(self.run_script("ask", "summarise", "-f", "big.txt", "-m", "opus", "--yes"))

    def test_cost_is_reported_without_double_counting_thinking(self):
        # 1000 input * $4/M ($0.004) + 1000 output (including 800 thinking) * $20/M ($0.020) = $0.024 -> $0.02
        result = self.run_script("ask", "x", "-m", "opus")
        self.assertOk(result)
        self.assertIn("tokens in=1000 out=1000 (thinking=800)", result.stderr)
        self.assertIn("cost ≈ $0.02", result.stderr)

    def test_haiku_long_context_pricing(self):
        spec = importlib.util.spec_from_file_location("claude_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = json.loads(BUNDLED_CATALOG.read_text())
        store = module.Store.__new__(module.Store)
        store.catalog, store.state, store.dirty = catalog, {}, False
        price = module.current_price(store, "claude-haiku-5-5")
        # <= 100k: $0.10 / $0.50
        self.assertAlmostEqual(module.token_cost({"input_tokens": 50_000, "output_tokens": 10_000}, price), 0.01)
        # > 100k: $0.50 / $2.50
        self.assertAlmostEqual(module.token_cost({"input_tokens": 200_000, "output_tokens": 10_000}, price), 0.125)

    def test_scheduled_price_change_applies_on_its_date(self):
        spec = importlib.util.spec_from_file_location("claude_under_test_2", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = json.loads(BUNDLED_CATALOG.read_text())
        catalog["models"]["claude-sonnet-5-5"]["changes"] = [{"from": "2027-01-01", "input": 1.5, "output": 7.5}]
        store = module.Store.__new__(module.Store)
        store.catalog, store.state, store.dirty = catalog, {}, False
        module.TODAY = dt.date(2026, 12, 31)
        self.assertEqual(module.current_price(store, "claude-sonnet-5-5")["upcoming"]["from"], "2027-01-01")
        module.TODAY = dt.date(2027, 1, 1)
        self.assertEqual(module.current_price(store, "claude-sonnet-5-5")["input"], 1.5)

    def test_stale_catalog_warns(self):
        stale = json.loads(BUNDLED_CATALOG.read_text())
        stale["verified_on"] = "2000-01-01"
        path = self.tmp / "stale.json"
        path.write_text(json.dumps(stale))
        result = self.run_script("check", "opus", env={"CLAUDE_CATALOG": str(path)})
        self.assertIn("refresh the catalog", result.stdout)

    # -- inputs, streaming, and conversations -------------------------------

    def test_stdin_media_and_conversation_continuation(self):
        (self.tmp / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
        (self.tmp / "doc.pdf").write_bytes(b"%PDF-1.7\n%fake\n")
        first = self.run_script("ask", "review", "-f", "-", "-f", "pic.png", "-f", "doc.pdf", "-s", "be terse", stdin="diff --git a b")
        self.assertOk(first)
        req1 = FakeAnthropic.requests[-1]
        self.assertEqual(req1["system"], "be terse")
        content = req1["messages"][0]["content"]
        self.assertEqual([b["type"] for b in content], ["image", "document", "text"])
        self.assertIn('<file path="stdin">', content[2]["text"])

        # Continue conversation
        self.assertIn("conversation_id=msg_test_1", first.stderr)
        second = self.run_script("ask", "what about error handling?", "-c", "msg_test_1")
        self.assertOk(second)
        req2 = FakeAnthropic.requests[-1]
        self.assertEqual(req2["system"], "be terse")
        self.assertEqual(len(req2["messages"]), 3)
        self.assertEqual([m["role"] for m in req2["messages"]], ["user", "assistant", "user"])
        self.assertIn("turns=3", second.stdout)

    def test_large_max_tokens_auto_streams(self):
        result = self.run_script("ask", "deep analysis", "-m", "fable-max", "--max-tokens", "32000")
        self.assertOk(result)
        self.assertTrue(FakeAnthropic.requests[-1].get("stream"))
        self.assertIn("answer from claude-fable-5-2 at max", result.stdout)
        self.assertIn("tokens in=1000 out=1000 (thinking=800)", result.stderr)

    def test_rate_limit_error_hint(self):
        FakeAnthropic.forced_status = 429
        result = self.run_script("ask", "x", "-m", "opus")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rate limit", result.stderr)

    # -- setup --------------------------------------------------------------

    def test_missing_key_explains_setup(self):
        env = {k: v for k, v in self.env.items() if k != "ANTHROPIC_API_KEY"}
        result = subprocess.run([sys.executable, str(SCRIPT), "ask", "x"], capture_output=True,
                                text=True, encoding="utf-8", env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ANTHROPIC_API_KEY", result.stderr)

    def test_doctor(self):
        result = self.run_script("doctor")
        self.assertOk(result)
        self.assertIn("found in $ANTHROPIC_API_KEY", result.stdout)
        self.assertNotIn(KEY, result.stdout)
        self.assertIn("reachable", result.stdout)

    def test_catalog_command_creates_editable_copy(self):
        result = self.run_script("catalog")
        self.assertOk(result)
        path = Path(result.stdout.strip())
        self.assertTrue(path.is_file())
        self.assertTrue(str(path).startswith(str(self.tmp)))
        edited = json.loads(path.read_text())
        edited["verified_on"] = "2999-01-01"
        edited["models"]["claude-opus-5-5"]["input"] = 9.0
        path.write_text(json.dumps(edited))
        self.assertIn("$9/$20", self.run_script("check", "opus").stdout)


if __name__ == "__main__":
    unittest.main()
