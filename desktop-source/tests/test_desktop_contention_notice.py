"""Real input-dispatch regressions: report continuous contention, not old waits."""
from unittest.mock import AsyncMock

import pytest

from codex_telegram_bridge.desktop_client import (
    DesktopBusyError, DesktopDraftConflictError, DesktopQueueModeError,
    DesktopTaskNotVisibleError,
)
from codex_telegram_bridge.state import BridgeState
from test_chat_isolation import app, message
from test_retry_delivery import received


@pytest.mark.parametrize('error,phase', [
    (DesktopQueueModeError('Queue control unavailable'), 'awaiting_queue_mode'),
    (DesktopDraftConflictError(context='target task', draft_text='private draft'), 'awaiting_draft'),
    (DesktopTaskNotVisibleError('not visible'), 'awaiting_task'),
])
async def test_non_contention_ui_outcome_ends_old_wait_across_restart(app, monkeypatch, error, phase):
    clock = [100.0]
    monkeypatch.setattr('codex_telegram_bridge.retry_delivery.time.time', lambda: clock[0])
    app.desktop.send_message = AsyncMock(side_effect=DesktopBusyError('Reserved'))
    await app._handle_telegram_message(message('/ask First'))
    thread = app.state.threads['task-a']
    job = thread.queued_inputs[0]
    assert job.desktop_wait_since == 100

    clock[0] = 110
    app.desktop.send_message.side_effect = error
    await app._attempt_queued_input(thread)
    assert job.phase == phase and job.desktop_wait_since == 0
    assert job.attempts == 0
    app.telegram.send_message.reset_mock()

    app.state = BridgeState.load(app.config.bridge.state_path)
    thread = app.state.threads['task-a']
    clock[0] = 200
    app.desktop.send_message.side_effect = DesktopBusyError('Reserved again')
    await app._attempt_queued_input(thread)
    assert thread.queued_inputs[0].desktop_wait_since == 200
    app.telegram.send_message.assert_not_awaited()
    assert thread.reaction_deliveries['-1001:10']['stage'] == 'queued'

    clock[0] = 261
    await app._attempt_queued_input(thread)
    notice = app.telegram.send_message.call_args.kwargs['text']
    assert 'waiting for desktop input access' in notice
    assert 'has not reached the agent yet' in notice
    app.telegram.send_message.assert_awaited_once()
    assert thread.queued_inputs[0].attempts == 0


async def test_successful_native_queue_read_resets_wait_without_resending_uncertain_click(app, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr('codex_telegram_bridge.retry_delivery.time.time', lambda: clock[0])
    app.desktop.supports_native_queue = True
    app.desktop.send_message = AsyncMock(side_effect=DesktopBusyError('Reserved'))
    await app._handle_telegram_message(message('/ask First'))
    thread = app.state.threads['task-a']
    job = thread.queued_inputs[0]

    clock[0] = 110
    app.desktop.send_message.side_effect = None
    app.desktop.send_message.return_value = app.desktop.threads['task-a']
    await app._attempt_queued_input(thread)
    assert job.phase == 'verify' and job.desktop_wait_since == 0
    assert app.desktop.send_message.await_count == 2

    clock[0] = 200
    app.desktop.read_native_queue = AsyncMock(side_effect=DesktopBusyError('Reserved'))
    await app._attempt_queued_input(thread)
    assert job.desktop_wait_since == 200
    clock[0] = 210
    app.desktop.read_native_queue.side_effect = None
    app.desktop.read_native_queue.return_value = []
    await app._attempt_queued_input(thread)
    assert job.desktop_wait_since == 0
    app.telegram.send_message.assert_not_awaited()
    assert app.desktop.send_message.await_count == 2

    app.desktop.threads['task-a'] = received(job.text)
    await app._attempt_queued_input(thread)
    assert not thread.queued_inputs
    assert thread.input_receipts['-1001:10']['status'] == 'confirmed'
    assert app.desktop.send_message.await_count == 2
