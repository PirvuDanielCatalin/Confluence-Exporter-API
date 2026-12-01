import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import healthcheck


class HealthcheckTests(unittest.TestCase):
    def test_returns_success_for_healthy_api_response(self):
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"OK"

        with patch.object(healthcheck, "urlopen", return_value=response):
            self.assertEqual(healthcheck.main(), 0)

    def test_returns_failure_for_unhealthy_api_response(self):
        response = Mock(status=503)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"UNHEALTHY"

        with patch.object(healthcheck, "urlopen", return_value=response):
            self.assertEqual(healthcheck.main(), 1)

    def test_returns_failure_for_connection_error(self):
        with patch.object(
            healthcheck,
            "urlopen",
            side_effect=URLError("connection refused"),
        ):
            self.assertEqual(healthcheck.main(), 1)


if __name__ == "__main__":
    unittest.main()
