# Ripcord — 连续工作流桌面 Agent 设计

日期：2026-12-23
状态：已批准（用户确认按此方案建仓并开源）
许可：MIT（与上游 Freefall 一致）

## 1. 背景

OpenCode / Freefall 这类 agent 的基本循环是"请求 → 模型思考 → 工具调用 → 回传结果 → 再请求"。
对实时桌面操控来说，每一步都要等模型往返，用户感受到明显停顿。OpenAI Skydive 用实时音视频流 +
专用模型做到了像真人一样边说边做，但闭源且昂贵。

社区在 Skydive 发布当天用 30 分钟做出的 MIT 开源替代 **Freefall**
(`walidboulanouar/freefall`, v0.3.0) 已经实现了我们需要的绝大部分底座：

- 屏幕连续采集 + 变化门控（`capture/gate.py`, `capture/ring.py`）
- 模型流式输出"一行一个命令"，到行即执行（`commands.py`, `brain/loop.py`）
- `StreamGuard` 处理流重复/乱序/重启，避免重复执行
- 本地 instant commands（不调模型，~1ms）
- 决策模型 / 本地启发式做快速判断（`decide/`）
- 安全门、dry-run 默认、Esc×2 急停（`safety/`）
- 本地 WebSocket 协议 + Windows 预览客户端（`clients/windows/`）
- DeepSeek provider（0-1000 归一化坐标、关 thinking）
- 六时钟 JSONL 延迟指标（`telemetry.py`, `replay`, `bench`）

因此 Ripcord 不再从零实现，而是 **fork Freefall 并在其上做四项增量**。

## 2. 目标与非目标

### 目标（v0.1）

1. 在 Freefall 上新增 **OpenCode Go provider**，直接使用 Go 订阅的
   `deepseek-v4.1-flash-fast` / `deepseek-v4.1-flash`（文本 + 图像输入）。
2. 新增 **共享黑板**（`WorldBoard` / `IntentBoard` / `ActionLog` / `TaskBoard`）与
   **并发代理调度**：Listener（语音/打字意图与抢占）、Observer（画面状态）、
   Planner/Actor（唯一执行者）、可选 Hedge（并发投机，获胜锁只允许一路进入执行器）。
3. 新增 **本地流式语音转文字** 适配：`sherpa-onnx` 流式模型中英双语，partial/final 事件写入
   `IntentBoard`，支持"边说边发起 + 未吐命令前抢占重启"。
4. 提供并发池：请求优先级、并发上限、可选频率预算守卫。

### 非目标（v0.1 不做）

- 系统音频 / 电脑音频输入（DeepSeek 该模型输入只有 text + image）
- shell / 文件 / 浏览器 CDP 工具（保持纯 GUI 操控）
- 桌面 GUI 客户端（先 CLI，后续再包）
- 真正的实时多模态长连接（DeepSeek 接口不支持；用黑板 + 并发 + 抢占逼近）

## 3. 总体架构

```
              ┌──────────────────── 共享黑板 (Blackboard) ────────────────────┐
              │ WorldBoard        IntentBoard        ActionLog      TaskBoard │
              │ 帧 + Observer     partial/final     执行结果/错误   任务状态   │
              │ 摘要 + UIA        修订号                             │
              └───────▲───────────────▲───────────────▲─────────────────────┘
                      │写             │读写           │写
  采集(变化门控) ──► Observer      Listener(本地状态机)   Planner/Actor(唯一执行者)
                      │              ▲  打字/语音STT     │  ▲
                      └── 低思考调用  │                  │  │ SSE 流式行命令
                                     │                  ▼  │
                              用户键盘 / sherpa-onnx   SafetyGate ─► Executor
                              流式 STT (partial/final)      ▲
                                                             │ 可选 Hedge（并发投入，获胜锁）
```

### 3.1 共享黑板

所有字段写入带单调修订号与时间戳，读取返回不可变快照 `BoardSnapshot`。
单事件循环内原子更新，无需锁；跨线程输入只投递事件。

- `FrameBoard`：最新帧引用 + 时间戳（复用 Freefall 帧环）
- `WorldBoard`：Observer 产出的结构化世界状态（当前应用/窗口/摘要/元素/变化）
- `IntentBoard`：用户意图当前态（来源 text/voice、文本、是否 final、修订号）
- `ActionLog`：已执行命令与结果、错误（保留最近 N 条）
- `TaskBoard`：Freefall 任务/轮次状态摘要

### 3.2 并发角色

