"""Vercel Serverless entrypoint for ResolveGuard FastAPI + LangGraph backend."""

import os

# Use writable /tmp on Vercel serverless runtime
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/support_agent.db")
os.environ.setdefault("CHECKPOINT_DB_PATH", "/tmp/langgraph_checkpoints.db")
os.environ.setdefault("LLM_PROVIDER", "deterministic")

from app.main import app  # noqa: E402,F401
