"""Application entry point — FastAPI app factory + lifespan."""
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from app.database import init_db, AsyncSessionLocal
from app.api import api_router
from app.api.ui import router as ui_router
from app.jobs.scheduler import start_scheduler, stop_scheduler
from app.startup_seed import seed_if_empty, ensure_admin_user
from app.utils.logging import configure_logging
from app.config import get_settings
from app.security import OwnerAuthMiddleware, router as auth_router

configure_logging()
settings = get_settings()

# Fail fast: without a real SECRET_KEY, session cookies get signed with the
# owner password / bridge secret fallback (app/security.py:_signing_secret) —
# never acceptable in production.
if settings.app_env == "production" and settings.secret_key in ("", "change-me"):
    raise RuntimeError(
        "SECRET_KEY is not set. Generate one with "
        "python -c \"import secrets; print(secrets.token_urlsafe(48))\" "
        "and set it in the environment before starting in production."
    )

cors_origins = [origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    async with AsyncSessionLocal() as session:
        await seed_if_empty(session)
        await ensure_admin_user(session)
    start_scheduler()
    yield
    stop_scheduler()


app = FastAPI(
    title="AI Recruitment System",
    description=(
        "Automated recruitment pipeline: JD analysis → candidate sourcing → "
        "shortlisting → outreach → interview scheduling."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(OwnerAuthMiddleware)


# ── Global error handlers ─────────────────────────────────────────────────────

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Catch-all for any unhandled exception — log to DB and return 500."""
    tb_str = traceback.format_exc()
    try:
        from app.utils.error_log import log_error
        await log_error(
            message=str(exc),
            source=f"http:{request.url.path}",
            level="ERROR",
            exc=exc,
            traceback_str=tb_str,
            method=request.method,
            path=str(request.url.path),
            status_code=500,
        )
    except Exception:
        pass
    # Never return raw exception text/type to the client — SQL, file paths and
    # provider messages leaked here. Full details are in the error log (System
    # Status page); the client gets a friendly generic message.
    return JSONResponse(
        status_code=500,
        content={"detail": "Something went wrong on the server. The error has been logged — check System Status → Problems log."},
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Log 5xx HTTP exceptions; pass 4xx through silently."""
    if exc.status_code >= 500:
        try:
            from app.utils.error_log import log_error
            await log_error(
                message=str(exc.detail),
                source=f"http:{request.url.path}",
                level="ERROR",
                error_type="HTTPException",
                method=request.method,
                path=str(request.url.path),
                status_code=exc.status_code,
            )
        except Exception:
            pass
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent / "app" / "static")),
    name="static",
)

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return RedirectResponse("/static/kg-logo.png")


app.include_router(api_router, prefix="/api/v1")
app.include_router(ui_router)
app.include_router(auth_router)


@app.get("/health", tags=["system"])
async def health():
    return {"status": "ok", "env": settings.app_env}


@app.get("/", tags=["system"])
async def root():
    return RedirectResponse(url="/ui/")
