"""The news sender's last run: systemd state plus its small run-status record.

The Bale news digest is a systemd oneshot unit on a short timer. A crashed run
leaves systemd with a non-success result, and a timer that stops firing leaves
the last completion timestamp ageing. Those two facts tell a quiet day (the run
succeeds, the filter sends nothing) from a dead sender.

When a run is activating, systemd clears the previous exit timestamp, so a
failed run followed immediately by another start would look alive. The sender
therefore also writes a tiny JSON record after every run (``ts``, ``ok`` and an
optional ``error``); when configured, that record is the last completed run's
result and can show a failure even while the next run is already starting.

Only the unit's own state and that status record are read. The sender's log,
environment and message contents are never touched.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

# systemd unit names used here contain ASCII alphanumerics and a few punctuation
# marks, including template instances such as ``name@instance.service``.
_UNIT_NAME = re.compile(r"[A-Za-z0-9_.@:-]+")

CHIP_TEXT = {
    "unconfigured": "تنظیم نشده",
    "notfound": "واحد پیدا نشد",
    "error": "نامشخص",
    "no_run": "اجرا نشده",
    "running": "در حال اجرا",
    "stuck": "گیر کرده",
    "failed": "ناموفق",
    "stale": "کهنه",
    "ok": "سالم",
}

CHIP_TONE = {
    "unconfigured": "muted",
    "notfound": "warn",
    "error": "warn",
    "no_run": "muted",
    "running": "muted",
    "stuck": "danger",
    "failed": "danger",
    "stale": "danger",
    "ok": "ok",
}

RESULT_TEXT = {
    "exit-code": "کد خروج ناموفق",
    "signal": "پایان با سیگنال",
    "core-dump": "core dump",
    "timeout": "اتمام زمان",
    "watchdog": "watchdog",
    "start-limit-hit": "محدودیت شروع",
    "resources": "کمبود منابع",
    "protocol": "خطای پروتکل",
    "oom-kill": "کشته‌شده توسط OOM",
}

PROPERTIES = (
    "LoadState",
    "ActiveState",
    "Result",
    "ExecMainStatus",
    "ExecMainStartTimestamp",
    "ExecMainExitTimestamp",
)

PROBE_TIMEOUT = 3
STATUS_MAX_BYTES = 8 * 1024
STATUS_ERROR_CHARS = 300
STATUS_CLOCK_SKEW = timedelta(seconds=30)
DANGER_STATES = {"failed", "stuck", "stale"}


@dataclass(frozen=True)
class RunStatus:
    """The sender's own record of its last completed run."""

    ts: datetime
    ok: bool
    error: str = ""


@dataclass(frozen=True)
class UnitPulse:
    # unconfigured | notfound | error | no_run | running | stuck | failed | stale | ok
    state: str
    unit: str = ""
    last_run: datetime | None = None
    started_at: datetime | None = None
    result: str = ""
    status: int | None = None
    error: str = ""
    stale_minutes: int = 0
    run_error: str = ""

    @property
    def chip_text(self) -> str:
        return CHIP_TEXT[self.state]

    @property
    def chip_tone(self) -> str:
        return CHIP_TONE[self.state]

    @property
    def result_text(self) -> str:
        if self.state in {"running", "stuck"}:
            return "در حال اجرا"
        if self.state == "no_run" or not self.result:
            return "—"
        if self.result == "status-failed":
            return "ناموفق"
        if self.result == "exit-code":
            if self.status is not None:
                return f"کد خروج {self.status}"
            return RESULT_TEXT["exit-code"]
        if self.result == "success":
            if self.status not in (None, 0):
                return f"کد خروج {self.status}"
            return "موفق"
        return RESULT_TEXT.get(self.result, "ناموفق")

    @property
    def notice(self) -> str:
        if self.state == "failed":
            if self.run_error:
                return f"آخرین اجرا ناموفق بود: {self.run_error}"
            return f"آخرین اجرا ناموفق بود ({self.result_text})."
        if self.state == "stale":
            return f"اجرای قبلی بیش از {self.stale_minutes} دقیقه پیش بوده است."
        if self.state == "stuck":
            return f"این اجرا بیش از {self.stale_minutes} دقیقه طول کشیده است."
        if self.state == "no_run":
            return "هنوز اجرایی ثبت نشده است."
        if self.state == "notfound":
            return "واحد پیدا نشد؛ VITALS_NEWS_UNIT را بررسی کنید."
        return self.error


