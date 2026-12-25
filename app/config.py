"""Configuration, loaded once from the environment (and the project's .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

# Existing environment variables win: deployment sets them in the unit, and the
# .env file is what a local run reads. Neither should silently override the other.
load_dotenv(ENV_FILE, override=False)

DEFAULT_ENDPOINT = "https://api.avalai.ir/user/v1/credit"
DEFAULT_PACKAGES_URL = (
    "https://chat.avalai.ir/platform/billing/packages"
    "?marketplace&q=%DA%A9%D8%AF%D8%B1&sort=price"
)
DEFAULT_HORMOUZ_ENDPOINT = "https://api.hormouz.net/mcp"
DEFAULT_HORMOUZ_BILLING_URL = "https://app.hormouz.net/billing"
DEFAULT_TARS_WALLET_ENDPOINT = "https://tars.chat/api/wallet"
DEFAULT_TARS_WALLET_URL = "https://tars.chat/wallet"
DEFAULT_FARSIROUTER_MCP_ENDPOINT = "https://farsirouter.ir/mcp"
DEFAULT_FARSIROUTER_WALLET_URL = "https://farsirouter.ir/wallet"
DEFAULT_GO_ENDPOINT = "https://opencode.ai/zen/go/v1/usage"
DEFAULT_COMMANDCODE_ENDPOINT = "https://api.commandcode.ai"
DEFAULT_COMMANDCODE_USAGE_URL = "https://commandcode.ai/settings/usage"
DEFAULT_COMMANDCODE_CLI_VERSION = "1.96.2"
DEFAULT_CHATGPT_SESSION_ENDPOINT = "https://chatgpt.com/api/auth/session"
DEFAULT_CHATGPT_USAGE_ENDPOINT = "https://chatgpt.com/backend-api/wham/usage"
DEFAULT_CHATGPT_USAGE_URL = "https://chatgpt.com/codex/settings/usage"
CREDIT_PROVIDERS = ("hormouz", "tars", "farsirouter")


class ConfigError(RuntimeError):
    """A required setting is missing or malformed."""


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    raw = _text(name)
    if not raw:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _int(name: str, default: int, *, low: int, high: int) -> int:
    raw = _text(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, got {value}")
    return value


def _float(name: str, default: float, *, low: float, high: float) -> float:
    raw = _text(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, got {value}")
    return value


def _https_url(name: str, value: str) -> str:
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise ConfigError(f"{name} must be an https:// URL") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise ConfigError(f"{name} must be an https:// URL")
    return value


def _proxy_url(name: str, value: str) -> str:
    """Read an explicit HTTP proxy for one provider; empty means no proxy.

    The dashboard never reads the process environment's proxy variables, so that
    provider keys cannot reach an unconfigured proxy; a provider that needs a
    proxy has to name it here.
    """
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise ConfigError(f"{name} must be an http:// or https:// proxy URL") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{name} must be an http:// or https:// proxy URL")
    return value


def _header_value(name: str, value: str) -> str:
    """Validate a printable-ASCII HTTP header value."""
    if any(ord(char) < 0x20 or ord(char) > 0x7E for char in value):
        raise ConfigError(f"{name} must contain only printable ASCII characters")
    return value


def _api_key(name: str) -> str:
    return _header_value(name, _text(name))


def _cookie_header(name: str) -> str:
    """Read a whole Cookie request header, tolerating a copied "Cookie:" prefix.

    HTTP header values are ASCII: a control byte would be header injection and a
    non-ASCII byte would make httpx raise while building the request, outside the
    card's error path.
    """
    value = _text(name)
    if value.lower().startswith("cookie:"):
        value = value[len("cookie:") :].strip()
    return _header_value(name, value)


@dataclass(frozen=True)
class AccountConfig:
    slot: str
    key: str
    label: str


@dataclass(frozen=True)
class HormouzConfig:
    key: str
    label: str
    endpoint: str
    billing_url: str


@dataclass(frozen=True)
class TarsConfig:
    cookie: str
    label: str
    endpoint: str
    wallet_url: str


@dataclass(frozen=True)
class FarsiRouterConfig:
    key: str
    label: str
    endpoint: str
    wallet_url: str
    key_env: str


@dataclass(frozen=True)
class ChatGptConfig:
    cookie: str
    label: str
    session_endpoint: str
    usage_endpoint: str
    usage_url: str


@dataclass(frozen=True)
class GoAccountConfig:
    slot: str
    key: str
    workspace_id: str
    label: str

    @property
    def missing_env(self) -> tuple[str, ...]:
        """Variable names this card still needs, in the order they are shown."""
        prefix = f"OPENCODE_GO_{self.slot.upper()}"
        missing = []
        if not self.key:
            missing.append(f"{prefix}_API_KEY")
        if not self.workspace_id:
            missing.append(f"{prefix}_WORKSPACE_ID")
        return tuple(missing)


@dataclass(frozen=True)
class CommandCodeConfig:
    key: str
    label: str
    endpoint: str
    usage_url: str
    cli_version: str
    proxy: str
    cache_ttl: int

    @property
    def missing_env(self) -> tuple[str, ...]:
        return () if self.key else ("COMMANDCODE_API_KEY",)


@dataclass(frozen=True)
class Settings:
    secret_key: str
    password_hash: str
    allowed_hosts: tuple[str, ...]
    cookie_secure: bool
    session_idle_hours: int
    session_max_hours: int
    endpoint: str
    packages_url: str
    disk_path: str
    disk_threshold_gib: float
    pulse_path: str
    news_unit: str
    news_stale_minutes: int
    news_status_path: str
    cache_ttl: int
    retry_after: int
    http_timeout: float
    credit_provider: str
    personal: AccountConfig
    hormouz: HormouzConfig
    tars: TarsConfig
    farsirouter_personal: FarsiRouterConfig
    farsirouter_company: FarsiRouterConfig
    chatgpt: ChatGptConfig
    go_endpoint: str
    go_proxy: str
    go_cache_ttl: int
    go_personal: GoAccountConfig
    commandcode: CommandCodeConfig

    @property
    def session_idle_seconds(self) -> int:
        return self.session_idle_hours * 3600

    @property
    def session_max_seconds(self) -> int:
        return self.session_max_hours * 3600


def load_settings() -> Settings:
    """Read and validate every setting. Raises ConfigError with a readable message."""
    secret = _text("VITALS_SECRET_KEY")
    if len(secret) < 32:
        raise ConfigError(
            "VITALS_SECRET_KEY is missing or shorter than 32 characters. "
            "Generate one with: python -c 'import secrets; print(secrets.token_urlsafe(48))'"
        )

    password_hash = _text("VITALS_PASSWORD_HASH")
    if not password_hash.startswith("$argon2"):
        raise ConfigError(
            "VITALS_PASSWORD_HASH is missing or is not an Argon2 hash. "
            "Run: uv run python scripts/set_password.py"
        )

    hosts = tuple(
        h.strip() for h in _text("VITALS_ALLOWED_HOSTS").split(",") if h.strip()
    )
    if not hosts:
        hosts = ("vitals.example.com", "localhost", "127.0.0.1")

    endpoint = _text("AVALAI_CREDIT_ENDPOINT", DEFAULT_ENDPOINT)
    if not endpoint.startswith("https://"):
        raise ConfigError("AVALAI_CREDIT_ENDPOINT must be an https:// URL")

    packages_url = _text("AVALAI_PACKAGES_URL", DEFAULT_PACKAGES_URL)
    if not packages_url.startswith("https://"):
        raise ConfigError("AVALAI_PACKAGES_URL must be an https:// URL")

    hormouz_endpoint = _https_url(
        "HORMOUZ_MCP_ENDPOINT",
        _text("HORMOUZ_MCP_ENDPOINT", DEFAULT_HORMOUZ_ENDPOINT),
    )
    hormouz_billing_url = _https_url(
        "HORMOUZ_BILLING_URL",
        _text("HORMOUZ_BILLING_URL", DEFAULT_HORMOUZ_BILLING_URL),
    )

    credit_provider = _text("VITALS_CREDIT_PROVIDER", "hormouz").lower()
    if credit_provider not in CREDIT_PROVIDERS:
        raise ConfigError(
            "VITALS_CREDIT_PROVIDER must be one of: " + ", ".join(CREDIT_PROVIDERS)
        )

    tars_endpoint = _https_url(
        "TARS_WALLET_ENDPOINT",
        _text("TARS_WALLET_ENDPOINT", DEFAULT_TARS_WALLET_ENDPOINT),
    )
    tars_wallet_url = _https_url(
        "TARS_WALLET_URL",
        _text("TARS_WALLET_URL", DEFAULT_TARS_WALLET_URL),
    )
    tars_cookie = _cookie_header("TARS_SESSION_COOKIE")

    farsirouter_endpoint = _https_url(
        "FARSIROUTER_MCP_ENDPOINT",
        _text("FARSIROUTER_MCP_ENDPOINT", DEFAULT_FARSIROUTER_MCP_ENDPOINT),
    )
    farsirouter_wallet_url = _https_url(
        "FARSIROUTER_WALLET_URL",
        _text("FARSIROUTER_WALLET_URL", DEFAULT_FARSIROUTER_WALLET_URL),
    )
    farsirouter_personal_key = _api_key("FARSIROUTER_PERSONAL_API_KEY")
    farsirouter_company_key = _api_key("FARSIROUTER_COMPANY_API_KEY")

    # ChatGPT has no API key; the card exchanges this web session cookie for a
    # fresh access token. The endpoints are internal and may move, so both stay
    # configurable.
    chatgpt_cookie = _cookie_header("CHATGPT_SESSION_COOKIE")
    chatgpt_session_endpoint = _https_url(
        "CHATGPT_SESSION_ENDPOINT",
        _text("CHATGPT_SESSION_ENDPOINT", DEFAULT_CHATGPT_SESSION_ENDPOINT),
    )
    chatgpt_usage_endpoint = _https_url(
        "CHATGPT_USAGE_ENDPOINT",
        _text("CHATGPT_USAGE_ENDPOINT", DEFAULT_CHATGPT_USAGE_ENDPOINT),
    )
    chatgpt_usage_url = _https_url(
        "CHATGPT_USAGE_URL",
        _text("CHATGPT_USAGE_URL", DEFAULT_CHATGPT_USAGE_URL),
    )

    # The Go usage endpoint is undocumented and may move; keeping it configurable
    # means a provider change does not need a code release.
    go_endpoint = _text("OPENCODE_GO_ENDPOINT", DEFAULT_GO_ENDPOINT)
    try:
        go_parts = urlsplit(go_endpoint)
        # Reading `.port` validates it: httpx may leak an out-of-range port as a
        # non-HTTPError while connecting, which would escape the card's error path.
        _ = go_parts.port
        go_url_valid = go_parts.scheme == "https" and bool(go_parts.hostname)
    except ValueError:
        go_url_valid = False
    if not go_url_valid:
        raise ConfigError("OPENCODE_GO_ENDPOINT must be an https:// URL")

    # Empty keeps the Go client on the direct path, which is the default. A proxy
    # is set only where the direct route to the provider is unusably slow.
    go_proxy = _proxy_url("OPENCODE_GO_PROXY", _text("OPENCODE_GO_PROXY"))

    # Command Code has no public billing endpoint; the official CLI reads the
    # undocumented /alpha/* routes on the API root with a bearer key and its
    # client version header. Keep the endpoint and version configurable so a
    # provider change does not need a code release.
    commandcode_endpoint = _https_url(
        "COMMANDCODE_ENDPOINT",
        _text("COMMANDCODE_ENDPOINT", DEFAULT_COMMANDCODE_ENDPOINT),
    )
    commandcode_usage_url = _https_url(
        "COMMANDCODE_USAGE_URL",
        _text("COMMANDCODE_USAGE_URL", DEFAULT_COMMANDCODE_USAGE_URL),
    )
    commandcode_key = _api_key("COMMANDCODE_API_KEY")
    commandcode_cli_version = _text(
        "COMMANDCODE_CLI_VERSION", DEFAULT_COMMANDCODE_CLI_VERSION
    )
    if not commandcode_cli_version:
        commandcode_cli_version = DEFAULT_COMMANDCODE_CLI_VERSION
    commandcode_cli_version = _header_value(
        "COMMANDCODE_CLI_VERSION", commandcode_cli_version
    )
    commandcode_proxy = _proxy_url("COMMANDCODE_PROXY", _text("COMMANDCODE_PROXY"))

    # No existence check: a mount can appear after the service starts, and the card
    # shows a read failure rather than the process refusing to boot.
    disk_path = _text("VITALS_DISK_PATH", "/")
    if not disk_path:
        raise ConfigError("VITALS_DISK_PATH must not be empty")

    # Empty means the bot pulse is not set up, and the card says so. No existence
    # check: the crier may not have run yet, and the card has a state for that.
    pulse_path = _text("VITALS_PULSE_PATH")

    # The news sender's systemd unit is read with `systemctl --user show`; an empty
    # value leaves its card unconfigured. The timer interval is the unit's own, so
    # the staleness limit is a setting rather than a value inferred here.
    news_unit = _text("VITALS_NEWS_UNIT")
    news_stale_minutes = _int("VITALS_NEWS_STALE_MINUTES", 30, low=5, high=10_080)
    # Optional record of the sender's last completed run. Empty keeps the card
    # systemd-only; a configured path is read on every request and fails closed.
    news_status_path = _text("VITALS_NEWS_STATUS_PATH")

    session_idle_hours = _int("VITALS_SESSION_IDLE_HOURS", 168, low=1, high=720)
    session_max_hours = _int("VITALS_SESSION_MAX_HOURS", 720, low=1, high=8760)
    if session_max_hours < session_idle_hours:
        raise ConfigError(
            "VITALS_SESSION_MAX_HOURS must be at least VITALS_SESSION_IDLE_HOURS"
        )

    return Settings(
        secret_key=secret,
        password_hash=password_hash,
        allowed_hosts=hosts,
        cookie_secure=_bool("VITALS_COOKIE_SECURE", True),
        session_idle_hours=session_idle_hours,
        session_max_hours=session_max_hours,
        endpoint=endpoint,
        packages_url=packages_url,
        disk_path=disk_path,
        disk_threshold_gib=_float(
            "VITALS_DISK_THRESHOLD_GIB", 2.0, low=0.1, high=1_000_000
        ),
        pulse_path=pulse_path,
        news_unit=news_unit,
        news_stale_minutes=news_stale_minutes,
        news_status_path=news_status_path,
        cache_ttl=_int("VITALS_CACHE_TTL", 30, low=5, high=3600),
        retry_after=_int("VITALS_RETRY_AFTER", 120, low=5, high=3600),
        http_timeout=_float("VITALS_HTTP_TIMEOUT", 12, low=2, high=60),
        credit_provider=credit_provider,
        personal=AccountConfig(
            slot="personal",
            key=_text("AVALAI_PERSONAL_API_KEY"),
            label=_text("AVALAI_PERSONAL_LABEL", "حساب اول"),
        ),
        hormouz=HormouzConfig(
            key=_text("HORMOUZ_API_KEY"),
            label=_text("HORMOUZ_LABEL", "هرمز"),
            endpoint=hormouz_endpoint,
            billing_url=hormouz_billing_url,
        ),
        tars=TarsConfig(
            cookie=tars_cookie,
            label=_text("TARS_LABEL", "تارس"),
            endpoint=tars_endpoint,
            wallet_url=tars_wallet_url,
        ),
        farsirouter_personal=FarsiRouterConfig(
            key=farsirouter_personal_key,
            label=_text("FARSIROUTER_PERSONAL_LABEL", "فارسی روتر — شخصی"),
            endpoint=farsirouter_endpoint,
            wallet_url=farsirouter_wallet_url,
            key_env="FARSIROUTER_PERSONAL_API_KEY",
        ),
        farsirouter_company=FarsiRouterConfig(
            key=farsirouter_company_key,
            label=_text("FARSIROUTER_COMPANY_LABEL", "فارسی روتر"),
            endpoint=farsirouter_endpoint,
            wallet_url=farsirouter_wallet_url,
            key_env="FARSIROUTER_COMPANY_API_KEY",
        ),
        chatgpt=ChatGptConfig(
            cookie=chatgpt_cookie,
            label=_text("CHATGPT_LABEL", "ChatGPT Plus — شرکت"),
            session_endpoint=chatgpt_session_endpoint,
            usage_endpoint=chatgpt_usage_endpoint,
            usage_url=chatgpt_usage_url,
        ),
        go_endpoint=go_endpoint,
        go_proxy=go_proxy,
        # Go windows move slowly, and the client polls this endpoint less often
        # than AvalAI credit, so it gets its own longer cache.
        go_cache_ttl=_int("OPENCODE_GO_CACHE_TTL", 300, low=30, high=3600),
        go_personal=GoAccountConfig(
            slot="personal",
            key=_text("OPENCODE_GO_PERSONAL_API_KEY"),
            workspace_id=_text("OPENCODE_GO_PERSONAL_WORKSPACE_ID"),
            label=_text("OPENCODE_GO_PERSONAL_LABEL", "OpenCode Go — شخصی"),
        ),
        commandcode=CommandCodeConfig(
            key=commandcode_key,
            label=_text("COMMANDCODE_LABEL", "CommandCode — شخصی"),
            endpoint=commandcode_endpoint,
            usage_url=commandcode_usage_url,
            cli_version=commandcode_cli_version,
            proxy=commandcode_proxy,
            # Windows move slowly, so the Command Code account read can be cached
            # longer than the AvalAI credit.
            cache_ttl=_int("COMMANDCODE_CACHE_TTL", 300, low=30, high=3600),
        ),
    )
