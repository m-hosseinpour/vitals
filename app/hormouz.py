"""Reading the Hormouz account balance through its read-only MCP server.

Hormouz's REST API does not expose the balance. The documented MCP server at
`https://api.hormouz.net/mcp` has a `get_balance` tool that returns the prepaid
balance, credit line and spend today/this month in USD. It needs a read-only
account key (`account:read`), which cannot spend credit.

The balance is one JSON-RPC `tools/call`; the server returns the balance as a
JSON string in the first text content item. Nothing here writes to the provider.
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

from .config import HormouzConfig, Settings

logger = logging.getLogger("vitals.hormouz")


@dataclass(frozen=True)
class HormouzCredit:
    label: str
    billing_url: str
    configured: bool
    state: str
    available: float | None
    balance: float | None
    credit_limit: float | None
    spend_today: float | None
    spend_this_month: float | None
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
            return "کلید تنظیم نشده"
        return {
            "live": "دریافت زنده از هرمز",
            "cache": "از حافظه‌ی موقت",
            "stale": "آخرین دریافت موفق",
            "none": "دریافت ناموفق",
        }.get(self.source, "دریافت ناموفق")


class FetchError(Exception):
    """The provider could not be read. The message is safe to show to the user."""


def _num(value: Any) -> float | None:
    """Amounts must be finite numbers; booleans and NaN are not amounts."""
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
) -> HormouzCredit:
    """Turn the MCP balance payload into the numbers the dashboard shows.

    A changed response shape produces "could not read it", never a fake zero.
    """
    available = _num(payload.get("available_usd"))
    balance = _num(payload.get("balance_usd"))
    if available is None:
        available = balance
    credit_limit = _num(payload.get("credit_limit_usd"))
    spend_today = _num(payload.get("spend_today_usd"))
    spend_this_month = _num(payload.get("spend_this_month_usd"))

    if available is None:
        state = "unknown"
        error = error or "فیلد موجودی در پاسخ هرمز خوانده نشد؛ صفر فرض نشد."
    elif available <= 0:
        state = "empty"
    else:
        state = "ok"

    return HormouzCredit(
        label="",
        billing_url="",
        configured=True,
        state=state,
        available=available,
        balance=balance,
        credit_limit=credit_limit,
        spend_today=spend_today,
        spend_this_month=spend_this_month,
        error=error,
        source=source,
        fetched_at=fetched_at,
    )


def _with_label(credit: HormouzCredit, config: HormouzConfig) -> HormouzCredit:
    return replace(credit, label=config.label, billing_url=config.billing_url)


def _unconfigured(config: HormouzConfig) -> HormouzCredit:
    return HormouzCredit(
        label=config.label,
        billing_url=config.billing_url,
        configured=False,
        state="unknown",
        available=None,
        balance=None,
        credit_limit=None,
        spend_today=None,
        spend_this_month=None,
        error="",
        source="none",
        fetched_at=None,
    )


def _unavailable(
    config: HormouzConfig,
    error: str,
    source: str = "none",
    fetched_at: datetime | None = None,
) -> HormouzCredit:
    return HormouzCredit(
        label=config.label,
        billing_url=config.billing_url,
        configured=True,
        state="unknown",
        available=None,
        balance=None,
        credit_limit=None,
        spend_today=None,
        spend_this_month=None,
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


def _envelope(response: httpx.Response) -> dict[str, Any]:
    """Read the JSON-RPC envelope, including an SSE-framed response."""
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        return payload

    for line in response.text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            event = json.loads(chunk)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(event, dict):
            return event
    raise FetchError("پاسخ هرمز قابل خواندن نبود.")


class HormouzService:
    """Reads the Hormouz balance with a short cache and a failure backoff.

    The dashboard redraws often, so a successful read is kept for the shared
    provider TTL and a failure for `VITALS_RETRY_AFTER`. A live read — the
    dashboard's refresh button — skips both waits.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._config = settings.hormouz
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout, connect=5.0),
            follow_redirects=False,
            # Do not let an environment proxy silently receive the account key.
            trust_env=False,
            headers={
                "Accept": "application/json, text/event-stream",
                "User-Agent": "vitals/0.1",
            },
        )
        self._cache: _CacheEntry | None = None
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def summary(self, *, live: bool = False) -> HormouzCredit:
        if not self._config.key:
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
                logger.exception("could not analyze the Hormouz response")
                return _unavailable(self._config, "پاسخ هرمز قابل خواندن نبود.")

    async def _fetch(self) -> dict[str, Any]:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_balance", "arguments": {}},
        }
        try:
            response = await self._client.post(
                self._config.endpoint,
                headers={"Authorization": f"Bearer {self._config.key}"},
                json=request,
            )
        except httpx.TimeoutException as exc:
            raise FetchError("هرمز در زمان مقرر پاسخ نداد.") from exc
        except httpx.HTTPError as exc:
            logger.warning("Hormouz request failed: %s", type(exc).__name__)
            raise FetchError("دسترسی به هرمز برقرار نشد.") from exc

        if response.status_code in (401, 403):
            raise FetchError(
                f"کلید هرمز رد شد (پاسخ {response.status_code}). "
                "کلید فقط‌خواندنی با دسترسی account:read لازم است."
            )
        if response.status_code >= 400:
            raise FetchError(f"هرمز پاسخ {response.status_code} داد.")

        envelope = _envelope(response)
        if envelope.get("error") is not None:
            logger.warning("Hormouz MCP returned an error")
            raise FetchError("هرمز درخواست موجودی را رد کرد.")
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise FetchError("پاسخ هرمز شکل مورد انتظار را نداشت.")
        if result.get("isError"):
            raise FetchError("ابزار موجودی هرمز خطا داد.")

        content = result.get("content")
        if not isinstance(content, list):
            raise FetchError("پاسخ هرمز فیلد محتوا را نداشت.")
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            try:
                payload = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(payload, dict) and (
                "available_usd" in payload or "balance_usd" in payload
            ):
                return payload
        raise FetchError("پاسخ هرمز فیلد موجودی را نداشت.")
