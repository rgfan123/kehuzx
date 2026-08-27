import os

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["MCP_READ_TOKEN"] = "test-read-token"
os.environ["MCP_FOLLOWUP_READ_TOKEN"] = "test-followup-read-token"
os.environ["MCP_WRITE_TOKEN"] = "test-write-token"
os.environ["MCP_APPROVAL_SIGNING_KEY"] = "test-approval-signing-key-32-bytes"
os.environ["MCP_WRITE_ENABLED"] = "1"

import pytest
from fastapi.testclient import TestClient

from app import models
from app.auth import hash_password
from app.database import Base, SessionLocal, engine
from app.main import app


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add(models.User(
            username="test-admin",
            password_hash=hash_password("test-password"),
            display_name="测试管理员",
            role="admin",
        ))
        db.commit()
    yield


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        login = test_client.post(
            "/api/auth/login",
            json={"username": "test-admin", "password": "test-password"},
        )
        assert login.status_code == 200, login.text
        test_client.headers["Authorization"] = f"Bearer {login.json()['token']}"
        yield test_client


@pytest.fixture
def unauthenticated_client():
    with TestClient(app) as test_client:
        yield test_client
