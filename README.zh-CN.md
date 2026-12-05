# SpireMind

[简体中文](README.zh-CN.md) | [English](README.md)

[![CI](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml/badge.svg)](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml)
[![Python](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/code-MIT-green.svg)](LICENSE)

让 AI 在你电脑上打《杀戮尖塔 2》（Slay the Spire 2），并且把每一步怎么算、为什么这么选摊在明面上。

你可以放手看它从一楼一路往上爬，也可以打到一半把残局丢给它接管，或者随时暂停自己接手。

## 它能做什么

- **先算清生死，再做长线取舍**：斩杀线、保命所需的格挡、会自杀的扣血牌都先算明白再出手；抓哪张牌、走哪条路线、商店买不买、事件怎么选这类权衡交给大模型决定——不会手里捏着斩杀却空过，也不会残血自爆。
- **实时看盘，随时抢方向盘**：打开本地浏览器控制台就能看到手牌风险提示、怪物意图、每一步的出牌理由和伤害账本。支持一键开新局、中途接管当前对局、单步试走，随时暂停还给你自己操作。
- **整局录像逐回合复盘**：每一局都会自动存下完整过程。不论通关还是暴毙，事后都能拖动进度条回看任意一层的场面和当时的判断。
- **主流模型即填即用，没 Key 也能跑**：内置 DeepSeek、OpenAI 与本地 Ollama 预设，填上 API Key 就能开打；不配模型也可以直接用纯规则模式试跑。

---

## 部署与上手

> 当前实机适配 **Windows + Steam 版《杀戮尖塔 2》v0.111.0（标准单人模式）**。需提前安装 [Git](https://git-scm.com/)；使用浏览器控制台还需安装 [Node.js](https://nodejs.org/) 与 `pnpm`。

### 1. 一键安装

**先关闭《杀戮尖塔 2》**，在 PowerShell 中执行：

```powershell
git clone https://github.com/optima-xu/SpireMind.git
Set-Location SpireMind
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup.ps1
```

脚本会自动配好本地运行环境、构建控制台页面，并把游戏桥接模组 `STS2AIMCP` 安装进你的 Steam 游戏目录。如果游戏不在默认路径，加上 `-GameRoot "D:\SteamLibrary\steamapps\common\Slay the Spire 2"` 即可。

### 2. 启动游戏与控制台

1. 从 Steam 启动《杀戮尖塔 2》，勾选启用 **STS2AIMCP** 模组；
2. 在项目目录运行：
   ```powershell
   .\spiremind.cmd
   ```

浏览器会自动打开 `http://127.0.0.1:8765`：
1. 进入 **设置与诊断**，选一个模型预设、填入 API Key 并保存；
2. 点一下 **检测游戏桥接** 和 **测试 LLM API**，确认两边连通；
3. 切回 **实时控制台**，点击 **开新局** 或 **接管当前对局**。

---

## 命令行用法（可选）

| 命令 | 用途 | 示例 |
| --- | --- | --- |
| `spiremind ui`（默认） | 启动本地网页控制台 | `.\spiremind.cmd ui --port 8765 --no-browser` |
| `spiremind play` | 不开网页，直接在终端跑完一局 | `.\spiremind.cmd play --character ironclad --ascension 0 --policy model` |
| `spiremind doctor` | 检查本地配置、游戏桥接与模型连通性 | `.\spiremind.cmd doctor --check-llm` |

不想配置大模型时，可以直接用纯规则模式接管当前对局：

```powershell
.\spiremind.cmd play --attach --policy rules
```

手动安装、配置文件说明与常见问题排查见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)；内部设计说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
