"""The FastAPI application: two routes of data, one login, one logout."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import auth
from .chatgpt import ChatGptService
from .commandcode import CommandCodeService
from .config import CREDIT_PROVIDERS, Settings, load_settings
from .disk import read_disk
from .formatting import (
    ago,
    asset,
    clock,
    countdown,
    duration,
    money,
    percent,
    short_countdown,
    usd,
)
from .farsirouter import FarsiRouterCredit, FarsiRouterService
from .hormouz import HormouzCredit, HormouzService
from .pulse import read_pulse
from .security import LoginThrottle, SecurityHeadersMiddleware
from .tars import TarsCredit, TarsService
from .today import read_today
from .unit import read_unit

logger = logging.getLogger("vitals")

BASE_DIR = Path(__file__).resolve().parent
MAX_FORM_BYTES = 4096

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters.update(
    {
        "money": money,
        "percent": percent,
        "duration": duration,
        "countdown": countdown,
        "short_countdown": short_countdown,
        "ago": ago,
        "clock": clock,
        "usd": usd,
    }
)
templates.env.globals["asset"] = asset


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _render(
    request: Request,
    name: str,
    context: dict,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        name,
        {"request": request, **context},
        status_code=status_code,
        headers=headers,
    )


async def _read_form(request: Request) -> FormData | None:
    """Read a small urlencoded form, refusing anything that could be an upload."""
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith("application/x-www-form-urlencoded"):
        return None
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        try:
            if int(raw_length) > MAX_FORM_BYTES:
                return None
        except ValueError:
            return None
    try:
        return await request.form(max_fields=10, max_part_size=2048)
    except Exception:  # noqa: BLE001 - malformed body is a refused request
        return None


def _latest(
    accounts: tuple[
        HormouzCredit | TarsCredit | FarsiRouterCredit, ...
    ],
):
    stamps = [
        account.fetched_at for account in accounts if account.fetched_at is not None
    ]
    return max(stamps) if stamps else None


def _live_failed(live: bool, *credits) -> bool:
    return live and any(getattr(credit, "error", "") for credit in credits)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    throttle = LoginThrottle()
    cookie_name = "__Host-vitals" if settings.cookie_secure else "vitals_session"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.commandcode = CommandCodeService(settings)
        app.state.chatgpt = ChatGptService(settings)
        app.state.hormouz = HormouzService(settings)
        app.state.tars = TarsService(settings)
        app.state.farsirouter_personal = FarsiRouterService(
            settings, settings.farsirouter_personal
        )
        app.state.farsirouter_company = FarsiRouterService(
            settings, settings.farsirouter_company
        )
        try:
            yield
        finally:
            await app.state.commandcode.aclose()
            await app.state.chatgpt.aclose()
            await app.state.hormouz.aclose()
            await app.state.tars.aclose()
            await app.state.farsirouter_personal.aclose()
            await app.state.farsirouter_company.aclose()

    app = FastAPI(
        title="Vitals",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    credit_labels = {
        "hormouz": settings.hormouz.label,
        "tars": settings.tars.label,
        "farsirouter": settings.farsirouter_company.label,
    }
    credit_provider_options = [
        (name, credit_labels[name]) for name in CREDIT_PROVIDERS
    ]

    async def credit_card(request: Request, provider: str, *, live: bool):
        if provider == "tars":
            return await request.app.state.tars.summary(live=live)
        if provider == "farsirouter":
            return await request.app.state.farsirouter_company.summary(live=live)
        return await request.app.state.hormouz.summary(live=live)

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        if not auth.is_authenticated(request, settings):
            return RedirectResponse("/login", status_code=303)
        # The page carries placeholders only: every panel reads its own provider
        # from the browser, so opening the dashboard never waits for the slowest
        # one and a slow provider cannot hold the other cards back.
        return _render(
            request,
            "dashboard.html",
            {
                "csrf": auth.csrf_token(request),
                "credit_provider": settings.credit_provider,
                "credit_provider_values": ",".join(CREDIT_PROVIDERS),
            },
        )

    async def panel_commandcode(request: Request, live: bool) -> tuple[str, dict]:
        commandcode = await request.app.state.commandcode.summary(live=live)
        return "panels/commandcode.html", {
            "commandcode": commandcode,
            "live_failed": _live_failed(live, commandcode),
        }

    async def panel_chatgpt(request: Request, live: bool) -> tuple[str, dict]:
        chatgpt = await request.app.state.chatgpt.summary(live=live)
        return "panels/chatgpt.html", {
            "chatgpt": chatgpt,
            "live_failed": _live_failed(live, chatgpt),
        }

    async def panel_farsirouter(request: Request, live: bool) -> tuple[str, dict]:
        credit = await request.app.state.farsirouter_personal.summary(live=live)
        return "panels/farsirouter.html", {
            "credit": credit,
            "updated_at": _latest((credit,)),
            "live_failed": _live_failed(live, credit),
        }

    async def panel_credit(request: Request, live: bool) -> tuple[str, dict]:
        provider = request.query_params.get("provider", "").strip().lower()
        if provider not in CREDIT_PROVIDERS:
            provider = settings.credit_provider
        credit = await credit_card(request, provider, live=live)
        return "panels/credit.html", {
            "credit": credit,
            "credit_provider": provider,
            "credit_providers": credit_provider_options,
            "updated_at": _latest((credit,)),
            "live_failed": _live_failed(live, credit),
        }

    async def panel_system(request: Request, live: bool) -> tuple[str, dict]:
        # Local reads: no provider, no cache, and nothing to wait for. The date
        # strip rides in the same response so it reloads with the system panel.
        disk, news, pulse = await asyncio.gather(
            asyncio.to_thread(
                read_disk, settings.disk_path, settings.disk_threshold_gib
            ),
            asyncio.to_thread(
                read_unit,
                settings.news_unit,
                settings.news_stale_minutes,
                settings.news_status_path,
            ),
            asyncio.to_thread(read_pulse, settings.pulse_path),
        )
        return "panels/system.html", {
            "today": read_today(),
            "disk": disk,
            "news": news,
            "pulse": pulse,
        }

    panels = {
        "commandcode": panel_commandcode,
        "chatgpt": panel_chatgpt,
        "farsirouter": panel_farsirouter,
        "credit": panel_credit,
        "system": panel_system,
    }

    @app.get("/partials/panel/{name}", response_class=HTMLResponse)
    async def panel_partial(
        request: Request, name: str, live: bool = False
    ) -> HTMLResponse:
        if not auth.is_authenticated(request, settings):
            # A redirect here would be followed by fetch() and swap the login page
            # into the dashboard. A 401 lets the client navigate instead.
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        handler = panels.get(name)
        if handler is None:
            return JSONResponse({"error": "unknown panel"}, status_code=404)
        template, context = await handler(request, live)
        return _render(request, template, context)

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> HTMLResponse:
        if auth.is_authenticated(request, settings):
            return RedirectResponse("/", status_code=303)
        return _render(
            request, "login.html", {"csrf": auth.csrf_token(request), "error": ""}
        )

    @app.post("/login")
    async def login_submit(request: Request):
        ip = _client_ip(request)
        wait = throttle.retry_after(ip)
        if wait:
            return _render(
                request,
                "login.html",
                {
                    "csrf": auth.csrf_token(request),
                    "error": f"تلاش‌های ناموفق زیاد بوده است. {duration(wait)} دیگر دوباره امتحان کنید.",
                },
                status_code=429,
                headers={"Retry-After": str(wait)},
            )

        form = await _read_form(request)
        if form is None:
            return _render(
                request,
                "login.html",
                {
                    "csrf": auth.csrf_token(request),
                    "error": "درخواست قابل خواندن نبود.",
                },
                status_code=400,
            )

        if not auth.csrf_valid(request, form.get("csrf")):
            return _render(
                request,
                "login.html",
                {
                    "csrf": auth.csrf_token(request),
                    "error": "نشست منقضی شده است؛ صفحه را دوباره باز کنید.",
                },
                status_code=403,
            )

        password = form.get("password")
        if not isinstance(password, str) or not auth.verify_password(
            settings, password
        ):
            throttle.record_failure(ip)
            logger.warning("failed dashboard login from %s", ip)
            wait = throttle.retry_after(ip)
            if wait:
                return _render(
                    request,
                    "login.html",
                    {
                        "csrf": auth.csrf_token(request),
                        "error": f"تلاش‌های ناموفق زیاد بوده است. {duration(wait)} دیگر دوباره امتحان کنید.",
                    },
                    status_code=429,
                    headers={"Retry-After": str(wait)},
                )
            return _render(
                request,
                "login.html",
                {"csrf": auth.csrf_token(request), "error": "رمز عبور نادرست است."},
                status_code=401,
            )

        throttle.record_success(ip)
        auth.start_session(request, settings)
        logger.info("successful dashboard login from %s", ip)
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        form = await _read_form(request)
        if form is None or not auth.csrf_valid(request, form.get("csrf")):
            return PlainTextResponse("درخواست معتبر نیست.", status_code=403)
        auth.end_session(request)
        return RedirectResponse("/login", status_code=303)

    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts)
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie=cookie_name,
        max_age=settings.session_max_seconds,
        path="/",
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.cookie_secure)

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    return app


app = create_app()
