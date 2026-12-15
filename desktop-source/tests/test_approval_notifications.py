import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from codex_telegram_bridge.approval_notifications import ApprovalNotificationMixin, ApprovalNotifications, approval_status_js
from codex_telegram_bridge.config import AppConfig, BridgeConfig, DesktopConfig, TelegramConfig, load_config
from codex_telegram_bridge.current_desktop import CurrentDesktopClient
from codex_telegram_bridge.desktop_client import DesktopClientError
from codex_telegram_bridge.state import BridgeState
from codex_telegram_bridge.telegram_api import TelegramApiError


def monitor(tmp_path, owner=42, enabled=True):
    config = AppConfig(desktop=DesktopConfig(), telegram=TelegramConfig(bot_token='test', primary_chat_id=owner),
                       bridge=BridgeConfig(state_path=tmp_path / 'state.json', approval_notifications=enabled))
    state = BridgeState()
    async def save():
        state.save(config.bridge.state_path)
    send = AsyncMock(return_value=SimpleNamespace(message_id=101))
    return ApprovalNotifications(config, state, send, save, clock=lambda: 100), state, send, config


@pytest.mark.asyncio
async def test_owner_only_no_request_content_and_restart_dedup(tmp_path):
    m, state, send, config = monitor(tmp_path)
    await m.sync({'a': True, 'unregistered': True}, {'a': 'Agent A'})
    send.assert_awaited_once()
    options = send.call_args.kwargs
    assert options['chat_id'] == 42 and 'Agent A' in options['text']
    assert 'Replying here does not approve' in options['text']
    assert 'reply_markup' not in options
    restored = BridgeState.load(config.bridge.state_path)
    m2 = ApprovalNotifications(config, restored, send, AsyncMock())
    await m2.sync({'a': True}, {'a': 'Agent A'})
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_missing_row_never_rearms_but_observed_resolution_does(tmp_path):
    m, state, send, _ = monitor(tmp_path)
    titles = {'a': 'Agent A'}
    for status in [{'a': True}, {}, {'a': None}, {'a': True}]:
        await m.sync(status, titles)
    assert send.await_count == 1
    await m.sync({'a': False}, titles)
    await m.sync({'a': True}, titles)
    assert send.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('owner,enabled', [(None, True), (-123, True), (True, True), (42, False)])
async def test_disabled_and_unpaired_never_send(tmp_path, owner, enabled):
    m, state, send, _ = monitor(tmp_path, owner, enabled)
    await m.sync({'a': True}, {'a': 'Agent'})
    send.assert_not_awaited()
    assert state.approval_notifications == {}


@pytest.mark.asyncio
async def test_safe_retry_backoff_and_restart_uncertainty(tmp_path):
    m, state, send, config = monitor(tmp_path)
    send.side_effect = TelegramApiError('retry', retryable=True, retry_after=30)
    await m.sync({'a': True}, {'a': 'A'})
    assert state.approval_notifications['a']['next_at'] == 130
    await m.sync({'a': True}, {'a': 'A'})
    assert send.await_count == 1
    m.clock = lambda: 130
    send.side_effect = TelegramApiError('ambiguous', uncertain=True)
    await m.sync({'a': True}, {'a': 'A'})
    assert state.approval_notifications['a']['status'] == 'uncertain'
    await m.sync({'a': True}, {'a': 'A'})
    assert send.await_count == 2
    state.approval_notifications['b'] = {'status': 'sending', 'attempts': 1}
    state.save(config.bridge.state_path)
    loaded = BridgeState.load(config.bridge.state_path)
    m2 = ApprovalNotifications(config, loaded, send, AsyncMock())
    await m2.sync({'b': True}, {'b': 'B'})
    assert loaded.approval_notifications['b']['status'] == 'uncertain'
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_inflight_saved_before_network_and_cancellation(tmp_path):
    m, state, send, config = monitor(tmp_path)
    async def interrupt(**kwargs):
        assert BridgeState.load(config.bridge.state_path).approval_notifications['a']['status'] == 'sending'
        raise asyncio.CancelledError
    send.side_effect = interrupt
    with pytest.raises(asyncio.CancelledError):
        await m.sync({'a': True}, {'a': 'A'})
    assert BridgeState.load(config.bridge.state_path).approval_notifications['a']['status'] == 'sending'


def test_old_state_and_config(tmp_path):
    path = tmp_path / 'state.json'
    path.write_text('{"version":7,"threads":{}}')
    assert BridgeState.load(path).approval_notifications == {}
    assert BridgeConfig().approval_notifications
    config = tmp_path / 'config.toml'
    config.write_text('[telegram]\nbot_token="fake"\n[bridge]\napproval_notifications=false\napproval_poll_interval_seconds=15\n')
    assert not load_config(config).bridge.approval_notifications
    assert load_config(config).bridge.approval_poll_interval_seconds == 15
    for value in [0, 4, float('nan'), float('inf')]:
        with pytest.raises(ValueError):
            BridgeConfig(approval_poll_interval_seconds=value)


def test_detector_exact_host_scope_and_read_only():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required for browser adapter test')
    def row(key, host, indicator):
        return {'data-app-action-sidebar-thread-id': key, 'data-app-action-sidebar-thread-host-id': host,
                'data-sidebar-indicator': indicator}
    rows = [row('local:a', 'local', 'approval'), row('local:b', 'local', 'working'),
            row('local:other', 'local', 'approval'), row('local:c', 'remote', 'approval'),
            row('remote:d', 'local', 'approval'), row('local:a', 'local', None)]
    script = 'const rows=' + json.dumps(rows) + '; const document={querySelectorAll:()=>rows.map(r=>({getAttribute:k=>r[k]??null,click:()=>{throw Error("must not click")}}))}; console.log(JSON.stringify(' + approval_status_js(['a','b','c','d']) + '));'
    result = subprocess.run([node, '-e', script], text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) == {'a': True, 'b': False}


@pytest.mark.asyncio
async def test_client_unknown_status_and_unregistered_ids():
    client = object.__new__(CurrentDesktopClient)
    client.task_titles = {'a': 'A'}
    client._eval_json = AsyncMock(return_value={'a': True, 'other': True})
    assert await client.read_approval_statuses() == {'a': True}
    client._eval_json.return_value = None
    with pytest.raises(DesktopClientError):
        await client.read_approval_statuses()


@pytest.mark.asyncio
async def test_monitor_reads_without_input_booking_or_transcript_generation(tmp_path):
    monitor_instance, state, send, _ = monitor(tmp_path)
    app = SimpleNamespace(
        desktop=SimpleNamespace(read_approval_statuses=AsyncMock(return_value={'a': True}),
                                send_message=AsyncMock(side_effect=AssertionError('no input')),
                                ui=AsyncMock(side_effect=AssertionError('desktop is busy'))),
        routing=SimpleNamespace(titles={'a': 'Agent A'}), _approval_monitor=monitor_instance)
    await ApprovalNotificationMixin._sync_approval_notifications_once(app)
    send.assert_awaited_once()
    app.desktop.ui.assert_not_called()
    app.desktop.send_message.assert_not_called()
