"""Shared pytest fixtures providing isolated DB and LangGraph checkpointer per test."""

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth.security import create_access_token
from app.config import get_settings
from app.db.models import Base
from app.db.session import SessionLocal, configure_database, init_db
from app.main import app
from app.workflows.graph import reset_checkpointer
from mock_services.payments.server import provider_store
from mock_services.shipping.server import shipping_store
from scripts.seed_data import seed_all


@pytest.fixture()
def isolated_env(tmp_path: Path) -> Generator[Path, None, None]:
    settings = get_settings()
    db_file = tmp_path / "test_support.db"
    cp_file = tmp_path / "test_cp.db"
    settings.database_url = f"sqlite:///{db_file}"
    settings.checkpoint_db_path = str(cp_file)

    reset_checkpointer()
    eng = configure_database(settings.database_url)
    Base.metadata.drop_all(bind=eng)
    init_db(eng)
    provider_store.reset()
    shipping_store.reset()

    with SessionLocal() as db:
        seed_all(db)

    yield tmp_path

    reset_checkpointer()
    from app.db.session import engine

    engine.dispose()


@pytest.fixture()
def client(isolated_env: Path) -> TestClient:
    return TestClient(app)


@pytest.fixture()
def alice_headers() -> dict[str, str]:
    tok = create_access_token("auth|alice_chen", "customer", "cust_alice", "Alice Chen")
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture()
def bob_headers() -> dict[str, str]:
    tok = create_access_token("auth|bob_patel", "customer", "cust_bob", "Bob Patel")
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture()
def carol_headers() -> dict[str, str]:
    tok = create_access_token("auth|carol_diaz", "customer", "cust_carol", "Carol Diaz")
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture()
def reviewer_headers() -> dict[str, str]:
    tok = create_access_token("reviewer|sarah_ops", "reviewer", None, "Sarah Ops")
    return {"Authorization": f"Bearer {tok}"}
