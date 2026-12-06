# Changelog

## 1.1.0 (2026-12-06)

Fixes for large and long requests, the same failure modes found in the Gemini skill.

- **An answer cut off by thinking is explained and costed.** Thinking counts toward `max_tokens`; when it used all of it, the response has `stop_reason: max_tokens` and no text, and the script printed raw JSON and exited before its cost line. It now prints the usage and cost first, explains the cause, and suggests a lower effort, less input or a higher `--max-tokens`. A partial answer is marked as cut off.
- **Refusals are explained** (`stop_reason: refusal`, with the `stop_details` category) instead of dumped as raw JSON.
- **A dropped connection is one clear error, never a traceback,** on both the plain and the streaming path. A stream cut off partway keeps the partial answer and what it cost. Nothing that may already be billed is resent automatically.
- **Safe retries.** 429, 5xx and 529 responses, and a server that couldn't be reached, are retried twice with backoff (honouring `retry-after`), as Anthropic's SDKs do. An error inside a stream that had started is reported, not retried.
- **Long requests stream with room to think.** From 8,000 input tokens, or at high effort and above, requests stream with `max_tokens` 64,000 unless one is set, so a long answer doesn't sit on one quiet connection. `--stream` / `--no-stream` override.
- **The cost guard counts the likely thinking,** not only the input. Large inputs are counted exactly with `POST /v1/messages/count_tokens`; the fallback estimate is code-aware (characters / 4 was 15-20% low on code). A large input at high effort gets a warning, printed before the guard stops.
- The cost guard setting is now `max_cost` / `CLAUDE_MAX_COST`; `max_input_cost` / `CLAUDE_MAX_INPUT_COST` still work.
- 34 tests (from 22). New ones cover the thinking cap (plain and streamed), refusals, a reset mid-answer, a stream cut off, an error inside a stream, a retried overload, the streaming choice, the token count and guard, and the old setting name.

## 1.0.0 (2026-11-26)

First release.
