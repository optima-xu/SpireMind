# SpireMind

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml/badge.svg)](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml)
[![Python](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/code-MIT-green.svg)](LICENSE)

Let an AI play *Slay the Spire 2* on your machine — with every move, damage calculation, and reason shown live.

Watch it climb from floor 1 on its own, hand it a run you already started, step one action at a time, or pause whenever you want to take the wheel back.

## What You Get

- **Does the math before making a move**: Lethal lines, required block, and fatal HP-cost plays are checked deterministically first; longer-term tradeoffs — card rewards, map routes, shops, and events — go to an LLM. It won't miss lethal on board or kill itself with a blood-cost card.
- **Watch live or jump in anytime**: The local browser console shows hand risk warnings, enemy intents, step-by-step reasoning, and arithmetic as the run happens. Start a fresh run, attach to an active one, step once, or pause and play yourself.
- **Full run replay**: Every run is recorded automatically. Scrub through any floor or turn afterward to inspect the exact board state and why each pick or play was made.
- **Works with your preferred model — or none**: Built-in presets for DeepSeek, OpenAI, and local Ollama. You can also run in rules-only mode without an API key.

---

## Getting Started

> Live play targets **Windows + Steam *Slay the Spire 2* v0.111.0 (standard single-player)**. Install [Git](https://git-scm.com/) beforehand, plus [Node.js](https://nodejs.org/) and `pnpm` if you want the browser console.

### 1. One-Command Setup

**Close *Slay the Spire 2* first**, then run in PowerShell:

```powershell
git clone https://github.com/optima-xu/SpireMind.git
Set-Location SpireMind
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup.ps1
```

This sets up the local runtime, builds the browser console, and installs the pinned `STS2AIMCP` bridge mod into your Steam game folder. If Steam is in a custom location, pass `-GameRoot "D:\SteamLibrary\steamapps\common\Slay the Spire 2"`.

### 2. Launch & Play

1. Start *Slay the Spire 2* from Steam with **STS2AIMCP** enabled.
2. Run:
   ```powershell
   .\spiremind.cmd
   ```

Your browser will open `http://127.0.0.1:8765`:
1. Open **Settings & Doctor**, pick a model preset, enter your API key, and click **Save Settings**;
2. Click **Test Game Bridge** and **Test LLM API** to confirm both are green;
3. Switch to **Cockpit** and click **Start New Run** or **Attach Run**.

---

## CLI Commands (Optional)

| Command | Purpose | Example |
| --- | --- | --- |
| `spiremind ui` (default) | Launch the local browser console | `.\spiremind.cmd ui --port 8765 --no-browser` |
| `spiremind play` | Play a full run in the terminal | `.\spiremind.cmd play --character ironclad --ascension 0 --policy model` |
| `spiremind doctor` | Check config, game bridge, and model connectivity | `.\spiremind.cmd doctor --check-llm` |

To try a run with zero model calls:

```powershell
.\spiremind.cmd play --attach --policy rules
```

For manual setup, configuration details, and troubleshooting, see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). For internal design notes, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
