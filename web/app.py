"""CityBot2 Web Dashboard - FastAPI application."""

import asyncio
import json
import logging
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect

# Add project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from database.models import (
    Announcement,
    DataSource,
    Earthquake,
    EmailSubscriber,
    KeywordFilter,
    NewsArticle,
    PostHistory,
    PostQueue,
    SocialAccount,
    User,
    WeatherAlert,
    WeatherReport,
)
from database.operations import DatabaseManager
from social_media.social_media_manager import PLATFORM_CLASSES
from web.auth import (
    SESSION_COOKIE,
    create_session_token,
    encrypt_secret,
    generate_invite_token,
    has_role,
    hash_password,
    setup_code,
    validate_session_token,
    verify_password,
)

logger = logging.getLogger("CityBot2.web")


def _utcnow() -> datetime:
    """Current UTC time as a naive datetime (matches what SQLite/SQLAlchemy
    DateTime columns store here, and what every existing comparison in this
    file assumes). datetime.utcnow() is deprecated; this is the same value
    via the non-deprecated call."""
    return datetime.now(UTC).replace(tzinfo=None)


# ─── Login rate limiting ────────────────────────────────────────────────────
# Simple in-memory sliding-window limiter: this is a single-process admin
# dashboard with no distributed state, so an in-memory dict is sufficient to
# stop brute-force password guessing against /login. Keyed by client IP.
LOGIN_MAX_ATTEMPTS = 8
# Compared against when a login names no account, to keep timing even.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
LOGIN_WINDOW_SECONDS = 900  # 15 minutes
_login_attempts: dict[str, list] = {}

app = FastAPI(title="CityBot2", docs_url=None, redoc_url=None)

# Uvicorn applies X-Forwarded-For/Proto only from proxies listed in
# FORWARDED_ALLOW_IPS (see citybot/__main__.py).


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Baseline headers for installs without Caddy in front (Caddy sets the same)."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


# Mount static files and templates
WEB_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))

# Database manager (lazy init)
_db: DatabaseManager | None = None


def get_db() -> DatabaseManager:
    """Get or create the database manager."""
    global _db
    if _db is None:
        data_dir = PROJECT_ROOT / "data"
        data_dir.mkdir(exist_ok=True)
        db_url = f"sqlite:///{data_dir}/citybot.db"
        _db = DatabaseManager(db_url)
    return _db


