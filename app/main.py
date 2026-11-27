"""FastAPI application entrypoint with auto-init, CORS, and static React UI serving."""

import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.config import get_settings
from app.db.models import Customer
from app.db.session import SessionLocal, init_db
from scripts.seed_data import seed_all

_DB_BOOTSTRAPPED = False
_BOOTSTRAP_LOCK = threading.Lock()


def ensure_bootstrapped() -> None:
    """Idempotently initialize schema and synthetic seed data (handles serverless cold starts)."""
    global _DB_BOOTSTRAPPED
    if _DB_BOOTSTRAPPED:
        return
    with _BOOTSTRAP_LOCK:
        if _DB_BOOTSTRAPPED:
            return
        settings = get_settings()
        settings.ensure_data_dirs()
        init_db()
        with SessionLocal() as db:
            if db.query(Customer).first() is None:
                seed_all(db)
        _DB_BOOTSTRAPPED = True


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_bootstrapped()
    yield


app = FastAPI(
    title="ResolveGuard — Customer Support Resolution Agent",
    version="1.0.0",
    description=(
        "Enterprise-grade Agentic AI Customer Support Resolution System with LangGraph, "
        "FastAPI, PostgreSQL/pgvector, human-in-the-loop approvals, and idempotent financial execution."
    ),
    lifespan=lifespan,
)


@app.middleware("http")
async def _lazy_bootstrap_middleware(request, call_next):
    ensure_bootstrapped()
    return await call_next(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api")
app.include_router(router, include_in_schema=False)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
if _STATIC_DIR.exists():
    assets_dir = _STATIC_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        return FileResponse(_STATIC_DIR / "index.html")
