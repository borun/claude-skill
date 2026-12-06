# claude-skill

[![tests](https://github.com/borun/claude-skill/actions/workflows/test.yml/badge.svg)](https://github.com/borun/claude-skill/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An Antigravity plugin and [Agent Skill](https://agentskills.io) that lets your coding agent **consult Anthropic Claude** for second opinions, code reviews, and deep analysis using your own Anthropic API key. Modeled after [borun/gemini-skill](https://github.com/borun/gemini-skill).

It works natively as a plugin in Google Antigravity (App, CLI, and IDE extensions), and as a standard Agent Skill in OpenAI Codex, Gemini CLI, Cursor, GitHub Copilot, OpenCode, Goose, Amp, Devin Desktop (Windsurf), and any agent that can run a shell command.

```
You:    Consult Claude Opus High about this migration plan.
Agent:  [claude] opus-high → claude-opus-5-5 · effort high (supported by API) · $4/$20 per 1M tokens in/out · ~2,000 input tokens ≈ $0.0080
        [claude] tokens in=2000 out=1850 (thinking=1210) · cost ≈ $0.05 · conversation_id=msg_01...
        Claude Opus 5.5 says the backfill should run before the constraint is added. I agree: …
```

## Why this plugin

- **It doesn't go stale.** Model names and capabilities come from Anthropic's live `GET /v1/models` endpoint for your key, so `opus`, `sonnet`, `haiku`, and `fable` always resolve to the newest active stable version. You get a one-line notice when Anthropic ships a new release.
- **It checks before it spends.** Every request runs preflight checks: is the model available for your key, is the requested effort level supported, and what will it cost? The estimate covers the input (counted exactly by Anthropic's token counter for large inputs) and the likely thinking and answer. A cost guard ($0.50 by default) stops oversized requests until you approve, and a large input at high effort gets a warning that thinking may use up `max_tokens`.
- **It tells you the real cost.** Every call ends with input, output, thinking, and cache token counts plus an estimated cost (without double-counting thinking tokens, and automatically applying tiered long-context rates and scheduled price changes).
- **Multi-turn conversations & rich files.** Follow up in the same conversation with `-c CONVERSATION_ID` (stored locally in `~/.cache/claude-skill/conversations/` with `0600` permissions), pipe diffs from stdin (`-f -`), and attach images (PNG/JPEG/WebP/GIF) or native PDFs.
- **Long requests stay safe.** Large inputs and high-effort requests stream, with room to think (`max_tokens` 64,000 unless set), so a long answer doesn't sit on one quiet connection. Overload (529), rate limits and server errors are retried twice. A connection that drops mid-answer is reported with any partial answer and its cost, and never silently sent again, so you don't pay twice.
- **No unexplained failures.** An answer cut off because thinking used the whole output budget, or a refusal, comes with its cost and a plain explanation instead of raw JSON.
- **It keeps your key safe.** The key comes from `$ANTHROPIC_API_KEY` or your system keychain, and is never pasted into chat or printed.
- **It needs nothing extra.** It's one Python file using only the standard library, and runs on Python 3.9+ on macOS, Linux, and Windows.

## Requirements

- Python 3.9 or later (`python3`; on Windows, `python`).
- An Anthropic API key from [console.anthropic.com](https://console.anthropic.com/).
- Outbound HTTPS to `api.anthropic.com`.

## 1. Install

### Antigravity: via the `agy` CLI (recommended)

Install directly from GitHub — plugins installed this way automatically sync across the Antigravity App, Antigravity CLI, and IDE extensions:

```bash
agy plugin install https://github.com/borun/claude-skill
```

Verify that it is active:

```bash
agy plugin list
```

### Antigravity: manual git clone

Clone the repository directly into Antigravity's global plugins folder (available in all workspaces):

```bash
mkdir -p ~/.gemini/config/plugins
git clone https://github.com/borun/claude-skill.git ~/.gemini/config/plugins/claude
```

Or install it for a single workspace only:

```bash
mkdir -p .agents/plugins
git clone https://github.com/borun/claude-skill.git .agents/plugins/claude
```

Antigravity discovers plugins in these directories automatically (no restart required). To update later:

```bash
git -C ~/.gemini/config/plugins/claude pull
```

### Other Agent Skills tools

With the [`skills` CLI](https://github.com/vercel-labs/skills) (Node.js 22.20+):

```bash
npx skills add borun/claude-skill -g
```

With the [GitHub CLI](https://cli.github.com/manual/gh_skill_install) (replace `codex` with your agent):

```bash
gh skill install borun/claude-skill claude --agent codex --scope user
```

Or by hand: clone the repo and symlink (or, on Windows, copy) `skills/claude` into your agent's skills folder:

```bash
git clone https://github.com/borun/claude-skill.git ~/src/claude-skill
mkdir -p ~/.agents/skills && ln -s ~/src/claude-skill/skills/claude ~/.agents/skills/claude
```

| Agent | User-level skills folder |
|---|---|
| Google Antigravity | `~/.gemini/config/plugins/` (plugin) or `~/.gemini/config/skills/` (skill) |
| OpenAI Codex | `~/.agents/skills/` |
| Gemini CLI | `~/.gemini/skills/` or `~/.agents/skills/` |
| GitHub Copilot CLI / VS Code | `~/.copilot/skills/` or `~/.agents/skills/` |
| Cursor | `~/.cursor/skills/` or `~/.agents/skills/` |
| OpenCode | `~/.config/opencode/skills/` or `~/.agents/skills/` |
| Goose / Amp | `~/.agents/skills/` |
| Devin Desktop (Windsurf) | `~/.config/devin/skills/` or `~/.agents/skills/` |

**An agent without skill support** can still use the command-line tool. Add a line like this to your `AGENTS.md`:

```
To consult Anthropic Claude, follow ~/src/claude-skill/skills/claude/SKILL.md (the script is in its scripts/ folder).
```

## 2. Add your API key

Store the key once, in your own terminal. Never paste it into an agent's chat.

**macOS (Keychain).** Prompts for the key; nothing is shown as you type:

```bash
security add-generic-password -a "$USER" -s anthropic-api-key -w
```

**Linux (Secret Service)** (requires `secret-tool` from `libsecret-tools`):

```bash
secret-tool store --label="Anthropic API key" service anthropic-api-key
```

**Any platform (environment variable):** set `ANTHROPIC_API_KEY` in your shell profile. On Windows: `setx ANTHROPIC_API_KEY "your-key"`.

Then verify your setup:

```bash
python3 ~/.gemini/config/plugins/claude/skills/claude/scripts/claude.py doctor
```

`doctor` reports where the key was found (never the key itself), your defaults, the catalog in use, and whether `api.anthropic.com` is reachable.

## 3. Use it

Just ask your agent:

- "Consult Claude Opus High: is this caching strategy safe under concurrent writes?"
- "Ask Claude Fable to review this diff for subtle concurrency bugs."
- "Get a quick sanity check from Claude Haiku on this regex."
- "Check which Claude models, effort levels, and prices are available."

The skill gives the agent a standard procedure:
1. It turns your words into a model and effort spec.
2. It writes a self-contained prompt with only the files the question needs, never secrets.
3. It runs preflight checks (availability, effort support, and cost guard).
4. It tells you, rather than silently substituting, if a model is missing or an effort level is unsupported/rejected.
5. It reports Claude's answer, its own independent assessment of that answer, and the cost.

### Models and effort

| Alias | Family | Good for |
|---|---|---|
| `fable` | Claude Fable | Strongest reasoning: the hardest design questions and long-horizon analysis. Slowest. |
| `opus` | Claude Opus | Frontier coding, heavy reviews, and complex synthesis. |
| `sonnet` | Claude Sonnet | Best balance of intelligence, speed, and cost for everyday work. The built-in default. |
| `haiku` | Claude Haiku | Fastest and cheapest: quick checks, classification, and extraction. |

Add an effort level after a hyphen: `opus-high`, `fable-max`, `sonnet-medium`, `haiku-low`. Run `claude.py models` to see the current active versions, supported effort levels (`*` marks the default), and prices. A full model ID such as `claude-opus-5-5-high` pins an exact version.

## Command-line reference

The same commands work directly from your terminal. `claude.py` stands for `python3 <skill folder>/scripts/claude.py`.

```
claude.py ask "QUESTION" [-f FILE ...] [-m MODEL[-EFFORT]] [-t LEVEL] [-s SYSTEM] [-c ID] [--max-tokens N] [--stream] [--yes] [--raw]
claude.py check [MODEL[-EFFORT]] [--probe] [--refresh]
claude.py models [--all] [--refresh]
claude.py doctor
claude.py catalog
```

| Command | What it does |
|---|---|
| `ask` | Sends a question. Use `-f` for context files (`-f -` reads stdin, e.g. `git diff \| claude.py ask "Review" -f -`; images and PDFs are attached natively). Use `-c ID` to continue a conversation; the `conversation_id` is printed on stderr. `--max-tokens` covers thinking and the answer: 16,384 by default, or 64,000 when streaming. Requests stream from 8,000 input tokens or at high effort and above; `--stream` / `--no-stream` override. |
| `check` | Previews a request without sending a prompt. `--probe` confirms an effort level live with a tiny prompt (costs a fraction of a cent; a rejection is free). |
| `models` | Lists each alias's current active model, effort levels, price, and role. `--all` lists every model ID your key can use. |
| `doctor` | Checks the key, config, catalog, and API reachability. |
| `catalog` | Prints the path of your editable price catalog, creating it if needed. |

The answer goes to stdout. Status lines (`[claude] …`) and errors go to stderr. The exit code is non-zero on failure.

## Configuration

| Setting | `~/.config/claude-skill/config.json` key | Environment variable | Built-in default |
|---|---|---|---|
| Default model | `default_model` | `CLAUDE_DEFAULT_MODEL` | `sonnet` |
| Cost guard (USD: estimated input plus likely thinking and answer) | `max_cost` (1.0: `max_input_cost`) | `CLAUDE_MAX_COST` (1.0: `CLAUDE_MAX_INPUT_COST`) | `0.50` |
| Max output tokens, thinking included | `max_tokens` | `CLAUDE_MAX_TOKENS` | `16384`, or `64000` when streaming (a set value is always used) |

For example:

```json
{ "default_model": "opus-high", "max_cost": 1.0 }
```

Environment variables override the config file. `$XDG_CONFIG_HOME` and `$XDG_CACHE_HOME` are respected.

## How it stays current

- **Model list & capabilities.** Fetched from `GET /v1/models` and cached for 24 hours in `~/.cache/claude-skill/state.json`. Each alias picks the highest active, non-deprecated, unpinned version in its family (falling back to dated snapshots only if no unpinned alias exists). If the API is unreachable, it falls back to the cached list, then built-in names.
- **Effort levels.** Read live from `capabilities.effort` in `/v1/models` and confirmed by the API itself. Accepted and rejected levels are recorded and shown by `check` and `models`, and rejections suggest the nearest working level.
- **Prices.** Prices aren't published by the API, so they live in [`skills/claude/catalog.json`](skills/claude/catalog.json) with a `verified_on` date, optional `long_context` tiers, and scheduled `changes`.
  - When prices are over 30 days old, or a newly released model has no price, the script flags it so the agent can refresh your editable copy at `~/.config/claude-skill/catalog.json`.
  - Whichever catalog was checked more recently wins, so pulling a newer version of this repo updates your prices too.

Pull requests that refresh `catalog.json` are welcome. Update `verified_on` and cite Anthropic's pricing page.

## Costs, privacy, and terms

- You pay Anthropic for what you use, at the rates on your Anthropic Console account. Thinking tokens are included in `output_tokens`, billed at output rates, and count toward `max_tokens`. The thinking estimate before a call is a guess from the input size and effort; the cost line after it is exact.
- Everything you send goes to Anthropic. `SKILL.md` instructs the agent to send only what the question needs, and never `.env` files, keys, or credentials. Review what your agent sends.
- This plugin uses the official Anthropic Messages API with your own API key. It does not use or reuse a Claude.ai or Claude Code subscription login.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `no API key found` | Store the key as in step 2, then run `doctor`. |
| `API error 401` | Check that `ANTHROPIC_API_KEY` is valid and active in [console.anthropic.com](https://console.anthropic.com/). |
| `API error 403` or `429` | Your account may lack access to that model, or you hit a rate/spend limit. Try `-m haiku` or retry shortly. |
| `API error 529` | Anthropic's API is overloaded; the script already retried twice. Wait a moment and try again. |
| `not a known alias or a model in Anthropic's live list` | Run `models --all` to see every model ID your key can use. |
| `refresh the catalog` | Ask your agent to refresh it (steps are in `SKILL.md`), or pull the latest version of this repo. |
| `used its whole output budget thinking` | Thinking counts toward `max_tokens`. The cost line shows what the call cost. Lower the effort, send less, or raise `--max-tokens` (up to the model's limit, 128,000 on current models). A retry is a new, paid request. |
| `the answer was cut off at max_tokens` | The text is partial. Raise `--max-tokens` or lower the effort. |
| `Claude declined this request (category)` | A safety classifier declined it. Rephrase, send less, or try another model. |
| `connection ... was lost` / `the stream was cut off` | The request may already be billed; any partial answer and its cost are shown. Large and high-effort requests stream, which makes this rarer. |
| `warning: ... may use all of it before any answer` | The input is large for the effort level. Split it, lower the effort, or raise `--max-tokens`. |

## Development

```
claude-skill/
├── plugin.json                 # Antigravity plugin manifest
├── skills/claude/
│   ├── SKILL.md                # instructions and standard procedure
│   ├── catalog.json            # prices and default effort levels, with verified_on
│   └── scripts/claude.py       # zero-dependency client (stdlib only)
├── tests/test_claude.py        # offline unit tests against a fake Anthropic API
└── .github/workflows/test.yml  # CI across Linux, macOS, and Windows
```

Run the offline tests (no API key or network required):

```bash
python3 -m unittest discover -s tests -v
```

Validate the Antigravity plugin manifest and structure:

```bash
agy plugin validate . --strict
```

## Disclaimer

This is an independent project, not affiliated with or endorsed by Anthropic or Google. Claude is a trademark of Anthropic, PBC. Model names, effort levels, and prices reflect Anthropic's documentation as of the catalog's `verified_on` date. Check [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing) for current rates.

## License

[MIT](LICENSE)