def _fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _timestamp(value: str | None) -> datetime | None:
    """A realtime timestamp from ``systemctl --timestamp=unix``, or ``None``."""
    if not value:
        return None
    raw = value.removeprefix("@")
    try:
        seconds = float(raw)
    except ValueError:
        return None
    # Some systemd versions print microseconds for this format; the units used
    # here are small enough to tell the two scales apart.
    if seconds > 10**12:
        seconds /= 1_000_000
    if seconds <= 0:
        return None
    try:
        parsed = datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    if not 2000 <= parsed.year <= 2100:
        return None
    return parsed


def _status(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _run_probe(unit: str) -> tuple[dict[str, str] | None, str]:
    command = ["systemctl", "--user", "--no-pager", "--timestamp=unix", "show", unit]
    for name in PROPERTIES:
        command.extend(["-p", name])
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        return None, "systemctl روی این ماشین در دسترس نیست."
    except subprocess.TimeoutExpired:
        return None, "خواندن وضعیت سرویس بیش از حد طول کشید."
    except OSError as exc:
        reason = exc.strerror or str(exc)
        return None, f"خواندن وضعیت سرویس ممکن نشد: {reason}"
    if proc.returncode != 0:
        lines = [line for line in (proc.stderr or "").splitlines() if line.strip()]
        detail = lines[-1].strip() if lines else f"کد {proc.returncode}"
        return None, f"systemctl وضعیت واحد را برنگرداند: {detail}"
    return _fields(proc.stdout), ""


def _iso_timestamp(value: object) -> datetime | None:
    """An ISO timestamp from the sender's status file, or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    if not 2000 <= parsed.year <= 2100:
        return None
    return parsed


def _read_run_status(path_text: str) -> tuple[RunStatus | None, str]:
    """Read the sender's last-run record; a missing or bad file is an error."""
    raw_path = path_text.strip()
    if not raw_path:
        return None, ""

    path = Path(raw_path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None, (
            "فایل وضعیت اجرا پیدا نشد؛ VITALS_NEWS_STATUS_PATH را بررسی کنید."
        )
    except OSError as exc:
        reason = exc.strerror or str(exc)
        return None, f"خواندن فایل وضعیت اجرا ممکن نشد: {reason}"

    if info.st_size > STATUS_MAX_BYTES:
        return None, "فایل وضعیت اجرا بیش از حد بزرگ است."
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        reason = exc.strerror or str(exc)
        return None, f"خواندن فایل وضعیت اجرا ممکن نشد: {reason}"
    except UnicodeError:
        return None, "فایل وضعیت اجرا قابل خواندن نبود."

    try:
        payload = json.loads(raw)
    except ValueError:
        return None, "فایل وضعیت اجرا قابل خواندن نبود."
    if not isinstance(payload, dict):
        return None, "فایل وضعیت اجرا قابل خواندن نبود."

    ts = _iso_timestamp(payload.get("ts"))
    ok = payload.get("ok")
    error_value = payload.get("error", "")
    if ts is None or not isinstance(ok, bool) or not isinstance(error_value, str):
        return None, "فایل وضعیت اجرا قابل خواندن نبود."

    error = " ".join(error_value.split())[:STATUS_ERROR_CHARS]
    return RunStatus(ts=ts, ok=ok, error=error), ""


def _apply_run_status(pulse: UnitPulse, status_path: str) -> UnitPulse:
    """Let the sender's own last-run record override a misleading systemd state."""
    raw_path = status_path.strip() if status_path else ""
    if not raw_path:
        return pulse

    status, error = _read_run_status(raw_path)
    if status is None:
        if pulse.state in DANGER_STATES:
            return pulse
        return replace(pulse, state="error", error=error)

    if not status.ok:
        if pulse.state == "stuck":
            return pulse
        if pulse.state == "failed":
            return replace(pulse, run_error=status.error)
        last_run = status.ts
        if pulse.last_run is not None and pulse.last_run > last_run:
            last_run = pulse.last_run
        return replace(
            pulse,
            state="failed",
            last_run=last_run,
            result="status-failed",
            status=None,
            run_error=status.error,
        )

    # The last completed run succeeded, but a newer crash or overlong current
    # run is still a failure that systemd already knows about.
    if pulse.state in {"running", "failed", "stuck"}:
        return pulse

    if (
        pulse.state == "ok"
        and pulse.last_run is not None
        and status.ts + STATUS_CLOCK_SKEW < pulse.last_run
    ):
        return replace(
            pulse,
            state="error",
            error="فایل وضعیت اجرا با آخرین اجرای سرویس هم‌خوان نیست.",
        )

    last_run = status.ts
    if pulse.last_run is not None and pulse.last_run > last_run:
        last_run = pulse.last_run
    ok_pulse = replace(
        pulse,
        state="ok",
        last_run=last_run,
        result="success",
        status=0,
        run_error="",
    )
    if _older_than(last_run, pulse.stale_minutes):
        return replace(ok_pulse, state="stale")
    return ok_pulse


def read_unit(unit: str, stale_minutes: int, status_path: str = "") -> UnitPulse:
    unit = unit.strip()
    if not unit:
        return UnitPulse(state="unconfigured")
    if unit.startswith("-") or not _UNIT_NAME.fullmatch(unit):
        return UnitPulse(
            state="error",
            unit=unit,
            error="نام واحد در VITALS_NEWS_UNIT معتبر نیست.",
        )
    if unit.endswith(".timer"):
        return UnitPulse(
            state="error",
            unit=unit,
            error="این یک واحد تایمر است؛ واحد سرویس را در VITALS_NEWS_UNIT بگذارید.",
        )

    fields, error = _run_probe(unit)
    if fields is None:
        return UnitPulse(state="error", unit=unit, error=error)
    if "LoadState" not in fields:
        return UnitPulse(
            state="error",
            unit=unit,
            error="پاسخ systemctl قابل خواندن نبود.",
        )

    if fields.get("LoadState") == "not-found":
        return UnitPulse(state="notfound", unit=unit)

    result = fields.get("Result", "")
    status = _status(fields.get("ExecMainStatus"))
    started_at = _timestamp(fields.get("ExecMainStartTimestamp"))
    last_run = _timestamp(fields.get("ExecMainExitTimestamp"))
    active = fields.get("ActiveState", "")

    pulse = UnitPulse(
        state="ok",
        unit=unit,
        last_run=last_run,
        started_at=started_at,
        result=result,
        status=status,
        stale_minutes=stale_minutes,
    )

    if active in {"active", "activating", "reloading"}:
        # A oneshot is "activating" while it runs and "active" only with
        # RemainAfterExit. The start timestamp is the age of this invocation.
        if started_at is None:
            pulse = replace(pulse, state="no_run")
        elif _older_than(started_at, stale_minutes):
            pulse = replace(pulse, state="stuck")
        else:
            pulse = replace(pulse, state="running")
    elif active == "failed" or (result and result != "success") or (status or 0) != 0:
        pulse = replace(pulse, state="failed")
    elif last_run is None:
        pulse = replace(pulse, state="no_run")
    elif _older_than(last_run, stale_minutes):
        pulse = replace(pulse, state="stale")

    return _apply_run_status(pulse, status_path)


def _older_than(value: datetime, minutes: int) -> bool:
    return datetime.now(UTC) - value > timedelta(minutes=minutes)
