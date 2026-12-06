# SpireMind

[简体中文](README.zh-CN.md) | [English](README.md)

[![CI](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml/badge.svg)](https://github.com/optima-xu/SpireMind/actions/workflows/test.yml)
[![Python](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/code-MIT-green.svg)](LICENSE)

面向《杀戮尖塔 2》（*Slay the Spire 2*）的本地 AI 决策代理与实时可视化控制台——结合确定性战斗演算与大模型全局规划，实时展示每一步的伤害账本与决策依据。

你可以让它从一楼自动爬塔，也可以中途接管已有对局、单步推进观察思路，或随时暂停由自己接手操作。

## 核心特性

- **确定性护栏兜底，大模型统筹战术与长线**：每次行动前先对斩杀序列、生存所需格挡与自伤扣血风险做确定性演算，杜绝错失场上斩杀或残血自伤暴毙；当回合存在战术空间（如延迟斩杀以触发回血/永久成长、用手牌格挡省下关键药水）以及面对抓牌、路线、营火、商店与事件时，交由大模型结合角色流派规则、怪物机制与按需算术工具综合权衡。
- **本地实时控制台，人机随时无缝交接**：通过 `http://127.0.0.1:8765` 实时查看手牌致死风险角标、敌人意图、确定性评估与推理过程。支持 **开新局**、**接管当前对局**、**单步执行**，也可随时点击 **暂停** 切回手动操作。
- **全流程轨迹记录与逐回合复盘**：每局自动在本地保存完整场面快照、战斗评估、算术校验结果与 Token 消耗。对局结束后可通过方向键（`←` / `→`）逐层、逐步回放当时的牌面与决策原因。
- **兼容主流接口，无 Key 也可运行**：内置 DeepSeek（默认 `deepseek-v4-flash-1017`）、OpenAI 与本地 Ollama 一键预设，API Key 仅保存在本地 `.env` 并在界面与日志中全程脱敏；未配置模型时也可切换 **仅确定性规则** 模式直接试跑。

---

## 快速上手

> 实机运行面向 **Windows + Steam 版《杀戮尖塔 2》`v0.111.0`（标准单人模式）**。请预先安装 [Git](https://git-scm.com/)；如需构建网页控制台还需安装 [Node.js](https://nodejs.org/)（20+）与 `pnpm`（`uv`、Python 环境与 .NET 9 SDK 若缺失将由脚本自动下载至 `.tools/`）。

### 1. 一键初始化

**请先关闭《杀戮尖塔 2》**，然后在 PowerShell 中执行：

```powershell
git clone https://github.com/optima-xu/SpireMind.git
Set-Location SpireMind
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup.ps1
```

脚本会自动创建本地运行环境、编译前端静态页面，并将固定版本的桥接模组 `STS2AIMCP` 安装至 Steam 游戏目录。若游戏安装在自定义库路径，可附加 `-GameRoot "D:\SteamLibrary\steamapps\common\Slay the Spire 2"`。

### 2. 启动与开局

1. 从 Steam 启动《杀戮尖塔 2》，勾选启用 **STS2AIMCP** 模组；
2. 在项目根目录执行：
   ```powershell
   .\spiremind.cmd
   ```

浏览器将自动打开 `http://127.0.0.1:8765`：
1. 进入 **设置与诊断**，选择模型预设、填入 API Key 并点击 **保存配置**；
2. 依次点击 **检测游戏桥接** 与 **测试 LLM API**，确认两侧连接正常；
3. 切回 **实时控制台**，点击 **开新局** 或 **接管当前对局**。

---

## 命令行参考

| 命令 | 用途 | 示例 |
| --- | --- | --- |
| `spiremind ui`（默认） | 启动本地网页控制台 | `.\spiremind.cmd ui --port 8765 --no-browser` |
| `spiremind play` | 在终端无界面运行完整对局或接管残局 | `.\spiremind.cmd play --character ironclad --ascension 0 --policy model` |
| `spiremind doctor` | 检查本地配置、游戏桥接与模型连通性 | `.\spiremind.cmd doctor --check-llm` |

无需配置大模型，直接使用纯规则模式接管当前对局：

```powershell
.\spiremind.cmd play --attach --policy rules
```

## 进阶文档

- 手动安装、`config.local.toml` 参数说明、前后端热重载与常见问题排查：[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- 模块分层边界、决策闭环与轨迹存储格式：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 版本变更记录：[CHANGELOG.md](CHANGELOG.md)
