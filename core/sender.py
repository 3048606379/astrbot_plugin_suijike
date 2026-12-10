from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain


class SenderMixin:
    """发送：合成事件、直接发送、分段与写入历史。"""

    async def _do_talk(self, session_id: str, template_event: Optional[AstrMessageEvent] = None) -> bool:
        """对指定会话执行一次搭话。返回是否成功发出。

        template_event：可选的真实事件。手动 /搭话 现在 时把当前命令事件传进来，
        当事件缓存为空（例如插件刚重载、哥哥还没发过消息）时用作合成模板，
        避免误落到绕过框架管线的"直接发送"。
        """
        prompt, intent = await self._build_prompt(session_id)
        if not prompt or not intent:
            return False
        platform = session_id.split(":")[0] if ":" in session_id else session_id
        last_event = self._last_events.get(session_id) or template_event
        platform_info = self._platform_cache.get(platform, {})
        adapter = self._adapter_name(last_event, platform_info)

        if not self._platform_supports_proactive(session_id, adapter):
            logger.warning(f"[芙熙搭话] 平台不支持主动消息，跳过 {session_id}。")
            return False

        # 有模板事件、且适配器类型兼容（未知时也尝试）→ 合成事件走完整管线
        uses_synthetic = (
            last_event is not None and (adapter == "" or adapter.startswith("aiocqhttp"))
        )
        if uses_synthetic:
            try:
                synth = self._make_synthetic_event(session_id, prompt, last_event, platform_info)
                self.context.get_event_queue().put_nowait(synth)
                logger.info(
                    f"[芙熙搭话] 触发（合成事件管线）→ {session_id} "
                    f"| adapter={adapter or '未知'} | intent={intent}"
                )
                self._record_talk(session_id, intent)
                return True
            except Exception as e:
                logger.warning(f"[芙熙搭话] 合成事件失败，回退直接发送: {e}")

        # 回退：直接调 LLM + 发送
        logger.warning(
            f"[芙熙搭话] 回退直接发送（无模板事件或适配器不兼容）→ {session_id} "
            f"| adapter={adapter or '未知'} | intent={intent}"
        )
        ok = await self._send_direct(session_id, prompt)
        if ok:
            self._record_talk(session_id, intent)
        return ok

    def _make_synthetic_event(
        self,
        session_id: str,
        prompt: str,
        last_event: Optional[AstrMessageEvent],
        platform_info: dict,
    ) -> AstrMessageEvent:
        """构造一条「伪装成用户发来」的合成事件，塞进框架队列走完整管线。"""
        # 优先走公开 API；旧版本没有这些入口时回退到 core 内部路径。
        try:
            from astrbot.api.all import (  # type: ignore
                AstrBotMessage,
                MessageMember,
                MessageType,
            )
            from astrbot.api.message_components import Plain  # type: ignore
        except Exception:
            from astrbot.core.message.components import Plain  # type: ignore
            from astrbot.core.platform.astrbot_message import (  # type: ignore
                AstrBotMessage,
                MessageMember,
            )
            from astrbot.core.platform.message_type import MessageType  # type: ignore

        target_uid = ""
        if last_event is not None:
            try:
                target_uid = str(last_event.get_sender_id())
            except Exception:
                target_uid = ""

        msg = AstrBotMessage()
        if last_event is not None:
            obj = last_event.message_obj
            msg.type = getattr(obj, "type", MessageType.FRIEND_MESSAGE)
            msg.self_id = getattr(obj, "self_id", "")
            group_id = getattr(obj, "group_id", "")
            platform_meta = last_event.platform_meta
        else:
            msg.type = MessageType.GROUP_MESSAGE if "GroupMessage" in session_id else MessageType.FRIEND_MESSAGE
            msg.self_id = platform_info.get("self_id", "")
            group_id = session_id.split(":")[2] if ("GroupMessage" in session_id and session_id.count(":") >= 2) else ""
            platform_meta = platform_info.get("platform_meta")

        # 关键：`session_id` 参数必须传"纯会话段"（如 3048606379）。
        # 框架会用 platform_meta.id + message_type + session_id 自己拼成
        # unified_msg_origin；若把完整 UMO 传进来，会被拼成
        # "平台:类型:平台:类型:会话"（重复），导致会话/人格/provider 全部错乱。
        sess_part = ""
        if last_event is not None:
            try:
                sess_part = str(last_event.get_session_id())
            except Exception:
                sess_part = ""
        if not sess_part:
            _parts = session_id.split(":", 2)
            sess_part = _parts[2] if len(_parts) >= 3 else session_id

        msg.session_id = sess_part
        msg.message_id = f"fuxi_active_{int(time.time())}"
        msg.sender = MessageMember(user_id=target_uid or sess_part, nickname=target_uid or sess_part)
        msg.message = [Plain(text=prompt)]
        msg.message_str = prompt
        msg.raw_message = None
        msg.timestamp = int(time.time())
        if group_id:
            msg.group_id = group_id

        event = AstrMessageEvent(
            message_str=prompt,
            message_obj=msg,
            platform_meta=platform_meta,
            session_id=sess_part,
        )
        event.is_at_or_wake_command = True   # 强制当作需要回复
        # 注意语义是反的：这个字段表示“禁止默认 LLM 请求”，False = 允许触发。
        event.call_llm = False
        event.set_extra("_fuxi_active_synthetic", True)
        # [Fix 2026-10-29] 合成事件是基类 AstrMessageEvent，其 send() 只做埋点、
        # 不会真正发送。分段插件只直发前 N-1 段，最后一段交回框架，
        # 因此最后一段会静默丢失。这里补一个基于 context.send_message 的发送实现。
        async def _synthetic_send(_chain, _umo=event.unified_msg_origin):
            event._has_send_oper = True
            return await self.context.send_message(_umo, _chain)

        event.send = _synthetic_send
        return event

    async def _send_direct(self, session_id: str, prompt: str) -> bool:
        """无缓存事件时：直接调 LLM 生成搭话内容并分段发送。"""
        try:
            provider_id = None
            if hasattr(self.context, "get_current_chat_provider_id"):
                try:
                    provider_id = await self.context.get_current_chat_provider_id(umo=session_id)
                except Exception:
                    provider_id = None
            if not provider_id and hasattr(self.context, "get_using_provider_async"):
                prov = await self.context.get_using_provider_async(session_id)
                provider_id = self._provider_id(prov) if prov else None
            if not provider_id:
                logger.warning(f"[芙熙搭话] 会话 {session_id} 无可用 LLM provider，跳过。")
                return False

            sys_prompt = await self._get_persona_prompt(session_id)
            contexts = await self._get_history_contexts(session_id)

            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                system_prompt=sys_prompt,
                contexts=contexts,
            )
            text = (resp.completion_text or "").strip() if resp else ""
            if not text:
                logger.warning(f"[芙熙搭话] LLM 未生成内容（{session_id}）。")
                return False

            await self._send_segmented(session_id, text)
            await self._write_history(session_id, prompt, text)
            logger.info(f"[芙熙搭话] 触发（直接发送）→ {session_id} | {len(text)} 字")
            return True
        except Exception as e:
            logger.error(f"[芙熙搭话] 直接发送失败（{session_id}）: {e}")
            return False

    async def _get_persona_prompt(self, session_id: str) -> str:
        try:
            pm = getattr(self.context, "persona_manager", None)
            if pm and hasattr(pm, "get_default_persona_v3"):
                persona = await pm.get_default_persona_v3(umo=session_id)
                if isinstance(persona, dict):
                    return persona.get("prompt", "") or ""
        except Exception as e:
            logger.debug(f"[芙熙搭话] 获取 persona 失败: {e}")
        return ""

    async def _get_history_contexts(self, session_id: str) -> list:
        """读取会话当前对话历史，转为 llm_generate 的 contexts 参数。失败返回 []。"""
        try:
            from astrbot.core.agent.message import bind_checkpoint_messages, is_checkpoint_message  # type: ignore

            conv_mgr = self.context.conversation_manager
            cid = await conv_mgr.get_curr_conversation_id(session_id)
            if not cid:
                return []
            conversation = await conv_mgr.get_conversation(session_id, cid)
            if not conversation or not conversation.history:
                return []
            history = json.loads(conversation.history)
            if not isinstance(history, list):
                return []
            history = [m for m in history if not is_checkpoint_message(m)]
            history = history[-40:]  # 最多 20 轮
            return bind_checkpoint_messages(history)
        except Exception as e:
            logger.debug(f"[芙熙搭话] 读取历史失败，将不带上下文: {e}")
            return []

    async def _send_segmented(self, session_id: str, text: str) -> None:
        """按自然句边界分段发送，段间加延迟，模拟真人打字。"""
        for seg in self._segment(text):
            seg = seg.strip()
            if not seg:
                continue
            try:
                await self.context.send_message(session_id, MessageChain().message(seg))
            except Exception as e:
                logger.warning(f"[芙熙搭话] 发送失败: {e}")
            await asyncio.sleep(min(0.4 + len(seg) * 0.08, 2.5))

    async def _write_history(self, session_id: str, prompt: str, reply: str) -> None:
        """把搭话写进对话历史，让芙熙后续能记得自己找过哥哥。"""
        try:
            conv_mgr = self.context.conversation_manager
            cid = await conv_mgr.get_curr_conversation_id(session_id)
            if not cid:
                try:
                    cid = await conv_mgr.new_conversation(unified_msg_origin=session_id)
                except Exception:
                    cid = None
            if not cid:
                return
            user_msg = {"role": "user", "content": [{"type": "text", "text": f"[系统主动搭话触发] {prompt}"}]}
            asst_msg = {"role": "assistant", "content": [{"type": "text", "text": reply}]}
            await conv_mgr.add_message_pair(cid=cid, user_message=user_msg, assistant_message=asst_msg)
        except Exception as e:
            logger.debug(f"[芙熙搭话] 写入历史失败: {e}")
