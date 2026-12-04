"""A systemd unit's last run, read for the news-sender card.

The Bale news digest is a systemd oneshot unit on a short timer. A crashed run
leaves systemd with a non-success result, and a timer that stops firing leaves
the last completion timestamp ageing. Those two facts tell a quiet day (the run
succeeds, the filter sends nothing) from a dead sender.

Only the unit's own state is read. Its log, environment and message contents are
never touched.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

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
    "running": "ok",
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


def read_unit(unit: str, stale_minutes: int) -> UnitPulse:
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
            return replace(pulse, state="no_run")
        if _older_than(started_at, stale_minutes):
            return replace(pulse, state="stuck")
        return replace(pulse, state="running")

    if active == "failed" or (result and result != "success") or (status or 0) != 0:
        return replace(pulse, state="failed")

    if last_run is None:
        return replace(pulse, state="no_run")

    if _older_than(last_run, stale_minutes):
        return replace(pulse, state="stale")

    return pulse


def _older_than(value: datetime, minutes: int) -> bool:
    return datetime.now(UTC) - value > timedelta(minutes=minutes)
