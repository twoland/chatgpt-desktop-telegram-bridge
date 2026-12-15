"""Read-only, owner-only alerts for approvals visible in the app sidebar."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from .desktop_client import DesktopClientError
from .telegram_api import TelegramApiError

logger = logging.getLogger(__name__)


def approval_status_js(thread_ids):
    import json
    # No activation, scrolling, React callbacks or approval actions. Missing rows
    # mean unknown, not resolved: virtualized sidebar rows may disappear.
    return r'''(() => {
      const allowed = new Set(THREAD_IDS);
      const result = {};
      for (const row of document.querySelectorAll('[data-app-action-sidebar-thread-row]')) {
        const key = row.getAttribute('data-app-action-sidebar-thread-id') || '';
        const host = row.getAttribute('data-app-action-sidebar-thread-host-id');
        if (host !== 'local' || !key.startsWith('local:')) continue;
        const id = key.slice(6);
        if (!allowed.has(id)) continue;
        const pending = row.getAttribute('data-sidebar-indicator') === 'approval';
        result[id] = result[id] === true || pending;
      }
      return result;
    })()'''.replace('THREAD_IDS', json.dumps(list(thread_ids)))


class ApprovalNotifications:
    def __init__(self, config, state, send, save, *, clock=time.time):
        self.owner = config.telegram.primary_chat_id
        self.enabled = config.bridge.approval_notifications and type(self.owner) is int and self.owner > 0
        self.data = state.approval_notifications
        self.send, self.save, self.clock = send, save, clock
        for entry in self.data.values():
            if entry.get('status') == 'sending':
                entry['status'] = 'uncertain'

    async def sync(self, statuses, titles):
        if not self.enabled:
            return
        for thread_id, pending in statuses.items():
            if thread_id not in titles or type(pending) is not bool:
                continue
            if not pending:
                if thread_id in self.data:
                    del self.data[thread_id]
                    await self.save()
                continue
            entry = self.data.get(thread_id)
            if entry is None:
                entry = self.data[thread_id] = {'status': 'pending', 'attempts': 0}
                await self.save()
            if entry['status'] != 'pending' or entry.get('next_at', 0) > self.clock():
                continue
            entry.update(status='sending', attempts=entry['attempts'] + 1)
            await self.save()
            try:
                sent = await self.send(chat_id=self.owner, text=(
                    f"{titles[thread_id][:160]} is waiting for approval in the Codex desktop app.\n\n"
                    "Open that conversation and review the pending request. "
                    "Replying here does not approve it."
                ))
                if not sent or not sent.message_id:
                    raise RuntimeError('Telegram delivery was not confirmed')
            except TelegramApiError as exc:
                if exc.uncertain:
                    entry['status'] = 'uncertain'
                elif exc.retryable:
                    entry.update(status='pending', next_at=self.clock() + max(
                        min(2 ** min(entry['attempts'], 12), 3600), float(exc.retry_after or 0)))
                else:
                    entry['status'] = 'failed'
                logger.warning('Approval notification delivery %s', entry['status'])
            except asyncio.CancelledError:
                raise
            except Exception:
                entry['status'] = 'uncertain'
                logger.warning('Approval notification delivery uncertain; automatic resend held')
            else:
                entry.update(status='sent', message_id=sent.message_id)
                logger.info('Desktop approval notification sent')
            await self.save()


class ApprovalNotificationMixin:
    async def run(self):
        self._approval_monitor = ApprovalNotifications(
            self.config, self.state, self.telegram.send_message, self._save_state)
        if not self._approval_monitor.enabled:
            return await super().run()
        task = asyncio.create_task(self._approval_notification_loop(), name='approval-notifications')
        self._tasks.add(task)
        try:
            await super().run()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._tasks.discard(task)

    async def _approval_notification_loop(self):
        while not self._shutdown.is_set():
            if self._bot_id is not None:
                try:
                    await self._sync_approval_notifications_once()
                except asyncio.CancelledError:
                    raise
                except (DesktopClientError, OSError, ValueError, TimeoutError):
                    pass  # Unknown/offline is never treated as resolved.
                except Exception:
                    logger.exception('Desktop approval notification check failed')
            try:
                await asyncio.wait_for(self._shutdown.wait(), self.config.bridge.approval_poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def _sync_approval_notifications_once(self):
        # Read-only metadata needs no desktop input reservation, even while an
        # agent is stalled on a permission and retains that reservation.
        async with asyncio.timeout(5):
            statuses = await self.desktop.read_approval_statuses()
        await self._approval_monitor.sync(statuses, self.routing.titles)
