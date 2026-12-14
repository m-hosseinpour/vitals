"""Reading ChatGPT Plus usage: the web session, the internal endpoint, and cache.

A ChatGPT subscription has no API key and no public usage API. The ChatGPT app
and the Codex CLI read the account's five-hour and weekly allowances from an
undocumented endpoint, `GET https://chatgpt.com/backend-api/wham/usage`, using a
ChatGPT access token. Here the signed-in web session cookie is exchanged for a
fresh access token on every read, so no token is stored and nothing serves as an
API key.

The cookie is a full account session. It only leaves the server for the two
configured chatgpt.com endpoints, never appears in an error or a log, and a
rejected cookie is an error, never zero usage.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .config import ChatGptConfig, Settings

logger = logging.getLogger("vitals.chatgpt")

# The two windows the subscription enforces, in display order, with the label
# used when the response does not state the window length.
WINDOWS = (
    ("primary_window", "۵ ساعته"),
    ("secondary_window", "هفتگی"),
)
WARN_PERCENT = 70.0
DANGER_PERCENT = 90.0
# The documented ChatGPT endpoints sit behind Cloudflare, and a plain tool
# user-agent is the kind of request it challenges. This is the same browser
# string the Codex ecosystem uses for the read-only call.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class Meter:
    key: str
    label: str
    percent: float
    resets_at: datetime
    limited: bool

    @property
    def remaining(self) -> float:
        """Quota left in the window, so the bar starts full and drains with use."""
        return max(0.0, 100.0 - self.percent)

    @property
    def note_label(self) -> str:
        return self.label

    @property
    def tone(self) -> str:
        """A bar class suffix; the draining bar turns bad as the quota runs out."""
        if self.limited or self.percent >= DANGER_PERCENT:
            return "danger"
        if self.percent >= WARN_PERCENT:
            return "warn"
        return ""


@dataclass(frozen=True)
class ChatGptUsage:
    label: str
    usage_url: str
    configured: bool
    state: str
    meters: tuple[Meter, ...]
    error: str
    source: str
    fetched_at: datetime | None

    @property
    def chip_text(self) -> str:
        if not self.configured:
            return "تنظیم نشده"
        return {
            "healthy": "سالم",
            "warn": "سالم",
            "near": "نزدیک سقف",
            "limited": "محدودشده",
            "login": "نیاز به ورود مجدد",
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
            "login": "danger",
            "unreadable": "warn",
        }.get(self.state, "warn")

    @property
    def source_text(self) -> str:
        if not self.configured:
            return "کوکی نشست تنظیم نشده"
        return {
            "live": "دریافت زنده از ChatGPT",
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


def _percent(value: Any) -> float:
    """Percent used must be a finite number inside 0..100.

    Strings are rejected rather than coerced: a changed response shape should be
    visible as unreadable, not silently turned into a number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParseError("used_percent is not a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ParseError("used_percent is out of range") from exc
    if not math.isfinite(number) or not 0 <= number <= 100:
        raise ParseError("used_percent is out of range")
    return number


def _window_seconds(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParseError("limit_window_seconds is not a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ParseError("limit_window_seconds is out of range") from exc
    if not math.isfinite(number) or number <= 0:
        raise ParseError("limit_window_seconds is out of range")
    return int(number)


def _window_label(key: str, seconds: int | None) -> str:
    """Label by the response's own window length when it names one.

    A plan can put its weekly window in `primary_window`; trusting the key alone
    would then print a seven-day allowance as five hours.
    """
    if seconds == 18_000:
        return "۵ ساعته"
    if seconds == 604_800:
        return "هفتگی"
    if seconds is not None:
        if seconds >= 86_400:
            days = seconds / 86_400
            return f"{days:g} روزه"
        if seconds >= 3_600:
            hours = seconds / 3_600
            return f"{hours:g} ساعته"
        return f"{seconds // 60} دقیقه‌ای"
    return dict(WINDOWS)[key]


def _reset_at(window: dict[str, Any], now: datetime) -> datetime:
    raw = window.get("reset_at")
    if raw is not None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ParseError("reset_at is not a timestamp")
        try:
            stamp = float(raw)
        except OverflowError as exc:
            raise ParseError("reset_at is out of range") from exc
        if not math.isfinite(stamp) or stamp <= 0:
            raise ParseError("reset_at is out of range")
        try:
            return datetime.fromtimestamp(stamp, UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ParseError("reset_at is out of range") from exc

    # Older payloads carried only the relative figure. Accept it so a reset
    # countdown still works, but never guess a reset that is not reported.
    after = window.get("reset_after_seconds")
    if after is not None:
        if isinstance(after, bool) or not isinstance(after, (int, float)):
            raise ParseError("reset_after_seconds is not a number")
        try:
            seconds = float(after)
        except OverflowError as exc:
            raise ParseError("reset_after_seconds is out of range") from exc
        if not math.isfinite(seconds) or seconds < 0:
            raise ParseError("reset_after_seconds is out of range")
        return now + timedelta(seconds=seconds)

    raise ParseError("the window has no reset time")


def parse_usage(
    payload: Any, *, now: datetime | None = None
) -> tuple[tuple[Meter, ...], bool]:
    """Validate the response and return its windows plus the global limit flag.

    A missing window is skipped: a plan may enforce only one of the two. At
    least one window must remain, and a malformed one makes the whole card
    unreadable rather than showing a partly invented gauge.
    """
    if not isinstance(payload, dict):
        raise ParseError("payload is not an object")
    rate_limit = payload.get("rate_limit")
    if not isinstance(rate_limit, dict):
        raise ParseError("rate_limit is not an object")

    moment = now or datetime.now(UTC)
    meters: list[Meter] = []
    for key, _label in WINDOWS:
        raw = rate_limit.get(key)
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise ParseError(f"{key} is not an object")
        used = _percent(raw.get("used_percent"))
        seconds = _window_seconds(raw.get("limit_window_seconds"))
        meters.append(
            Meter(
                key=key,
                label=_window_label(key, seconds),
                percent=used,
                resets_at=_reset_at(raw, moment),
                limited=used >= 100,
            )
        )
    if not meters:
        raise ParseError("the response has no usage window")
    return tuple(meters), rate_limit.get("limit_reached") is True


def _state(meters: tuple[Meter, ...], limit_reached: bool) -> str:
    if limit_reached or any(meter.limited for meter in meters):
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
) -> ChatGptUsage:
    """Turn a provider payload into the rows the dashboard shows."""
    # A relative reset time is measured from the response, not from the render.
    # Re-analyzing a cached payload with "now" would slide its reset forward on
    # every redraw, so anchor it to the fetch time.
    meters, limit_reached = parse_usage(payload, now=fetched_at)
    return ChatGptUsage(
        label="",
        usage_url="",
        configured=True,
        state=_state(meters, limit_reached),
        meters=meters,
        error=error,
        source=source,
        fetched_at=fetched_at,
    )


def _with_config(usage: ChatGptUsage, config: ChatGptConfig) -> ChatGptUsage:
    return replace(usage, label=config.label, usage_url=config.usage_url)


def _unconfigured(config: ChatGptConfig) -> ChatGptUsage:
    return ChatGptUsage(
        label=config.label,
        usage_url=config.usage_url,
        configured=False,
        state="unconfigured",
        meters=(),
        error="",
        source="none",
        fetched_at=None,
    )


def _unavailable(
    config: ChatGptConfig,
    error: str,
    *,
    state: str = "unreadable",
    fetched_at: datetime | None = None,
) -> ChatGptUsage:
    return ChatGptUsage(
        label=config.label,
        usage_url=config.usage_url,
        configured=True,
        state=state,
        meters=(),
        error=error,
        source="none",
        fetched_at=fetched_at,
    )


def _account_id(token: str) -> str | None:
    """Read the ChatGPT account id from the access token, when it is there.

    The value is only forwarded as a hint header; a token without the claim
    still works for a personal account, so a decode failure is not an error.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        data = json.loads(payload)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    auth = data.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        return None
    account = auth.get("chatgpt_account_id")
    return account if isinstance(account, str) and account else None


def _log_status(endpoint: str, response: httpx.Response) -> None:
    """Record a failed provider response without its body, cookie, or token."""
    detail = ""
    if response.status_code == 429:
        retry_after = response.headers.get("retry-after")
        if retry_after:
            detail = f" (Retry-After: {retry_after})"
    logger.warning(
        "ChatGPT %s returned HTTP %s%s", endpoint, response.status_code, detail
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


class ChatGptService:
    """Reads ChatGPT usage with the dashboard's shared cache and failure backoff.

    A successful read is kept for `VITALS_CACHE_TTL` and a failure for
    `VITALS_RETRY_AFTER`. A live read — the dashboard's refresh button — skips
    both waits, and the last good payload survives a failure.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._config = settings.chatgpt
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout, connect=5.0),
            follow_redirects=False,
            # Do not let an environment proxy silently receive the session cookie.
            trust_env=False,
            headers={
                "Accept": "application/json",
                "User-Agent": BROWSER_USER_AGENT,
            },
        )
        self._cache: _CacheEntry | None = None
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def summary(self, *, live: bool = False) -> ChatGptUsage:
        if not self._config.cookie:
            return _unconfigured(self._config)

        async with self._lock:
            now_mono = time.monotonic()
            entry = self._cache
            if entry is not None and not live:
                if (
                    entry.error
                    and now_mono - entry.error_mono < self._settings.retry_after
                ):
                    if entry.payload is not None:
                        return _with_config(
                            analyze(
                                entry.payload,
                                source="stale",
                                fetched_at=entry.fetched_at,
                                error=entry.error,
                            ),
                            self._config,
                        )
                    return _unavailable(
                        self._config,
                        entry.error,
                        state=entry.error_state,
                        fetched_at=entry.fetched_at,
                    )
                if (
                    entry.payload is not None
                    and now_mono - entry.fetched_mono < self._settings.cache_ttl
                ):
                    return _with_config(
                        analyze(
                            entry.payload,
                            source="cache",
                            fetched_at=entry.fetched_at,
                        ),
                        self._config,
                    )

            try:
                payload = await self._fetch()
            except FetchError as exc:
                message = str(exc)
                self._cache = _CacheEntry(
                    payload=(entry.payload if entry else None),
                    fetched_at=(entry.fetched_at if entry else None),
                    fetched_mono=(entry.fetched_mono if entry else 0.0),
                    error=message,
                    error_mono=now_mono,
                    error_state=exc.state,
                )
                if entry is not None and entry.payload is not None:
                    return _with_config(
                        analyze(
                            entry.payload,
                            source="stale",
                            fetched_at=entry.fetched_at,
                            error=message,
                        ),
                        self._config,
                    )
                return _unavailable(self._config, message, state=exc.state)

            fetched_at = datetime.now(UTC)
            try:
                usage = analyze(payload, source="live", fetched_at=fetched_at)
            except Exception as exc:
                # The response is untrusted: an unreadable payload degrades to
                # this card, never to the whole dashboard.
                if isinstance(exc, ParseError):
                    logger.warning("could not parse the ChatGPT response: %s", exc)
                else:
                    logger.exception("could not parse the ChatGPT response")
                message = "پاسخ ChatGPT قابل خواندن نبود."
                self._cache = _CacheEntry(
                    payload=(entry.payload if entry else None),
                    fetched_at=(entry.fetched_at if entry else None),
                    fetched_mono=(entry.fetched_mono if entry else 0.0),
                    error=message,
                    error_mono=now_mono,
                )
                if entry is not None and entry.payload is not None:
                    return _with_config(
                        analyze(
                            entry.payload,
                            source="stale",
                            fetched_at=entry.fetched_at,
                            error=message,
                        ),
                        self._config,
                    )
                return _unavailable(self._config, message)

            self._cache = _CacheEntry(
                payload=payload,
                fetched_at=fetched_at,
                fetched_mono=now_mono,
            )
            return _with_config(usage, self._config)

    async def _access_token(self) -> str:
        try:
            response = await self._client.get(
                self._config.session_endpoint,
                headers={"Cookie": self._config.cookie},
            )
        except httpx.TimeoutException as exc:
            raise FetchError("ChatGPT در زمان مقرر پاسخ نداد.") from exc
        except httpx.InvalidURL as exc:
            logger.warning("ChatGPT session endpoint is not a valid URL")
            raise FetchError("آدرس ChatGPT معتبر نیست.") from exc
        except (httpx.HTTPError, UnicodeError) as exc:
            logger.warning("ChatGPT session request failed: %s", type(exc).__name__)
            raise FetchError("دسترسی به ChatGPT برقرار نشد.") from exc

        if response.status_code in (401, 403):
            _log_status("session endpoint", response)
            raise FetchError(
                f"کوکی نشست ChatGPT رد شد (پاسخ {response.status_code}). "
                "دوباره وارد chatgpt.com شوید و CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )
        if response.is_redirect:
            _log_status("session endpoint", response)
            raise FetchError(
                "نشست ChatGPT منقضی شده است. دوباره وارد chatgpt.com شوید و "
                "CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )
        if response.status_code >= 400:
            _log_status("session endpoint", response)
            raise FetchError(f"ChatGPT پاسخ {response.status_code} داد.")
        if response.headers.get("content-type", "").startswith("text/html"):
            logger.warning("ChatGPT session endpoint returned an HTML page")
            raise FetchError(
                "نشست ChatGPT منقضی شده است. دوباره وارد chatgpt.com شوید و "
                "CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise FetchError("پاسخ نشست ChatGPT قابل خواندن نبود.") from exc
        if not isinstance(payload, dict):
            raise FetchError("پاسخ نشست ChatGPT شکل مورد انتظار را نداشت.")
        token = payload.get("accessToken")
        if not isinstance(token, str) or not token:
            logger.warning("ChatGPT session endpoint returned no access token")
            raise FetchError(
                "نشست ChatGPT توکن دسترسی برنگرداند. دوباره وارد chatgpt.com "
                "شوید و CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )
        return token

    async def _fetch(self) -> dict[str, Any]:
        token = await self._access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Cookie": self._config.cookie,
            "Referer": self._config.usage_url,
        }
        account_id = _account_id(token)
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id

        try:
            response = await self._client.get(
                self._config.usage_endpoint, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise FetchError("ChatGPT در زمان مقرر پاسخ نداد.") from exc
        except httpx.InvalidURL as exc:
            logger.warning("ChatGPT usage endpoint is not a valid URL")
            raise FetchError("آدرس ChatGPT معتبر نیست.") from exc
        except (httpx.HTTPError, UnicodeError) as exc:
            logger.warning("ChatGPT usage request failed: %s", type(exc).__name__)
            raise FetchError("دسترسی به ChatGPT برقرار نشد.") from exc

        # The ChatGPT web app treats 401, 403, and 404 from this endpoint the
        # same way: the session cannot read usage. A revoked or rotated
        # session token can surface as a bare 404, so it means "sign in
        # again", not "the response was malformed".
        if response.status_code in (401, 403, 404):
            _log_status("usage endpoint", response)
            raise FetchError(
                f"ChatGPT دسترسی به مصرف را رد کرد (پاسخ {response.status_code}). "
                "دوباره وارد chatgpt.com شوید و CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )
        if response.is_redirect:
            _log_status("usage endpoint", response)
            raise FetchError(
                "نشست ChatGPT منقضی شده است. دوباره وارد chatgpt.com شوید و "
                "CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )
        if response.status_code >= 400:
            _log_status("usage endpoint", response)
            raise FetchError(f"ChatGPT پاسخ {response.status_code} داد.")
        if response.headers.get("content-type", "").startswith("text/html"):
            logger.warning("ChatGPT usage endpoint returned an HTML page")
            raise FetchError(
                "نشست ChatGPT منقضی شده است. دوباره وارد chatgpt.com شوید و "
                "CHATGPT_SESSION_COOKIE را تازه کنید.",
                state="login",
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise FetchError("پاسخ ChatGPT قابل خواندن نبود.") from exc
        if not isinstance(payload, dict):
            raise FetchError("پاسخ ChatGPT شکل مورد انتظار را نداشت.")
        return payload
