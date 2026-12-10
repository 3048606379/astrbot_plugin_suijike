from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, List, Optional

from .prompts import _NSFW_PLACEHOLDER, _NSFW_RE, _PROACTIVE_MARKERS


class TextMixin:
    """时间、文本清洗与分段工具。"""

    @staticmethod
    def _time_of_day(now: datetime) -> str:
        h = now.hour
        if h < 5:
            return "深夜"
        if h < 8:
            return "清晨"
        if h < 11:
            return "上午"
        if h < 13:
            return "中午"
        if h < 17:
            return "下午"
        if h < 19:
            return "傍晚"
        if h < 23:
            return "晚上"
        return "深夜"

    @staticmethod
    def _humanize_ago(ts: Optional[float]) -> str:
        if not ts:
            return "有一段时间"
        delta = time.time() - float(ts)
        if delta < 60:
            return "刚刚"
        if delta < 3600:
            return f"{int(delta // 60)}分钟"
        if delta < 86400:
            return f"{int(delta // 3600)}小时"
        return f"{int(delta // 86400)}天"

    @staticmethod
    def _format_talk_time(ts: Optional[float]) -> str:
        if not ts:
            return "刚才"
        dt = datetime.fromtimestamp(float(ts))
        if dt.date() == datetime.now().date():
            return dt.strftime("%H:%M")
        return dt.strftime("%m-%d %H:%M")

    @staticmethod
    def _content_to_text(content: Any) -> str:
        """把历史消息的 content（str / list[dict]）压成纯文本。"""
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return str(content or "")
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            if not isinstance(item, dict):
                continue
            typ = str(item.get("type") or "")
            if typ == "text":
                parts.append(str(item.get("text") or ""))
            elif typ in ("image", "image_url"):
                parts.append("[图片]")
            elif typ in ("record", "audio"):
                parts.append("[语音]")
            elif typ == "file":
                parts.append("[文件]")
        return " ".join(p for p in parts if p)

    @staticmethod
    def _is_proactive_text(text: str) -> bool:
        return any(marker in (text or "") for marker in _PROACTIVE_MARKERS)

    @staticmethod
    def _nsfw_hits(text: str) -> int:
        return len(_NSFW_RE.findall(text or ""))

    def _clean_dialog_text(
        self, text: str, limit: int = 240, age_hours: Optional[float] = None
    ) -> str:
        """清理历史噪音、遮蔽敏感词，并把过期的露骨长段折叠成占位符。"""
        text = text or ""
        text = re.sub(r"<system_reminder>.*?</system_reminder>", "", text, flags=re.S)
        text = re.sub(r"<RAG-Faiss-Memory>.*?</RAG-Faiss-Memory>", "", text, flags=re.S)
        text = re.sub(r"<[^>\n]{1,40}>.*?</[^>\n]{1,40}>", "", text, flags=re.S)
        text = re.sub(r"\s+", " ", text).strip()

        if self._cfg_bool("nsfw_filter", True):
            hits = self._nsfw_hits(text)
            if hits:
                # 陈旧的多处露骨描写，或长篇露骨段落 → 整段折叠；
                # 仍然相关的短句只遮蔽敏感词，尽量保留话题上下文。
                stale = age_hours is None or age_hours >= 2.0
                heavy = hits >= 3 or len(text) > 240
                if (stale and hits >= 2) or heavy:
                    return _NSFW_PLACEHOLDER
                text = _NSFW_RE.sub("……", text)

        if len(text) > limit:
            text = text[:limit] + "…"
        return text

    @staticmethod
    def _segment(text: str, soft_limit: int = 120) -> List[str]:
        text = (text or "").strip()
        if not text:
            return []
        parts = re.split(r"(?<=[。！？!?\n])", text)
        merged: List[str] = []
        buf = ""
        for p in parts:
            if not p:
                continue
            if len(buf) + len(p) <= soft_limit:
                buf += p
            else:
                if buf:
                    merged.append(buf)
                buf = p
        if buf:
            merged.append(buf)
        return merged
