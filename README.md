# 随机刻主动回复（astrbot_plugin_suijike）

意图驱动的主动搭话插件：在允许时段内按「间隔 + 概率」巡检，命中后先由一个轻量模型担任**意图导演**，整理最近对话、长期记忆、时间和未回复消息，给出一个 30 字以内的意图；再把意图交给主会话模型，走 AstrBot 的完整消息管线生成并发送。

插件不绑定具体人格，默认称呼为「助手」和「用户」，但 `bot_name`、`user_name`、`llm_prompt`、`intent_prompt` 都可以改，用于其他人格。

---

## 一、特性

- **意图驱动**：不再从固定动机池里抽签，每次由导演模型结合上下文给出具体方向。
- **可参考 LivingMemory**：默认接入 [LivingMemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory) `>=2.17.0`（也可换成其他提供 `memory-recall` 契约的记忆插件），通过插件服务读取当前会话最近 N 条记忆作为导演材料（需要配置 `memory_grant` 授权凭证）；没有也能正常工作。
- **完整管线**：在 `aiocqhttp` 下通过合成事件走 AstrBot 的完整流程，人格、记忆召回、分段回复、其他插件的 `on_llm_request` 都会生效。
- **防打扰**：允许时段、沉默门槛、两次搭话冷却、未回复连发上限、每日上限、早/中/晚额度均衡。
- **防复读**：记录最近意图，相似度过高会重试或跳过；提示词里也会带上未回复的主动消息。
- **可观测**：日志会记录本次意图、记忆条数、耗时与发送结果；`state.json` 保存最近意图。
- **数据持久化**：计数、冷却、最近意图等写入插件数据目录的 `state.json`，不写插件自身目录。

---

## 二、它是怎么工作的

默认是 **随机刻（Poisson）** 模式：每个会话有一个独立的随机等待时间，到期才处理；也可以切回旧的固定轮询。

```
后台调度器（asyncio）
  │  随机刻：睡到最近一个会话到期（最长 30 分钟检查一次时段/配置）
  │  固定轮询：每 (interval_hours ± interval_float_hours) 小时巡检一轮
  ▼
允许时段内？ ──否──▶ 睡到下一个时段开始
  │是
  ▼
遍历「已知会话」（用户发过消息的会话）
  │  ① 会话未被黑名单命中 / 命中白名单
  │  ② 沉默时长 ≥ min_silence_minutes
  │  ③ 距上次搭话 ≥ min_talk_interval_minutes
  │  ④ 未达未回复连发上限 / 每日上限 / 时段额度
  │  ⑤ 随机刻模式：到期即可；固定轮询：概率命中（probability%）
  │  ⑥ 脏检查：上下文没变就不重复询问导演
  ▼
组装导演材料：最近对话 + 记忆插件最近 N 条记忆 + 时间 + 未回复消息 + 最近意图
  ▼
意图导演（intent_provider_id，留空则用当前会话主模型）→ ≤30 字意图，或 SKIP
  │  SKIP / 失败 ──▶ 本轮放弃（不回退固定模板）
  ▼
生成搭话提示词 → 发送
  ├─ 有缓存事件（aiocqhttp 等）→ 合成事件进完整管线：
  │    persona、记忆召回、分段、其它插件钩子全部生效
  └─ 无缓存事件（如刚重启、用户还没说话）→ 直接调 LLM 生成 + 自行分段发送
```

- 每个会话每轮最多触发一次。
- 搭话内容由意图导演 + 人格 + 最近上下文共同决定。
- 意图失败或跳过时不发消息，也不消耗每日额度。
- **只有一个会话时**：不需要理解每会话调度——它就是“一个随机闹钟”。保持默认即可，只需要按需选择时段（默认全天）和记忆授权（可选）。
- **随机刻的速率**：平均等待 ≈ `interval_hours ÷ probability ÷ heat`。默认 `2h / 15%` 仍约 13 小时一次，和旧逻辑的期望一致；`heat` 在 0.25–3.0 之间，由最近发言时间和未回复次数决定。

---

## 三、配置

