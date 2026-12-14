from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from typing import Any, List, Optional, Tuple

from astrbot.api import logger

from .prompts import _DEFAULT_INTENT_PROMPT, _DEFAULT_TALK_PROMPT

# 记忆插件通过 AstrBot 4.30.4 的插件服务暴露只读记忆。
# 默认接入 LivingMemory 2.17.0+；其他记忆插件只要实现同名契约也可以替换。
_DEFAULT_MEMORY_PLUGIN_ID = "lxfight/astrbot_plugin_livingmemory"
_DEFAULT_MEMORY_SERVICE_ID = "memory-recall"


class IntentMixin:
    """意图导演：上下文材料、模型选择、生成、解析与搭话提示词。"""

    async def _get_recent_dialog(
        self, session_id: str, max_messages: int = 8
    ) -> Tuple[str, int, str]:
        """读取最近真实对话，并单独提取用户未回复的主动搭话。

        返回 (格式化对话文本, 实际消息条数, 未回复的主动搭话文本)。
        失败时返回 ("", 0, "")，不影响搭话。
        """
        try:
            conv_mgr = self.context.conversation_manager
            cid = await conv_mgr.get_curr_conversation_id(session_id)
            if not cid:
                logger.warning(f"[随机刻] 读取上下文失败：{session_id} 当前没有 conversation_id")
                return "", 0, ""
            conversation = await conv_mgr.get_conversation(session_id, cid)
            raw_history = getattr(conversation, "history", None) if conversation else None
            if not raw_history:
                logger.warning(f"[随机刻] 读取上下文为空：{session_id} conv={cid}")
                return "", 0, ""
            history = json.loads(raw_history)
            if not isinstance(history, list):
                return "", 0, ""
            try:
                from astrbot.core.agent.message import (  # type: ignore
                    is_checkpoint_message,
                )

                history = [m for m in history if not is_checkpoint_message(m)]
            except Exception:
                history = [
                    m
                    for m in history
                    if not (isinstance(m, dict) and m.get("role") == "_checkpoint")
                ]

            age_hours: Optional[float] = None
            last_user_ts = self.state.get("last_user_ts", {}).get(session_id)
            if last_user_ts:
                age_hours = max(0.0, (time.time() - float(last_user_ts)) / 3600.0)

            picked: List[Tuple[str, str]] = []
            proactive_after_user: List[Tuple[int, str]] = []
            last_real_user_pos = -1
            pending_proactive = False

            for pos, m in enumerate(history):
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                if role not in ("user", "assistant"):
                    continue
                raw_text = self._content_to_text(m.get("content"))
                is_proactive = role == "user" and self._is_proactive_text(raw_text)
                text = self._clean_dialog_text(raw_text, age_hours=age_hours)

                # 插件注入的“搭话指令”伪用户消息：不进入普通对话，
                # 但它后面紧跟着的 assistant 回复要单独收集起来防复读。
                if is_proactive:
                    pending_proactive = True
                    continue
                if not text:
                    continue
                if role == "user":
                    pending_proactive = False
                    last_real_user_pos = pos
                    picked.append(("user", text))
                    continue
                if pending_proactive:
                    pending_proactive = False
                    proactive_after_user.append((pos, text))
                    continue
                picked.append(("assistant", text))

            # 只保留“最后一次用户说话之后”的主动搭话，之前已经回复过的不再提示。
            unanswered = [
                text for pos, text in proactive_after_user if pos > last_real_user_pos
            ]
            unanswered_text = "；".join(unanswered[-2:]) if unanswered else ""
            if len(unanswered_text) > 200:
                unanswered_text = unanswered_text[:200] + "…"

            picked = picked[-max(2, max_messages):]
            if not picked:
                logger.warning(
                    f"[随机刻] 读取上下文后无可用消息：{session_id} conv={cid} "
                    f"total={len(history)} unanswered={bool(unanswered_text)}"
                )
                return "", 0, unanswered_text
            user_name = self._cfg_str("user_name", "用户")
            bot_name = self._cfg_str("bot_name", "助手")
            lines = [f"{user_name if r == 'user' else bot_name}：{t}" for r, t in picked]
            logger.info(
                f"[随机刻] 读取上下文成功 | umo={session_id} | conv={cid} "
                f"| history={len(history)} | 使用最近 {len(picked)} 条 "
                f"| 未回复搭话={len(unanswered)} 条"
            )
            return "\n".join(lines), len(picked), unanswered_text
        except Exception as e:
            logger.warning(f"[随机刻] 读取最近对话失败（{session_id}）: {e}")
            return "", 0, ""

    @staticmethod
    def _provider_id(prov: Any) -> str:
        cfg = getattr(prov, "provider_config", None)
        return str(cfg.get("id") or "") if isinstance(cfg, dict) else ""

    @staticmethod
    def _provider_model_names(prov: Any) -> List[str]:
        """读取 provider 里已配置的模型名（不发起网络请求）。"""
        names: List[str] = []
        try:
            model = prov.get_model()
            if model:
                names.append(str(model))
        except Exception:
            pass
        cfg = getattr(prov, "provider_config", None)
        if isinstance(cfg, dict):
            for key in ("model", "models", "model_list"):
                val = cfg.get(key)
                if isinstance(val, str) and val:
                    names.append(val)
                elif isinstance(val, list):
                    names.extend(str(x) for x in val if x)
        return list(dict.fromkeys(names))

    async def _resolve_intent_provider_id(self, session_id: str) -> str:
        """意图模型：配置指定 > 当前会话主模型。

        配置值可以是 provider id，也可以是模型名片段；匹配时会读取
        AstrBot 已注册 provider 的模型列表。
        """
        wanted = self._cfg_str("intent_provider_id", "").strip()
        providers: List[Any] = []
        try:
            providers = list(self.context.get_all_providers() or [])
        except Exception:
            providers = []

        if wanted:
            for prov in providers:
                if self._provider_id(prov) == wanted:
                    return wanted
            for prov in providers:
                pid = self._provider_id(prov)
                names = self._provider_model_names(prov)
                if any(wanted == n or wanted in n for n in names if n):
                    logger.info(f"[随机刻] 意图模型按名称匹配：{wanted} → {pid}")
                    return pid
            # 配置里没写模型名时，再调一次 provider 的模型列表接口
            for prov in providers:
                pid = self._provider_id(prov)
                try:
                    models = await asyncio.wait_for(prov.get_models(), timeout=8)
                except Exception:
                    models = []
                if any(wanted == str(m) or wanted in str(m) for m in (models or [])):
                    logger.info(f"[随机刻] 意图模型按接口匹配：{wanted} → {pid}")
                    return pid
            try:
                if self.context.get_provider_by_id(wanted):
                    return wanted
            except Exception:
                pass
            logger.warning(f"[随机刻] 找不到意图模型 {wanted!r}，回退到当前会话主模型。")

        try:
            pid = await self.context.get_current_chat_provider_id(umo=session_id)
            if pid:
                return str(pid)
        except Exception:
            pass
        try:
            prov = await self.context.get_using_provider_async(session_id)
            if prov:
                return self._provider_id(prov)
        except Exception:
            pass
        return ""

    async def _require_memory_service(self) -> Tuple[Any, str]:
        """获取记忆插件的只读服务句柄。

        默认接入 LivingMemory 的 `memory-recall`；插件 ID / 服务 ID 均可在配置里替换。
        返回 (service, grant)；未配置授权凭证、AstrBot 版本不支持插件服务、
        或提供方未就绪时返回 (None, "")，调用方按“无记忆”降级处理。
        """
        grant = self._cfg_str("memory_grant", "").strip()
        if not grant:
            logger.debug("[随机刻] 未配置记忆授权凭证，意图阶段不使用记忆。")
            return None, ""
        service_api = getattr(self.context, "service", None) if self.context else None
        if service_api is None:
            logger.debug("[随机刻] 当前 AstrBot 不支持插件服务，意图阶段不使用记忆。")
            return None, ""
        plugin_id = self._cfg_str("memory_plugin_id", _DEFAULT_MEMORY_PLUGIN_ID).strip()
        service_id = self._cfg_str("memory_service_id", _DEFAULT_MEMORY_SERVICE_ID).strip()
        try:
            service = await service_api.require(
                plugin_id=plugin_id,
                service_id=service_id,
                timeout=0,
            )
        except Exception as e:
            logger.debug(f"[随机刻] 记忆服务 {plugin_id}/{service_id} 不可用：{e}")
            return None, ""
        return service, grant

    async def _get_memory_items(
        self, session_id: str, limit: int = 20
    ) -> List[str]:
        """通过插件服务读取该会话最近的记忆，供意图导演参考。"""
        if limit <= 0:
            return []
        service, grant = await self._require_memory_service()
        if service is None:
            return []
        limit = max(1, min(20, int(limit)))
        try:
            items = await asyncio.wait_for(
                service.recent(grant=grant, origin=session_id, limit=limit),
                timeout=10,
            )
        except asyncio.TimeoutError:
            logger.warning(f"[随机刻] 读取记忆超时（{session_id}）。")
            return []
        except Exception as e:
            logger.warning(
                f"[随机刻] 读取记忆失败（{session_id}）：{e}；"
                "请检查授权凭证是否有效、是否为绑定该会话的后台授权。"
            )
            return []

        memories: List[str] = []
        seen = set()
        for item in items or []:
            if not isinstance(item, dict):
                continue
            text = self._clean_dialog_text(str(item.get("text") or ""), limit=150)
            if not text:
                continue
            key = re.sub(r"\s+", "", text)[:80]
            if key in seen:
                continue
            seen.add(key)
            meta = item.get("metadata")
            meta = meta if isinstance(meta, dict) else {}
            day = ""
            for ts_key in ("create_time", "timestamp", "updated_at"):
                ts = meta.get(ts_key)
                if not ts:
                    continue
                try:
                    day = datetime.fromtimestamp(float(ts)).strftime("%m-%d")
                    break
                except (TypeError, ValueError, OSError):
                    continue
            memories.append(f"- {f'[{day}] ' if day else ''}{text}")
            if len(memories) >= limit:
                break
        logger.info(f"[随机刻] 意图记忆：{len(memories)}/{limit} 条 | umo={session_id}")
        return memories

    def _last_intents_text(self, session_id: str, limit: int = 3) -> str:
        history = self.state.get("last_intents")
        items = history.get(session_id) if isinstance(history, dict) else None
        if not isinstance(items, list) or not items:
            return "无"
        return "；".join(str(x) for x in items[-limit:])

    def _build_director_material(
        self,
        now: datetime,
        last_user_ts: Optional[float],
        recent_dialog: str,
        memories: List[str],
        unanswered_text: str,
        session_id: str,
    ) -> str:
        weekday = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now.weekday()]
        user_name = self._cfg_str("user_name", "用户")
        parts = [
            f"【现在】{now.strftime('%Y-%m-%d %H:%M')}（{weekday}，{self._time_of_day(now)}）",
            f"【距离{user_name}上次说话】{self._humanize_ago(last_user_ts)}",
            "【最近对话（从旧到新，可能被截断）】\n"
            + (recent_dialog or "（暂时读不到最近对话）"),
        ]
        if memories:
            parts.append(
                f"【长期记忆（最近 {len(memories)} 条，从新到旧，只作背景）】\n"
                + "\n".join(memories)
            )
        else:
            parts.append("【长期记忆】（暂无）")
        if unanswered_text:
            parts.append(
                "【上一条还没回复的主动消息（不要重复类似问法）】\n" + unanswered_text
            )
        last_intents = self._last_intents_text(session_id)
        if last_intents != "无":
            parts.append("【最近几次主动意图（这次换个角度）】\n" + last_intents)
        return "\n\n".join(parts)

    def _parse_intent(self, raw: str) -> str:
        """把导演模型的输出压成一行意图；判断跳过时返回 'SKIP'。"""
        text = (raw or "").strip()
        if not text:
            return ""
        line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        line = line.strip("`*_#> ")
        line = re.sub(r"^\d+[.、)）]\s*", "", line)
        line = re.sub(r"^(意图|intent)\s*[:：]\s*", "", line, flags=re.I)
        line = line.strip("“”\"'「」『』【】 ")
        if line.strip("。.!！ ").upper() in ("SKIP", "跳过", "不聊", "无"):
            return "SKIP"
        line = re.sub(r"\s+", " ", line)
        max_chars = max(10, self._cfg_int("intent_max_chars", 30))
        if len(line) > max_chars:
            head = line[:max_chars]
            marks = list(re.finditer(r"[，。；、！？,;.!?]", head))
            if marks and marks[-1].start() >= max_chars // 2:
                line = head[: marks[-1].start()]
            else:
                line = head.rstrip("，。；、！？,;.!? ")
        return line.strip()

    @staticmethod
    def _intent_similar(a: str, b: str) -> float:
        from difflib import SequenceMatcher

        return SequenceMatcher(None, a or "", b or "").ratio()

    async def _generate_intent(
        self,
        session_id: str,
        recent_dialog: str,
        unanswered_text: str,
        now: datetime,
    ) -> Tuple[str, str]:
        """让导演模型给出本次意图。返回 (kind, intent)，kind 为 ok/skip/fail。"""
        provider_id = await self._resolve_intent_provider_id(session_id)
        if not provider_id:
            logger.warning(f"[随机刻] 没有可用的意图模型（{session_id}），本轮放弃。")
            return "fail", ""

        last_user_ts = self.state.get("last_user_ts", {}).get(session_id)
        memories = await self._get_memory_items(
            session_id, limit=self._cfg_int("intent_memory_limit", 20)
        )
        material = self._build_director_material(
            now, last_user_ts, recent_dialog, memories, unanswered_text, session_id
        )
        max_chars = max(10, self._cfg_int("intent_max_chars", 30))
        instruction = (
            self._cfg_str("intent_prompt", _DEFAULT_INTENT_PROMPT)
            or _DEFAULT_INTENT_PROMPT
        )
        instruction = instruction.replace("{max_chars}", str(max_chars)).replace(
            "{bot_name}", self._cfg_str("bot_name", "助手")
        )
        timeout = max(5, self._cfg_int("intent_timeout_seconds", 25))
        allow_skip = self._cfg_bool("intent_allow_skip", True)
        history = self.state.get("last_intents")
        raw_last = history.get(session_id) if isinstance(history, dict) else None
        last_intents = (
            [str(x) for x in raw_last if x] if isinstance(raw_last, list) else []
        )

        retry_note = ""
        for _attempt in range(2):
            prompt = material + (f"\n\n【补充要求】{retry_note}" if retry_note else "")
            started = time.time()
            try:
                resp = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=provider_id,
                        prompt=prompt,
                        system_prompt=instruction,
                        contexts=[],
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(f"[随机刻] 意图生成超时（{timeout}s，{session_id}）。")
                return "fail", ""
            except Exception as e:
                logger.warning(f"[随机刻] 意图生成失败（{session_id}）: {e}")
                return "fail", ""

            raw = (getattr(resp, "completion_text", "") or "").strip() if resp else ""
            intent = self._parse_intent(raw)
            elapsed_ms = int((time.time() - started) * 1000)
            logger.info(
                f"[随机刻] 意图 | umo={session_id} | provider={provider_id} "
                f"| memories={len(memories)} | chars={len(intent)} | {elapsed_ms}ms "
                f"| intent={intent or '（空）'}"
            )
            logger.debug(f"[随机刻] 导演材料:\n{material}\n--- 原始输出 ---\n{raw}")

            if not intent:
                retry_note = "上一次输出为空，请只输出一行具体意图。"
                continue
            if intent.upper() == "SKIP":
                if allow_skip:
                    logger.info(f"[随机刻] 导演判断本轮跳过（{session_id}）。")
                    self._mark_director_seen(session_id)
                    return "skip", ""
                retry_note = "不要输出 SKIP，必须给一个具体的意图。"
                continue
            if any(self._intent_similar(intent, old) >= 0.6 for old in last_intents[-3:]):
                retry_note = "上一次给的方向和最近的意图太像了，换一个完全不同的角度。"
                continue
            self._mark_director_seen(session_id)
            return "ok", intent

        return "fail", ""

    async def _build_prompt(self, session_id: str) -> Tuple[str, str]:
        now = datetime.now()
        tpl = self._cfg_str("llm_prompt", _DEFAULT_TALK_PROMPT) or _DEFAULT_TALK_PROMPT
        weekday = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now.weekday()]

        last_user_ts = self.state.get("last_user_ts", {}).get(session_id)
        age_hours: Optional[float] = None
        if last_user_ts:
            age_hours = max(0.0, (time.time() - float(last_user_ts)) / 3600.0)

        # 导演能看到多少条最近对话；旧话题超过 3 小时只留一半，避免被几小时前的情绪拖住
        max_messages = max(2, self._cfg_int("intent_context_messages", 12))
        if age_hours is not None and age_hours >= 3.0:
            max_messages = max(4, max_messages // 2)
        recent_dialog, recent_count, unanswered_text = await self._get_recent_dialog(
            session_id, max_messages=max_messages
        )

        intent_kind, intent = await self._generate_intent(
            session_id, recent_dialog, unanswered_text, now
        )
        if intent_kind != "ok" or not intent:
            logger.info(f"[随机刻] 本轮没有可用意图（{intent_kind}），放弃搭话：{session_id}")
            return "", ""

        fmt_args = {
            "current_time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "weekday": weekday,
            "time_of_day": self._time_of_day(now),
            "last_interaction_ago": self._humanize_ago(last_user_ts),
            "user_name": self._cfg_str("user_name", "用户"),
            "bot_name": self._cfg_str("bot_name", "助手"),
            "recent_dialog": recent_dialog,
            "intent": intent,
            "motive_instruction": intent,  # 兼容旧模板
        }
        # 兼容旧模板：既没有 {intent} 也没有 {motive_instruction} 时，把方向追加到末尾
        if "{intent}" not in tpl and "{motive_instruction}" not in tpl:
            tpl = tpl.rstrip() + "\n\n这次的方向：\n{intent}"
        try:
            base = tpl.format(**fmt_args)
        except (KeyError, IndexError, ValueError) as e:
            logger.warning(f"[随机刻] 提示词模板格式化失败（{e}），使用内置默认模板。")
            base = _DEFAULT_TALK_PROMPT.format(**fmt_args)

        # 最近对话只作背景，是否承接由意图决定，不再无条件要求“续最后话题”
        if recent_dialog:
            if age_hours is not None and age_hours >= 3.0:
                base += (
                    "\n\n【最近的对话（已过去 {ago}，只作背景；旧话题多半已经翻篇）】\n"
                    "{dialog}\n"
                    "除非本次意图明确要求“续话题”，否则不要主动提起这些旧内容，"
                    "更不要硬接几小时前的情绪。"
                ).format(ago=self._humanize_ago(last_user_ts), dialog=recent_dialog)
            else:
                base += (
                    "\n\n【最近的对话（从旧到新，仅供你了解语境，不要照抄）】\n"
                    "{dialog}\n"
                    "是否承接由本次意图决定：如果本次不是“续话题”，就不要强行接旧话题。"
                ).format(dialog=recent_dialog)
        else:
            base += (
                "\n\n【注意】暂时读不到最近的对话历史。请只发一句轻量、自然的日常关心/想念，"
                "不要编造具体的共同经历或细节。"
            )

        # 未回复的主动搭话：明确告诉模型上一条说过什么，防止隔几个小时复读
        if unanswered_text:
            talk_ts = self.state.get("last_talk_ts", {}).get(session_id)
            talk_time = self._format_talk_time(talk_ts)
            last_talk_text = unanswered_text.replace("\n", "；")
            if len(last_talk_text) > 180:
                last_talk_text = last_talk_text[:180] + "…"
            base += (
                "\n\n【注意：自用户上次说话后，你已经在 {time} 主动发过：“{last_talk_text}”"
                "（用户尚未回复），这次请换个全新的角度或小事，绝对不要重复类似的问法和话题】"
            ).format(time=talk_time, last_talk_text=last_talk_text)

        logger.info(
            f"[随机刻] 提示词构建完成 | umo={session_id} | recent={recent_count}条 "
            f"| unanswered={bool(unanswered_text)} | intent={intent} | prompt_len={len(base)}"
        )
        logger.debug(f"[随机刻] prompt 全文:\n{base}")
        return base, intent
