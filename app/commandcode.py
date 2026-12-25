"""Reading Command Code subscription usage: the HTTP calls, parsing, and cache.

The official CLI reads account usage from undocumented `/alpha/*` endpoints on
the API root with a bearer key and a client-version header. The billing credits
call holds the remaining monthly pool and the rolling five-hour and weekly
windows; the subscription call names the active plan and when the month resets.

Nothing here writes to the provider, the key never leaves the server, and a
response that cannot be read is an error rather than a zero.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import CommandCodeConfig, Settings

logger = logging.getLogger("vitals.commandcode")

WINDOWS = (
    ("five_hour", "پنجره ۵ ساعته"),
    ("weekly", "هفتگی"),
    ("monthly", "ماهانه"),
)
WARN_PERCENT = 70.0
DANGER_PERCENT = 90.0

_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_MONTHLY_CAPS = {
    "go": 10.0,
    "goat": 70.0,
    "pro": 80.0,
    "teams-pro": 40.0,
}
_PLAN_PREFIXES = tuple(
    sorted(
        {
            "individual-go": "go",
            "individual-goat": "goat",
            "individual-pro-v1": "pro",
            "individual-pro": "pro",
            "individual-max": "max",
            "teams-pro": "teams-pro",
        }.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)


@dataclass(frozen=True)
class Meter:
    key: str
    label: str
    percent: float
    status: str
    resets_at: datetime | None

    @property
    def limited(self) -> bool:
        return self.status == "rate-limited"

    @property
    def remaining(self) -> float:
        """Quota left in the window, so the bar starts full and drains with use."""
        return 100.0 - self.percent

    @property
    def note_label(self) -> str:
        """The window name as it reads after «پنجرهٔ» in the note."""
        return "۵ ساعته" if self.key == "five_hour" else self.label

    @property
    def tone(self) -> str:
        """A bar class suffix; the draining bar turns bad as the quota runs out."""
        if self.limited or self.percent >= DANGER_PERCENT:
            return "danger"
        if self.percent >= WARN_PERCENT:
            return "warn"
        return ""


@dataclass(frozen=True)
class CommandCodeUsage:
    label: str
    configured: bool
    state: str
    meters: tuple[Meter, ...]
    missing: tuple[str, ...]
    error: str
    source: str
    fetched_at: datetime | None
    usage_url: str

    @property
    def chip_text(self) -> str:
        if not self.configured:
            return "تنظیم نشده"
        return {
            "healthy": "سالم",
            "warn": "سالم",
            "near": "نزدیک سقف",
            "limited": "محدودشده",
            "unsubscribed": "بدون اشتراک",
            "unreadable": "ناخوانا",
        }.get(self.state, "نامشخص")

    @property
    def chip_tone(self) -> str:
        if not self.configured:
            return "muted"
        return {
            "healthy": "ok",
            "warn": "warn",
            "near": "danger",
            "limited": "danger",
            "unsubscribed": "danger",
            "unreadable": "warn",
        }.get(self.state, "warn")

    @property
    def source_text(self) -> str:
        if not self.configured:
            return "تنظیم نشده"
        return {
            "live": "دریافت زنده از CommandCode",
            "cache": "از حافظهٔ موقت",
            "stale": "آخرین دریافت موفق",
            "none": "دریافت ناموفق",
        }.get(self.source, "دریافت ناموفق")

    @property
    def limit_note(self) -> str:
        """Name the window that is actually closest to stopping work."""
        if not self.meters:
            return ""
        limited = [meter for meter in self.meters if meter.limited]
        if limited:
            meter = max(limited, key=lambda item: item.percent)
            return f"پنجرهٔ {meter.note_label} محدود شده؛ تا بازنشانی باید صبر کرد."
        peak = max(self.meters, key=lambda item: item.percent)
        if peak.percent <= 0:
            return "هنوز از سهمیه استفاده نشده است."
        return f"بیشترین مصرف: {peak.note_label} {peak.percent:.0f}٪."


class ParseError(ValueError):
    """The response did not have the shape the card can trust."""


class FetchError(Exception):
    """The provider could not be read. The message is safe to show to the user."""

    def __init__(self, message: str, *, state: str = "unreadable") -> None:
        super().__init__(message)
        self.state = state


# --- parsing -----------------------------------------------------------------


def _number(value: Any) -> float | None:
    """A finite number; quoted decimal numerals are accepted as sent."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or not _NUMBER.fullmatch(text):
            return None
        try:
            number = float(text)
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None
    return None


