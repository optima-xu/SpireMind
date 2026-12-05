# SpireMind 架构

## 模块职责

Web 控制台和 CLI 共用一个 `AgentSession`。包层级和模块导入环由 [tests/test_architecture_clean.py](../tests/test_architecture_clean.py) 检查。

| 模块 | 核心职责 |
| --- | --- |
| `config.py` | 读取配置和密钥，写回本地设置并生成脱敏快照。 |
| `domain/` | 定义不可变状态、动作和决策，校验合法动作与状态转移，用 `ProgressGuard` 限制重复动作。 |
| `bridge/` | 将 STS2AIMCP 的观测归一化为 `GameState`，提交动作并对账待处理回执。 |
| `knowledge/` | 按版本提供静态卡牌事实、敌人机制和角色策略包。 |
| `agent/session.py` | 管理桥接握手、会话状态、决策循环和轨迹。 |
| `agent/policies.py`、`mechanics/` | 按场景路由，计算可验证的战斗结果，执行规则或调用模型。 |
| `agent/tracker.py`、`deck.py`、`route.py` | 维护本局计划、分析牌组、汇总可见路线。 |
| `agent/prompt.py`、`views.py` | 生成状态视图，按预算组装模型所需的上下文。 |
| `llm/` | 调用兼容 Chat Completions 的模型，执行有轮次上限的算术工具调用。 |
| `storage/` | 写入逐步轨迹和终局汇总，读取新旧格式的回放。 |
| `server/`、`cli.py` | 提供 REST、`/api/ws`、Web 控制台和 `ui`、`play`、`doctor` 命令。 |

## 决策循环

```mermaid
flowchart TD
    Connect["桥接握手与卡牌同步"] --> Observe["读取稳定状态"]
    Observe --> Frame["更新本局上下文并筛选动作"]
    Frame --> Decide{"规则可确定动作？"}
    Decide -->|是| Execute["校验并执行单个动作"]
    Decide -->|否| Policy["模型选项或规则保底"]
    Policy --> Execute
    Execute --> Record["重读状态、核验并记录结果"]
    Record --> Observe
```

每个桥接连接先通过 `health()` 确认协议与游戏版本。静态卡牌库保存在 `<runs_dir>/cards.sqlite`，按游戏版本和模组版本校验，在缺失、损坏或版本变化时重新导出。同步失败时控制台会提示降级，会话继续使用实时事实。卡牌库为提示词、牌组分析和策略更新校验提供数据。

主菜单和选人由生命周期规则处理。对局中，战斗评估按当前决策、候选动作与回合掉血标记复用，牌组分析按观测结果和卡牌库版本复用。模型从筛选后的 `action_id` 中选择。战斗评估会标出未建模的能力和遗物，遇到不支持的版本时仍提供实时预览。

动作发出后，桥接恢复只重试读取稳定状态，核验后把原决策与回执写入同一条轨迹。`ProgressGuard` 根据游戏状态识别重复动作。模型重试与 JSON 修复共享同一次决策的算术轮次上限，失败请求已消耗的 token 也计入运行预算。

## 控制台与回放

游戏桥接默认使用 `127.0.0.1:8080`，SpireMind 后端默认使用 `127.0.0.1:8765`。Vite 在开发时代理 API 和 WebSocket。FastAPI 从工作区或 wheel 托管构建好的前端。

设置成功写入磁盘后才更新会话。界面提交的新密钥存入 `.env`，配置和轨迹使用脱敏内容。

每局的 `manifest.json` 保存脱敏配置，`steps.jsonl` 逐行保存状态、决策、算术结果、动作回执和 token 用量，`progress.json` 与 `summary.json` 保存进度和结果。回放也支持使用 `states.jsonl` 与 `decisions.jsonl` 的旧轨迹。
