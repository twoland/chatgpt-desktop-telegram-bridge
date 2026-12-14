from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from codex_telegram_bridge.config import AppConfig, BridgeConfig, DesktopConfig, TelegramConfig, load_config
from codex_telegram_bridge.state import BridgeState
from codex_telegram_bridge.telegram_api import TelegramApiError
from codex_telegram_bridge.usage_reports import UsageReports, report_text, report_entities


ZONE = ZoneInfo("America/New_York")


def stamp(value):
    return datetime.fromisoformat(value).timestamp()


def quota():
    return {"rateLimitsByLimitId": {"codex": {"primary": {
        "usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1800000000},
        "secondary": {"usedPercent": 48, "windowDurationMins": 10080}}}}


@pytest.fixture
def reporter(tmp_path):
    config = AppConfig(TelegramConfig("fake", primary_chat_id=123), DesktopConfig(), BridgeConfig(
        state_path=tmp_path / "state.json", usage_notifications=False,
        usage_reports_enabled=True, usage_reports_timezone="America/New_York"))
    state = BridgeState()
    clock = [stamp("2026-12-02T08:59:00-05:00")]
    async def save():
        state.save(config.bridge.state_path)
    r = UsageReports(config, state, send=AsyncMock(return_value=SimpleNamespace(message_id=88)),
                     save=save, read=AsyncMock(return_value=quota()), clock=lambda: clock[0])
    r.test_clock = clock
    return r


async def test_due_private_account_summary_once_and_restart(reporter):
    r = reporter
    await r.tick()
    r.read.assert_not_awaited()
    r.test_clock[0] += 60
    await r.tick()
    r.send.assert_awaited_once()
    args = r.send.call_args.kwargs
    assert args['chat_id'] == 123 and set(args) == {'chat_id', 'text', 'entities'}
    assert args['text'].startswith('Daily Codex usage check\n\nWeekly quota used: 48%')
    assert '5-hour' not in args['text']
    assert 'Average daily usage: unavailable' in args['text']
    assert 'Reset: unavailable' in args['text']
    restarted = UsageReports(r.config, BridgeState.load(r.config.bridge.state_path), send=r.send,
                             save=AsyncMock(), read=r.read, clock=r.clock)
    await restarted.tick()
    assert r.read.await_count == 1 and r.send.await_count == 1
    r.test_clock[0] = stamp('2026-12-05T11:00:00-05:00')
    await restarted.tick()
    assert r.send.await_count == 2  # One current report, no missed-day backlog.


async def test_default_off_and_independent_of_limit_alert_setting(reporter):
    r = reporter
    assert BridgeConfig().usage_reports_enabled is False
    r.config.bridge.usage_reports_enabled = False
    off = UsageReports(r.config, r.state, send=r.send, save=r.save, read=r.read)
    await off.tick()
    r.send.assert_not_awaited()
    r.read.assert_not_awaited()
    assert r.enabled and not r.config.bridge.usage_notifications


@pytest.mark.parametrize('owner', [None, -123, 0, True])
async def test_no_unpaired_or_group_destination(reporter, owner):
    r = reporter
    r.config.telegram.primary_chat_id = owner
    r.config.telegram.allowed_chat_ids = [456]
    new = UsageReports(r.config, r.state, send=r.send, save=r.save, read=r.read)
    await new.tick()
    assert not new.enabled
    r.send.assert_not_awaited()


async def test_weekday_schedule_and_timezone(reporter):
    r = reporter
    r.config.bridge.usage_reports_days = ['mon']
    r.test_clock[0] = stamp('2026-12-06T15:00:00+00:00')  # Sunday.
    await r.tick()
    r.read.assert_not_awaited()
    r.test_clock[0] = stamp('2026-12-07T13:59:00+00:00')  # 08:59 New York.
    await r.tick()
    r.read.assert_not_awaited()
    r.test_clock[0] += 60
    await r.tick()
    r.send.assert_awaited_once()


async def test_dst_skipped_time_and_repeated_hour_do_not_duplicate(reporter):
    r = reporter
    r.config.bridge.usage_reports_time = '02:30'
    r.test_clock[0] = stamp('2026-03-08T01:59:00-05:00')
    await r.tick()
    r.read.assert_not_awaited()
    r.test_clock[0] = stamp('2026-03-08T03:00:00-04:00')
    await r.tick()
    assert r.send.await_count == 1
    r.config.bridge.usage_reports_time = '01:30'
    r.test_clock[0] = stamp('2026-11-01T01:30:00-04:00')
    await r.tick()
    r.test_clock[0] = stamp('2026-11-01T01:30:00-05:00')
    await r.tick()
    assert r.send.await_count == 2


@pytest.mark.parametrize('payload', [{}, None, {'rateLimits': {'primary': {'usedPercent': None}}}])
async def test_unavailable_is_not_zero_usage(reporter, payload):
    r = reporter
    r.test_clock[0] += 60
    r.read.return_value = payload
    await r.tick()
    assert 'unavailable' in r.send.call_args.kwargs['text']
    assert '0% used' not in r.send.call_args.kwargs['text']


async def test_read_error_still_reports_unavailable_without_secret(reporter):
    r = reporter
    r.test_clock[0] += 60
    r.read.side_effect = TimeoutError('private authentication detail')
    await r.tick()
    text = r.send.call_args.kwargs['text']
    assert 'unavailable' in text and 'private authentication' not in text


async def test_safe_retry_uses_persisted_report_and_backoff(reporter):
    r = reporter
    r.test_clock[0] += 60
    r.send.side_effect = TelegramApiError('busy', retryable=True, retry_after=120)
    await r.tick()
    assert r.data['notice']['status'] == 'pending'
    await r.tick()
    assert r.send.await_count == 1
    r.test_clock[0] += 120
    r.send.side_effect = None
    await r.tick()
    assert r.send.await_count == 2 and r.read.await_count == 1
    assert r.data['notice']['message_id'] == 88


async def test_uncertain_and_interrupted_sends_are_not_replayed(reporter):
    r = reporter
    r.test_clock[0] += 60
    r.send.side_effect = TelegramApiError('timeout', uncertain=True)
    await r.tick()
    assert r.data['notice']['status'] == 'uncertain'
    r.data['notice']['status'] = 'sending'
    await r.save()
    restarted = UsageReports(r.config, BridgeState.load(r.config.bridge.state_path), send=r.send,
                             save=AsyncMock(), read=r.read, clock=r.clock)
    await restarted.tick()
    assert restarted.data['notice']['status'] == 'uncertain' and r.send.await_count == 1


async def test_old_pending_expires_and_new_owner_does_not_receive_old_data(reporter):
    r = reporter
    r.data['notice'] = {'kind': 'daily', 'date': '2026-12-01', 'status': 'pending', 'text': 'old private report'}
    await r.tick()
    assert r.data['notice']['status'] == 'expired'
    r.send.assert_not_awaited()
    r.config.telegram.primary_chat_id = 456
    new = UsageReports(r.config, r.state, send=r.send, save=r.save, read=r.read, clock=r.clock)
    assert new.data == {'owner': 456}


@pytest.mark.parametrize('kwargs', [
    {'usage_reports_time': '24:00'}, {'usage_reports_time': '9:00'},
    {'usage_reports_timezone': 'unknown/zone'}, {'usage_reports_timezone': None},
    {'usage_reports_days': []}, {'usage_reports_days': ['monday']}, {'usage_reports_days': 'mon'},
])
def test_schedule_config_validation(kwargs):
    with pytest.raises(ValueError):
        BridgeConfig(**kwargs)


def test_config_load_and_legacy_payload(tmp_path):
    p = tmp_path / 'config.toml'
    p.write_text('[telegram]\nbot_token="fake"\n[bridge]\nusage_reports_enabled=true\nusage_reports_time="18:15"\nusage_reports_timezone="Europe/London"\nusage_reports_days=["mon","fri"]\n')
    c = load_config(p).bridge
    assert c.usage_reports_enabled and c.usage_reports_days == ['mon', 'fri']
    assert c.usage_reports_time == '18:15' and c.usage_reports_timezone == 'Europe/London'
    now = datetime.fromisoformat('2026-12-02T09:00:00-05:00')
    text = report_text({'rateLimits': {'primary': {'usedPercent': 0}}}, now)
    assert 'Quota used: 0%' in text and 'Reset: unavailable' in text


async def test_reports_run_while_desktop_sync_blocked_with_limit_alerts_disabled(reporter, monkeypatch):
    import asyncio
    from codex_telegram_bridge.bridge import BridgeApp
    r = reporter
    r.config.bridge.usage_reports_time = '00:00'
    checked, syncing = asyncio.Event(), asyncio.Event()
    desktop = SimpleNamespace(start=AsyncMock(return_value=SimpleNamespace(
        page_title='Codex', page_url='app://-/', debugger_url='local')),
        wait_until_task_index_ready=AsyncMock(), close=AsyncMock())
    app = BridgeApp(r.config, r.state, desktop=desktop)
    await app.telegram.close()
    app.telegram = SimpleNamespace(get_me=AsyncMock(return_value={'id': 42}),
                                   send_message=r.send, close=AsyncMock())
    app._cleanup_stale_approval_messages = AsyncMock()
    async def blocked():
        syncing.set()
        await asyncio.Event().wait()
    app._sync_all_threads_once = blocked
    real_init = UsageReports.__init__
    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        async def read(config):
            checked.set()
            return quota()
        self.read = read
    monkeypatch.setattr(UsageReports, '__init__', init)
    runner = asyncio.create_task(app.run())
    try:
        await asyncio.wait_for(syncing.wait(), 1)
        await asyncio.wait_for(checked.wait(), 1)
        for _ in range(10):
            if r.send.await_count:
                break
            await asyncio.sleep(0)
        r.send.assert_awaited_once()
        assert 'Daily Codex usage' in r.send.call_args.kwargs['text']
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    assert not app._tasks
    desktop.close.assert_awaited_once()


def weekly_payload(used, reset, minutes=10080):
    return {'rateLimits': {'primary': {'usedPercent': used, 'resetsAt': reset,
                                       'windowDurationMins': minutes}}}


def test_requested_layout_and_elapsed_window_average():
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00').astimezone(ZONE)
    reset = now.timestamp() + 5 * 86400  # Two days of the weekly window elapsed.
    assert report_text(weekly_payload(12, reset), now) == (
        'Daily Codex usage check\n\n'
        'Weekly quota used: 12%\n'
        'Average daily usage: 6.0%\n'
        'Trend: low usage 🔵\n\n'
        'Reset: Mon 08 Jun, 12:00 EDT (in 5 days)')


@pytest.mark.parametrize('remaining, expected', [
    (6*86400+10*3600, 'in 6 days 10 hours'), (86400+3600, 'in 1 day 1 hour'),
    (3600, 'in 1 hour'), (120, 'in 2 minutes'), (30, 'in less than a minute'),
    (0, 'due now'), (-3600, 'due now'),
])
def test_reset_countdown(remaining, expected):
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    text = report_text(weekly_payload(12, now.timestamp()+remaining), now)
    assert f'({expected})' in text
    if remaining <= 0:
        assert 'Average daily usage: unavailable' in text


@pytest.mark.parametrize('remaining', [7*86400+1])
def test_average_unknown_for_inconsistent_window(remaining):
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    assert 'Average daily usage: unavailable' in report_text(weekly_payload(12, now.timestamp()+remaining), now)


def test_rate_is_elapsed_time_not_calendar_days_across_dst():
    now = datetime.fromisoformat('2026-11-02T00:00:00-05:00')
    reset = now.timestamp()+6*86400
    assert 'Average daily usage: 12.0%' in report_text(weekly_payload(12, reset), now)


def test_shared_codex_weekly_preferred_over_other_meter_and_short_window():
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    payload = {'rateLimitsByLimitId': {
        'other': {'primary': {'usedPercent': 99, 'windowDurationMins': 10080}},
        'codex': {'primary': {'usedPercent': 80, 'windowDurationMins': 300},
                  'secondary': {'usedPercent': 12, 'windowDurationMins': 10080}}}}
    text = report_text(payload, now)
    assert 'Weekly quota used: 12%' in text and '99%' not in text and '80%' not in text


@pytest.mark.parametrize('elapsed', [0, 30, 3600, 23*3600, 86400-1])
def test_average_line_hidden_during_first_full_day(elapsed):
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    text = report_text(weekly_payload(12, now.timestamp()+7*86400-elapsed), now)
    assert 'Average daily usage' not in text
    assert 'Weekly quota used: 12%\nTrend: ' in text
    assert '\n\nReset:' in text


@pytest.mark.parametrize('elapsed, expected', [(86400, '12.0%'), (86401, '12.0%'), (2*86400, '6.0%')])
def test_average_shown_from_exactly_24_hours(elapsed, expected):
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    text = report_text(weekly_payload(12, now.timestamp()+7*86400-elapsed), now)
    assert f'Average daily usage: {expected}' in text


def test_first_day_boundary_uses_elapsed_hours_across_spring_dst():
    start = datetime(2026, 3, 7, 12, tzinfo=ZONE)
    now = datetime(2026, 3, 8, 12, tzinfo=ZONE)  # 23 elapsed hours, despite new calendar date.
    assert 'Average daily usage' not in report_text(weekly_payload(12, start.timestamp()+7*86400), now)


@pytest.mark.parametrize('used, expected', [
    (39.999, 'low usage 🔵'), (40, 'on track ✅'),
    (50, 'on track ✅'), (55, 'on track ✅'), (55.001, 'high usage 🔴'),
])
def test_trend_thresholds_are_inclusive_percentage_points(used, expected):
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    # Half a week elapsed: baseline 50%, inclusive on-track band 40–55%.
    text = report_text(weekly_payload(used, now.timestamp() + 3.5 * 86400), now)
    assert f'Trend: {expected}' in text
    assert '**' not in text  # Bold is carried by native Telegram entities.
    entity, = report_entities(text)
    encoded = text.encode('utf-16-le')
    bold = encoded[entity['offset']*2:(entity['offset']+entity['length'])*2].decode('utf-16-le')
    assert entity['type'] == 'bold' and bold == f'Trend: {expected}'


def test_trend_uses_fractional_day_from_actual_reset_and_shows_on_first_day():
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    # 0.7 elapsed days: baseline 10%, on-track band 0–15%.
    text = report_text(weekly_payload(16, now.timestamp() + 6.3 * 86400), now)
    assert 'Trend: high usage 🔴' in text
    assert 'Average daily usage' not in text


@pytest.mark.parametrize('minutes, remaining', [
    (10080, 0), (10080, -1), (10080, 7*86400+1), (300, 3600),
])
def test_trend_does_not_classify_stale_inconsistent_or_short_window(minutes, remaining):
    now = datetime.fromisoformat('2026-06-03T12:00:00-04:00')
    text = report_text(weekly_payload(30, now.timestamp()+remaining, minutes), now)
    assert 'Trend: unavailable' in text


async def test_bold_entities_survive_daily_report_retry_and_restart(reporter):
    r = reporter
    r.test_clock[0] += 60
    r.send.side_effect = TelegramApiError('busy', retryable=True, retry_after=120)
    await r.tick()
    expected = r.send.call_args.kwargs
    assert expected['entities'] == report_entities(expected['text'])
    restarted_send = AsyncMock(return_value=SimpleNamespace(message_id=89))
    restarted = UsageReports(r.config, BridgeState.load(r.config.bridge.state_path),
        send=restarted_send, save=AsyncMock(), read=r.read, clock=r.clock)
    r.test_clock[0] += 120
    await restarted.tick()
    assert restarted_send.call_args.kwargs == expected
    assert r.read.await_count == 1
