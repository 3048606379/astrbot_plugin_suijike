# main.py
"""
astrbot_plugin_fuxi_active —— 芙熙专属「主动搭话」插件

让芙熙在允许时段内，按【固定间隔 + 概率】主动来找哥哥说话。独立实现，
不依赖任何好感度 / 身体状态插件。

设计要点
--------
1. 事件缓存：用 `event_message_type(ALL, priority=-1)` 钩子缓存每个会话最近一次
   真实事件（`_last_events`）与平台信息（`_platform_cache`）。框架本身无法凭空
   发起消息，必须攒一个「模板事件」才能在搭话时合成。
2. 调度器：`asyncio` 后台循环，每 `interval_hours ± interval_float_hours` 巡检一轮。
   在允许时段内，对每个已知会话判定：
       沉默时长 >= min_silence_minutes  且  概率命中  且  未达每日上限
   → 触发一次搭话。每个会话每轮最多触发一次。
3. 意图导演：触发后先用一个轻量模型（默认当前会话主模型，可配置成 Flash）
   读最近对话与 LivingMemory 最近 N 条记忆，给出 30 字以内的本次意图；
   失败或判断 SKIP 时本轮放弃，不再退回固定动机模板。
4. 发送：
   - 有缓存事件（aiocqhttp / 绝大多数情况）→ 合成一条 `AstrMessageEvent` 塞进框架
     事件队列，走【完整九阶段管线】：persona、分段、其它插件的 on_llm_request 全部生效。
   - 无缓存事件（如机器人重启后、哥哥还没发过消息）→ 直接调 `context.llm_generate`
     生成，再自行分段发送。
5. 配置：`_conf_schema.json` 提供默认值；聊天指令 `/搭话 ...` 写入运行时覆盖
   （存于插件数据目录的 state.json），二者都可调，无需重启。

作者：Tenet
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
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

PLUGIN_NAME = "astrbot_plugin_fuxi_active"

# 运行时状态文件的默认结构
_DEFAULT_STATE: Dict[str, Any] = {
    "last_user_ts": {},   # {session_id: epoch}  哥哥最后一次说话时间
    "last_talk_ts": {},   # {session_id: epoch}  上次主动搭话时间
    "daily_count": {},    # {session_id: {"date": "YYYY-MM-DD", "count": n, "periods": [早,中,晚]}}
    "last_intents": {},   # {session_id: ["续聊：...", ...]} 最近生成的主动意图
    "unanswered_count": {},  # {session_id: n} 哥哥未回复时连续主动搭话次数
    "overrides": {},      # {config_key: value}  聊天指令写入的运行时覆盖
}



class FuxiActiveChat(SchedulerMixin, IntentMixin, SenderMixin, TextMixin, Star):
    def __init__(self, context: Context, config: Optional[dict] = None):
        super().__init__(context)
        self.context = context
        self.framework_config: Dict[str, Any] = config or {}
        self._can_persist_config = hasattr(self.framework_config, "save_config")

        # ---- 数据目录与状态文件 ----
        self.data_dir = self._resolve_data_dir()
        self.state_file = self.data_dir / "state.json"
        self.state = self._load_state()

        # ---- 运行时缓存 ----
        self._last_events: Dict[str, AstrMessageEvent] = {}
        self._platform_cache: Dict[str, dict] = {}
        self._last_save = 0.0
        self._task: Optional[asyncio.Task] = None

        logger.info(
            f"[芙熙搭话] 插件加载 | 启用={self._cfg_bool('enabled', False)} "
            f"| 时段 {self._cfg_str('time_start', '09:00')}-{self._cfg_str('time_end', '23:30')} "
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
        logger.info("[芙熙搭话] 调度器已停止。")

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
            logger.warning(f"[芙熙搭话] 读取 state.json 失败，使用默认状态: {e}")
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
            logger.warning(f"[芙熙搭话] 写入 state.json 失败: {e}")

    def _cfg(self, key: str, default: Any = None) -> Any:
        """运行时覆盖 > 框架配置 > 代码默认。"""
        ov = self.state.get("overrides", {})
        if key in ov and ov[key] is not None:
            return ov[key]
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

    def _set_override(self, key: str, value: Any) -> None:
        """写入运行时配置。

        优先写回框架配置并落盘（这样 WebUI 与指令共用同一份配置，不会互相遮挡）；
        若当前环境不支持 `save_config()`，则退化为写入本地 state.json 的 overrides。
        """
        if self._can_persist_config:
            try:
                self.framework_config[key] = value
                self.framework_config.save_config()
                return
            except Exception as e:
                logger.warning(f"[芙熙搭话] 写回框架配置失败，改用本地覆盖: {e}")
        self.state.setdefault("overrides", {})[key] = value
        self._save_state(force=True)

    # ==================================================================
    # 事件缓存：为合成搭话事件提供模板
    # ==================================================================
    @filter.event_message_type(filter.EventMessageType.ALL, priority=-1)
    async def _on_message(self, event: AstrMessageEvent) -> None:
        try:
            # 跳过自己合成的搭话事件，避免覆盖真实事件 / 误记哥哥时间
            if event.get_extra("_fuxi_active_synthetic"):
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

            # 记录哥哥最后一次说话时间（仅真实消息）
            self.state.setdefault("last_user_ts", {})[session_id] = time.time()
            # 哥哥只要回了任意消息，未回复连发计数就清零
            self.state.setdefault("unanswered_count", {})[session_id] = 0
            self._save_state()
        except Exception as e:
            logger.debug(f"[芙熙搭话] 缓存消息事件失败: {e}")

    @filter.on_llm_request()
    async def _tune_active_chat_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """搭话合成事件：清空工具表（可用配置项 disable_tools 关闭）。

        搭话只需要芙熙说一句话，不需要任何函数工具。而本机注册了几十个工具
        （irmia_devkit + 内置 + TTS 等，实测 76 个），其 schema 每次请求都随
        tools 字段发一遍，白占几万 token、拖慢首字、还会让模型跑偏去调
        astrbot_execute_shell。这里直接置空，工具量表从请求里消失。
        """
        if not event.get_extra("_fuxi_active_synthetic"):
            return
        if not self._cfg_bool("disable_tools", True):
            return
        try:
            req.func_tool = None
        except Exception as e:
            logger.debug(f"[芙熙搭话] 清空工具表失败: {e}")

    # ==================================================================
    # 聊天指令
    # ==================================================================
    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            cfg = self.context.get_config() or {}
            admins = [str(a) for a in (cfg.get("admins_id", []) or [])]
            if str(event.get_sender_id()) in admins:
                return True
        except Exception:
            pass
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    @filter.command("搭话", alias={"主动搭话", "芙熙搭话"})
    async def cmd_talk(self, event: AstrMessageEvent, action: str = "", arg1: str = "", arg2: str = ""):
        """主动搭话指令：/搭话 [状态|开|关|现在|意图 预览|概率 N|间隔 H|时段 HH:MM HH:MM|沉默 N|上限 N]"""
        if not self._is_admin(event):
            yield event.plain_result("这个指令只给哥哥用哦～")
            return

        action = (action or "").strip()

        if action in ("", "帮助", "help", "状态", "status"):
            yield event.plain_result(self._status_text(event.unified_msg_origin))
            return

        if action in ("开", "开启", "on", "启用"):
            self._set_override("enabled", True)
            yield event.plain_result("好，芙熙会主动来找你了。")
            return

        if action in ("关", "关闭", "off", "停用"):
            self._set_override("enabled", False)
            yield event.plain_result("嗯，那芙熙先不主动打扰你了。")
            return

        if action in ("现在", "now", "立即"):
            # 先用当前命令事件刷新缓存：即便插件刚重载、缓存为空，也能走合成事件管线
            sid = event.unified_msg_origin
            self._last_events[sid] = event
            plat = sid.split(":")[0] if ":" in sid else sid
            if hasattr(event, "platform_meta"):
                self._platform_cache.setdefault(plat, {
                    "platform_meta": getattr(event, "platform_meta", None),
                    "self_id": getattr(getattr(event, "message_obj", None), "self_id", "") or "",
                })
            ok = await self._do_talk(sid, template_event=event)
            if ok:
                yield event.plain_result("（好啦，已经找过你了）")
            else:
                yield event.plain_result("这次没发出去，看看日志吧。")
            return

        if action in ("意图", "intent"):
            sub = (arg1 or "").strip()
            if sub in ("预览", "preview", "试试"):
                _, intent = await self._build_prompt(event.unified_msg_origin)
                if intent:
                    yield event.plain_result(f"【意图预览】{intent}")
                else:
                    yield event.plain_result("这次没生成出意图（可能是 SKIP 或模型不可用），看日志吧。")
                return
            yield event.plain_result(
                "【意图导演】\n"
                f"模型：{self._cfg_str('intent_provider_id', '') or '当前会话主模型'}\n"
                f"记忆条数：{self._cfg_int('intent_memory_limit', 20)}\n"
                f"最大字数：{self._cfg_int('intent_max_chars', 30)}\n"
                f"允许跳过：{'是' if self._cfg_bool('intent_allow_skip', True) else '否'}\n"
                f"最近意图：{self._last_intents_text(event.unified_msg_origin)}\n"
                "用法：/搭话 意图 预览"
            )
            return

        if action in ("概率", "probability"):
            try:
                n = int(arg1)
            except (TypeError, ValueError):
                yield event.plain_result("用法：/搭话 概率 15（0-100）")
                return
            n = max(0, min(100, n))
            self._set_override("probability", n)
            yield event.plain_result(f"每轮触发概率调成 {n}% 了。")
            return

        if action in ("间隔", "interval"):
            try:
                h = float(arg1)
            except (TypeError, ValueError):
                yield event.plain_result("用法：/搭话 间隔 2（小时，可用小数）")
                return
            h = max(0.1, h)
            self._set_override("interval_hours", h)
            yield event.plain_result(f"巡检间隔调成 {h} 小时了（下次巡检生效）。")
            return

        if action == "时段":
            if not self._valid_hm(arg1) or not self._valid_hm(arg2):
                yield event.plain_result("用法：/搭话 时段 09:00 23:30")
                return
            self._set_override("time_start", arg1)
            self._set_override("time_end", arg2)
            yield event.plain_result(f"允许搭话时段调成 {arg1}–{arg2} 了。")
            return

        if action in ("沉默", "silence"):
            try:
                m = int(arg1)
            except (TypeError, ValueError):
                yield event.plain_result("用法：/搭话 沉默 30（分钟，0=不限制）")
                return
            self._set_override("min_silence_minutes", max(0, m))
            yield event.plain_result(f"最少沉默时长调成 {max(0, m)} 分钟了。")
            return

        if action in ("上限", "cap"):
            try:
                m = int(arg1)
            except (TypeError, ValueError):
                yield event.plain_result("用法：/搭话 上限 3（0=不限制）")
                return
            self._set_override("max_per_day", max(0, m))
            yield event.plain_result(f"每日上限调成 {max(0, m)} 次了。")
            return

        if action in ("冷却", "最小间隔", "gap"):
            try:
                m = int(arg1)
            except (TypeError, ValueError):
                yield event.plain_result("用法：/搭话 冷却 120（分钟，0=不限制）")
                return
            m = max(0, m)
            self._set_override("min_talk_interval_minutes", m)
            yield event.plain_result(f"两次主动搭话的最小间隔调成 {m} 分钟了。")
            return

        if action in ("连发", "未回复", "unanswered"):
            try:
                m = int(arg1)
            except (TypeError, ValueError):
                yield event.plain_result("用法：/搭话 连发 2（0=不限制）")
                return
            m = max(0, m)
            self._set_override("max_unanswered", m)
            yield event.plain_result(f"哥哥未回复时的连续搭话上限调成 {m} 次了。")
            return

        if action in ("均衡", "时段均衡", "balance"):
            v = (arg1 or "").strip().lower()
            if v in ("开", "开启", "on", "启用", "1", "true"):
                self._set_override("period_balance", True)
                yield event.plain_result("早/中/晚时段额度均衡已开启。")
                return
            if v in ("关", "关闭", "off", "停用", "0", "false"):
                self._set_override("period_balance", False)
                yield event.plain_result("早/中/晚时段额度均衡已关闭。")
                return
            yield event.plain_result("用法：/搭话 均衡 开|关")
            return

        yield event.plain_result("没听懂的指令，发 /搭话 看帮助～")

    @staticmethod
    def _valid_hm(s: str) -> bool:
        try:
            h, m = map(int, str(s).split(":"))
            return 0 <= h <= 23 and 0 <= m <= 59
        except (ValueError, AttributeError):
            return False

    def _status_text(self, session_id: str) -> str:
        en = "开" if self._cfg_bool("enabled", False) else "关"
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        entry = self.state.get("daily_count", {}).get(session_id, {})
        used = entry.get("count", 0) if entry.get("date") == today else 0
        periods = (
            self._normalize_periods(entry)
            if entry.get("date") == today
            else [0, 0, 0]
        )
        period_idx = self._period_index(now)
        last_talk = self.state.get("last_talk_ts", {}).get(session_id)
        last_talk_str = (
            datetime.fromtimestamp(last_talk).strftime("%m-%d %H:%M")
            if last_talk
            else "还没搭过"
        )
        gap = self._cfg_int("min_talk_interval_minutes", 120)
        gap_str = f"{gap} 分钟" if gap > 0 else "不限"
        max_unanswered = self._cfg_int("max_unanswered", 2)
        unanswered = int(self.state.get("unanswered_count", {}).get(session_id, 0))
        unanswered_str = (
            f"{unanswered}/{max_unanswered}" if max_unanswered > 0 else f"{unanswered}/不限"
        )
        last_intents = self._last_intents_text(session_id)
        intent_model = self._cfg_str("intent_provider_id", "") or "当前会话主模型"
        return (
            "【芙熙搭话 · 状态】\n"
            f"开关：{en}\n"
            f"允许时段：{self._cfg_str('time_start', '09:00')} – {self._cfg_str('time_end', '23:30')}\n"
            f"巡检间隔：{self._cfg_float('interval_hours', 2.0)}h ± {self._cfg_float('interval_float_hours', 0.5)}h\n"
            f"触发概率：{self._cfg_int('probability', 15)}%\n"
            f"最少沉默：{self._cfg_int('min_silence_minutes', 30)} 分钟\n"
            f"最小搭话间隔：{gap_str}\n"
            f"未回复连发：{unanswered_str}\n"
            f"每日上限：{self._cfg_int('max_per_day', 3)}（今日已用 {used}）\n"
            f"时段均衡：{'开' if self._cfg_bool('period_balance', True) else '关'}"
            f"（早 {periods[0]} / 中 {periods[1]} / 晚 {periods[2]}，当前{self._period_name(period_idx)}段）\n"
            f"意图模型：{intent_model}（记忆 {self._cfg_int('intent_memory_limit', 20)} 条 / "
            f"上限 {self._cfg_int('intent_max_chars', 30)} 字 / "
            f"跳过 {'允许' if self._cfg_bool('intent_allow_skip', True) else '禁止'}）\n"
            f"最近意图：{last_intents}\n"
            f"敏感内容折叠：{'开' if self._cfg_bool('nsfw_filter', True) else '关'}\n"
            f"搭话禁用工具：{'开' if self._cfg_bool('disable_tools', True) else '关'}\n"
            f"上次搭话：{last_talk_str}\n"
            "指令：/搭话 开|关|现在|意图 预览|概率 N|间隔 H|时段 HH:MM HH:MM|沉默 N|上限 N"
            "|冷却 N|连发 N|均衡 开|关"
        )
