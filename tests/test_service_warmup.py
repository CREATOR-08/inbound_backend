import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.main import app


class ServiceWarmupTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.connection = MagicMock()
        engine_connect_patcher = patch("app.main.engine.connect")
        self.engine_connect = engine_connect_patcher.start()
        self.addCleanup(engine_connect_patcher.stop)
        self.engine_connect.return_value.__enter__.return_value = self.connection
        redis_ping_patcher = patch("app.main.redis_connection.ping")
        self.redis_ping = redis_ping_patcher.start()
        self.addCleanup(redis_ping_patcher.stop)

    def test_warms_database_and_redis(self):
        response = self.client.get("/warmup")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "ok",
                "services": {"database": "ready", "redis": "ready"},
            },
        )
        self.connection.execute.assert_called_once()
        self.redis_ping.assert_called_once_with()

    def test_checks_redis_even_when_database_is_unavailable(self):
        self.engine_connect.side_effect = SQLAlchemyError("private database detail")

        response = self.client.get("/warmup")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["detail"],
            {
                "status": "unavailable",
                "services": {"database": "unavailable", "redis": "ready"},
            },
        )
        self.redis_ping.assert_called_once_with()
        self.assertNotIn("private database detail", response.text)

    def test_reports_redis_unavailable_without_exposing_connection_details(self):
        self.redis_ping.side_effect = RedisError("private redis detail")

        response = self.client.get("/warmup")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["detail"]["services"],
            {"database": "ready", "redis": "unavailable"},
        )
        self.assertNotIn("private redis detail", response.text)


if __name__ == "__main__":
    unittest.main()