def _non_negative(value: Any, name: str) -> float:
    number = _number(value)
    if number is None or number < 0:
        raise ParseError(f"{name} is not a non-negative number")
    return number


def _timestamp(value: Any, name: str) -> datetime | None:
    """Read an epoch (milliseconds, or seconds) or ISO timestamp.

    Zero is the service's "no window is running" sentinel and stays absent; a
    missing reset date limits the countdown, not the gauge.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ParseError(f"{name} is not a timestamp") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ParseError(f"{name} has no timezone")
        return parsed
    number = _number(value)
    if number is None:
        raise ParseError(f"{name} is not a timestamp")
    if number <= 0:
        return None
    # Epoch milliseconds is what the API states; accept seconds too so a
    # timestamp in the other unit cannot render a countdown of millions of days.
    milliseconds = number if number > 1e11 else number * 1000
    try:
        return datetime.fromtimestamp(milliseconds / 1000, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ParseError(f"{name} is not a timestamp") from exc


def _window(raw: Any, key: str, label: str) -> tuple[Meter, float]:
    if not isinstance(raw, dict):
        raise ParseError(f"{key} is not an object")
    used = _non_negative(raw.get("used"), f"{key}.used")
    cap = _non_negative(raw.get("cap"), f"{key}.cap")
    if cap <= 0:
        raise ParseError(f"{key}.cap must be positive")
    exceeded = raw.get("exceeded") is True
    resets_at = _timestamp(raw.get("resetAt"), f"{key}.resetAt")
    percent = min(max((used / cap) * 100.0, 0.0), 100.0)
    return (
        Meter(
            key=key,
            label=label,
            percent=percent,
            status="rate-limited" if exceeded else "ok",
            resets_at=resets_at,
        ),
        cap,
    )


def _monthly_cap(plan_id: str, five_hour_cap: float, weekly_cap: float) -> float:
    normalized = plan_id.strip().lower().replace("_", "-")
    for prefix, tier in _PLAN_PREFIXES:
        if not normalized.startswith(prefix):
            continue
        if tier == "max":
            if five_hour_cap == 45.0 and weekly_cap == 90.0:
                return 150.0
            if five_hour_cap == 90.0 and weekly_cap == 180.0:
                return 300.0
            raise ParseError("max plan size is unknown")
        return _MONTHLY_CAPS[tier]
    raise ParseError("plan is not recognized")


def parse_usage(payload: Any) -> tuple[Meter, ...]:
    """Validate the account response and return the three windows in display order.

    All or nothing: a missing or malformed window, or a plan whose monthly pool
    is unknown, makes the card unreadable rather than showing an invented gauge.
    """
    if not isinstance(payload, dict):
        raise ParseError("payload is not an object")
    credits_body = payload.get("credits")
    if not isinstance(credits_body, dict):
        raise ParseError("credits response is not an object")
    limits = credits_body.get("windowLimits")
    if not isinstance(limits, dict):
        raise ParseError("windowLimits is not an object")
    credits_data = credits_body.get("credits")
    if not isinstance(credits_data, dict):
        raise ParseError("credits is not an object")
    subscription = payload.get("subscription")
    if not isinstance(subscription, dict):
        raise ParseError("subscription response is not an object")
    subscription_data = subscription.get("data")
    if not isinstance(subscription_data, dict):
        raise ParseError("subscription data is not an object")

    five_hour, five_cap = _window(
        limits.get("fiveHour"), "five_hour", WINDOWS[0][1]
    )
    weekly, weekly_cap = _window(limits.get("weekly"), "weekly", WINDOWS[1][1])

    remaining = _non_negative(
        credits_data.get("monthlyCredits"), "credits.monthlyCredits"
    )
    plan_id = subscription_data.get("planId")
    if not isinstance(plan_id, str) or not plan_id.strip():
        plan_id = credits_data.get("planId")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise ParseError("planId is missing")
    monthly_cap = _monthly_cap(plan_id, five_cap, weekly_cap)
    tolerance = max(0.5, monthly_cap * 0.01)
    if remaining > monthly_cap + tolerance:
        raise ParseError("monthly balance exceeds plan cap")
    used = max(monthly_cap - remaining, 0.0)
    monthly_percent = min(max((used / monthly_cap) * 100.0, 0.0), 100.0)
    monthly = Meter(
        key="monthly",
        label=WINDOWS[2][1],
        percent=monthly_percent,
        status="rate-limited" if remaining <= 0 else "ok",
        resets_at=_timestamp(
            subscription_data.get("currentPeriodEnd"), "currentPeriodEnd"
        ),
    )
    return (five_hour, weekly, monthly)


def _state(meters: tuple[Meter, ...]) -> str:
    if any(meter.limited for meter in meters):
        return "limited"
    peak = max(meter.percent for meter in meters)
    if peak >= DANGER_PERCENT:
        return "near"
    if peak >= WARN_PERCENT:
        return "warn"
    return "healthy"


def analyze(
    payload: Any,
    *,
    source: str,
    fetched_at: datetime | None,
    error: str = "",
) -> CommandCodeUsage:
    """Turn a provider payload into the card the dashboard shows."""
    meters = parse_usage(payload)
    return CommandCodeUsage(
        label="",
        configured=True,
        state=_state(meters),
        meters=meters,
        missing=(),
        error=error,
        source=source,
        fetched_at=fetched_at,
        usage_url="",
    )


def _with_identity(
    usage: CommandCodeUsage, config: CommandCodeConfig
) -> CommandCodeUsage:
    return replace(usage, label=config.label, usage_url=config.usage_url)


def _unconfigured(config: CommandCodeConfig) -> CommandCodeUsage:
    return CommandCodeUsage(
        label=config.label,
        configured=False,
        state="unconfigured",
        meters=(),
        missing=config.missing_env,
        error="",
        source="none",
        fetched_at=None,
        usage_url=config.usage_url,
    )


def _unavailable(
    config: CommandCodeConfig,
    error: str,
    *,
    state: str = "unreadable",
    fetched_at: datetime | None = None,
) -> CommandCodeUsage:
    return CommandCodeUsage(
        label=config.label,
        configured=True,
        state=state,
        meters=(),
        missing=(),
        error=error,
        source="none",
        fetched_at=fetched_at,
        usage_url=config.usage_url,
    )


# --- fetching ----------------------------------------------------------------


@dataclass
class _CacheEntry:
    payload: dict[str, Any] | None
    fetched_at: datetime | None
    fetched_mono: float
    error: str = ""
    error_mono: float = 0.0
    error_state: str = "unreadable"


class CommandCodeService:
    """Fetches the account usage with its own in-memory cache.

    The cache keeps redraws off the provider, and a failed read is remembered for
    `VITALS_RETRY_AFTER`. A stale payload survives a failure and is labelled as the
    last successful read. A caller that asks for `live` data — the dashboard's
    refresh button — skips both waits and reads the endpoints now.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout),
            proxy=settings.commandcode.proxy or None,
            follow_redirects=False,
            # Do not let an environment proxy silently receive the API key.
            trust_env=False,
            headers={"Accept": "application/json", "User-Agent": "vitals/0.1"},
        )
        self._cache: dict[str, _CacheEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def summary(self, *, live: bool = False) -> CommandCodeUsage:
        return await self._get(self._settings.commandcode, live=live)

    async def _get(
        self, config: CommandCodeConfig, *, live: bool = False
    ) -> CommandCodeUsage:
        if config.missing_env:
            return _unconfigured(config)

        # Key the lock and cache by a hash of the credential, never by the key
        # itself, so the process does not keep it in a dictionary.
        digest = hashlib.sha256(
            f"{config.endpoint}\0{config.key}".encode("utf-8")
        ).hexdigest()[:16]
        lock = self._locks.setdefault(digest, asyncio.Lock())

        async with lock:
            now_mono = time.monotonic()
            entry = self._cache.get(digest)
            if entry is not None and not live:
                if entry.error:
                    if now_mono - entry.error_mono < self._settings.retry_after:
                        if entry.payload is not None:
                            return _with_identity(
                                analyze(
                                    entry.payload,
                                    source="stale",
                                    fetched_at=entry.fetched_at,
                                    error=entry.error,
                                ),
                                config,
                            )
                        return _unavailable(
                            config,
                            entry.error,
                            state=entry.error_state,
                            fetched_at=entry.fetched_at,
                        )
                elif (
                    entry.payload is not None
                    and now_mono - entry.fetched_mono < config.cache_ttl
                ):
                    return _with_identity(
                        analyze(
                            entry.payload,
                            source="cache",
                            fetched_at=entry.fetched_at,
                        ),
                        config,
                    )

            try:
                payload = await self._fetch(config)
            except FetchError as exc:
                message = str(exc)
                previous = entry.payload if entry else None
                self._cache[digest] = _CacheEntry(
                    payload=previous,
                    fetched_at=(entry.fetched_at if entry else None),
                    fetched_mono=(entry.fetched_mono if entry else 0.0),
                    error=message,
                    error_mono=now_mono,
                    error_state=exc.state,
                )
                if previous is not None:
                    return _with_identity(
                        analyze(
                            previous,
                            source="stale",
                            fetched_at=entry.fetched_at,
                            error=message,
                        ),
                        config,
                    )
                return _unavailable(config, message, state=exc.state)

            fetched_at = datetime.now(UTC)
            try:
                usage = analyze(payload, source="live", fetched_at=fetched_at)
            except Exception as exc:
                # The response is untrusted: one unreadable account must degrade
                # to its own card, never take the whole dashboard down.
                if isinstance(exc, ParseError):
                    logger.warning(
                        "could not parse the CommandCode response: %s", exc
                    )
                else:
                    logger.exception("could not parse the CommandCode response")
                message = "پاسخ CommandCode قابل خواندن نبود."
                previous = entry.payload if entry else None
                self._cache[digest] = _CacheEntry(
                    payload=previous,
                    fetched_at=(entry.fetched_at if entry else None),
                    fetched_mono=(entry.fetched_mono if entry else 0.0),
                    error=message,
                    error_mono=now_mono,
                )
                if previous is not None:
                    return _with_identity(
                        analyze(
                            previous,
                            source="stale",
                            fetched_at=entry.fetched_at,
                            error=message,
                        ),
                        config,
                    )
                return _unavailable(config, message, state="unreadable")

            self._cache[digest] = _CacheEntry(
                payload=payload,
                fetched_at=fetched_at,
                fetched_mono=now_mono,
            )
            return _with_identity(usage, config)

    async def _get_json(
        self,
        config: CommandCodeConfig,
        path: str,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self._client.get(
                f"{config.endpoint.rstrip('/')}{path}",
                headers=headers,
                params=params,
            )
        except httpx.TimeoutException as exc:
            raise FetchError("CommandCode در زمان مقرر پاسخ نداد.") from exc
        except httpx.InvalidURL as exc:
            logger.warning("CommandCode endpoint is not a valid URL")
            raise FetchError("آدرس CommandCode معتبر نیست.") from exc
        except httpx.HTTPError as exc:
            logger.warning("CommandCode request failed: %s", type(exc).__name__)
            raise FetchError("دسترسی به CommandCode برقرار نشد.") from exc

        if response.status_code == 401:
            raise FetchError("کلید رد شد (پاسخ 401).")
        if response.status_code == 403:
            raise FetchError(
                "این حساب اشتراک CommandCode ندارد یا کلید دسترسی لازم را ندارد.",
                state="unsubscribed",
            )
        if response.status_code >= 400:
            raise FetchError(f"CommandCode پاسخ {response.status_code} داد.")
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise FetchError("پاسخ CommandCode قابل خواندن نبود.") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("error") is not None
            or not payload
        ):
            raise FetchError("پاسخ CommandCode شکل مورد انتظار را نداشت.")
        return payload

    async def _fetch(self, config: CommandCodeConfig) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {config.key}",
            "x-command-code-version": config.cli_version,
            "x-cli-environment": "production",
        }
        whoami = await self._get_json(config, "/alpha/whoami", headers)
        org = whoami.get("org")
        org_id = ""
        if isinstance(org, dict) and isinstance(org.get("id"), str):
            org_id = org["id"].strip()
        subscription_path = "/alpha/billing/subscriptions"
        subscription_params = {"orgId": org_id} if org_id else None
        credits, subscription = await asyncio.gather(
            self._get_json(config, "/alpha/billing/credits", headers),
            self._get_json(
                config,
                subscription_path,
                headers,
                params=subscription_params,
            ),
        )
        return {"credits": credits, "subscription": subscription}
