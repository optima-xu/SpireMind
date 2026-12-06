# SpireMind

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml/badge.svg)](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml)
[![Python](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/code-MIT-green.svg)](LICENSE)

An AI agent and live local cockpit for *Slay the Spire 2* — combining deterministic combat verification with LLM strategy, with every calculation and decision trace visible in real time.

Let it climb from Floor 1 on its own, attach it to a run already in progress, step one action at a time, or pause whenever you want to take control back.

## Highlights

- **Deterministic safety floors, LLM tactical & macro judgment**: Exact combat simulation checks lethal sequences, required survival block, and self-lethal HP costs before every play — so it won't miss lethal on board or kill itself with a blood-cost card. When a turn isn't forced (or when delaying lethal enables healing, permanent scaling, or saving potions via card block), the LLM weighs combat lines alongside card rewards, map routes, campfires, shops, and events with on-demand tool-assisted arithmetic.
- **Live web cockpit & seamless handoff**: Monitor hand risk badges, enemy intents, damage math, archetype plans, and step-by-step reasoning at `http://127.0.0.1:8765`. Start a fresh run, attach mid-run, advance via **Step Once**, or hit **Pause** to play turns yourself.
- **Turn-by-turn run replay**: Every run is recorded locally with full board states, combat assessments, arithmetic checks, and token usage. Scrub through any floor or turn afterward (`←` / `→`) to inspect why each play or pick was made.
- **Bring any OpenAI-compatible model — or none**: One-click presets for DeepSeek (`deepseek-v4-flash-1017`), OpenAI, and local Ollama, with API keys stored locally in `.env` and redacted everywhere else. You can also run in **Rules Only** mode without an API key.

---

## Quick Start

> Live play targets **Windows + Steam *Slay the Spire 2* `v0.111.0` (standard single-player)**. Install [Git](https://git-scm.com/) beforehand, plus [Node.js](https://nodejs.org/) (20+) and `pnpm` to build the browser console (`uv`, Python, and the .NET 9 SDK are bootstrapped automatically into `.tools/` if missing).

### 1. One-Command Setup

**Close *Slay the Spire 2* first**, then run in PowerShell:

```powershell
git clone https://github.com/optima-xu/SpireMind.git
Set-Location SpireMind
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup.ps1
```

This prepares the Python runtime, builds the web console, and installs the pinned `STS2AIMCP` bridge mod into your Steam game directory. If your Steam library is in a custom path, pass `-GameRoot "D:\SteamLibrary\steamapps\common\Slay the Spire 2"`.

### 2. Launch & Play

1. Launch *Slay the Spire 2* from Steam with the **STS2AIMCP** mod enabled.
2. Start SpireMind from the project root:
   ```powershell
   .\spiremind.cmd
   ```

Your browser will open `http://127.0.0.1:8765`:
1. Open **Settings & Doctor**, select a model preset, enter your API key, and click **Save Settings**.
2. Click **Test Game Bridge** and **Test LLM API** to verify both connections are healthy.
3. Switch to **Cockpit** and click **Start New Run** or **Attach Run**.

---

## CLI Reference

| Command | Purpose | Example |
| --- | --- | --- |
| `spiremind ui` *(default)* | Launch the local web cockpit | `.\spiremind.cmd ui --port 8765 --no-browser` |
| `spiremind play` | Run a full or attached session headlessly in the terminal | `.\spiremind.cmd play --character ironclad --ascension 0 --policy model` |
| `spiremind doctor` | Verify config, game bridge, and optional LLM connectivity | `.\spiremind.cmd doctor --check-llm` |

To attach to an active run using deterministic rules only (zero LLM calls):

```powershell
.\spiremind.cmd play --attach --policy rules
```

## Documentation

- Manual installation, `config.local.toml` reference, development hot-reload, and troubleshooting: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- Module boundaries, decision loop, and trace format: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Release history: [CHANGELOG.md](CHANGELOG.md)
