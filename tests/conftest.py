import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 15, 12, tzinfo=UTC)


@pytest.fixture
def database_url(tmp_path):
    postgres_url = os.getenv("AFTERSALES_TEST_POSTGRES_URL")
    if not postgres_url:
        yield f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
        return

    admin_engine = create_engine(postgres_url)
    schema = f"test_aftersales_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
        yield url.render_as_string(hide_password=False)
    finally:
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()


@pytest.fixture
def database(database_url, monkeypatch):
    from aftersales.db import make_engine
    from aftersales.seed import seed_demo_orders

    monkeypatch.setenv("AFTERSALES_DATABASE_URL", database_url)
    monkeypatch.delenv("AFTERSALES_DEEPSEEK_API_KEY", raising=False)
    command.upgrade(Config(ROOT / "alembic.ini"), "head")
    engine = make_engine(database_url)
    try:
        for _ in range(2):
            seed_demo_orders(engine, now=NOW)
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def client(database):
    from aftersales.api import create_app

    with TestClient(create_app(demo_auth=True, clock=lambda: NOW)) as test_client:
        yield test_client
