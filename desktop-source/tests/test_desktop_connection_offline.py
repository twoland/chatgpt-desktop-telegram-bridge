import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from codex_telegram_bridge.desktop_client import DesktopConnectionUnavailableError
from codex_telegram_bridge.state import BridgeState
from test_chat_isolation import app, message
from test_retry_delivery import received


async def test_offline_notice_is_clear_once_and_saved_across_restart(app, monkeypatch):
    monkeypatch.setattr('codex_telegram_bridge.retry_delivery.time.time', lambda: 100)
    app.desktop.send_message = AsyncMock(side_effect=DesktopConnectionUnavailableError('offline'))
    await app._handle_telegram_message(message('/ask First'))
    thread = app.state.threads['task-a']; job = thread.queued_inputs[0]
    assert job.attempts == 0 and job.phase == 'ready' and job.next_attempt_at == 130
    assert job.connection_notice_sent
    text = app.telegram.send_message.call_args.kwargs['text']
    assert 'connection is offline' in text and 'has not reached the agent' in text
    assert 'open_desktop_for_telegram.command' in text
    app.state = BridgeState.load(app.config.bridge.state_path)
    thread = app.state.threads['task-a']; thread.queued_inputs[0].next_attempt_at = 0
    await app._attempt_queued_input(thread)
    app.telegram.send_message.assert_awaited_once()
    assert thread.queued_inputs[0].attempts == 0
    async def restored(task, text, **kwargs):return received(text)
    app.desktop.send_message.side_effect = restored
    thread.queued_inputs[0].next_attempt_at = 0
    await app._attempt_queued_input(thread)
    assert not thread.queued_inputs
    assert thread.input_receipts['-1001:10']['status'] == 'confirmed'


async def test_offline_never_makes_uncertain_submission_sendable(app):
    app.desktop.send_message = AsyncMock(return_value=app.desktop.threads['task-a'])
    await app._handle_telegram_message(message('/ask Original'))
    thread = app.state.threads['task-a']; job = thread.queued_inputs[0]
    assert job.phase == 'verify'
    app.desktop.supports_native_queue = True
    app.desktop.read_native_queue = AsyncMock(side_effect=DesktopConnectionUnavailableError('offline'))
    attempts = job.attempts
    job.next_attempt_at = 0
    await app._attempt_queued_input(thread)
    assert job.phase == 'verify' and job.attempts == attempts
    assert 'Delivery has not been confirmed' in app.telegram.send_message.call_args.kwargs['text']
    assert app.desktop.send_message.await_count == 1


async def test_listener_receives_telegram_when_desktop_offline_at_startup(app):
    from codex_telegram_bridge.bridge import BridgeApp
    app.desktop.start = AsyncMock(side_effect=DesktopConnectionUnavailableError('offline'))
    app.desktop.wait_until_task_index_ready = AsyncMock()
    app.telegram.get_me = AsyncMock(return_value={'id':9000,'username':'test_bot'})
    app._cleanup_stale_approval_messages = AsyncMock()
    app._sync_all_threads_once = AsyncMock()
    running = asyncio.Event()
    async def updates():
        running.set()
        await app._shutdown.wait()
    app._telegram_updates_loop = updates
    app._thread_sync_loop = AsyncMock(side_effect=lambda: None)
    # Disable optional account polling in this isolated transport test.
    app.config.bridge.usage_notifications = False
    app.config.bridge.usage_reports_enabled = False
    task = asyncio.create_task(BridgeApp.run(app))
    try:
        await asyncio.wait_for(running.wait(), 1)
        app.desktop.wait_until_task_index_ready.assert_not_awaited()
        app.telegram.get_me.assert_awaited_once()
    finally:
        app._shutdown.set()
        await asyncio.wait_for(task, 1)
