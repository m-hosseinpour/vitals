"""Reading the Tars account wallet through the signed-in dashboard session.

Tars does not document a balance endpoint for API keys; account routes answer
`api_key_route_forbidden` to them. The dashboard reads the same wallet the Tars
web panel shows, `GET https://tars.chat/api/wallet`, with the session cookie.
The response holds `available_usd` (free credit), `reserved_usd` (held for
requests still running) and the top-up hints.

The cookie is a spend-capable session, so it never leaves the server and is only
sent to the configured endpoint. A session expires ten days after login; an
expired or rejected cookie is an error, never a zero balance.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import Settings, TarsConfig

logger = logging.getLogger("vitals.tars")


@dataclass(frozen=True)
class TarsCredit:
    label: str
    wallet_url: str
    configured: bool
    state: str
    available: float | None
    reserved: float | None
    total: float | None
    warnings: tuple[str, ...]
    error: str
    source: str
    fetched_at: datetime | None

    @property
    def chip_text(self) -> str:
        if not self.configured:
            return "تنظیم نشده"
        return {
            "ok": "موجود",
            "empty": "تمام‌شده",
            "unknown": "نامشخص",
        }.get(self.state, "نامشخص")

    @property
    def chip_tone(self) -> str:
        if not self.configured:
            return "muted"
        return {
            "ok": "ok",
            "empty": "danger",
            "unknown": "warn",
        }.get(self.state, "warn")

    @property
    def source_text(self) -> str:
        if not self.configured:
            return "کوکی نشست تنظیم نشده"
        return {
            "live": "دریافت زنده از تارس",
            "cache": "از حافظه‌ی موقت",
            "stale": "آخرین دریافت موفق",
            "none": "دریافت ناموفق",
        }.get(self.source, "دریافت ناموفق")


class FetchError(Exception):
    """The provider could not be read. The message is safe to show to the user."""


def _num(value: Any) -> float | None:
    """Amounts arrive as decimal strings; booleans and NaN are not amounts."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def analyze(
    payload: dict[str, Any],
    *,
    source: str,
    fetched_at: datetime | None,
    error: str = "",
) -> TarsCredit:
    """Turn the dashboard wallet payload into the numbers the card shows.

    A changed response shape produces "could not read it", never a fake zero.
    """
    available = _num(payload.get("available_usd"))
    if available is None:
        # Keep working if Tars renames the free balance to a plain balance.
        available = _num(payload.get("balance_usd"))
    reserved = _num(payload.get("reserved_usd"))

    warnings: list[str] = []
    if available is None:
        state = "unknown"
        error = error or "فیلد موجودی در پاسخ تارس خوانده نشد؛ صفر فرض نشد."
        total = None
    else:
        if "reserved_usd" in payload and reserved is None:
            warnings.append("فیلد رزروشده در پاسخ تارس خوانده نشد.")
        total = available + (reserved or 0.0)
        state = "empty" if available <= 0 else "ok"

    return TarsCredit(
        label="",
        wallet_url="",
        configured=True,
        state=state,
        available=available,
        reserved=reserved,
        total=total,
        warnings=tuple(warnings),
        error=error,
        source=source,
        fetched_at=fetched_at,
    )


def _with_label(credit: TarsCredit, config: TarsConfig) -> TarsCredit:
    return replace(credit, label=config.label, wallet_url=config.wallet_url)


def _unconfigured(config: TarsConfig) -> TarsCredit:
    return TarsCredit(
        label=config.label,
        wallet_url=config.wallet_url,
        configured=False,
        state="unknown",
        available=None,
        reserved=None,
        total=None,
        warnings=(),
        error="",
        source="none",
        fetched_at=None,
    )


def _unavailable(
    config: TarsConfig,
    error: str,
    source: str = "none",
    fetched_at: datetime | None = None,
) -> TarsCredit:
    return TarsCredit(
        label=config.label,
        wallet_url=config.wallet_url,
        configured=True,
        state="unknown",
        available=None,
        reserved=None,
        total=None,
        warnings=(),
        error=error,
        source=source,
        fetched_at=fetched_at,
    )


# --- fetching ----------------------------------------------------------------


@dataclass
class _CacheEntry:
    payload: dict[str, Any] | None
    fetched_at: datetime | None
    fetched_mono: float
    error: str = ""
    error_mono: float = 0.0


class TarsService:
    """Reads the Tars wallet with a short cache and a failure backoff.

    The dashboard redraws often, so a successful read is kept for the shared
    provider TTL and a failure for `VITALS_RETRY_AFTER`. A live read — the
    dashboard's refresh button — skips both waits.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._config = settings.tars
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout, connect=5.0),
            follow_redirects=False,
            # Do not let an environment proxy silently receive the session cookie.
            trust_env=False,
            headers={
                "Accept": "application/json",
                "User-Agent": "vitals/0.1",
            },
        )
        self._cache: _CacheEntry | None = None
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def summary(self, *, live: bool = False) -> TarsCredit:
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
                        return _with_label(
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
                        source="none",
                        fetched_at=entry.fetched_at,
                    )
                if (
                    entry.payload is not None
                    and now_mono - entry.fetched_mono < self._settings.cache_ttl
                ):
                    return _with_label(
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
                )
                if entry is not None and entry.payload is not None:
                    return _with_label(
                        analyze(
                            entry.payload,
                            source="stale",
                            fetched_at=entry.fetched_at,
                            error=message,
                        ),
                        self._config,
                    )
                return _unavailable(self._config, message)

            fetched_at = datetime.now(UTC)
            self._cache = _CacheEntry(
                payload=payload,
                fetched_at=fetched_at,
                fetched_mono=now_mono,
            )
            try:
                return _with_label(
                    analyze(payload, source="live", fetched_at=fetched_at),
                    self._config,
                )
            except Exception:
                logger.exception("could not analyze the Tars response")
                return _unavailable(self._config, "پاسخ تارس قابل خواندن نبود.")

    async def _fetch(self) -> dict[str, Any]:
        try:
            response = await self._client.get(
                self._config.endpoint,
                headers={"Cookie": self._config.cookie},
            )
        except httpx.TimeoutException as exc:
            raise FetchError("تارس در زمان مقرر پاسخ نداد.") from exc
        except (httpx.HTTPError, UnicodeError) as exc:
            logger.warning("Tars request failed: %s", type(exc).__name__)
            raise FetchError("دسترسی به تارس برقرار نشد.") from exc

        if response.status_code in (401, 403):
            raise FetchError(
                f"کوکی نشست تارس رد شد (پاسخ {response.status_code}). "
                "دوباره وارد پنل تارس شوید و TARS_SESSION_COOKIE را تازه کنید."
            )
        if response.is_redirect:
            raise FetchError(
                "نشست تارس منقضی شده است. دوباره وارد پنل تارس شوید و "
                "TARS_SESSION_COOKIE را تازه کنید."
            )
        if response.status_code >= 400:
            raise FetchError(f"تارس پاسخ {response.status_code} داد.")
        if response.headers.get("content-type", "").startswith("text/html"):
            raise FetchError(
                "نشست تارس منقضی شده است. دوباره وارد پنل تارس شوید و "
                "TARS_SESSION_COOKIE را تازه کنید."
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise FetchError("پاسخ تارس قابل خواندن نبود.") from exc
        if not isinstance(payload, dict):
            raise FetchError("پاسخ تارس شکل مورد انتظار را نداشت.")
        return payload
