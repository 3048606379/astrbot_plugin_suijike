from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime
from typing import List, Optional, Tuple

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .prompts import _NO_PROACTIVE_PLATFORMS

_MAX_SLEEP_SECONDS = 1800  # 单次最长睡眠：配置变更、时段切换最多半小时内生效
_MIN_WAIT_SECONDS = 60.0


class SchedulerMixin:
    """调度与门控：时段、沉默、冷却、额度、概率。

    支持两种调度模式：
    - ``poisson``（默认）：每个会话独立的指数等待（随机刻），速率由概率、
      间隔与 heat（最近活跃度 / 未回复降温）共同决定；
    - ``interval``：旧的全局轮询（固定间隔 ± 浮动 + 每轮掷骰），用于回滚对比。
    """

    async def _scheduler(self) -> None:
        logger.info("[随机刻] 调度器已启动。")
        first_round = True
        while True:
            try:
                if first_round:
                    await asyncio.sleep(60)  # 启动后 1 分钟先跑一轮，便于验证
                    first_round = False
                if not self._cfg_bool("enabled", False):
                    await asyncio.sleep(60)
                    continue
                if self._scheduler_mode() == "poisson":
                    await self._poisson_step()
                else:
                    await self._interval_step()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[随机刻] 调度器出错: {e}")
                await asyncio.sleep(600)  # 出错后退避 10 分钟

    def _scheduler_mode(self) -> str:
        mode = self._cfg_str("scheduler_mode", "poisson").strip().lower()
        return mode if mode in ("poisson", "interval") else "poisson"

    async def _interval_step(self) -> None:
        """旧的全局轮询：统一闹钟 + 每轮概率。"""
        base = max(0.1, self._cfg_float("interval_hours", 2.0))
        fl = max(0.0, self._cfg_float("interval_float_hours", 0.5))
        if fl > 0:
            wait_h = random.uniform(max(0.1, base - fl), base + fl)
        else:
            wait_h = base
        logger.debug(f"[随机刻] 本轮等待 {wait_h:.2f}h。")
        await asyncio.sleep(wait_h * 3600)
        await self._run_round()

    async def _poisson_step(self) -> None:
        """每会话随机闹钟：睡到最近一个到期时间，只处理到期会话。"""
        now = datetime.now()
        if not self._in_time_window(now):
            wait = self._seconds_until_window_start(now)
            logger.debug(
                f"[随机刻] 当前 {now.strftime('%H:%M')} 不在允许时段，"
                f"{wait / 60:.0f} 分钟后再看。"
            )
            await asyncio.sleep(min(max(wait, 30.0), _MAX_SLEEP_SECONDS))
            return

        if self._cfg_int("probability", 15) <= 0:
            await asyncio.sleep(_MAX_SLEEP_SECONDS)
            return

        sessions = [s for s in self._last_events.keys() if self._session_allowed(s)]
        if not sessions:
            logger.debug("[随机刻] 暂无已缓存会话（用户发过消息后才会出现），稍后再试。")
            await asyncio.sleep(60)
            return

        now_ts = time.time()
        for session_id in sessions:
            if session_id not in self._next_tick:
                self._next_tick[session_id] = now_ts + self._draw_wait_seconds(
                    session_id, now
                )

        due_session = min(sessions, key=lambda s: self._next_tick[s])
        wait = self._next_tick[due_session] - time.time()
        if wait > 0:
            logger.debug(
                f"[随机刻] 最近一次机会在 {wait / 60:.0f} 分钟后（{due_session}）。"
            )
            await asyncio.sleep(min(wait, _MAX_SLEEP_SECONDS))
            return

        max_sessions = self._cfg_int("max_sessions_per_round", 1)
        triggered = 0
        now_ts = time.time()
        for session_id in sorted(sessions, key=lambda s: self._next_tick[s]):
            if self._next_tick[session_id] > now_ts:
                break
            if max_sessions > 0 and triggered >= max_sessions:
                # 本轮名额用完：把其余到期会话重新抽样，避免下一轮立刻连发
                self._next_tick[session_id] = time.time() + self._draw_wait_seconds(
                    session_id, datetime.now()
                )
                continue
            # 无论是否真正发出都先排下一次，避免被门控卡住时忙等
            self._next_tick[session_id] = time.time() + self._draw_wait_seconds(
                session_id, datetime.now()
            )
            if not self._session_ready(session_id, datetime.now()):
                continue
            if not self._director_should_run(session_id):
                logger.debug(
                    f"[随机刻] 跳过 {session_id}：上下文未变化，暂不重复询问导演。"
                )
                continue
            if await self._do_talk(session_id):
                triggered += 1
        if triggered:
            logger.info(f"[随机刻] 触发 {triggered} 个会话。")

    def _session_ready(self, session_id: str, now: datetime) -> bool:
        """硬门控：沉默、冷却、未回复上限、每日上限、时段额度。"""
        return (
            self._silence_ok(session_id, now)
            and self._talk_gap_ok(session_id, now)
            and self._unanswered_ok(session_id)
            and self._under_daily_cap(session_id, now)
            and self._period_quota_ok(session_id, now)
        )

    def _seconds_until_window_start(self, now: datetime) -> float:
        window = self._time_window_minutes()
        if not window:
            return 3600.0
        start_min = window[0]
        now_min = now.hour * 60 + now.minute + now.second / 60.0
        if now_min < start_min:
            delta = start_min - now_min
        else:
            delta = 24 * 60 - now_min + start_min
        return max(60.0, delta * 60.0)

    # ------------------------------------------------------------------
    # 随机刻速率：heat 加权
    # ------------------------------------------------------------------
    def _heat(self, session_id: str, now: datetime) -> float:
        """0.25–3.0 的活跃度倍率。

        刚聊过 → 更容易接话；长期沉默 → 降低但不归零；
        连续未回复 → 主动降温，避免对空气自说自话。
        """
        if not self._cfg_bool("heat_enabled", True):
            return 1.0
        last_user = self.state.get("last_user_ts", {}).get(session_id)
        half_life = max(0.5, self._cfg_float("heat_half_life_hours", 6.0))
        if last_user:
            age_h = max(0.0, (now.timestamp() - float(last_user)) / 3600.0)
            recency = 0.5 ** (age_h / half_life)
        else:
            recency = 0.5
        counts = self.state.get("unanswered_count")
        unanswered = (
            int(counts.get(session_id, 0) or 0) if isinstance(counts, dict) else 0
        )
        backoff = 0.5 ** min(max(unanswered, 0), 3)
        return max(0.25, min(3.0, recency * backoff))

    def _mean_wait_seconds(self, session_id: str, now: datetime) -> float:
        """指数分布均值：interval ÷ probability ÷ heat。

        这样默认 ``2h / 15%`` 仍约等于旧的“平均 13 小时一次”，
        概率不会因为换成 Poisson 而突然放大。
        """
        interval_h = max(0.1, self._cfg_float("interval_hours", 2.0))
        probability = max(0.0, min(100.0, float(self._cfg_int("probability", 15))))
        if probability <= 0:
            return float("inf")
        mean = (interval_h * 3600.0) / (probability / 100.0)
        return max(_MIN_WAIT_SECONDS, mean / self._heat(session_id, now))

    def _draw_wait_seconds(self, session_id: str, now: datetime) -> float:
        mean = self._mean_wait_seconds(session_id, now)
        if mean == float("inf"):
            return float(7 * 24 * 3600)
        return max(_MIN_WAIT_SECONDS, random.expovariate(1.0 / mean))

    # ------------------------------------------------------------------
    # 脏检查：上下文没变就不重复询问导演
    # ------------------------------------------------------------------
    def _director_should_run(self, session_id: str) -> bool:
        cooldown_h = max(0, self._cfg_int("stale_intent_cooldown_hours", 6))
        if cooldown_h <= 0:
            return True
        seen = self.state.get("intent_seen")
        entry = seen.get(session_id) if isinstance(seen, dict) else None
        if not isinstance(entry, dict):
            return True
        last_user = self.state.get("last_user_ts", {}).get(session_id)
        if last_user != entry.get("user_ts"):
            return True
        try:
            return (time.time() - float(entry.get("at", 0))) >= cooldown_h * 3600
        except (TypeError, ValueError):
            return True

    def _mark_director_seen(self, session_id: str) -> None:
        seen = self.state.get("intent_seen")
        if not isinstance(seen, dict):
            seen = {}
            self.state["intent_seen"] = seen
        seen[session_id] = {
            "user_ts": self.state.get("last_user_ts", {}).get(session_id),
            "at": time.time(),
        }
        self._save_state()

    async def _run_round(self) -> None:
        now = datetime.now()
        if not self._in_time_window(now):
            logger.debug(f"[随机刻] 当前 {now.strftime('%H:%M')} 不在允许时段，跳过本轮。")
            return

        sessions = list(self._last_events.keys())
        if not sessions:
            logger.debug("[随机刻] 暂无已缓存会话（用户发过消息后才会出现），跳过本轮。")
            return

        random.shuffle(sessions)
        max_sessions = self._cfg_int("max_sessions_per_round", 1)
        triggered = 0

        for session_id in sessions:
            if max_sessions > 0 and triggered >= max_sessions:
                break
            if not self._session_allowed(session_id):
                continue
            if not self._silence_ok(session_id, now):
                continue
            if not self._talk_gap_ok(session_id, now):
                continue
            if not self._unanswered_ok(session_id):
                continue
            if not self._under_daily_cap(session_id, now):
                continue
            if not self._period_quota_ok(session_id, now):
                continue

            prob = max(0, min(100, self._cfg_int("probability", 15)))
            if random.randint(1, 100) > prob:
                continue

            if await self._do_talk(session_id):
                triggered += 1

        if triggered:
            logger.info(f"[随机刻] 本轮触发 {triggered} 个会话。")

    def _in_time_window(self, now: datetime) -> bool:
        try:
            sh, sm = map(int, self._cfg_str("time_start", "09:00").split(":"))
            eh, em = map(int, self._cfg_str("time_end", "23:30").split(":"))
        except (ValueError, AttributeError):
            logger.warning("[随机刻] 时段格式错误（需 HH:MM），跳过。")
            return False
        now_min = now.hour * 60 + now.minute
        return (sh * 60 + sm) <= now_min <= (eh * 60 + em)

    def _silence_ok(self, session_id: str, now: datetime) -> bool:
        need = self._cfg_int("min_silence_minutes", 30)
        if need <= 0:
            return True
        last_user = self.state.get("last_user_ts", {}).get(session_id)
        if not last_user:
            return True  # 从未记录（如刚重启），不拦
        return (now.timestamp() - float(last_user)) >= need * 60

    def _talk_gap_ok(self, session_id: str, now: datetime) -> bool:
        """两次主动搭话之间的最小冷却。"""
        gap = self._cfg_int("min_talk_interval_minutes", 120)
        if gap <= 0:
            return True
        last_talk = self.state.get("last_talk_ts", {}).get(session_id)
        if not last_talk:
            return True
        if (now.timestamp() - float(last_talk)) >= gap * 60:
            return True
        logger.debug(
            f"[随机刻] 跳过 {session_id}：距上次搭话不足 {gap} 分钟。"
        )
        return False

    def _unanswered_ok(self, session_id: str) -> bool:
        """用户一直没回时，限制连续主动搭话次数。"""
        cap = self._cfg_int("max_unanswered", 2)
        if cap <= 0:
            return True
        counts = self.state.get("unanswered_count")
        if not isinstance(counts, dict):
            counts = {}
            self.state["unanswered_count"] = counts
        # 跨天后重新给几次机会，避免用户一整天没回就永久静默
        last_talk = self.state.get("last_talk_ts", {}).get(session_id)
        if last_talk and datetime.fromtimestamp(float(last_talk)).date() != datetime.now().date():
            counts[session_id] = 0
        count = int(counts.get(session_id, 0) or 0)
        if count < cap:
            return True
        logger.debug(
            f"[随机刻] 跳过 {session_id}：用户未回复已连续 {count} 次，"
            f"达到上限 {cap}。"
        )
        return False

    def _time_window_minutes(self) -> Optional[Tuple[int, int]]:
        try:
            sh, sm = map(int, self._cfg_str("time_start", "09:00").split(":"))
            eh, em = map(int, self._cfg_str("time_end", "23:30").split(":"))
        except (ValueError, AttributeError):
            return None
        start, end = sh * 60 + sm, eh * 60 + em
        if start > end:  # 当前版本仍不支持跨夜
            return None
        return start, end

    def _period_index(self, now: datetime) -> int:
        """把允许时段等分成早/中/晚三段，返回当前段索引 0/1/2。"""
        window = self._time_window_minutes()
        if not window:
            return 1
        start, end = window
        span = max(1, end - start)
        pos = now.hour * 60 + now.minute - start
        pos = max(0, min(span, pos))
        return min(2, pos * 3 // span)

    @staticmethod
    def _period_name(idx: int) -> str:
        return ("早", "中", "晚")[idx] if 0 <= idx <= 2 else "中"

    @staticmethod
    def _normalize_periods(entry: Optional[dict]) -> List[int]:
        periods = entry.get("periods") if isinstance(entry, dict) else None
        if not isinstance(periods, list) or len(periods) != 3:
            return [0, 0, 0]
        return [max(0, int(x or 0)) for x in periods]

    def _period_quota_ok(self, session_id: str, now: datetime) -> bool:
        """早/中/晚额度均衡：每段先拿一份，前面没用完的额度顺延到后面。"""
        if not self._cfg_bool("period_balance", True):
            return True
        cap = self._cfg_int("max_per_day", 3)
        if cap <= 0:
            return True
        entry = self.state.get("daily_count", {}).get(session_id)
        if not isinstance(entry, dict) or entry.get("date") != now.strftime("%Y-%m-%d"):
            return True
        periods = self._normalize_periods(entry)
        idx = self._period_index(now)
        share = cap / 3.0
        carry = sum(max(0.0, share - periods[j]) for j in range(idx))
        # 保底允许当前时段先发 1 次，避免 max_per_day=1/2 时被小数份额卡死
        allowance = max(1.0, share + carry)
        if periods[idx] + 1 > allowance + 1e-9:
            logger.debug(
                f"[随机刻] 跳过 {session_id}：{self._period_name(idx)}时段额度已用 "
                f"{periods[idx]}/{allowance:.2f}，给后续时段留额度。"
            )
            return False
        return True

    def _under_daily_cap(self, session_id: str, now: datetime) -> bool:
        cap = self._cfg_int("max_per_day", 3)
        if cap <= 0:
            return True
        today = now.strftime("%Y-%m-%d")
        entry = self.state.get("daily_count", {}).get(session_id)
        if not isinstance(entry, dict) or entry.get("date") != today:
            return True
        return int(entry.get("count", 0) or 0) < cap

    def _bump_daily(self, session_id: str, now: datetime) -> None:
        today = now.strftime("%Y-%m-%d")
        daily = self.state.setdefault("daily_count", {})
        entry = daily.get(session_id)
        idx = self._period_index(now)
        if not isinstance(entry, dict) or entry.get("date") != today:
            periods = [0, 0, 0]
            periods[idx] = 1
            daily[session_id] = {"date": today, "count": 1, "periods": periods}
        else:
            entry["count"] = int(entry.get("count", 0) or 0) + 1
            periods = self._normalize_periods(entry)
            periods[idx] += 1
            entry["periods"] = periods

    def _bump_unanswered(self, session_id: str) -> None:
        counts = self.state.get("unanswered_count")
        if not isinstance(counts, dict):
            counts = {}
            self.state["unanswered_count"] = counts
        counts[session_id] = int(counts.get(session_id, 0) or 0) + 1

    def _remember_intent(self, session_id: str, intent: str) -> None:
        history = self.state.get("last_intents")
        if not isinstance(history, dict):
            history = {}
            self.state["last_intents"] = history
        items = history.get(session_id)
        if not isinstance(items, list):
            items = []
        items.append(intent)
        history[session_id] = items[-6:]

    def _record_talk(self, session_id: str, intent: str) -> None:
        """一次搭话成功入队/发出后，统一更新计数与状态。"""
        now = datetime.now()
        self.state.setdefault("last_talk_ts", {})[session_id] = now.timestamp()
        self._bump_daily(session_id, now)
        self._bump_unanswered(session_id)
        self._remember_intent(session_id, intent)
        self._save_state(force=True)

    def _session_allowed(self, session_id: str) -> bool:
        allowed = self._cfg("allowed_sessions", []) or []
        blocked = self._cfg("blocked_sessions", []) or []
        if self._match_session(session_id, blocked):
            return False
        if allowed and not self._match_session(session_id, allowed):
            return False
        return True

    @staticmethod
    def _match_session(session_id: str, patterns: List[str]) -> bool:
        """支持完整 UMO、平台前缀、以及尾缀（如纯 QQ 号）。"""
        sid = str(session_id)
        for p in patterns:
            p = str(p).strip()
            if not p:
                continue
            if sid == p or sid.startswith(p + ":") or sid.endswith(":" + p) or sid.split(":")[0] == p:
                return True
        return False

    @staticmethod
    def _adapter_name(last_event: Optional[AstrMessageEvent] = None,
                      platform_info: Optional[dict] = None) -> str:
        """取协议端适配器类型名（如 aiocqhttp）。

        会话 id 的前缀是平台实例的显示名（例如「MyBot（napcat）」），不是适配器类型；
        必须用 platform_meta.name 判断，否则自定义平台名会让 startswith 判断失效。
        """
        sources = (
            getattr(last_event, "platform_meta", None) if last_event is not None else None,
            (platform_info or {}).get("platform_meta"),
        )
        for pm in sources:
            name = getattr(pm, "name", "") if pm is not None else ""
            if name:
                return str(name).strip().lower()
        return ""

    @staticmethod
    def _platform_supports_proactive(session_id: str, adapter: str = "") -> bool:
        platform = (adapter or (session_id.split(":")[0] if ":" in session_id else session_id)).strip().lower()
        return bool(platform) and platform not in _NO_PROACTIVE_PLATFORMS