- **Listener**（无模型）：吃 `VoicePartial` / `VoiceFinal` / `TextSubmit`，做抢占决策：
  - 打字 Enter：立即抢占重启；
  - 语音 partial：当前轮尚未吐命令 → 抢占重启（250ms 合并窗口）；已吐命令 → 排队；
  - 语音 final 或与已提交文本明显不同 → 抢占；
  - 无活跃轮次 → 发起。
- **Observer**（低思考模型，可选）：消费变化门控后的帧，输出严格 JSON 写入 `WorldBoard`，
  永不执行动作。
- **Planner/Actor**：复用 Freefall 现有 planner 流式行命令 + 安全门 + 执行器；请求上下文中
  注入黑板摘要（Observer 观察、ActionLog、Intent）。
- **Hedge（默认关）**：同一轮并发发起 N 路 provider 流（可不同模型/推理档），
  共享请求前缀命中上下文缓存；**只有第一条通过校验的非空命令流获胜**，其余立即取消；
  获胜锁保证同一时刻只有一个流进入执行器。输掉的流产生的文本永不执行。

### 3.3 OpenCode Go provider

- vendor：`opencode-go`；model：`deepseek-v4.1-flash-fast`（默认）、`deepseek-v4.1-flash`
- base URL：`https://opencode.ai/inference/go/openai/v1`（Chat Completions 兼容）
- key：`OPENCODE_API_KEY`（也可在 config `[keys]` 映射）
- 请求头：`User-Agent: ripcord/0.1`，`x-opencode-session: <稳定会话 ID>`（支持缓存路由）
- 沿用 DeepSeek 的 0-1000 归一化坐标与图像 URL 内联格式；thinking 默认关闭/低档可配
- 注意：Go 订阅按 token 计限额，Hedge 会让成本 ×N，必须显式开启

### 3.4 本地流式 STT

- `sherpa-onnx` 流式中英双语模型（由 `RIPCORD_SHERPA_DIR` 指向模型目录）
- 适配器接受 PCM 采样块，持续输出 `partial` / `final` 事件；无模型/无依赖时功能关闭、打字仍可用
- 事件 → Listener → 抢占策略

### 3.5 并发池与预算

- `RequestPool`：最大在途数 + 优先级（USER > OBSERVER > HEDGE）+ 可选每分钟启动上限
- 预算拒绝时返回 `BudgetExceeded`，由调用方降级（跳过 Observer 或 Hedge，不阻塞用户回合）

## 4. 错误处理

- 流重复/乱序/重启：复用 `StreamGuard`，分歧即停止本轮
- Hedge：输家取消/异常忽略；赢家中途失败直接上报（不在已执行命令后偷偷重放另一路）
- Provider 网络/5xx：未执行任何命令前可按 Freefall 既有 blip 策略重试；已执行后不重放
- 抢占：取消在途流与未开始命令，记录已执行动作；新一轮上下文写明被中断
- STT 不可用：提示一次并退回纯文字输入
- Go 限额/余额：上报错误，不自动切换非法渠道

## 5. 安全

- 沿用 Freefall：默认 dry-run、安全门、送/删/付/凭证需确认、Esc×2 停止
- Observer 只读；只有 Planner 胜出流能触发执行器
- Hedge 输家流永不执行；`StreamGuard` + 获胜锁双重保护
- 不新增 shell/文件权限；MIT 许可保留上游版权声明

## 6. 测试与验收

- 复用上游全部测试（离线执行）
- 新增单测：
  - Go provider：注册、配置默认值、请求头/负载、SSE 文本增量解析
  - Blackboard：修订号、快照不可变、latest-wins
  - Listener：各抢占/排队/合并规则
  - Hedge：快者胜、失败者忽略、输家不执行、取消生效、赢家中途错误直接上报
  - RequestPool：并发上限、优先级、预算拒绝
  - Sherpa STT 适配：fake recognizer 的 partial/final 事件
- 真实调用冒烟（需 `OPENCODE_API_KEY`）：Go 流式首 token 延迟与文本/图像输入

## 7. 里程碑

- M0：fork + 基线测试通过
- M1：OpenCode Go provider + 真实调用冒烟
- M2：黑板 / Listener / Observer 接口 + Hedge 包装 + 并发池 + 单测
- M3：sherpa-onnx 流式 STT 适配
- M4：README/文档/开源信息，推送

## 8. 开源与归属

- 仓库：`https://github.com/tr163/ripcord`（fork 自 `walidboulanouar/freefall`）
- 许可：MIT，保留上游 `LICENSE` 与版权声明，在 README 明确 fork 来源与增量