def load_city_config_safe() -> dict[str, Any]:
    """Load city config without raising on missing env vars."""
    try:
        city_name = os.getenv("CITY_NAME")
        if not city_name:
            cities_dir = PROJECT_ROOT / "config" / "cities"
            if cities_dir.exists():
                configs = list(cities_dir.glob("*.json"))
                if configs:
                    city_name = configs[0].stem
                    os.environ["CITY_NAME"] = city_name

        if not city_name:
            return {"name": "Unknown", "state": "", "_error": "CITY_NAME not set"}

        config_path = PROJECT_ROOT / "config" / "cities" / f"{city_name}.json"
        if not config_path.exists():
            return {
                "name": city_name,
                "state": "",
                "_error": f"Config file not found: {config_path}",
            }

        with open(config_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001 - never let a bad config file 500 the homepage
        return {"name": "Error", "state": "", "_error": str(e)}


def fmt_timestamp(dt: datetime | None) -> str:
    """Format a datetime for display."""
    if dt is None:
        return "N/A"
    return dt.strftime("%b %d, %Y %I:%M %p")


def fmt_relative(dt: datetime | None) -> str:
    """Format a datetime as relative time."""
    if dt is None:
        return "N/A"
    now = _utcnow()
    diff = now - dt
    seconds = int(diff.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        mins = seconds // 60
        return f"{mins}m ago"
    if seconds < 86400:
        hours = seconds // 3600
        return f"{hours}h ago"
    days = seconds // 86400
    return f"{days}d ago"


# Register template filters
templates.env.filters["fmt_ts"] = fmt_timestamp
templates.env.filters["fmt_rel"] = fmt_relative


# ─── Auth Helpers ──────────────────────────────────────────────────────────────


def get_current_user_or_none(request: Request):
    """Return the logged-in User or None."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    uid = validate_session_token(token)
    if uid is None:
        return None
    db = get_db()
    with db.Session() as session:
        user = session.query(User).filter_by(id=uid, is_active=True).first()
        if user:
            session.expunge(user)
        return user


def require_login(request: Request):
    """Return user or None (caller should redirect if None)."""
    return get_current_user_or_none(request)


def user_count() -> int:
    """Return total number of users in the database."""
    db = get_db()
    with db.Session() as session:
        return session.query(func.count(User.id)).scalar() or 0


def _client_ip(request: Request) -> str:
    """Client IP for login rate limiting.

    Uvicorn has already swapped in the X-Forwarded-For address when the
    request came through a trusted proxy (FORWARDED_ALLOW_IPS). Reading the
    header here directly let anyone dodge the limit by sending a new fake
    address with each guess.
    """
    return request.client.host if request.client else "unknown"


def _login_rate_limited(ip: str) -> bool:
    """Return True if this IP has exceeded the login attempt limit."""
    now = _utcnow().timestamp()
    attempts = [
        t for t in _login_attempts.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS
    ]
    _login_attempts[ip] = attempts
    return len(attempts) >= LOGIN_MAX_ATTEMPTS


def _record_login_attempt(ip: str) -> None:
    """Record a failed login attempt for this IP."""
    now = _utcnow().timestamp()
    _login_attempts.setdefault(ip, []).append(now)


def _clear_login_attempts(ip: str) -> None:
    """Clear attempt history for this IP after a successful login."""
    _login_attempts.pop(ip, None)


def _is_https(request: Request) -> bool:
    """Detect HTTPS via scheme or X-Forwarded-Proto header."""
    if request.url.scheme == "https":
        return True
    return request.headers.get("x-forwarded-proto", "") == "https"


def _set_session_cookie(response, token: str, request: Request):
    """Set the session cookie with appropriate secure flags."""
    secure = _is_https(request)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=86400,
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def get_base_url(request: Request) -> str:
    """Return the public base URL (e.g. https://ventura.news).
    Uses CITYBOT_DOMAIN env var if set, otherwise builds from request."""
    domain = os.getenv("CITYBOT_DOMAIN", "")
    if domain:
        scheme = "https" if _is_https(request) or domain != "localhost" else "http"
        return f"{scheme}://{domain}"
    return str(request.base_url).rstrip("/")


def _flash(response, message, category="success"):
    """Set a flash cookie."""
    response.set_cookie("flash_msg", message, max_age=10, httponly=True)
    response.set_cookie("flash_cat", category, max_age=10, httponly=True)


def _get_flash(request):
    """Read flash from cookies."""
    msg = request.cookies.get("flash_msg", "")
    cat = request.cookies.get("flash_cat", "success")
    return msg, cat


def _base_context(request: Request, **kwargs):
    """Build base template context with user and flash."""
    user = get_current_user_or_none(request)
    flash_msg, flash_cat = _get_flash(request)
    ctx = {
        "request": request,
        "city": load_city_config_safe(),
        "user": user,
        "has_role": has_role,
        "flash_msg": flash_msg,
        "flash_cat": flash_cat,
        "now": _utcnow(),
        "base_url": get_base_url(request),
    }
    ctx.update(kwargs)
    return ctx


def _clear_flash(response):
    """Clear flash cookies."""
    response.delete_cookie("flash_msg")
    response.delete_cookie("flash_cat")
    return response


def _load_json_file(path: Path) -> dict:
    """Blocking JSON file read, meant to be run via asyncio.to_thread."""
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _save_json_file(path: Path, data: dict) -> None:
    """Blocking JSON file write, meant to be run via asyncio.to_thread."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _page_number(request: Request) -> int:
    """?page= as a positive int. A bad value used to raise a 500."""
    try:
        return max(int(request.query_params.get("page", 1)), 1)
    except ValueError:
        return 1


def _table_exists(session, table_name: str) -> bool:
    """Check if a table exists in the database."""
    try:
        inspector = sa_inspect(session.bind)
        return table_name in inspector.get_table_names()
    except Exception:  # noqa: BLE001 - treat any inspection failure as "table missing"
        return False


# ─── Public Routes ─────────────────────────────────────────────────────────────


@app.get("/", response_class=HTMLResponse)
async def feed_page(request: Request):
    """Public community news feed homepage."""
    db = get_db()
    current_type = request.query_params.get("type")
    page = _page_number(request)
    per_page = 20

    feed_items = []
    has_more = False
    weather = None
    alerts = []
    recent_earthquakes = []

    with db.Session() as session:
        # Latest weather for hero
        weather = (
            session.query(WeatherReport)
            .order_by(WeatherReport.timestamp.desc())
            .first()
        )
        # Active alerts
        try:
            alerts = (
                session.query(WeatherAlert)
                .filter(WeatherAlert.expires > _utcnow())
                .order_by(WeatherAlert.severity.desc())
                .all()
            )
        except Exception:  # noqa: BLE001 - alerts are optional, never break the feed page
            alerts = []

        # Recent earthquakes for sidebar
        eq_cutoff = _utcnow() - timedelta(hours=24)
        recent_earthquakes = (
            session.query(Earthquake)
            .filter(Earthquake.timestamp >= eq_cutoff)
            .order_by(Earthquake.timestamp.desc())
            .limit(3)
            .all()
        )

        # Feed items from PostQueue
        if _table_exists(session, "post_queue"):
            try:
                q = session.query(PostQueue).filter(
                    PostQueue.status == "posted",
                    # is_public is nullable, so .is_(True) and == True both drop
                    # NULL rows. .is_(True) is the form ruff's E712 accepts.
                    PostQueue.is_public.is_(True),
                )
                if current_type:
                    q = q.filter(PostQueue.content_type == current_type)
                q = q.order_by(PostQueue.posted_at.desc())

                feed_items = q.offset((page - 1) * per_page).limit(per_page + 1).all()

                if len(feed_items) > per_page:
                    has_more = True
                    feed_items = feed_items[:per_page]
            except Exception:  # noqa: BLE001 - queue read is best-effort on the public feed
                feed_items = []

    ctx = _base_context(
        request,
        feed_items=feed_items,
        current_type=current_type,
        page=page,
        has_more=has_more,
        weather=weather,
        alerts=alerts,
        recent_earthquakes=recent_earthquakes,
    )
    resp = templates.TemplateResponse(request, "feed.html", ctx)
    return _clear_flash(resp)


@app.get("/weather", response_class=HTMLResponse)
async def weather_page(request: Request):
    """Weather history and current conditions."""
    db = get_db()

    with db.Session() as session:
        reports = (
            session.query(WeatherReport)
            .order_by(WeatherReport.timestamp.desc())
            .limit(50)
            .all()
        )
        active_alerts = (
            session.query(WeatherAlert)
            .filter(WeatherAlert.expires > _utcnow())
            .order_by(WeatherAlert.onset.desc())
            .all()
        )
        all_alerts = (
            session.query(WeatherAlert)
            .order_by(WeatherAlert.timestamp.desc())
            .limit(20)
            .all()
        )

    ctx = _base_context(
        request,
        reports=reports,
        active_alerts=active_alerts,
        all_alerts=all_alerts,
    )
    resp = templates.TemplateResponse(request, "weather.html", ctx)
    return _clear_flash(resp)


@app.get("/earthquakes", response_class=HTMLResponse)
async def earthquakes_page(request: Request):
    """Earthquake history."""
    db = get_db()

    with db.Session() as session:
        earthquakes = (
            session.query(Earthquake)
            .order_by(Earthquake.timestamp.desc())
            .limit(100)
            .all()
        )
        eq_24h = _utcnow() - timedelta(hours=24)
        count_24h = (
            session.query(func.count(Earthquake.id))
            .filter(Earthquake.timestamp >= eq_24h)
            .scalar()
            or 0
        )
        max_mag = (
            session.query(func.max(Earthquake.magnitude))
            .filter(Earthquake.timestamp >= eq_24h)
            .scalar()
        )

    ctx = _base_context(
        request,
        earthquakes=earthquakes,
        count_24h=count_24h,
        max_mag=max_mag,
    )
    resp = templates.TemplateResponse(request, "earthquakes.html", ctx)
    return _clear_flash(resp)


@app.get("/news", response_class=HTMLResponse)
async def news_page(request: Request):
    """News articles feed."""
    db = get_db()

    with db.Session() as session:
        articles = (
            session.query(NewsArticle)
            .order_by(NewsArticle.timestamp.desc())
            .limit(100)
            .all()
        )

    ctx = _base_context(request, articles=articles)
    resp = templates.TemplateResponse(request, "news.html", ctx)
    return _clear_flash(resp)


@app.get("/posts", response_class=HTMLResponse)
async def posts_page(request: Request):
    """Posting history across platforms."""
    user = require_login(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)

    db = get_db()

    with db.Session() as session:
        posts = (
            session.query(PostHistory)
            .order_by(PostHistory.timestamp.desc())
            .limit(200)
            .all()
        )
        stats = _get_posting_stats(session)

    ctx = _base_context(request, posts=posts, stats=stats)
    resp = templates.TemplateResponse(request, "posts.html", ctx)
    return _clear_flash(resp)


def _read_redacted_env_vars(env_path: Path) -> dict[str, str]:
    """Read config/credentials.env, redacting anything secret-looking."""
    env_vars = {}
    if env_path.exists():
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip()
                    if any(
                        s in key.lower() for s in ["secret", "password", "token", "key"]
                    ):
                        env_vars[key] = "****" + val[-4:] if len(val) > 4 else "****"
                    else:
                        env_vars[key] = val
    return env_vars


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """View current configuration (read-only). Admin-only: this page shows
    infra config and partially-redacted credential values, which editor-role
    accounts shouldn't be able to read."""
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    env_path = PROJECT_ROOT / "config" / "credentials.env"
    env_vars = await asyncio.to_thread(_read_redacted_env_vars, env_path)

    ctx = _base_context(request, env_vars=env_vars)
    resp = templates.TemplateResponse(request, "settings.html", ctx)
    return _clear_flash(resp)


# ─── Public: Subscribe ─────────────────────────────────────────────────────────


@app.get("/subscribe", response_class=HTMLResponse)
async def subscribe_page(request: Request):
    ctx = _base_context(request)
    resp = templates.TemplateResponse(request, "subscribe.html", ctx)
    return _clear_flash(resp)


@app.post("/subscribe")
async def subscribe_submit(request: Request, email: str = Form(...)):
    form = await request.form()
    prefs = []
    for p in ["weather", "earthquakes", "news", "announcements"]:
        if form.get(p):
            prefs.append(p)

    db = get_db()
    with db.Session() as session:
        existing = session.query(EmailSubscriber).filter_by(email=email).first()
        if existing:
            resp = RedirectResponse("/subscribe", status_code=303)
            _flash(resp, "This email is already subscribed.", "error")
            return resp

        confirm_token = secrets.token_urlsafe(32)
        unsub_token = secrets.token_urlsafe(32)
        sub = EmailSubscriber(
            email=email,
            confirm_token=confirm_token,
            unsubscribe_token=unsub_token,
            preferences=json.dumps(prefs),
            confirmed=False,
        )
        session.add(sub)
        session.commit()

    # TODO: wire SMTP — send a real confirmation email to `email` containing
    # the link /confirm/{confirm_token}. Email sending is not yet implemented;
    # the confirmation token is saved to the database but no email is dispatched.
    # Configure EMAIL_SMTP_HOST/PORT/USER/PASSWORD in credentials.env and add
    # an smtplib/aiosmtplib call here before redirecting. Never show the token
    # on the page: anyone can type someone else's address here, and the token
    # proves the reader owns the inbox.
    resp = RedirectResponse("/subscribe", status_code=303)
    _flash(
        resp,
        "We saved your address. We can't send confirmation emails yet, so your subscription "
        "isn't active.",
    )
    return resp


@app.get("/confirm/{token}", response_class=HTMLResponse)
async def confirm_subscription(request: Request, token: str):
    db = get_db()
    with db.Session() as session:
        sub = session.query(EmailSubscriber).filter_by(confirm_token=token).first()
        if sub:
            sub.confirmed = True
            session.commit()
            resp = RedirectResponse("/subscribe", status_code=303)
            _flash(resp, "Your subscription has been confirmed!")
            return resp

    resp = RedirectResponse("/subscribe", status_code=303)
    _flash(resp, "Invalid confirmation link.", "error")
    return resp


@app.get("/unsubscribe/{token}", response_class=HTMLResponse)
async def unsubscribe(request: Request, token: str):
    db = get_db()
    with db.Session() as session:
        sub = session.query(EmailSubscriber).filter_by(unsubscribe_token=token).first()
        if sub:
            sub.is_active = False
            session.commit()
            resp = RedirectResponse("/subscribe", status_code=303)
            _flash(resp, "You have been unsubscribed.")
            return resp

    resp = RedirectResponse("/subscribe", status_code=303)
    _flash(resp, "Invalid unsubscribe link.", "error")
    return resp


# ─── Auth Routes ───────────────────────────────────────────────────────────────


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    show_setup = user_count() == 0
    ctx = _base_context(request, show_setup=show_setup)
    resp = templates.TemplateResponse(request, "login.html", ctx)
    return _clear_flash(resp)


@app.post("/login")
async def login_submit(
    request: Request, email: str = Form(...), password: str = Form(...)
):
    ip = _client_ip(request)
    if _login_rate_limited(ip):
        logger.warning("Login rate limit hit for %s", ip)
        ctx = _base_context(
            request,
            error="Too many login attempts. Please wait a few minutes and try again.",
            show_setup=user_count() == 0,
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=429)

    db = get_db()
    with db.Session() as session:
        u = session.query(User).filter_by(email=email).first()
        # Always run one bcrypt check, so response time doesn't reveal
        # whether the email has an account.
        password_ok = verify_password(
            password, (u.password_hash if u else None) or _DUMMY_HASH
        )
        if u and u.is_active and u.password_hash and password_ok:
            u.last_login = _utcnow()
            session.commit()
            _clear_login_attempts(ip)
            token = create_session_token(u.id)
            resp = RedirectResponse("/admin/dashboard", status_code=303)
            _set_session_cookie(resp, token, request)
            return resp
    # Failed
    _record_login_attempt(ip)
    ctx = _base_context(
        request, error="Invalid email or password", show_setup=user_count() == 0
    )
    return templates.TemplateResponse(request, "login.html", ctx)


@app.get("/logout")
async def logout(request: Request):
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    if user_count() > 0:
        return RedirectResponse("/login", status_code=303)
    ctx = _base_context(request)
    return templates.TemplateResponse(request, "setup.html", ctx)


@app.post("/setup")
async def setup_submit(
    request: Request,
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    confirm_password: str = Form(...),
    code: str = Form("", alias="setup_code"),
):
    if user_count() > 0:
        return RedirectResponse("/login", status_code=303)
    ip = _client_ip(request)
    if _login_rate_limited(ip):
        ctx = _base_context(
            request, error="Too many attempts. Please wait a few minutes and try again."
        )
        return templates.TemplateResponse(request, "setup.html", ctx, status_code=429)
    # Compared as bytes, because compare_digest refuses non-ASCII text.
    if not secrets.compare_digest(code.strip().encode(), setup_code().encode()):
        _record_login_attempt(ip)
        ctx = _base_context(
            request, error="Wrong setup code. Find it in the server log."
        )
        return templates.TemplateResponse(request, "setup.html", ctx, status_code=403)
    if password != confirm_password:
        ctx = _base_context(request, error="Passwords do not match")
        return templates.TemplateResponse(request, "setup.html", ctx)
    if len(password) < 8:
        ctx = _base_context(request, error="Password must be at least 8 characters")
        return templates.TemplateResponse(request, "setup.html", ctx)
    if len(password.encode("utf-8")) > 72:
        ctx = _base_context(request, error="Password must be 72 characters or fewer")
        return templates.TemplateResponse(request, "setup.html", ctx)

    db = get_db()
    with db.Session() as session:
        u = User(
            email=email,
            display_name=display_name or email.split("@")[0],
            password_hash=hash_password(password),
            role="superadmin",
            is_active=True,
        )
        session.add(u)
        session.commit()
        token = create_session_token(u.id)

    resp = RedirectResponse("/admin/dashboard", status_code=303)
    _set_session_cookie(resp, token, request)
    _flash(resp, "Admin account created successfully!")
    return resp


@app.get("/invite/{token}", response_class=HTMLResponse)
async def invite_page(request: Request, token: str):
    db = get_db()
    with db.Session() as session:
        u = session.query(User).filter_by(invite_token=token).first()
        if not u or (u.invite_expires and u.invite_expires < _utcnow()):
            ctx = _base_context(request, error="Invalid or expired invite link")
            return templates.TemplateResponse(request, "login.html", ctx)
    ctx = _base_context(request, invite_token=token, invite_email=u.email)
    return templates.TemplateResponse(request, "invite.html", ctx)


@app.post("/invite/{token}")
async def invite_submit(
    request: Request,
    token: str,
    display_name: str = Form(""),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    if password != confirm_password:
        ctx = _base_context(request, invite_token=token, error="Passwords do not match")
        return templates.TemplateResponse(request, "invite.html", ctx)
    if len(password) < 8:
        ctx = _base_context(
            request, invite_token=token, error="Password must be at least 8 characters"
        )
        return templates.TemplateResponse(request, "invite.html", ctx)
    if len(password.encode("utf-8")) > 72:
        ctx = _base_context(
            request, invite_token=token, error="Password must be 72 characters or fewer"
        )
        return templates.TemplateResponse(request, "invite.html", ctx)

    db = get_db()
    with db.Session() as session:
        u = session.query(User).filter_by(invite_token=token).first()
        if not u or (u.invite_expires and u.invite_expires < _utcnow()):
            ctx = _base_context(request, error="Invalid or expired invite link")
            return templates.TemplateResponse(request, "login.html", ctx)
        u.password_hash = hash_password(password)
        u.display_name = display_name or u.email.split("@")[0]
        u.invite_token = None
        u.invite_expires = None
        u.is_active = True
        session.commit()
        sess_token = create_session_token(u.id)

    resp = RedirectResponse("/admin/dashboard", status_code=303)
    _set_session_cookie(resp, sess_token, request)
    _flash(resp, "Account created successfully!")
    return resp


# ─── Admin: Dashboard ─────────────────────────────────────────────────────────


@app.get("/admin", response_class=HTMLResponse)
async def admin_redirect(request: Request):
    return RedirectResponse("/admin/dashboard", status_code=303)


@app.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    """Admin dashboard page (old homepage)."""
    user = require_login(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)

    db = get_db()

    with db.Session() as session:
        latest_weather = (
            session.query(WeatherReport)
            .order_by(WeatherReport.timestamp.desc())
            .first()
        )
        active_alerts = (
            session.query(WeatherAlert)
            .filter(WeatherAlert.expires > _utcnow())
            .order_by(WeatherAlert.severity.desc())
            .all()
        )
        eq_cutoff = _utcnow() - timedelta(hours=24)
        recent_earthquakes = (
            session.query(Earthquake)
            .filter(Earthquake.timestamp >= eq_cutoff)
            .order_by(Earthquake.timestamp.desc())
            .limit(5)
            .all()
        )
        recent_news = (
            session.query(NewsArticle)
            .order_by(NewsArticle.timestamp.desc())
            .limit(5)
            .all()
        )
        stats = _get_posting_stats(session)
        status_cutoff = _utcnow() - timedelta(hours=7)
        recent_activity = (
            session.query(func.count(PostHistory.id))
            .filter(PostHistory.timestamp >= status_cutoff)
            .scalar()
        )
        bot_running = (recent_activity or 0) > 0
        recent_data = (
            session.query(func.count(WeatherReport.id))
            .filter(WeatherReport.timestamp >= status_cutoff)
            .scalar()
        )
        bot_running = bot_running or (recent_data or 0) > 0

    ctx = _base_context(
        request,
        weather=latest_weather,
        alerts=active_alerts,
        earthquakes=recent_earthquakes,
        news=recent_news,
        stats=stats,
        bot_running=bot_running,
    )
    resp = templates.TemplateResponse(request, "dashboard.html", ctx)
    return _clear_flash(resp)


# ─── Admin: City Settings ─────────────────────────────────────────────────────


@app.get("/admin/city", response_class=HTMLResponse)
async def admin_city_page(request: Request):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)
    city_config = load_city_config_safe()
    ctx = _base_context(request, city_config=city_config)
    resp = templates.TemplateResponse(request, "admin/city.html", ctx)
    return _clear_flash(resp)


@app.post("/admin/city")
async def admin_city_save(
    request: Request,
    city_name: str = Form(...),
    state: str = Form(""),
    description: str = Form(""),
    timezone: str = Form(""),
    latitude: str = Form(""),
    longitude: str = Form(""),
    weather_zone: str = Form(""),
    radar_station: str = Form(""),
):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    # Load existing config to preserve other fields
    slug = os.getenv("CITY_NAME", "")
    if not slug:
        cities_dir = PROJECT_ROOT / "config" / "cities"
        if cities_dir.exists():
            configs = list(cities_dir.glob("*.json"))
            if configs:
                slug = configs[0].stem

    if not slug:
        resp = RedirectResponse("/admin/city", status_code=303)
        _flash(resp, "Set CITY_NAME before saving city settings.", "error")
        return resp

    config_path = PROJECT_ROOT / "config" / "cities" / f"{slug}.json"
    existing = await asyncio.to_thread(_load_json_file, config_path)

    existing["name"] = city_name
    existing["state"] = state
    existing["description"] = description
    existing["timezone"] = timezone
    if "coordinates" not in existing:
        existing["coordinates"] = {}
    try:
        existing["coordinates"]["latitude"] = float(latitude) if latitude else 0
        existing["coordinates"]["longitude"] = float(longitude) if longitude else 0
    except ValueError:
        pass
    if "weather" not in existing:
        existing["weather"] = {}
    # The bot reads zone_code. This form used to write "zone", which nothing read.
    existing["weather"]["zone_code"] = weather_zone
    existing["weather"]["radar_station"] = radar_station

    await asyncio.to_thread(_save_json_file, config_path, existing)

    resp = RedirectResponse("/admin/city", status_code=303)
    _flash(resp, "City settings saved!")
    return resp


# ─── Admin: Users ──────────────────────────────────────────────────────────────


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(request: Request):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        users = session.query(User).order_by(User.created_at.desc()).all()
        for u in users:
            session.expunge(u)

    ctx = _base_context(request, users=users)
    resp = templates.TemplateResponse(request, "admin/users.html", ctx)
    return _clear_flash(resp)


@app.post("/admin/users/invite")
async def admin_users_invite(
    request: Request,
    email: str = Form(...),
    role: str = Form("editor"),
):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        existing = session.query(User).filter_by(email=email).first()
        if existing:
            resp = RedirectResponse("/admin/users", status_code=303)
            _flash(resp, f"User with email {email} already exists", "error")
            return resp

        token = generate_invite_token()
        u = User(
            email=email,
            role=role if role in ("editor", "admin") else "editor",
            invite_token=token,
            invite_expires=_utcnow() + timedelta(days=7),
            invited_by_id=user.id,
            is_active=False,
        )
        session.add(u)
        session.commit()

    resp = RedirectResponse("/admin/users", status_code=303)
    _flash(resp, f"Invite created! Link: /invite/{token}")
    return resp


@app.post("/admin/users/{user_id}/toggle")
async def admin_users_toggle(request: Request, user_id: int):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        target = session.query(User).filter_by(id=user_id).first()
        # Admins can't switch off accounts that outrank them (the superadmin).
        if target and target.id != user.id and has_role(user, target.role):
            target.is_active = not target.is_active
            session.commit()

    resp = RedirectResponse("/admin/users", status_code=303)
    _flash(resp, "User status updated")
    return resp


# ─── Admin: Social Accounts ───────────────────────────────────────────────────

# The connect form's fields come from each platform's own credential list.
PLATFORM_FIELDS = {
    name: list(cls.CREDENTIAL_FIELDS) for name, cls in PLATFORM_CLASSES.items()
}


@app.get("/admin/social", response_class=HTMLResponse)
async def admin_social_page(request: Request):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        accounts = session.query(SocialAccount).all()
        for a in accounts:
            session.expunge(a)

    connected = {a.platform: a for a in accounts if a.is_active}
    ctx = _base_context(
        request,
        platform_fields=PLATFORM_FIELDS,
        connected=connected,
        accounts=accounts,
    )
    resp = templates.TemplateResponse(request, "admin/social.html", ctx)
    return _clear_flash(resp)


@app.post("/admin/social/connect")
async def admin_social_connect(request: Request):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    form = await request.form()
    platform = form.get("platform", "")
    if platform not in PLATFORM_FIELDS:
        resp = RedirectResponse("/admin/social", status_code=303)
        _flash(resp, "Unknown platform", "error")
        return resp

    creds = {}
    for field in PLATFORM_FIELDS[platform]:
        creds[field] = form.get(field, "")

    account_name = (
        creds.get("handle") or creds.get("username") or creds.get("page_id") or platform
    )
    # Credentials are encrypted at rest (Fernet, keyed off data/secret.key) -
    # these are real social-platform passwords/API secrets/tokens, not
    # something that should ever sit in the sqlite file as plain JSON.
    encrypted_creds = encrypt_secret(json.dumps(creds))

    db = get_db()
    with db.Session() as session:
        existing = session.query(SocialAccount).filter_by(platform=platform).first()
        if existing:
            existing.credentials_json = encrypted_creds
            existing.account_name = account_name
            existing.is_active = True
            existing.connected_by_id = user.id
            existing.connected_at = _utcnow()
        else:
            sa = SocialAccount(
                platform=platform,
                account_name=account_name,
                credentials_json=encrypted_creds,
                connected_by_id=user.id,
            )
            session.add(sa)
        session.commit()

    resp = RedirectResponse("/admin/social", status_code=303)
    _flash(resp, f"{platform.title()} connected!")
    return resp


@app.post("/admin/social/{account_id}/disconnect")
async def admin_social_disconnect(request: Request, account_id: int):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        acct = session.query(SocialAccount).filter_by(id=account_id).first()
        if acct:
            acct.is_active = False
            session.commit()

    resp = RedirectResponse("/admin/social", status_code=303)
    _flash(resp, "Account disconnected")
    return resp


# ─── Admin: Announcements ─────────────────────────────────────────────────────


@app.get("/admin/announcements", response_class=HTMLResponse)
async def admin_announcements_page(request: Request):
    user = require_login(request)
    if not has_role(user, "editor"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        announcements = (
            session.query(Announcement).order_by(Announcement.created_at.desc()).all()
        )
        # One query for every creator, instead of one per announcement.
        creator_ids = {a.created_by_id for a in announcements if a.created_by_id}
        creators = (
            {u.id: u for u in session.query(User).filter(User.id.in_(creator_ids))}
            if creator_ids
            else {}
        )
        ann_list = []
        for a in announcements:
            creator = creators.get(a.created_by_id)
            ann_list.append(
                {
                    "id": a.id,
                    "title": a.title,
                    "body": a.body,
                    "created_at": a.created_at,
                    "scheduled_for": a.scheduled_for,
                    "posted": a.posted,
                    "posted_at": a.posted_at,
                    "creator_name": creator.display_name if creator else "Unknown",
                }
            )

    ctx = _base_context(request, announcements=ann_list)
    resp = templates.TemplateResponse(request, "admin/announcements.html", ctx)
    return _clear_flash(resp)


@app.post("/admin/announcements")
async def admin_announcements_create(
    request: Request,
    title: str = Form(...),
    body: str = Form(...),
    scheduled_for: str = Form(""),
):
    user = require_login(request)
    if not has_role(user, "editor"):
        return RedirectResponse("/login", status_code=303)

    sched = None
    if scheduled_for:
        try:
            sched = datetime.fromisoformat(scheduled_for)
        except ValueError:
            pass

    db = get_db()
    with db.Session() as session:
        a = Announcement(
            title=title,
            body=body,
            created_by_id=user.id,
            scheduled_for=sched,
        )
        session.add(a)
        session.commit()

    resp = RedirectResponse("/admin/announcements", status_code=303)
    _flash(resp, "Announcement created!")
    return resp


# ─── Admin: Data Sources ──────────────────────────────────────────────────────


@app.get("/admin/sources", response_class=HTMLResponse)
async def admin_sources_page(request: Request):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        sources = session.query(DataSource).order_by(DataSource.created_at.desc()).all()
        # Eagerly load keyword_filters
        for src in sources:
            _ = src.keyword_filters  # force load
        for src in sources:
            session.expunge(src)

    ctx = _base_context(request, sources=sources)
    resp = templates.TemplateResponse(request, "admin/sources.html", ctx)
    return _clear_flash(resp)


@app.post("/admin/sources")
async def admin_sources_create(
    request: Request,
    name: str = Form(...),
    source_type: str = Form(...),
    url: str = Form(""),
    priority: int = Form(2),
    check_interval: int = Form(30),
):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        src = DataSource(
            name=name,
            source_type=source_type,
            url=url or None,
            priority=priority,
            check_interval=check_interval * 60,  # convert to seconds
            is_enabled=True,
            created_by_id=user.id,
        )
        session.add(src)
        session.commit()

    resp = RedirectResponse("/admin/sources", status_code=303)
    _flash(resp, f"Source '{name}' created!")
    return resp


@app.post("/admin/sources/{source_id}/toggle")
async def admin_sources_toggle(request: Request, source_id: int):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        src = session.query(DataSource).filter_by(id=source_id).first()
        if src:
            src.is_enabled = not src.is_enabled
            session.commit()

    resp = RedirectResponse("/admin/sources", status_code=303)
    _flash(resp, "Source updated")
    return resp


@app.post("/admin/sources/{source_id}/delete")
async def admin_sources_delete(request: Request, source_id: int):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        src = session.query(DataSource).filter_by(id=source_id).first()
        if src:
            # Delete associated keyword filters first
            session.query(KeywordFilter).filter_by(data_source_id=source_id).delete()
            session.delete(src)
            session.commit()

    resp = RedirectResponse("/admin/sources", status_code=303)
    _flash(resp, "Source deleted")
    return resp


@app.post("/admin/sources/{source_id}/keywords")
async def admin_sources_add_keyword(
    request: Request,
    source_id: int,
    keyword: str = Form(...),
    filter_type: str = Form(...),
):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    if filter_type not in ("must_include", "at_least_one", "exclude"):
        resp = RedirectResponse("/admin/sources", status_code=303)
        _flash(resp, "Invalid filter type", "error")
        return resp

    db = get_db()
    with db.Session() as session:
        kw = KeywordFilter(
            data_source_id=source_id,
            keyword=keyword.strip(),
            filter_type=filter_type,
        )
        session.add(kw)
        session.commit()

    resp = RedirectResponse("/admin/sources", status_code=303)
    _flash(resp, f"Keyword '{keyword}' added")
    return resp


@app.post("/admin/sources/{source_id}/keywords/{keyword_id}/delete")
async def admin_sources_delete_keyword(
    request: Request, source_id: int, keyword_id: int
):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        kw = (
            session.query(KeywordFilter)
            .filter_by(id=keyword_id, data_source_id=source_id)
            .first()
        )
        if kw:
            session.delete(kw)
            session.commit()

    resp = RedirectResponse("/admin/sources", status_code=303)
    _flash(resp, "Keyword removed")
    return resp


# ─── Admin: Post Queue ────────────────────────────────────────────────────────


@app.get("/admin/queue", response_class=HTMLResponse)
async def admin_queue_page(request: Request):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        pending_items = (
            session.query(PostQueue)
            .filter(PostQueue.status == "pending")
            .order_by(PostQueue.created_at.desc())
            .all()
        )
        recent_posts = (
            session.query(PostQueue)
            .filter(PostQueue.status == "posted")
            .order_by(PostQueue.posted_at.desc())
            .limit(20)
            .all()
        )
        failed_items = (
            session.query(PostQueue)
            .filter(PostQueue.status == "failed")
            .order_by(PostQueue.created_at.desc())
            .all()
        )

        # Stats
        today_start = _utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        posted_today = (
            session.query(func.count(PostQueue.id))
            .filter(PostQueue.status == "posted", PostQueue.posted_at >= today_start)
            .scalar()
            or 0
        )

        # Drip rate: posts in last hour
        hour_ago = _utcnow() - timedelta(hours=1)
        drip_rate = (
            session.query(func.count(PostQueue.id))
            .filter(PostQueue.status == "posted", PostQueue.posted_at >= hour_ago)
            .scalar()
            or 0
        )

    queue_stats = {
        "pending": len(pending_items),
        "posted_today": posted_today,
        "failed": len(failed_items),
        "drip_rate": drip_rate,
    }

    ctx = _base_context(
        request,
        pending_items=pending_items,
        recent_posts=recent_posts,
        failed_items=failed_items,
        queue_stats=queue_stats,
    )
    resp = templates.TemplateResponse(request, "admin/queue.html", ctx)
    return _clear_flash(resp)


@app.post("/admin/queue/{item_id}/post-now")
async def admin_queue_post_now(request: Request, item_id: int):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        item = session.query(PostQueue).filter_by(id=item_id).first()
        if item and item.status in ("pending", "failed"):
            # Hand it to the bot as an immediate post. This used to mark the
            # item "posted" without posting it anywhere.
            item.status = "pending"
            item.priority = "immediate"
            item.retry_count = 0
            item.error_message = None
            item.expires_at = _utcnow() + timedelta(hours=6)
            session.commit()

    resp = RedirectResponse("/admin/queue", status_code=303)
    _flash(resp, "Item queued to post now")
    return resp


@app.post("/admin/queue/{item_id}/cancel")
async def admin_queue_cancel(request: Request, item_id: int):
    user = require_login(request)
    if not has_role(user, "admin"):
        return RedirectResponse("/login", status_code=303)

    db = get_db()
    with db.Session() as session:
        item = session.query(PostQueue).filter_by(id=item_id).first()
        if item and item.status == "pending":
            item.status = "cancelled"
            session.commit()

    resp = RedirectResponse("/admin/queue", status_code=303)
    _flash(resp, "Item cancelled")
    return resp


# ─── RSS Feed ──────────────────────────────────────────────────────────────────


@app.get("/feed.xml")
async def rss_feed(request: Request):
    from feedgen.feed import FeedGenerator

    city_config = load_city_config_safe()
    city_name = city_config.get("name", "CityBot2")
    base_url = get_base_url(request)

    fg = FeedGenerator()
    fg.title(f"{city_name} - CityBot2 Feed")
    fg.link(href=base_url, rel="alternate")
    fg.link(href=f"{base_url}/feed.xml", rel="self")
    fg.description(f"Latest updates from {city_name} via CityBot2")
    fg.language("en")

    db = get_db()
    with db.Session() as session:
        # Recent weather
        reports = (
            session.query(WeatherReport)
            .order_by(WeatherReport.timestamp.desc())
            .limit(10)
            .all()
        )
        for r in reports:
            fe = fg.add_entry()
            fe.id(f"{base_url}/weather#report-{r.id}")
            fe.title(
                f"Weather Update: {r.temperature}F"
                if r.temperature
                else "Weather Update"
            )
            fe.description(r.forecast or "No forecast available")
            fe.link(href=f"{base_url}/weather")
            if r.timestamp:
                fe.published(r.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"))
                fe.updated(r.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"))

        # Recent earthquakes
        quakes = (
            session.query(Earthquake)
            .order_by(Earthquake.timestamp.desc())
            .limit(10)
            .all()
        )
        for q in quakes:
            fe = fg.add_entry()
            fe.id(f"{base_url}/earthquakes#eq-{q.id}")
            fe.title(
                f"M{q.magnitude} Earthquake - {q.location}"
                if q.magnitude
                else "Earthquake"
            )
            fe.description(
                f"Magnitude {q.magnitude} at depth {q.depth}km near {q.location}"
            )
            fe.link(href=f"{base_url}/earthquakes")
            if q.timestamp:
                fe.published(q.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"))
                fe.updated(q.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"))

        # Recent news
        articles = (
            session.query(NewsArticle)
            .order_by(NewsArticle.timestamp.desc())
            .limit(10)
            .all()
        )
        for a in articles:
            fe = fg.add_entry()
            fe.id(f"{base_url}/news#article-{a.id}")
            fe.title(a.title or "News Article")
            fe.description(a.content_snippet or "")
            fe.link(href=a.url or f"{base_url}/news")
            ts = a.published_date or a.timestamp
            if ts:
                fe.published(ts.strftime("%Y-%m-%dT%H:%M:%SZ"))
                fe.updated(ts.strftime("%Y-%m-%dT%H:%M:%SZ"))

        # Announcements
        anns = (
            session.query(Announcement)
            .filter_by(posted=True)
            .order_by(Announcement.created_at.desc())
            .limit(10)
            .all()
        )
        for ann in anns:
            fe = fg.add_entry()
            fe.id(f"{base_url}/admin/announcements#ann-{ann.id}")
            fe.title(ann.title)
            fe.description(ann.body)
            fe.link(href=base_url)
            if ann.created_at:
                fe.published(ann.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
                fe.updated(ann.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"))

    xml = fg.rss_str(pretty=True)
    return Response(content=xml, media_type="application/rss+xml")


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _get_posting_stats(session) -> dict[str, Any]:
    """Compute posting statistics."""
    cutoff_30d = _utcnow() - timedelta(days=30)
    cutoff_24h = _utcnow() - timedelta(hours=24)

    total = (
        session.query(func.count(PostHistory.id))
        .filter(PostHistory.timestamp >= cutoff_30d)
        .scalar()
        or 0
    )

    total_24h = (
        session.query(func.count(PostHistory.id))
        .filter(PostHistory.timestamp >= cutoff_24h)
        .scalar()
        or 0
    )

    platform_counts = dict(
        session.query(PostHistory.platform, func.count(PostHistory.id))
        .filter(PostHistory.timestamp >= cutoff_30d)
        .group_by(PostHistory.platform)
        .all()
    )

    type_counts = dict(
        session.query(PostHistory.item_type, func.count(PostHistory.id))
        .filter(PostHistory.timestamp >= cutoff_30d)
        .group_by(PostHistory.item_type)
        .all()
    )

    return {
        "total_30d": total,
        "total_24h": total_24h,
        "daily_avg": round(total / 30, 1) if total else 0,
        "by_platform": platform_counts,
        "by_type": type_counts,
    }


# ─── Entry point ───────────────────────────────────────────────────────────────


def main():
    """Run the web dashboard."""
    import uvicorn

    uvicorn.run(
        "web.app:app",
        host="127.0.0.1",
        port=8080,
        reload=True,
        log_level="info",
    )


if __name__ == "__main__":
    main()
