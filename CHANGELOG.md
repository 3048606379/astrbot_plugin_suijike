# Changelog

## [1.5.0] - 2026-12-14

### 变更

- **移除调度模式选择**：统一使用随机刻调度，不再提供固定轮询选项；`interval_float_hours` 同步移除。

## [1.4.0] - 2026-12-14

### 变更

- **移除启用开关**：插件加载后即生效，不再需要 `enabled`。
- **时段改为按需配置**：默认全天（`time_mode=all_day`）；选择「自定义时间段」后才显示并生效 `time_start` / `time_end`。

## [1.3.0] - 2026-12-14

### 新增

- **随机刻调度（默认）**：每个会话独立指数等待，到期才处理；`scheduler_mode=interval` 可切回旧的固定轮询。
- **heat 加权**：按最近发言时间（半衰期可调）和未回复次数调整速率，刚聊过更容易接话，长期沉默/没回复自动降温。
- **脏检查**：用户没发新消息且记忆没变时，`stale_intent_cooldown_hours` 内不再重复询问导演，节省 token。
- **记忆插件解耦**：新增 `memory_plugin_id` / `memory_service_id`，默认仍为 LivingMemory 的 `memory-recall`，其他实现同一契约的记忆插件可直接替换。

### 变更

- 随机刻模式下 `interval_float_hours` 不再参与调度；`probability` 折入平均等待（默认 `2h / 15%` 仍约 13 小时一次）。
- 单会话场景无需额外配置，默认值即等价于“一个随机闹钟”。

## [1.2.0] - 2026-12-14

### 新增

- **LivingMemory 插件服务**：改由 AstrBot 4.30.4 的插件服务调用 LivingMemory 2.17.0 的 `memory-recall` 接口（`recent()`），不再通过 `star_map` 访问内部 `MemoryEngine`。
- **`memory_grant` 配置**：填写 LivingMemory 管理页签发的授权凭证；后台搭话使用「指定会话只读」授权，按当前会话 UMO 读取记忆。

### 变更

- 记忆条数按服务限制收敛到 1–20；授权无效、服务未就绪或 AstrBot 版本过低时自动降级为“无记忆”，不影响搭话。
- README 补充授权步骤，测试改用服务桩覆盖授权、限流、异常降级等场景（58 项）。

## [1.1.0] - 2026-12-10

### 新增

- **意图导演**：每次触发先让轻量模型整理最近对话、LivingMemory 最近记忆、时间、未回复消息和最近意图，输出 30 字以内的具体意图，再交给主会话模型生成消息。
- **LivingMemory 记忆参考**：通过 LivingMemory 的 `MemoryEngine.get_session_memories()` 读取当前会话最近 N 条记忆（默认 20），只供导演使用，不塞进主模型提示词。
- **SKIP**：导演判断没有自然话题时跳过本轮，不发送、不消耗每日额度。
- **防复读**：记录最近 6 次意图，相似度过高时重试一次，仍重复则跳过。
- **新配置**：`intent_provider_id`、`intent_memory_limit`、`intent_context_messages`、`intent_max_chars`、`intent_timeout_seconds`、`intent_allow_skip`、`intent_prompt`、`bot_name`。
- **WebUI 选择器**：`intent_provider_id` 使用 AstrBot 的对话模型选择器，`allowed_sessions` / `blocked_sessions` 使用会话（UMO）选择器，无需手抄 ID。

### 变更

- 移除固定动机池和加权抽签，搭话方向完全由上下文决定。
- 提示词模板新增 `{intent}`；旧变量 `{motive_instruction}` 保留为 `{intent}` 的别名。
- 插件更名为「随机刻主动回复」：包名 `astrbot_plugin_suijike`，插件 ID `Tenet/astrbot_plugin_suijike`，插件数据目录同步迁移。
- 代码拆分为 `main.py` + `core/{prompts,text,scheduler,intent,sender}.py`，入口只保留生命周期、事件缓存与配置/状态。
- 测试改为标准库 `unittest`，覆盖意图解析、截断、SKIP、相似度重试、记忆格式化、模板兼容、时段判断、会话名单、沉默/冷却/额度、配置优先级、状态持久化、生命周期与事件处理器（53 项）。

### 移除

- 移除插件注册的全部聊天指令（`/搭话` 及其别名）及 `state.json` 运行时覆盖机制。所有配置统一在 WebUI 修改；旧 `overrides` 字段会被忽略。

### 修复

- 未回复的主动消息、旧话题降权和敏感内容折叠逻辑继续保留，并与意图流程配合。

## [1.0.0] - 2026-11-22

### 新增

- 主动搭话调度器：允许时段、巡检间隔、触发概率、沉默门槛、冷却、未回复连发上限、每日上限、早/中/晚额度均衡。
- 合成事件走 AstrBot 完整消息管线；无缓存事件时直接调用 LLM 并分段发送。
- 会话白/黑名单、运行时聊天指令、`state.json` 状态持久化。
