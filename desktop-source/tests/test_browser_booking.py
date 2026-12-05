"""Booking safety with temporary boards; no host UI, leases, or private config."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import re
from threading import Barrier
from unittest.mock import Mock

import pytest

import codex_telegram_bridge.desktop_booking as module
from codex_telegram_bridge.desktop_booking import (
    BoardError,
    DesktopBooking,
    initialize_legacy_board,
)


NOW = datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc)
BOOT = NOW - timedelta(hours=2)
SENTINEL = "- Preserve operator notes, reservations, and unrelated history.\n"
HEADER_FIELDS = ("Status", "Owner", "Task", "Apps", "Started", "Expected finish")


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(module, "host_boot_time", lambda: None)
    path = initialize_legacy_board(tmp_path)
    path.write_text(path.read_text() + SENTINEL)
    return tmp_path


def browser(home, owner="script:browser-a", name="chrome", **kwargs):
    return DesktopBooking(owner, home, mode="browser-only", browser=name, **kwargs)


def app(home, owner="script:telegram", **kwargs):
    return DesktopBooking(owner, home, browser_compatible=True, apps="ChatGPT", **kwargs)


def field(text, name):
    matches = re.findall(rf"^{re.escape(name)}: (.*)$", text, re.M)
    assert len(matches) == 1, (name, matches)
    return matches[0]


def header(text):
    return {key: field(text, key) for key in HEADER_FIELDS}


def board(home):
    return home / "desktop-control.md"


def replace_field(home, name, value):
    text = board(home).read_text()
    assert len(re.findall(rf"^{re.escape(name)}: ", text, re.M)) == 1
    board(home).write_text(re.sub(rf"^{re.escape(name)}: .*$", lambda _: f"{name}: {value}", text, flags=re.M))


def claims(home):
    return json.loads(field(board(home).read_text(), "Browser-only claims"))


def replace_claims(home, value):
    replace_field(home, "Browser-only claims", json.dumps(value, separators=(",", ":")))


def test_old_board_needs_no_extra_fields_for_default_desktop(home):
    original = board(home).read_text()
    assert "Browser-only claims:" not in original
    assert "Browser-compatible:" not in original
    booking = DesktopBooking("script:exclusive", home)
    assert booking.try_claim()
    booking.verify()
    booking.release()
    text = board(home).read_text()
    assert header(text) == header(original)
    assert SENTINEL in text


def test_browser_claim_keeps_desktop_slot_and_unrelated_history_unchanged(home):
    original = board(home).read_text()
    booking = browser(home, task="Candidate review", estimate_seconds=120)
    assert booking.try_claim()
    booking.verify()
    assert header(board(home).read_text()) == header(original)
    booking.release()
    assert header(board(home).read_text()) == header(original)
    assert SENTINEL in board(home).read_text()


@pytest.mark.parametrize("first_name,second_name,second_allowed", [
    ("chrome", "chrome", False),
    ("chrome", "safari", True),
    ("safari", "chrome", True),
])
def test_browser_concurrency_by_browser_identity(home, first_name, second_name, second_allowed):
    first = browser(home, name=first_name)
    second = browser(home, "script:browser-b", second_name)
    assert first.try_claim()
    assert second.try_claim() is second_allowed
    first.verify()
    if second_allowed:
        second.verify()
        first.release()
        second.verify()
        second.release()
    else:
        first.release()
        assert second.try_claim()
        second.release()


@pytest.mark.parametrize("browser_first", [True, False])
def test_compatible_app_and_browser_coexist_in_either_order(home, browser_first):
    browser_booking, app_booking = browser(home), app(home)
    first, second = (browser_booking, app_booking) if browser_first else (app_booking, browser_booking)
    assert first.try_claim()
    assert second.try_claim()
    browser_booking.verify()
    app_booking.verify()
    text = board(home).read_text()
    assert field(text, "Status") == "BUSY"
    assert field(text, "Owner") == app_booking.owner
    assert field(text, "Browser-compatible") == "yes"
    first.release()
    second.verify()
    second.release()
    assert field(board(home).read_text(), "Status") == "FREE"


@pytest.mark.parametrize("browser_first", [True, False])
def test_default_full_desktop_and_browser_exclude_each_other(home, browser_first):
    browser_booking = browser(home)
    exclusive = DesktopBooking("script:exclusive", home)
    first, second = (browser_booking, exclusive) if browser_first else (exclusive, browser_booking)
    assert first.try_claim()
    assert not second.try_claim()
    first.verify()
    first.release()
    assert second.try_claim()
    second.verify()
    second.release()


def test_compatible_desktop_slot_is_still_exclusive_between_app_owners(home):
    first, second = app(home), app(home, "script:other-app")
    assert first.try_claim()
    assert not second.try_claim()
    first.verify()
    first.release()
    assert second.try_claim()
    second.release()


def test_browser_release_preserves_other_browser_and_held_desktop_exactly(home):
    chrome = browser(home)
    safari = browser(home, "script:safari", "safari")
    telegram = app(home)
    assert chrome.try_claim() and safari.try_claim() and telegram.try_claim()
    desktop_header = header(board(home).read_text())
    chrome.release()
    assert header(board(home).read_text()) == desktop_header
    safari.verify()
    telegram.verify()
    assert not browser(home, "script:safari-waiter", "safari").try_claim()
    assert browser(home, "script:chrome-next").try_claim()


def test_compatible_app_release_preserves_live_browser_and_default_exclusion(home):
    chrome, telegram = browser(home), app(home)
    assert chrome.try_claim() and telegram.try_claim()
    telegram.release()
    chrome.verify()
    assert not DesktopBooking("script:exclusive", home).try_claim()
    chrome.release()


@pytest.mark.parametrize("action", ["verify", "release"])
@pytest.mark.parametrize("owner,name", [
    ("script:impostor", "chrome"),
    ("script:browser-a", "safari"),
    ("script:impostor", "safari"),
])
def test_browser_actions_require_exact_owner_and_browser(home, action, owner, name):
    actual = browser(home)
    assert actual.try_claim()
    original = board(home).read_bytes()
    with pytest.raises(BoardError):
        getattr(browser(home, owner, name), action)()
    assert board(home).read_bytes() == original
    actual.verify()


def test_browser_owner_cannot_release_desktop_slot_with_same_label(home):
    actual = browser(home)
    assert actual.try_claim()
    original = board(home).read_bytes()
    with pytest.raises(BoardError):
        DesktopBooking(actual.owner, home).release()
    assert board(home).read_bytes() == original
    actual.verify()


def test_same_owner_browser_claim_is_not_silently_readopted(home):
    original = browser(home)
    assert original.try_claim()
    before = board(home).read_bytes()
    with pytest.raises(BoardError):
        browser(home).try_claim()
    assert board(home).read_bytes() == before
    original.verify()


def test_same_owner_can_hold_distinct_browsers_and_release_only_one(home):
    chrome, safari = browser(home), browser(home, name="safari")
    assert chrome.try_claim() and safari.try_claim()
    chrome.release()
    safari.verify()
    with pytest.raises(BoardError):
        chrome.verify()
    safari.release()


@pytest.mark.parametrize("other_mode", ["browser-only", "desktop"])
def test_elapsed_browser_estimate_never_expires_same_boot_owner(home, monkeypatch, other_mode):
    monkeypatch.setattr(module, "host_boot_time", lambda: BOOT)
    live = browser(home, estimate_seconds=1)
    assert live.try_claim()

    class Later(Clock):
        @classmethod
        def now(cls, tz=None):
            later = NOW + timedelta(days=7)
            return later.replace(tzinfo=None) if tz is None else later.astimezone(tz)

    monkeypatch.setattr(module, "datetime", Later)
    contender = DesktopBooking("script:contender", home, mode=other_mode)
    assert not contender.try_claim()
    live.verify()


@pytest.mark.parametrize("started", ["none", "2026-12-01T00:00:00", "unknown"])
def test_unknown_full_desktop_claim_is_never_assumed_browser_compatible(home, started):
    replace_field(home, "Status", "BUSY")
    replace_field(home, "Owner", "Human or unknown agent")
    replace_field(home, "Started", started)
    original_header = header(board(home).read_text())
    assert not browser(home).try_claim()
    assert header(board(home).read_text()) == original_header


@pytest.mark.parametrize("mode", ["browser-only", "desktop"])
def test_same_boot_full_desktop_owner_not_stolen_even_when_estimate_is_old(home, monkeypatch, mode):
    monkeypatch.setattr(module, "host_boot_time", lambda: BOOT)
    owner = DesktopBooking("script:exclusive", home, estimate_seconds=1)
    assert owner.try_claim()
    replace_field(home, "Expected finish", (NOW - timedelta(days=1)).isoformat())
    before = header(board(home).read_text())
    assert not DesktopBooking("script:waiter", home, mode=mode).try_claim()
    assert header(board(home).read_text()) == before
    owner.verify()


def test_browser_mode_never_writes_or_calls_cli_for_generated_view(home, monkeypatch):
    generated = "Generated by `board`. Do not edit; run `board help`.\n"
    board(home).write_text(generated)
    command = Mock(side_effect=AssertionError("Browser mode has no installed CLI protocol"))
    monkeypatch.setattr(module.subprocess, "run", command)
    booking = browser(home)
    for action in (booking.try_claim, booking.verify, booking.release):
        with pytest.raises(BoardError):
            action()
        assert board(home).read_text() == generated
    booking.cancel_reservation()  # Browser mode has no full-desktop queue row.
    assert board(home).read_text() == generated
    command.assert_not_called()


def test_compatible_app_does_not_deadlock_behind_full_desktop_browser_waiter(home):
    chrome = browser(home)
    exclusive = DesktopBooking("script:exclusive-waiter", home)
    telegram = app(home)
    assert chrome.try_claim()
    assert not exclusive.try_claim()
    queued = next(line for line in board(home).read_text().splitlines()
                  if "| script:exclusive-waiter | NEXT |" in line)
    assert telegram.try_claim()
    chrome.verify()
    telegram.verify()
    assert queued in board(home).read_text()
    telegram.release()
    chrome.verify()
    assert not exclusive.try_claim()
    chrome.release()
    assert exclusive.try_claim()
    exclusive.release()


def test_compatible_app_waiters_keep_fifo_while_browser_is_held(home):
    chrome = browser(home)
    first = app(home, "script:app-first")
    second = app(home, "script:app-second")
    newcomer = app(home, "script:app-newcomer")
    assert chrome.try_claim() and first.try_claim()
    assert not second.try_claim()
    first.release()
    assert not newcomer.try_claim()
    assert second.try_claim()
    chrome.verify()
    second.release()
    assert newcomer.try_claim()
    chrome.verify()
    newcomer.release()
    chrome.release()


@pytest.mark.parametrize("mode", ["browser-only", "desktop"])
def test_only_kernel_proven_prior_boot_browser_claim_is_recovered(home, monkeypatch, mode):
    old = browser(home, "script:old-browser", "chrome")
    current = browser(home, "script:current-browser", "safari")
    assert old.try_claim() and current.try_claim()
    before = claims(home)
    before[0]["started"] = (BOOT - timedelta(seconds=1)).isoformat()
    before[0]["expected_finish"] = "2099-01-01T00:00:00+00:00"
    replace_claims(home, before)
    monkeypatch.setattr(module, "host_boot_time", lambda: BOOT)
    newcomer = DesktopBooking("script:newcomer", home, mode=mode)
    assert newcomer.try_claim() is (mode == "browser-only")
    after = claims(home)
    assert not any(record["owner"] == old.owner for record in after)
    assert next(record for record in after if record["owner"] == current.owner) == before[1]
    current.verify()
    assert "Recovered prior-boot browser-only claims" in board(home).read_text()


def test_kernel_boundary_recovers_same_owner_from_previous_boot(home, monkeypatch):
    old = browser(home)
    assert old.try_claim()
    records = claims(home)
    records[0]["started"] = (BOOT - timedelta(seconds=1)).isoformat()
    replace_claims(home, records)
    monkeypatch.setattr(module, "host_boot_time", lambda: BOOT)
    replacement = browser(home)
    assert replacement.try_claim()
    replacement.verify()
    assert claims(home)[0]["started"] == NOW.isoformat()
    replacement.release()


@pytest.mark.parametrize("started", [
    "unknown", "2026-12-01T00:00:00", BOOT.isoformat(), NOW.isoformat(),
])
def test_unknown_or_same_boot_browser_start_never_recovered(home, monkeypatch, started):
    live = browser(home)
    assert live.try_claim()
    records = claims(home)
    records[0]["started"] = started
    records[0]["expected_finish"] = (NOW - timedelta(days=7)).isoformat()
    replace_claims(home, records)
    monkeypatch.setattr(module, "host_boot_time", lambda: BOOT)
    original = board(home).read_bytes()
    assert not browser(home, "script:waiter").try_claim()
    assert board(home).read_bytes() == original
    live.verify()


def test_absent_kernel_boot_evidence_never_recovers_old_browser_record(home):
    live = browser(home)
    assert live.try_claim()
    records = claims(home)
    records[0]["started"] = "2000-01-01T00:00:00+00:00"
    records[0]["expected_finish"] = "2000-01-01T00:01:00+00:00"
    replace_claims(home, records)
    original = board(home).read_bytes()
    assert not browser(home, "script:waiter").try_claim()
    assert board(home).read_bytes() == original


@pytest.mark.parametrize("kind", [
    "invalid_json", "not_list", "not_record", "missing_key", "extra_key",
    "non_string", "empty_owner", "noncanonical_browser", "duplicate_browser",
    "duplicate_field", "duplicate_json_owner", "newline_owner",
])
@pytest.mark.parametrize("action", ["try_claim", "verify", "release"])
def test_malformed_browser_state_is_rejected_without_rewriting(home, kind, action):
    live = browser(home)
    assert live.try_claim()
    records = claims(home)
    if kind == "invalid_json":
        replace_field(home, "Browser-only claims", "not-json")
    elif kind == "not_list":
        replace_claims(home, {})
    elif kind == "not_record":
        replace_claims(home, [None])
    elif kind == "missing_key":
        del records[0]["started"]
        replace_claims(home, records)
    elif kind == "extra_key":
        records[0]["unexpected"] = "unknown"
        replace_claims(home, records)
    elif kind == "non_string":
        records[0]["owner"] = 7
        replace_claims(home, records)
    elif kind == "empty_owner":
        records[0]["owner"] = " "
        replace_claims(home, records)
    elif kind == "noncanonical_browser":
        records[0]["browser"] = "Google Chrome"
        replace_claims(home, records)
    elif kind == "duplicate_browser":
        records.append({**records[0], "owner": "script:other"})
        replace_claims(home, records)
    elif kind == "duplicate_field":
        board(home).write_text(board(home).read_text().replace(
            "## Reservations", "Browser-only claims: []\n## Reservations", 1))
    elif kind == "duplicate_json_owner":
        # Duplicate JSON keys are ambiguous even when a parser keeps the last.
        raw = json.dumps(records, separators=(",", ":"))
        raw = raw.replace('"owner":', '"owner":"script:other","owner":', 1)
        replace_field(home, "Browser-only claims", raw)
    elif kind == "newline_owner":
        records[0]["owner"] += "\nscript:other"
        replace_claims(home, records)
    original = board(home).read_bytes()
    with pytest.raises(BoardError):
        getattr(live, action)()
    assert board(home).read_bytes() == original


def test_missing_space_in_browser_claim_field_cannot_hide_an_existing_owner(home):
    live = browser(home)
    assert live.try_claim()
    board(home).write_text(board(home).read_text().replace("Browser-only claims: ", "Browser-only claims:", 1))
    original = board(home).read_bytes()
    with pytest.raises(BoardError):
        browser(home, "script:contender").try_claim()
    assert board(home).read_bytes() == original


@pytest.mark.parametrize("action", ["try_claim", "verify"])
def test_duplicate_browser_compatibility_fields_fail_closed_even_when_desktop_free(home, action):
    live = browser(home)
    assert live.try_claim()
    board(home).write_text(board(home).read_text().replace(
        "## Reservations", "Browser-compatible: yes\nBrowser-compatible: no\n## Reservations", 1))
    original = board(home).read_bytes()
    booking = browser(home, "script:contender", "safari") if action == "try_claim" else live
    with pytest.raises(BoardError):
        getattr(booking, action)()
    assert board(home).read_bytes() == original


def test_malformed_browser_state_is_checked_before_prior_boot_desktop_recovery(home, monkeypatch):
    live = browser(home)
    assert live.try_claim()
    replace_field(home, "Browser-only claims", "not-json")
    replace_field(home, "Status", "BUSY")
    replace_field(home, "Owner", "script:old-desktop")
    replace_field(home, "Started", (BOOT - timedelta(seconds=1)).isoformat())
    monkeypatch.setattr(module, "host_boot_time", lambda: BOOT)
    original = board(home).read_bytes()
    with pytest.raises(BoardError):
        browser(home, "script:contender").try_claim()
    assert board(home).read_bytes() == original


@pytest.mark.parametrize("apps", ["Chrome", "Google Chrome", "ChatGPT, Safari", "Browser", "all", "none", "unknown"])
def test_browser_compatibility_rejects_browser_or_unknown_app_scope(home, apps):
    with pytest.raises((BoardError, ValueError)):
        DesktopBooking("script:mis-scoped", home, browser_compatible=True, apps=apps)


@pytest.mark.parametrize("changed_apps", ["Chrome", "ChatGPT, Safari", "unknown"])
def test_compatible_desktop_scope_change_blocks_both_browser_and_app_verification(home, changed_apps):
    chrome, telegram = browser(home), app(home)
    assert chrome.try_claim() and telegram.try_claim()
    replace_field(home, "Apps", changed_apps)
    original = board(home).read_bytes()
    with pytest.raises(BoardError):
        chrome.verify()
    with pytest.raises(BoardError):
        telegram.verify()
    assert board(home).read_bytes() == original


@pytest.mark.parametrize("first_kind,second_kind,expected", [
    ("browser-only", "browser-only", [False, True]),
    ("browser-only", "desktop", [False, True]),
    ("browser-only", "compatible", [True, True]),
])
def test_contending_claims_are_serialized_under_the_existing_edit_lock(home, first_kind, second_kind, expected):
    def make(kind, owner):
        return app(home, owner) if kind == "compatible" else DesktopBooking(owner, home, mode=kind)

    bookings = [make(first_kind, "script:contender-a"), make(second_kind, "script:contender-b")]
    barrier = Barrier(2)

    def claim(booking):
        barrier.wait(timeout=3)
        return booking.try_claim()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(claim, bookings))
    assert sorted(outcomes) == expected
    for booking, claimed in zip(bookings, outcomes):
        if claimed:
            booking.verify()
    for booking, claimed in zip(bookings, outcomes):
        if claimed:
            booking.release()
    assert field(board(home).read_text(), "Status") == "FREE"


async def test_bridge_explicitly_uses_compatible_app_booking(home, monkeypatch):
    import codex_telegram_bridge.local_mode as local_mode

    observed = []

    def temporary_booking(owner, **kwargs):
        observed.append(kwargs)
        return DesktopBooking(owner, home, **kwargs)

    monkeypatch.setattr(local_mode, "DesktopBooking", temporary_booking)
    client = local_mode.SharedDesktopClient(
        task_titles={}, app_path=home, remote_debugging_port=9229,
        user_data_dir=home, launch_timeout_seconds=1,
        send_ack_timeout_seconds=1, poll_interval_seconds=.01,
    )
    chrome = browser(home)
    try:
        assert observed[0].get("browser_compatible") is True
        assert chrome.try_claim()
        async with client.ui():
            chrome.verify()
            client.booking.verify()
        chrome.verify()
        chrome.release()
    finally:
        await client.close()