管理面板 → 插件管理 → 本插件详情 → 配置。

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `time_mode` | `all_day` | 搭话时段：`all_day` 全天（默认）或 `custom` 自定义。 |
| `time_start` / `time_end` | `00:00` / `23:59` | 仅 `time_mode=custom` 时显示并生效。服务器本地时间，开始必须早于结束，不支持跨天。 |
| `interval_hours` | `2.0` | 速率基准。随机刻模式下平均等待 ≈ `interval_hours ÷ probability ÷ heat`；固定轮询模式下是巡检间隔。 |
| `interval_float_hours` | `0.5` | 仅固定轮询模式：巡检间隔的浮动幅度。0 = 固定间隔。 |
| `probability` | `15` | 随机刻模式下折入平均等待；固定轮询模式下是每轮每会话的触发概率（%）。 |
| `scheduler_mode` | `poisson` | `poisson` = 每会话独立随机刻（推荐）；`interval` = 旧的固定轮询，用于回滚对比。 |
| `heat_enabled` | 开 | 随机刻模式下按最近活跃度和未回复次数加权：刚聊过更快，长期沉默/没回复更慢。 |
| `heat_half_life_hours` | `6.0` | 距上次发言每过这么久，heat 权重减半。 |
| `stale_intent_cooldown_hours` | `6` | 用户没发新消息时，最多隔这么久再询问一次导演。0 = 关闭脏检查。 |
| `min_silence_minutes` | `30` | 用户刚说过话时，至少沉默这么久才打扰。0 = 不限。 |
| `min_talk_interval_minutes` | `120` | 两次主动搭话之间的最小冷却。0 = 不限。 |
| `max_unanswered` | `2` | 用户一直没回时，最多连续搭话几次。0 = 不限。 |
| `period_balance` | 开 | 把每日额度均摊到早/中/晚三段，前面没用完的额度顺延。 |
| `nsfw_filter` | 开 | 折叠/遮蔽注入提示词历史里的敏感内容。 |
| `max_per_day` | `3` | 每个会话每日上限。0 = 不限。 |
| `max_sessions_per_round` | `1` | 每轮最多对几个会话搭话。一对一保持 1。 |
| `allowed_sessions` | 空 | 搭话白名单；支持完整 UMO、纯尾缀（如 QQ 号）、平台前缀。 |
| `blocked_sessions` | 空 | 搭话黑名单；优先于白名单。 |
| `disable_tools` | 开 | 搭话请求时清空函数工具表，省 token、防止模型跑偏。 |
| `intent_provider_id` | 空 | 意图导演使用的模型。留空 = 当前会话主模型；可填 provider id 或模型名（如 `deepseek/deepseek-flash`），插件会读取 AstrBot 的模型列表来匹配。 |
| `memory_grant` | 空 | 记忆插件授权凭证。LivingMemory 在「诊断 → 插件联动与 API」创建授权后填入；留空 = 不读取记忆。 |
| `memory_plugin_id` | `lxfight/astrbot_plugin_livingmemory` | 记忆插件 ID。换其他记忆插件时填对方的 `author/name`。 |
| `memory_service_id` | `memory-recall` | 记忆服务 ID。对方需提供同名服务契约。 |
| `intent_memory_limit` | `20` | 导演参考的 LivingMemory 最近记忆条数（服务上限 20）。0 = 不读记忆。 |
| `intent_context_messages` | `12` | 导演参考的最近对话条数（旧话题超过 3 小时自动减半）。 |
| `intent_max_chars` | `30` | 意图最大字数，超出截到最近标点。 |
| `intent_timeout_seconds` | `25` | 意图生成超时；超时/失败本轮放弃。 |
| `intent_allow_skip` | 开 | 允许导演在“没什么可说”时输出 `SKIP`。 |
| `intent_prompt` | 内置 | 导演提示词，可用 `{max_chars}`；材料由插件自动附加。 |
| `user_name` | `用户` | 提示词里 `{user_name}` 的替换值。 |
| `bot_name` | `助手` | 提示词里 `{bot_name}` 的替换值；换人格时改这里。 |
| `llm_prompt` | 内置 | 搭话提示词模板，可用变量见下。 |

### 记忆（可选）

插件默认接入 LivingMemory，也可以通过配置换成其他记忆插件；完全不接记忆也能正常搭话。

- 记忆只用于「意图导演」，不会塞进主模型提示词。
- 通过 AstrBot 4.30.4 的插件服务调用，不直接读取记忆插件的数据库。
- 未授权、服务未就绪或版本不支持时自动降级，不影响搭话。

#### 绑定 LivingMemory（默认）

