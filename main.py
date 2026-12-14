# main.py
"""
astrbot_plugin_suijike —— 随机刻主动回复插件

让机器人在允许时段内，按【固定间隔 + 概率】主动来找用户说话。独立实现，
不依赖任何好感度 / 身体状态插件。

设计要点
--------
1. 事件缓存：用 `event_message_type(ALL, priority=-1)` 钩子缓存每个会话最近一次
   真实事件（`_last_events`）与平台信息（`_platform_cache`）。框架本身无法凭空
   发起消息，必须攒一个「模板事件」才能在搭话时合成。
2. 调度器：默认「随机刻」（Poisson）模式，每个会话独立等待、到期才处理，
   heat 按最近活跃度与未回复次数加权；可切回旧的固定轮询模式。
3. 意图导演：触发后先用一个轻量模型（默认当前会话主模型，可配置成 Flash）
   读最近对话与 LivingMemory 最近 N 条记忆（走 AstrBot 插件服务，需要授权凭证），
   给出 30 字以内的本次意图；失败或判断 SKIP 时本轮放弃，不再退回固定动机模板。
4. 发送：
   - 有缓存事件（aiocqhttp / 绝大多数情况）→ 合成一条 `AstrMessageEvent` 塞进框架
     事件队列，走【完整九阶段管线】：persona、分段、其它插件的 on_llm_request 全部生效。
   - 无缓存事件（如机器人重启后、用户还没发过消息）→ 直接调 `context.llm_generate`
     生成，再自行分段发送。
5. 配置：全部通过 `_conf_schema.json` 在 WebUI 调整；插件不注册聊天指令，
   `state.json` 只保存运行状态（时间戳、计数、最近意图）。

作者：Tenet
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

from .core.intent import IntentMixin
from .core.scheduler import SchedulerMixin
from .core.sender import SenderMixin
from .core.text import TextMixin

PLUGIN_NAME = "astrbot_plugin_suijike"

# 运行时状态文件的默认结构
_DEFAULT_STATE: Dict[str, Any] = {
    "last_user_ts": {},   # {session_id: epoch}  用户最后一次说话时间
    "last_talk_ts": {},   # {session_id: epoch}  上次主动搭话时间
    "daily_count": {},    # {session_id: {"date": "YYYY-MM-DD", "count": n, "periods": [早,中,晚]}}
    "last_intents": {},   # {session_id: ["续聊：...", ...]} 最近生成的主动意图
    "intent_seen": {},    # {session_id: {"user_ts": ..., "at": ...}} 脏检查：导演上次看到的状态
    "unanswered_count": {},  # {session_id: n} 用户未回复时连续主动搭话次数
}



class SuijikeActiveReply(SchedulerMixin, IntentMixin, SenderMixin, TextMixin, Star):
    def __init__(self, context: Context, config: Optional[dict] = None):
        super().__init__(context)
        self.context = context
        self.framework_config: Dict[str, Any] = config or {}

        # ---- 数据目录与状态文件 ----
        self.data_dir = self._resolve_data_dir()
        self.state_file = self.data_dir / "state.json"
        self.state = self._load_state()

        # ---- 运行时缓存 ----
        self._last_events: Dict[str, AstrMessageEvent] = {}
        self._platform_cache: Dict[str, dict] = {}
        self._last_save = 0.0
        self._task: Optional[asyncio.Task] = None
        self._next_tick: Dict[str, float] = {}  # 每会话下一次随机刻时间（内存，重启重抽）

        logger.info(
            f"[随机刻] 插件加载 | 时段={self._cfg_str('time_mode', 'all_day')} "
            f"({self._cfg_str('time_start', '00:00')}-{self._cfg_str('time_end', '23:59')}) "
            f"| 模式 {self._cfg_str('scheduler_mode', 'poisson')} "
            f"| 间隔 {self._cfg_float('interval_hours', 2.0)}h±{self._cfg_float('interval_float_hours', 0.5)}h "
            f"| 概率 {self._cfg_int('probability', 15)}% "
            f"| 冷却 {self._cfg_int('min_talk_interval_minutes', 120)}min "
            f"| 连发上限 {self._cfg_int('max_unanswered', 2)} "
            f"| 时段均衡={'开' if self._cfg_bool('period_balance', True) else '关'}"
        )

        # ---- 启动调度器 ----
        self._task = asyncio.create_task(self._scheduler())

    # ==================================================================
    # 生命周期
    # ==================================================================
    async def terminate(self):
        """插件卸载 / 停用时取消调度器并落盘。"""
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._save_state(force=True)
        logger.info("[随机刻] 调度器已停止。")

    # ==================================================================
    # 路径 / 配置 / 状态
    # ==================================================================
    def _resolve_data_dir(self) -> Path:
        try:
            from astrbot.api.star import StarTools  # type: ignore

            return Path(StarTools.get_data_dir())
        except Exception:
            try:
                cfg = self.context.get_config() or {}
                base = cfg.get("data", "./data")
                return Path(base) / "plugin_data" / PLUGIN_NAME
            except Exception:
                return Path(__file__).parent / "data"

    def _load_state(self) -> Dict[str, Any]:
        state = json.loads(json.dumps(_DEFAULT_STATE))  # 深拷贝默认结构
        try:
            if self.state_file.exists():
                raw = json.loads(self.state_file.read_text("utf-8"))
                if isinstance(raw, dict):
                    for key, default in _DEFAULT_STATE.items():
                        val = raw.get(key)
                        state[key] = val if isinstance(val, type(default)) else default
        except Exception as e:
            logger.warning(f"[随机刻] 读取 state.json 失败，使用默认状态: {e}")
        return state

    def _save_state(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_save < 3:
            return  # 简单节流，避免每条消息都写盘
        self._last_save = now
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2), "utf-8"
            )
        except Exception as e:
            logger.warning(f"[随机刻] 写入 state.json 失败: {e}")

    def _cfg(self, key: str, default: Any = None) -> Any:
        """框架配置 > 代码默认（插件已不再写入运行时覆盖）。"""
        if key in self.framework_config and self.framework_config[key] is not None:
            return self.framework_config[key]
        return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        val = self._cfg(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on", "是", "开")
        return bool(val)

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(float(self._cfg(key, default)))
        except (TypeError, ValueError):
            return default

    def _cfg_float(self, key: str, default: float) -> float:
        try:
            return float(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_str(self, key: str, default: str) -> str:
        val = self._cfg(key, default)
        return str(val) if val is not None else default

    # ==================================================================
    # 事件缓存：为合成搭话事件提供模板
    # ==================================================================
    @filter.event_message_type(filter.EventMessageType.ALL, priority=-1)
    async def _on_message(self, event: AstrMessageEvent) -> None:
        try:
            # 跳过自己合成的搭话事件，避免覆盖真实事件 / 误记用户时间
            if event.get_extra("_suijike_active_synthetic"):
                return

            session_id = event.unified_msg_origin
            if not session_id:
                return

            self._last_events[session_id] = event
            platform = session_id.split(":")[0] if ":" in session_id else session_id
            if platform not in self._platform_cache and hasattr(event, "platform_meta"):
                self._platform_cache[platform] = {
                    "platform_meta": getattr(event, "platform_meta", None),
                    "self_id": getattr(getattr(event, "message_obj", None), "self_id", "") or "",
                }

            # 记录用户最后一次说话时间（仅真实消息）
            self.state.setdefault("last_user_ts", {})[session_id] = time.time()
            # 新消息到达：让随机刻重新抽样，heat 立刻反映“刚聊过”
            self._next_tick.pop(session_id, None)
            # 用户只要回了任意消息，未回复连发计数就清零
            self.state.setdefault("unanswered_count", {})[session_id] = 0
            self._save_state()
        except Exception as e:
            logger.debug(f"[随机刻] 缓存消息事件失败: {e}")

    @filter.on_llm_request()
    async def _tune_active_chat_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """搭话合成事件：清空工具表（可用配置项 disable_tools 关闭）。

        搭话只需要机器人说一句话，不需要任何函数工具。而本机注册了几十个工具
        （irmia_devkit + 内置 + TTS 等，实测 76 个），其 schema 每次请求都随
        tools 字段发一遍，白占几万 token、拖慢首字、还会让模型跑偏去调
        astrbot_execute_shell。这里直接置空，工具量表从请求里消失。
        """
        if not event.get_extra("_suijike_active_synthetic"):
            return
        if not self._cfg_bool("disable_tools", True):
            return
        try:
            req.func_tool = None
        except Exception as e:
            logger.debug(f"[随机刻] 清空工具表失败: {e}")

