import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api.routes.google_auth import get_db
from app.main import app


class FakeQuery:
    def __init__(self, user):
        self.user = user

    def filter(self, *_conditions):
        return self

    def first(self):
        return self.user


class FakeDatabase:
    def __init__(self, user):
        self.user = user

    def query(self, *_models):
        return FakeQuery(self.user)


class DemoAuthTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(
            access_token="demo-access-token",
            email="demo@example.com",
        )
        self.database = FakeDatabase(self.user)

        def get_test_db():
            yield self.database

        self.original_override = app.dependency_overrides.get(get_db)
        app.dependency_overrides[get_db] = get_test_db
        self.client = TestClient(app)

    def tearDown(self):
        if self.original_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = self.original_override

    def test_demo_login_returns_google_bearer_token(self):
        with patch.dict(
            os.environ,
            {"ENABLE_DEMO_MODE": "true", "DEMO_USER_EMAIL": "demo@example.com"},
        ):
            response = self.client.post("/api/auth/demo")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "access_token": "demo-access-token",
                "token_type": "bearer",
                "email": "demo@example.com",
            },
        )

    def test_demo_login_is_enabled_by_configured_email_when_flag_is_unset(self):
        with patch.dict(
            os.environ,
            {"DEMO_USER_EMAIL": "demo@example.com"},
        ):
            os.environ.pop("ENABLE_DEMO_MODE", None)
            response = self.client.post("/api/auth/demo")

        self.assertEqual(response.status_code, 200, response.text)

    def test_demo_login_is_forbidden_when_disabled(self):
        with patch.dict(
            os.environ,
            {"ENABLE_DEMO_MODE": "false", "DEMO_USER_EMAIL": "demo@example.com"},
        ):
            response = self.client.post("/api/auth/demo")

        self.assertEqual(response.status_code, 403)

    def test_demo_login_returns_not_found_without_account(self):
        self.database.user = None
        with patch.dict(
            os.environ,
            {"ENABLE_DEMO_MODE": "true", "DEMO_USER_EMAIL": "demo@example.com"},
        ):
            response = self.client.post("/api/auth/demo")

        self.assertEqual(response.status_code, 404)