1. 确保 LivingMemory 已安装并启用（`>=2.17.0`），AstrBot 为 `>=4.30.4`。
2. 打开 LivingMemory 管理页 →「诊断 → 插件联动与 API」，为本插件创建授权。
3. 选择「插件 · 指定会话只读」，填写要搭话的**完整会话 UMO**（如 `aiocqhttp:FriendMessage:123456789`）和**实际人格 ID**。
4. 把仅显示一次的凭证填入本插件的 `memory_grant` 配置。

授权无效、过期或会话/人格不匹配时，插件只记录警告并跳过记忆，不影响搭话本身。

#### 使用其他记忆插件

只要对方提供同样的 `memory-recall` 服务契约：

```python
async def recent(*, grant: str, origin: str | None = None, limit: int = 10) -> list[dict]
```

把 `memory_plugin_id` / `memory_service_id` 改成对方的插件 ID 和服务 ID 即可；如果对方不需要授权凭证，`memory_grant` 按对方文档填写或留空。

### 提示词模板变量

`{current_time}` `{weekday}` `{time_of_day}` `{last_interaction_ago}` `{user_name}` `{bot_name}` `{recent_dialog}` `{intent}`

旧变量 `{motive_instruction}` 仍可用，等同于 `{intent}`。

---

## 四、隐私与数据

- 触发搭话时，**最近对话**和最多 `intent_memory_limit` 条 **记忆插件返回的记忆**会发送给 `intent_provider_id` 指定的模型；留空时就是当前会话的主模型。介意的话把 `intent_memory_limit` 设为 0，或换成本地模型。
- 最终消息仍走 AstrBot 正常的会话管线，受你现有的模型与隐私配置约束。
- 运行时数据保存在 AstrBot 数据目录的 `plugin_data/astrbot_plugin_suijike/state.json`（最后说话时间、上次搭话、每日计数、最近意图）。删除该文件即可重置状态。

---

## 五、已知边界

- **平台**：依赖平台适配器的主动消息能力。`weixin_official_account` 不支持，会被跳过；只有 `aiocqhttp`（或适配器未知）会走合成事件的完整管线，其他平台走直接发送兜底。
- **重启后**：事件缓存是内存数据，重启后清空；用户再发一条消息即恢复。随机刻的等待时间也会重新抽样（指数分布无记忆性，期望不变）。
- **时段不支持跨天**：`time_start` 必须早于 `time_end`。
- **意图失败即放弃**：导演超时、不可用或输出为空时，本轮不发消息，也不会退回固定模板。
- **记忆插件不可用时**：未安装、服务未就绪或授权无效时，导演只依据对话和时间生成意图，不报错。
- **记忆授权按会话绑定**：后台搭话使用「插件 · 指定会话只读」授权，凭证只对创建时填写的 UMO 和人格有效；换会话或换人格要重新授权。
- **内部 API 依赖**：合成事件使用了 AstrBot 的部分内部结构，锁定 `astrbot_version` 上限；升级 AstrBot 后建议先观察一轮日志。
- **一对一会话**：插件面向私聊人格，`max_sessions_per_round` 保持 1 即可。

---

## 六、开发与测试

```bash
python -m unittest discover -s tests -v
```

测试覆盖意图解析、超长截断、SKIP、相似度重试、记忆格式化、模板兼容、时段判断、会话名单、沉默/冷却/额度、配置优先级、状态持久化、生命周期与事件处理器。没有完整 AstrBot 环境时，测试会安装一个最小的 `astrbot` 桩。

### 项目结构

```
astrbot_plugin_suijike/
├── metadata.yaml        # 插件清单
├── main.py              # Star 入口：生命周期、事件缓存、配置/状态
├── core/
│   ├── prompts.py       # 提示词、主动消息标记、敏感内容常量
│   ├── text.py          # 时间/文本清洗/分段工具
│   ├── scheduler.py     # 调度与门控（时段、沉默、冷却、额度、概率）
│   ├── intent.py        # 意图导演：材料、模型选择、生成、解析、防复读
│   └── sender.py        # 合成事件、直接发送、分段、写入历史
├── _conf_schema.json    # WebUI 配置 schema
├── CHANGELOG.md
├── README.md
└── tests/
    ├── _support.py
    ├── test_intent.py
    ├── test_scheduler.py
    └── test_config.py
```

---

## 七、License

[AGPL-3.0](LICENSE)
