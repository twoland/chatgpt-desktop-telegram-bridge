"""Cooperative desktop leases through an installed CLI or explicit legacy board."""
from __future__ import annotations

import asyncio
import fcntl
import json
import math
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile


class BoardError(RuntimeError):
    pass


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate browser claim field")
        result[key] = value
    return result


@lru_cache(maxsize=1)
def host_boot_time():
    """Read the kernel's boot boundary; elapsed lease estimates are not expiry."""
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True, text=True, timeout=2, check=True,
        )
        match = re.match(r"\{\s*sec\s*=\s*(\d+),\s*usec\s*=\s*(\d+)\s*\}", result.stdout)
        if not match or not 0 <= int(match[2]) < 1_000_000:
            return None
        boot = datetime.fromtimestamp(int(match[1]), timezone.utc).replace(microsecond=int(match[2]))
        return boot if boot <= datetime.now(timezone.utc) else None
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None


def aware_timestamp(value):
    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp if timestamp.tzinfo is not None else None
    except ValueError:
        return None


LEGACY_BOARD = """# Desktop Control
## Current use
Status: FREE
Owner: none
Task: none
Apps: none
Started: none
Expected finish: none
Updated: never
## Reservations
| Requested at | Owner | Slot | Task | Apps | Estimate |
| --- | --- | --- | --- | --- | --- |
## Messages
- All desktop users must claim before interaction and release when finished.
"""


