"""Opt-in recovery of a previously healthy app relaunched without its input port."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import plistlib
import sys
import time

import httpx

from .desktop_booking import DesktopBooking
from .desktop_client import is_main_app_target

logger = logging.getLogger(__name__)


async def endpoint_ready(config):
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.get(f'http://127.0.0.1:{config.desktop.remote_debugging_port}/json/list')
            response.raise_for_status()
            targets = response.json()
            return isinstance(targets, list) and any(isinstance(t, dict) and is_main_app_target(t) for t in targets)
    except (httpx.HTTPError, ValueError, TypeError):
        return False


def app_identity(app):
    with (app / 'Contents/Info.plist').open('rb') as handle:
        info = plistlib.load(handle)
    return app / 'Contents/MacOS' / info['CFBundleExecutable'], info['CFBundleIdentifier']


async def process_identity(binary):
    process = await asyncio.create_subprocess_exec('/bin/ps', '-ww', '-axo', 'pid=,args=',
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    output, _ = await asyncio.wait_for(process.communicate(), 5)
    if process.returncode:
        raise RuntimeError('Cannot verify app process')
    matches = []
    for line in output.decode().splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and (parts[1] == str(binary) or parts[1].startswith(str(binary) + ' ')):
            matches.append((int(parts[0]), parts[1]))
    return matches[0] if len(matches) == 1 else None


def restart_candidate(data, process, now, grace):
    """Only a new, uniquely identified main process missing its launch flag."""
    if not process or not data.get('healthy_pid'):
        return False
    pid, command = process
    return (pid != data['healthy_pid'] and '--remote-debugging-port' not in command
            and pid != data.get('attempted_pid') and data.get('offline_since') is not None
            and now - data['offline_since'] >= grace
            and now - data.get('last_attempt', -3600) >= 3600)


class DesktopRecoveryMixin:
    async def run(self):
        if not self.config.bridge.desktop_auto_recover or sys.platform != 'darwin':
            return await super().run()
        task = asyncio.create_task(self._desktop_recovery_loop(), name='desktop-recovery')
        self._tasks.add(task)
        try:
            await super().run()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._tasks.discard(task)

    async def _desktop_recovery_loop(self):
        while not self._shutdown.is_set():
            try:
                if self._bot_id is not None:
                    await self._desktop_recovery_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Desktop auto-recovery deferred or failed')
            try:
                await asyncio.wait_for(self._shutdown.wait(), 15)
            except TimeoutError:
                pass

    async def _registered_agents_idle(self):
        for thread_id in self.routing.titles:
            conversation = await self.desktop.read_thread(thread_id)
            if not conversation or not conversation.latest_turn or not conversation.latest_turn.is_terminal:
                return False
        return True

    async def _desktop_recovery_once(self):
        data = self.state.desktop_recovery
        binary, bundle_id = app_identity(self.config.desktop.app_path)
        process = await process_identity(binary)
        if await endpoint_ready(self.config):
            if process:
                changed = data.get('healthy_pid') != process[0] or 'offline_since' in data
                data['healthy_pid'] = process[0]
                data.pop('offline_since', None)
                if changed:
                    await self._save_state()
            return
        if 'offline_since' not in data:
            data['offline_since'] = time.time()
            await self._save_state()
        if not restart_candidate(data, process, time.time(), self.config.bridge.desktop_recovery_grace_seconds):
            return
        if self.desktop._ui_lock.locked() or not await self._registered_agents_idle():
            return
        booking = DesktopBooking('script:telegram-recovery-' + str(self.config.desktop.remote_debugging_port),
                                  apps=self.config.desktop.app_path.stem,
                                  task='Restore lost Telegram app input connection')
        async with self.desktop._ui_lock:
            claimed = False
            try:
                if not booking.try_claim():
                    booking.cancel_reservation()
                    return
                claimed = True
                booking.verify()
                # Recheck after acquiring input ownership; defer on any uncertainty.
                if (await endpoint_ready(self.config) or await process_identity(binary) != process
                        or not await self._registered_agents_idle()):
                    return
                data.update(attempted_pid=process[0], last_attempt=time.time(), result='attempting')
                await self._save_state()  # Never retry an interrupted/uncertain quit.
                await self._recovery_notice('The desktop app relaunched without the Telegram input connection. Registered agents are idle; I’m attempting one graceful app relaunch. Saved bridge messages are preserved.')
                try:
                    await self._graceful_relaunch(binary, bundle_id, booking)
                except Exception:
                    data['result'] = 'failed'
                    await self._save_state()
                    await self._recovery_notice('Automatic desktop recovery could not finish. No app process was force-killed. Please review the desktop app; saved messages remain queued.')
                    raise
                data['result'] = 'restored'
                await self._save_state()
            finally:
                if claimed:
                    booking.release()
        await self._recovery_notice('The desktop input connection is restored. Saved Telegram messages will retry normally; receipt reactions indicate when an agent actually receives them.')

    async def _recovery_notice(self, text):
        owner = self.config.telegram.primary_chat_id
        if type(owner) is int and owner > 0:
            try:
                async with asyncio.timeout(5):
                    await self.telegram.send_message(chat_id=owner, text=text)
            except Exception:
                logger.warning('Desktop recovery notice delivery unavailable')

    async def _graceful_relaunch(self, binary, bundle_id, booking):
        # Native graceful quit preserves the app's normal save/quit behavior.
        # Never send SIGKILL, overwrite drafts, or answer a native dialog.
        booking.verify()
        event = 'tell application id ' + json.dumps(bundle_id) + ' to quit'
        command = await asyncio.create_subprocess_exec('/usr/bin/osascript', '-e', event,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(command.wait(), 25)
        except TimeoutError:
            command.terminate()  # Stop only our AppleScript helper, never the app.
            await command.wait()
            raise RuntimeError('Graceful quit timed out')
        if command.returncode:
            raise RuntimeError('Graceful quit refused')
        deadline = time.monotonic() + 20
        while await process_identity(binary):
            if time.monotonic() >= deadline:
                raise RuntimeError('App remains open; review its save/quit dialog')
            await asyncio.sleep(.5)
        booking.verify()
        command = await asyncio.create_subprocess_exec('/usr/bin/open', '-a', str(self.config.desktop.app_path),
                    '--args', '--remote-debugging-address=127.0.0.1',
                    f'--remote-debugging-port={self.config.desktop.remote_debugging_port}')
        await asyncio.wait_for(command.wait(), 10)
        if command.returncode:
            raise RuntimeError('App launch failed')
        for _ in range(30):
            if await endpoint_ready(self.config):
                return
            await asyncio.sleep(1)
        raise RuntimeError('App input endpoint did not recover')
