"""Reading the FarsiRouter wallet balance through its read-only MCP server.

FarsiRouter's API-key routes do not expose the wallet balance. The documented
MCP server at `https://farsirouter.ir/mcp` has a read-only `get_balance` tool
that returns the available balance of the account that owns the API key in USD
(and its Toman equivalent).

The balance is one JSON-RPC `tools/call`; the server returns the balance as
structured content or text. A key restricted to models, providers, endpoints or
a budget cannot read the balance. Nothing here writes to the provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import FarsiRouterConfig, Settings

logger = logging.getLogger("vitals.farsirouter")

# Only explicitly USD-labelled available-balance fields are read; the response
# also carries a Toman equivalent, and a generic balance could be another figure.
_AVAILABLE_USD_KEYS = (
    "available_usd",
    "available_balance_usd",
    "available_wallet_usd",
)


@dataclass(frozen=True)
class FarsiRouterCredit:
    label: str
    wallet_url: str
    key_env: str
    configured: bool
    state: str
    available: float | None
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
            "live": "دریافت زنده از فارسی روتر",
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


def _find_amount(payload: dict[str, Any]) -> float | None:
    def search(node: dict[str, Any], in_available: bool) -> float | None:
        for key in _AVAILABLE_USD_KEYS:
            amount = _num(node.get(key))
            if amount is not None:
                return amount
        if in_available:
            amount = _num(node.get("usd"))
            if amount is not None:
                return amount
        for key in ("wallet", "balance", "available", "data", "result", "summary"):
            child = node.get(key)
            if isinstance(child, dict):
                amount = search(child, in_available or key == "available")
                if amount is not None:
                    return amount
        return None

    return search(payload, False)


def _payload_from_text(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    candidates = [raw]
    if "```" in raw:
        for block in raw.split("```"):
            block = block.strip()
            if block.lower().startswith("json"):
                block = block[4:].strip()
            if block:
                candidates.append(block)
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


_NUMBER_RE = re.compile(r"[0-9][0-9,]*(?:\.[0-9]+)?")


def _amount_from_text(text: str) -> float | None:
    """Read one unambiguous labelled USD amount from a plain-text answer."""
    for line in text.splitlines():
        if not re.search(
            r"(available|balance|remaining|موجودی|قابل استفاده)", line, re.IGNORECASE
        ):
            continue
        if re.search(
            r"(toman|تومان|rial|ریال|rate|نرخ|exchange|=|\bis\b)", line, re.IGNORECASE
        ):
            continue
        numbers = _NUMBER_RE.findall(line)
        if len(numbers) != 1:
            continue
        number = numbers[0]
        prefix = re.search(
            rf"\$\s*{re.escape(number)}(?![0-9])", line, re.IGNORECASE
        )
        suffix = re.search(
            rf"(?<![0-9]){re.escape(number)}\s*(?:USD|دلار)",
            line,
            re.IGNORECASE,
        )
        if prefix is None and suffix is None:
            continue
        amount = _num(number.replace(",", ""))
        if amount is not None:
            return amount
    return None


def analyze(
    payload: dict[str, Any],
    *,
    source: str,
    fetched_at: datetime | None,
    error: str = "",
) -> FarsiRouterCredit:
    """Turn the MCP balance payload into the USD number the card shows.

    A changed response shape produces "could not read it", never a fake zero.
    """
    available = _find_amount(payload)
    if available is None:
        state = "unknown"
        error = error or "فیلد موجودی در پاسخ فارسی روتر خوانده نشد؛ صفر فرض نشد."
    elif available <= 0:
        state = "empty"
    else:
        state = "ok"

    return FarsiRouterCredit(
        label="",
        wallet_url="",
        key_env="",
        configured=True,
        state=state,
        available=available,
        error=error,
        source=source,
        fetched_at=fetched_at,
    )


def _with_label(
    credit: FarsiRouterCredit, config: FarsiRouterConfig
) -> FarsiRouterCredit:
    return replace(
        credit,
        label=config.label,
        wallet_url=config.wallet_url,
        key_env=config.key_env,
    )


def _unconfigured(config: FarsiRouterConfig) -> FarsiRouterCredit:
    return FarsiRouterCredit(
        label=config.label,
        wallet_url=config.wallet_url,
        key_env=config.key_env,
        configured=False,
        state="unknown",
        available=None,
        error="",
        source="none",
        fetched_at=None,
    )


def _unavailable(
    config: FarsiRouterConfig,
    error: str,
    source: str = "none",
    fetched_at: datetime | None = None,
) -> FarsiRouterCredit:
    return FarsiRouterCredit(
        label=config.label,
        wallet_url=config.wallet_url,
        key_env=config.key_env,
        configured=True,
        state="unknown",
        available=None,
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
    raise FetchError("پاسخ فارسی روتر قابل خواندن نبود.")


def _result_text(result: dict[str, Any]) -> str:
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


class FarsiRouterService:
    """Reads the FarsiRouter wallet with a short cache and a failure backoff.

    The dashboard redraws often, so a successful read is kept for the shared
    provider TTL and a failure for `VITALS_RETRY_AFTER`. A live read — the
    dashboard's refresh button — skips both waits.
    """

    def __init__(self, settings: Settings, config: FarsiRouterConfig) -> None:
        self._settings = settings
        self._config = config
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout),
            follow_redirects=False,
            # Do not let an environment proxy silently receive the API key.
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

    async def summary(self, *, live: bool = False) -> FarsiRouterCredit:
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
                logger.exception("could not analyze the FarsiRouter response")
                return _unavailable(self._config, "پاسخ فارسی روتر قابل خواندن نبود.")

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
            raise FetchError("فارسی روتر در زمان مقرر پاسخ نداد.") from exc
        except (httpx.HTTPError, UnicodeError) as exc:
            logger.warning("FarsiRouter request failed: %s", type(exc).__name__)
            raise FetchError("دسترسی به فارسی روتر برقرار نشد.") from exc

        if response.status_code in (401, 403):
            raise FetchError(
                f"کلید فارسی روتر رد شد (پاسخ {response.status_code}). "
                "یک کلید نامحدود بسازید که به مدل، ارائه‌دهنده، مسیر یا بودجه "
                "محدود نباشد."
            )
        if response.is_redirect:
            raise FetchError(
                "درخواست موجودی به فارسی روتر هدایت شد. "
                "نشانی FARSIROUTER_MCP_ENDPOINT را بررسی کنید."
            )
        if response.status_code >= 400:
            raise FetchError(f"فارسی روتر پاسخ {response.status_code} داد.")

        envelope = _envelope(response)
        if envelope.get("error") is not None:
            logger.warning("FarsiRouter MCP returned an error")
            raise FetchError("فارسی روتر درخواست موجودی را رد کرد.")
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise FetchError("پاسخ فارسی روتر شکل مورد انتظار را نداشت.")
        if result.get("isError"):
            detail = _result_text(result).lower()
            if "key" in detail:
                raise FetchError(
                    "کلید فارسی روتر رد شد یا اجازهٔ خواندن موجودی ندارد. "
                    "یک کلید نامحدود بسازید که به مدل، ارائه‌دهنده، مسیر یا "
                    "بودجه محدود نباشد."
                )
            raise FetchError("ابزار موجودی فارسی روتر خطا داد.")

        structured = result.get("structuredContent")
        if structured is not None:
            if isinstance(structured, dict) and _find_amount(structured) is not None:
                return structured
            raise FetchError("پاسخ فارسی روتر فیلد موجودی را نداشت.")

        content = result.get("content")
        if not isinstance(content, list):
            raise FetchError("پاسخ فارسی روتر فیلد محتوا را نداشت.")
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            payload = _payload_from_text(text)
            if payload is not None:
                if _find_amount(payload) is not None:
                    return payload
                continue
            amount = _amount_from_text(text)
            if amount is not None:
                return {"available_usd": amount}
        raise FetchError("پاسخ فارسی روتر فیلد موجودی را نداشت.")