def initialize_legacy_board(home=None):
    """Explicit operator setup only; never replace an existing coordination board."""
    home = Path(home) if home is not None else Path.home()
    if (home / ".local/bin/board").exists():
        raise BoardError("Use the installed board CLI's setup; do not replace its generated view")
    with (home / ".desktop-control.edit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = home / "desktop-control.md"
        with path.open("x") as handle:
            os.chmod(path, 0o600)
            handle.write(LEGACY_BOARD)
    return path


class DesktopBooking:
    def __init__(self, owner: str, home: Path | None = None, *, mode="desktop",
                 browser="chrome", browser_compatible=False, apps="ChatGPT",
                 task=None, estimate_seconds=60):
        if mode not in {"desktop", "browser-only"}:
            raise ValueError("Booking mode must be desktop or browser-only")
        if not isinstance(owner, str) or not owner.strip() or any(c in owner for c in "\n\r|"):
            raise ValueError("A booking requires a single-line owner")
        if (type(estimate_seconds) not in {int, float} or not math.isfinite(estimate_seconds)
                or estimate_seconds <= 0):
            raise ValueError("Booking estimate must be positive")
        if type(browser_compatible) is not bool:
            raise ValueError("Browser compatibility must be explicit")
        home = home or Path.home()
        self.owner = owner
        self.mode = mode
        self.browser = self.browser_name(browser)
        self.browser_compatible = browser_compatible
        self.apps = apps
        self.task = task or ("Browser work" if mode == "browser-only" else "Telegram delivery")
        if any(not isinstance(value, str) or not value.strip() or any(c in value for c in "\n\r|")
               for value in (self.apps, self.task)):
            raise ValueError("Booking app and task must be single-line text")
        self.estimate_seconds = estimate_seconds
        if browser_compatible and not self.non_browser_apps(apps):
            raise ValueError("Browser-compatible desktop work must target non-browser apps")
        self.board = home / "desktop-control.md"
        self.lock = home / ".desktop-control.edit.lock"
        self.board_command = home / ".local/bin/board"
        self._using_cli = False
        self._cli_claimed = False

    @staticmethod
    def browser_name(value):
        if not isinstance(value, str):
            raise ValueError("Browser must be a name")
        value = value.strip().casefold()
        aliases = {"google chrome": "chrome", "com.google.chrome": "chrome",
                   "microsoft edge": "edge", "msedge": "edge",
                   "brave browser": "brave"}
        value = aliases.get(value, value)
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", value):
            raise ValueError("Use a canonical browser name such as chrome")
        return value

    @staticmethod
    def non_browser_apps(value):
        if not isinstance(value, str) or not value.strip():
            return False
        value = value.strip().casefold()
        if value in {"none", "all", "desktop", "*", "unknown"}:
            return False
        return not re.search(r"chrome|chromium|firefox|safari|edge|brave|opera|vivaldi|browser", value)

    @staticmethod
    def optional_field(text, name, default=None):
        lines = re.findall(rf"^[ \t]*{re.escape(name)}\b[^\n]*$", text, re.M)
        if len(lines) > 1:
            raise BoardError(f"Ambiguous board field: {name}")
        if not lines:
            return default
        prefix = f"{name}: "
        if not lines[0].startswith(prefix):
            raise BoardError(f"Malformed board field: {name}")
        return lines[0][len(prefix):]

    @classmethod
    def browser_compatibility(cls, text):
        value = cls.optional_field(text, "Browser-compatible", "no")
        if value not in {"yes", "no"}:
            raise BoardError("Unrecognized browser compatibility")
        return value == "yes"

    @classmethod
    def browser_claims(cls, text):
        raw = cls.optional_field(text, "Browser-only claims", "[]")
        try:
            claims = json.loads(raw, object_pairs_hook=unique_json_object)
        except (ValueError, TypeError) as exc:
            raise BoardError("Cannot safely read browser-only claims") from exc
        if not isinstance(claims, list):
            raise BoardError("Browser-only claims must be a list")
        browsers = set()
        for claim in claims:
            if (not isinstance(claim, dict) or set(claim) !=
                    {"owner", "browser", "task", "started", "expected_finish"}
                    or any(not isinstance(v, str) or not v.strip() or any(c in v for c in "\n\r|")
                           for v in claim.values())):
                raise BoardError("Unrecognized browser-only claim")
            try:
                browser = cls.browser_name(claim["browser"])
            except ValueError as exc:
                raise BoardError("Unrecognized browser-only claim") from exc
            if browser != claim["browser"] or browser in browsers:
                raise BoardError("Duplicate or noncanonical browser-only claim")
            browsers.add(browser)
        return claims

    def browser_slot_available(self, text):
        compatible = self.browser_compatibility(text)
        status, owner = self.field(text, "Status"), self.field(text, "Owner")
        if status == "FREE":
            if owner not in {"none", "—", ""}:
                raise BoardError("FREE board still has an owner; manual review needed")
            return True
        if status != "BUSY" or owner in {"none", "—", ""}:
            raise BoardError("Unknown desktop ownership; manual review needed")
        if owner == self.owner:
            return True
        return compatible and self.non_browser_apps(self.field(text, "Apps"))

    def recover_browser_before_boot(self, text):
        claims = self.browser_claims(text)
        self.browser_compatibility(text)
        boot = host_boot_time()
        if boot is None:
            return text
        retained = [c for c in claims if not (
            (started := aware_timestamp(c["started"])) is not None and started < boot)]
        if len(retained) != len(claims):
            self.write(text, "Recovered prior-boot browser-only claims; same-boot claims preserved.",
                       **{"Browser-only claims": json.dumps(retained, separators=(",", ":"))})
            return self.board.read_text()
        return text

    def try_claim_browser(self):
        if self.uses_cli():
            raise BoardError("Browser-only mode cannot edit an installed coordinator's generated view")
        with self.edit() as text:
            text = self.recover_before_boot(text)
            text = self.recover_browser_before_boot(text)
            claims = self.browser_claims(text)
            for claim in claims:
                if claim["browser"] == self.browser:
                    if claim["owner"] == self.owner:
                        raise BoardError("An earlier browser booking is still held; review before recovery")
                    return False
            if not self.browser_slot_available(text):
                return False
            now = datetime.now(timezone.utc)
            # Preserve the existing desktop queue and scheduled windows. A new
            # browser task must not jump an already waiting desktop operation.
            for _, cells in self.reservations(text):
                if cells[1] == self.owner:
                    continue
                if cells[2] == "NEXT":
                    return False
                try:
                    start, end = [datetime.fromisoformat(v.strip()) for v in cells[2].split("/")]
                    if start.tzinfo is None or end.tzinfo is None or end <= start:
                        return False
                except ValueError:
                    return False
                if start <= now + timedelta(seconds=90):
                    return False
            claims.append({"owner": self.owner, "browser": self.browser, "task": self.task,
                           "started": now.isoformat(),
                           "expected_finish": (now + timedelta(seconds=self.estimate_seconds)).isoformat()})
            self.write(text, f"CLAIM browser-only — {self.browser}; desktop remains available.",
                       **{"Browser-only claims": json.dumps(claims, separators=(",", ":"))})
            return True

    def verify_browser(self):
        if self.uses_cli():
            raise BoardError("Browser-only mode cannot edit an installed coordinator's generated view")
        with self.edit() as text:
            claims = self.browser_claims(text)
            if not any(c["browser"] == self.browser and c["owner"] == self.owner for c in claims):
                raise BoardError("Browser ownership changed; stopping browser interaction")
            if not self.browser_slot_available(text):
                raise BoardError("Exclusive desktop work is active; stop browser interaction")
            self.reservations(text)

    def release_browser(self):
        if self.uses_cli():
            raise BoardError("Browser-only mode cannot edit an installed coordinator's generated view")
        with self.edit() as text:
            claims = self.browser_claims(text)
            self.browser_compatibility(text)
            retained = [c for c in claims if not (c["browser"] == self.browser and c["owner"] == self.owner)]
            if len(retained) == len(claims):
                raise BoardError("Cannot release a browser owned by someone else")
            self.write(text, f"RELEASE browser-only — {self.browser}; other claims preserved.",
                       **{"Browser-only claims": json.dumps(retained, separators=(",", ":"))})

    def uses_cli(self):
        # The installed board is a generated view of SQLite, not a writable
        # Markdown protocol. Once detected, never fall back to editing its view.
        try:
            text = self.board.read_text()
        except FileNotFoundError as exc:
            raise BoardError("Desktop board is missing. See README setup before using the desktop") from exc
        if text.startswith("Generated by `board`."):
            self._using_cli = True
        return self._using_cli

    def cli_owner(self):
        match = re.fullmatch(r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}) /([A-Za-z0-9._/-]+)", self.owner)
        if match:
            # Match the board's migration of the relay's legacy thread label.
            return f"codex:{match[1][-8:]}/{match[2]}"
        if re.fullmatch(r"(?:codex|claude|script|human):[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", self.owner):
            return self.owner
        raise BoardError("Cannot map relay identity to the installed board")

    def cli(self, *arguments, allow_refusal=False):
        environment = {**os.environ, "BOARD_OWNER": self.cli_owner()}
        try:
            result = subprocess.run(
                [str(self.board_command), *arguments, "--json"],
                env=environment, capture_output=True, text=True, timeout=5,
            )
            response = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise BoardError("Installed board unavailable; desktop interaction stopped") from exc
        if (not isinstance(response, dict) or response.get("code") != result.returncode
                or result.returncode not in ({0, 2} if allow_refusal else {0})):
            raise BoardError("Installed board refused the operation; check board status")
        if result.returncode == 0 and response.get("ok") is not True:
            raise BoardError("Installed board did not confirm the operation")
        return response

    def cli_leases(self):
        data = self.cli("status", "desktop").get("data", {})
        leases = data.get("leases")
        if not isinstance(leases, list) or data.get("maintenance_errors") or data.get("unreadable"):
            raise BoardError("Cannot safely verify installed desktop board")
        return leases

    def try_claim_cli(self):
        if any(lease.get("owner") == self.cli_owner() for lease in self.cli_leases()):
            raise BoardError("An earlier bridge booking is still BUSY; review before recovery")
        response = self.cli("claim", "desktop", "--task", "Deliver Telegram input",
                            "--apps", "ChatGPT", "--est", "60s", "--lease", "2m", allow_refusal=True)
        if response["code"] == 2:
            self.cli("queue", "desktop", "--task", "Deliver Telegram input")
            return False
        self._cli_claimed = True
        self.verify()
        return True

    @contextmanager
    def edit(self):
        with self.lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            text = self.board.read_text()
            if text.startswith("Generated by `board`."):
                self._using_cli = True
                raise BoardError("Desktop board migrated; retry through the installed board CLI")
            yield text

    @staticmethod
    def field(text, name):
        values = re.findall(rf"^{re.escape(name)}: (.*)$", text, re.M)
        if len(values) != 1:
            raise BoardError(f"Ambiguous or missing board field: {name}")
        return values[0]

    @staticmethod
    def reservations(text):
        if text.count("## Reservations") != 1 or text.count("## Messages") != 1:
            raise BoardError("Cannot safely read desktop reservations")
        section = text.split("## Reservations", 1)[1].split("## Messages", 1)[0]
        rows = []
        for line in section.splitlines():
            if not line.startswith("|"):
                continue
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if cells[0] == "Requested at" or all(set(c) <= {"-", ":", " "} for c in cells):
                continue
            if len(cells) != 6:
                raise BoardError("Unrecognized desktop reservation")
            rows.append((line, cells))
        return rows

    def write(self, text, message, **fields):
        now = datetime.now(timezone.utc).isoformat()
        for name, value in {**fields, "Updated": now}.items():
            if name in {"Browser-only claims", "Browser-compatible"} and self.optional_field(text, name) is None:
                self.field(text, "Updated")
                text = re.sub(r"^Updated: .*$", lambda m: m[0] + f"\n{name}: {value}", text, count=1, flags=re.M)
            else:
                self.field(text, name)
                text = re.sub(rf"^{re.escape(name)}: .*$", lambda _: f"{name}: {value}", text, flags=re.M)
        text = text.rstrip() + f"\n\n- {now} — {self.owner}: {message}\n"
        with NamedTemporaryFile("w", dir=self.board.parent, delete=False) as handle:
            handle.write(text)
            temporary = Path(handle.name)
        temporary.chmod(self.board.stat().st_mode & 0o777)
        temporary.replace(self.board)

    def recover_before_boot(self, text):
        """Under the edit lock, retire only coordination state from a prior boot.

        A timeout or missed estimate never authorizes taking another owner's
        desktop. A verified host reboot does: no prior-boot UI operation survived.
        Keep scheduled windows that still extend beyond boot and ambiguous rows.
        Installed board CLI leases remain exclusively under that CLI's control.
        """
        # Validate additive ownership metadata before any recovery write. A
        # malformed browser claim must never be silently treated as absent.
        self.browser_claims(text)
        self.browser_compatibility(text)
        boot = host_boot_time()
        if boot is None:
            return text
        status, owner = self.field(text, "Status"), self.field(text, "Owner")
        recovering_claim = False
        if status == "BUSY":
            started = aware_timestamp(self.field(text, "Started"))
            recovering_claim = started is not None and started < boot and owner not in {"none", "—", ""}
        elif status != "FREE" or owner not in {"none", "—", ""}:
            return text
        # Updated is board-wide: a new waiter's reservation can update it even
        # while the held claim itself still dates from the previous boot.
        rows = self.reservations(text)
        removed = 0
        for line, cells in rows:
            requested = aware_timestamp(cells[0])
            if requested is None or requested >= boot:
                continue
            expired = cells[2] == "NEXT"
            if not expired:
                window = cells[2].split("/")
                if len(window) == 2:
                    start, end = [aware_timestamp(v.strip()) for v in window]
                    expired = start is not None and end is not None and start < end <= boot
            if expired:
                text = text.replace(line + "\n", "", 1)
                removed += 1
        if recovering_claim:
            self.write(text, f"Recovered prior-boot desktop coordination; previous owner {owner}; "
                       f"removed {removed} obsolete reservations; kernel boot {boot.isoformat()}.",
                       Status="FREE", Owner="none", Task="none", Apps="none", Started="none",
                       **{"Expected finish": "none", "Browser-compatible": "no"})
            return self.board.read_text()
        if removed:
            # Pruning obsolete queue entries must never release a live or
            # unverifiable claim, including one with an elapsed finish estimate.
            self.write(text, f"Removed {removed} prior-boot desktop reservations; current claim preserved.")
            return self.board.read_text()
        return text

    def try_claim(self):
        if self.mode == "browser-only":
            return self.try_claim_browser()
        if self.uses_cli():
            return self.try_claim_cli()
        with self.edit() as text:
            text = self.recover_before_boot(text)
            text = self.recover_browser_before_boot(text)
            status = self.field(text, "Status")
            owner = self.field(text, "Owner")
            if status not in {"BUSY", "FREE"}:
                raise BoardError("Unknown desktop status; manual review needed")
            if status == "FREE" and owner not in {"none", "—", ""}:
                raise BoardError("FREE board still has an owner; manual review needed")
            # An old claim, even with this same owner, must not be treated as expired.
            if status == "BUSY" and owner == self.owner:
                raise BoardError("An earlier bridge booking is still BUSY; review before recovery")
            rows = self.reservations(text)
            now = datetime.now(timezone.utc)
            next_rows = [cells for _, cells in rows if cells[2] == "NEXT"]
            eligible = status == "FREE" and (not next_rows or next_rows[0][1] == self.owner)
            browser_claims = self.browser_claims(text)
            if (self.browser_compatible and status == "FREE" and browser_claims and next_rows
                    and next_rows[0][1] != self.owner):
                first = next_rows[0]
                # A full-desktop waiter cannot proceed while another owner has
                # the browser. It must not prevent independent Codex delivery.
                # Preserve FIFO for compatible waiters and a browser owner's
                # own requested desktop upgrade.
                browser_owners = {c["owner"] for c in browser_claims}
                if first[1] not in browser_owners and not first[3].endswith(" [browser-compatible]"):
                    eligible = True
            if not self.browser_compatible and any(c["owner"] != self.owner for c in browser_claims):
                eligible = False
            for _, cells in rows:
                if cells[2] == "NEXT":
                    continue
                try:
                    start, end = [datetime.fromisoformat(v.strip()) for v in cells[2].split("/")]
                    if start.tzinfo is None or end.tzinfo is None or end <= start:
                        raise ValueError
                except ValueError:
                    eligible = False  # Unrecognized formats require coordination.
                    continue
                if start <= now + timedelta(seconds=90):
                    eligible = False  # Includes missed windows: never silently take over.
            if not eligible:
                if not any(cells[1] == self.owner for _, cells in rows):
                    queue_task = self.task + (" [browser-compatible]" if self.browser_compatible else "")
                    row = f"| {now.isoformat()} | {self.owner} | NEXT | {queue_task} | {self.apps} | {self.estimate_seconds} seconds |\n\n"
                    text = text.replace("## Messages", row + "## Messages", 1)
                    self.write(text, "Reserved NEXT for Telegram delivery; waiting for desktop to be free.")
                return False
            for line, cells in rows:
                if cells[1] == self.owner:
                    text = text.replace(line + "\n", "", 1)
            self.write(text, f"CLAIM — {self.task}, {self.apps}, estimate {self.estimate_seconds} seconds.",
                       Status="BUSY", Owner=self.owner, Task=self.task,
                       Apps=self.apps, Started=now.isoformat(),
                       **{"Expected finish": (now + timedelta(seconds=self.estimate_seconds)).isoformat(),
                          "Browser-compatible": "yes" if self.browser_compatible else "no"})
            return True

    def verify(self):
        if self.mode == "browser-only":
            return self.verify_browser()
        if self.uses_cli():
            leases = self.cli_leases()
            if (not self._cli_claimed or len(leases) != 1
                    or leases[0].get("resource") != "desktop"
                    or leases[0].get("owner") != self.cli_owner()
                    or leases[0].get("state") != "held"):
                raise BoardError("Desktop ownership changed; stopping UI interaction")
            return
        with self.edit() as text:
            if self.field(text, "Status") != "BUSY" or self.field(text, "Owner") != self.owner:
                raise BoardError("Desktop ownership changed; stopping UI interaction")
            claims = self.browser_claims(text)
            compatible = self.browser_compatibility(text)
            if self.browser_compatible:
                if not compatible or not self.non_browser_apps(self.field(text, "Apps")):
                    raise BoardError("Browser-compatible desktop scope changed; stopping UI interaction")
            elif any(c["owner"] != self.owner for c in claims):
                raise BoardError("Browser is reserved; exclusive desktop interaction stopped")
            self.reservations(text)

    def release(self):
        if self.mode == "browser-only":
            return self.release_browser()
        if self.uses_cli():
            self.verify()
            self.cli("release", "desktop", "--note", "Telegram UI operation finished; desktop FREE.")
            self._cli_claimed = False
            return
        with self.edit() as text:
            self.browser_claims(text)
            self.browser_compatibility(text)
            if self.field(text, "Status") != "BUSY" or self.field(text, "Owner") != self.owner:
                raise BoardError("Cannot release a desktop owned by someone else")
            self.write(text, "RELEASE — Telegram UI operation finished; desktop FREE.",
                       Status="FREE", Owner="none", Task="none", Apps="none", Started="none",
                       **{"Expected finish": "none", "Browser-compatible": "no"})

    def cancel_reservation(self):
        if self.mode == "browser-only":
            return
        if self.uses_cli():
            self.cli("queue", "desktop", "--leave")
            return
        with self.edit() as text:
            self.browser_claims(text)
            self.browser_compatibility(text)
            changed = False
            for line, cells in self.reservations(text):
                if cells[1] == self.owner:
                    text = text.replace(line + "\n", "", 1)
                    changed = True
            if changed:
                self.write(text, "Cancelled Telegram delivery reservation.")

    @asynccontextmanager
    async def hold(self):
        claimed = False
        try:
            while not self.try_claim():
                await asyncio.sleep(2)
            claimed = True
            self.verify()
            async with asyncio.timeout(None if self.mode == "browser-only" else 55):
                yield
        finally:
            if claimed:
                self.release()
            else:
                self.cancel_reservation()
