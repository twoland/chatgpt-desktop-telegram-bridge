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


def report_text(payload, now):
    lines = [f"Daily Codex usage — {now:%Y-%m-%d} ({now.tzinfo})"]
    buckets = payload.get("rateLimitsByLimitId") if isinstance(payload, dict) else None
    if not isinstance(buckets, dict) or not buckets:
        legacy = payload.get("rateLimits") if isinstance(payload, dict) else None
        buckets = {"codex": legacy} if isinstance(legacy, dict) else {}
    found = False
    for key, bucket in list(buckets.items())[:8]:
        if not isinstance(bucket, dict):
            continue
        label = " ".join(str(bucket.get("limitName") or bucket.get("limitId") or key).split())[:80]
        for name in ("primary", "secondary"):
            window = bucket.get(name)
            if not isinstance(window, dict) or not number(window.get("usedPercent")):
                continue
            used = window["usedPercent"]
            if not 0 <= used <= 100:
                continue
            minutes = window.get("windowDurationMins")
            title = name.capitalize() + " quota"
            if number(minutes) and minutes > 0:
                title = ("Weekly quota" if minutes == 10080 else
                         f"{minutes / 60:g}-hour quota" if minutes % 60 == 0 else f"{minutes:g}-minute quota")
            line = f"{label} · {title}: {used:g}% used, {100 - used:g}% remaining."
            reset = window.get("resetsAt")
            if number(reset) and 0 < reset < 253402300800:
                try:
                    line += " Reset: " + datetime.fromtimestamp(reset, now.tzinfo).strftime("%a %d %b, %H:%M %Z") + "."
                except (ValueError, OverflowError, OSError):
                    pass
            lines.append(line)
            found = True
    if not found:
        lines.append("Current quota data is unavailable; no usage percentage can be confirmed.")
    lines.append("Shared account usage, not per-agent or per-device consumption.")
    return "\n\n".join(lines)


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
            self.data["notice"] = {
                "kind": "daily", "date": today, "text": report_text(payload, now),
                "status": "pending", "attempts": 0,
            }
            await self.save()
        await self.deliver()
