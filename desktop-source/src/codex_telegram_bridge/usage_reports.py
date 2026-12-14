"""Optional scheduled, owner-only shared-account usage summaries."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .usage_notifications import UsageNotifications, number, read_usage

logger = logging.getLogger(__name__)
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def reset_countdown(seconds):
    if seconds <= 0:
        return "due now"
    days, remainder = divmod(int(seconds), 86400)
    hours = remainder // 3600
    if days:
        text = f"in {days} day{'s' if days != 1 else ''}"
        if hours:
            text += f" {hours} hour{'s' if hours != 1 else ''}"
        return text
    if hours:
        return f"in {hours} hour{'s' if hours != 1 else ''}"
    minutes = int(seconds) // 60
    return f"in {minutes} minute{'s' if minutes != 1 else ''}" if minutes else "in less than a minute"


def report_text(payload, now):
    buckets = payload.get("rateLimitsByLimitId") if isinstance(payload, dict) else None
    if not isinstance(buckets, dict) or not buckets:
        legacy = payload.get("rateLimits") if isinstance(payload, dict) else None
        buckets = {"codex": legacy} if isinstance(legacy, dict) else {}
    # Focus on the shared Codex quota rather than unrelated model-specific buckets.
    bucket = buckets.get("codex") or next(iter(buckets.values()), {})
    windows = [bucket.get(name) for name in ("primary", "secondary")] if isinstance(bucket, dict) else []
    windows = [w for w in windows if isinstance(w, dict) and number(w.get("usedPercent"))
               and 0 <= w["usedPercent"] <= 100]
    weekly = next((w for w in windows if w.get("windowDurationMins") == 10080), None)
    window = weekly if weekly is not None else max(windows, default={}, key=lambda w:
        w["windowDurationMins"] if number(w.get("windowDurationMins")) else 0)
    minutes, used, reset = (window.get(key) for key in ("windowDurationMins", "usedPercent", "resetsAt"))
    title = "Weekly quota" if weekly is not None or not window else "Quota"
    if weekly is None and number(minutes) and minutes > 0:
        title = f"{minutes / 60:g}-hour quota" if minutes % 60 == 0 else f"{minutes:g}-minute quota"
    average = "unavailable"
    trend = "unavailable"
    reset_text = "unavailable"
    if number(reset) and 0 < reset < 253402300800:
        try:
            when = datetime.fromtimestamp(reset, now.tzinfo)
            remaining = reset - now.timestamp()
            reset_text = when.strftime("%a %d %b, %H:%M %Z") + f" ({reset_countdown(remaining)})"
            if number(minutes) and minutes > 0 and remaining > 0:
                elapsed = minutes * 60 - remaining
                if weekly is not None and 0 <= elapsed < 7 * 86400:
                    baseline = 100 * elapsed / (7 * 86400)
                    if used < baseline - 10:
                        trend = "low usage 🔵"
                    elif used > baseline + 5:
                        trend = "high usage 🔴"
                    else:
                        trend = "on track ✅"
                # Hide the rate until one full 24-hour day of this window has elapsed.
                if number(elapsed) and 0 <= elapsed < 86400:
                    average = None
                elif number(elapsed) and elapsed >= 86400:
                    average = f"{used * 86400 / elapsed:.1f}%"
        except (ValueError, OverflowError, OSError):
            pass
    used_text = f"{used:g}%" if number(used) else "unavailable"
    average_line = f"Average daily usage: {average}\n" if average is not None else ""
    return ("Daily Codex usage check\n\n"
            f"{title} used: {used_text}\n"
            f"{average_line}"
            f"Trend: {trend}\n\n"
            f"Reset: {reset_text}")


def report_entities(text):
    """Use Telegram's native bold entity; offsets count UTF-16 code units."""
    start = text.index("\nTrend: ") + 1
    line = text[start:].split("\n", 1)[0]
    return [{"type": "bold", "offset": len(text[:start].encode("utf-16-le")) // 2,
             "length": len(line.encode("utf-16-le")) // 2}]


class UsageReports(UsageNotifications):
    """Reuse durable notification delivery, with an independent schedule/receipt."""

    def __init__(self, config, state, *, send, save, read=read_usage, clock=time.time):
        self.config, self.state = config, state
        self.send, self.save, self.read, self.clock = send, save, read, clock
        self.owner = config.telegram.primary_chat_id
        self.enabled = config.bridge.usage_reports_enabled and type(self.owner) is int and self.owner > 0
        self.zone = ZoneInfo(config.bridge.usage_reports_timezone)
        self.data = state.usage_notifications.setdefault("daily_reports", {}) if self.enabled else {}
        if self.enabled and self.data.get("owner") != self.owner:
            self.data.clear()
            self.data["owner"] = self.owner
        if (self.data.get("notice") or {}).get("status") == "sending":
            self.data["notice"]["status"] = "uncertain"

    async def tick(self):
        if not self.enabled:
            return
        now = datetime.fromtimestamp(self.clock(), self.zone)
        today = now.date().isoformat()
        entry = self.data.get("notice") or {}
        # No backlog of old daily reports after a long outage.
        if entry.get("date") != today and entry.get("status") == "pending":
            entry["status"] = "expired"
            await self.save()
        due = (DAYS[now.weekday()] in self.config.bridge.usage_reports_days
               and now.strftime("%H:%M") >= self.config.bridge.usage_reports_time)
        if due and self.data.get("last_date", "") < today:
            try:
                payload = await self.read(self.config)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Daily usage data unavailable (%s)", type(exc).__name__)
                payload = None
            self.data["last_date"] = today
            text = report_text(payload, now)
            self.data["notice"] = {
                "kind": "daily", "date": today, "text": text,
                "entities": report_entities(text),
                "status": "pending", "attempts": 0,
            }
            await self.save()
        await self.deliver()
