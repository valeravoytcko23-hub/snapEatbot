import logging
import unittest

from safe_logging import AccessLogQueryRedactionFilter


class AccessLogQueryRedactionTests(unittest.TestCase):
    def setUp(self):
        self.filter = AccessLogQueryRedactionFilter()

    def test_removes_query_string_from_access_log(self):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            (
                "127.0.0.1:12345",
                "GET",
                "/api/state?init_data=private-token&day=2026-12-02",
                "1.1",
                200,
            ),
            None,
        )

        self.assertTrue(self.filter.filter(record))
        self.assertEqual(record.args[2], "/api/state")
        self.assertNotIn("private-token", record.getMessage())
        self.assertNotIn("init_data", record.getMessage())


    def test_install_is_idempotent(self):
        from safe_logging import install_access_log_redaction

        logger = logging.getLogger("uvicorn.access")
        original_filters = list(logger.filters)
        try:
            logger.filters[:] = [
                item for item in original_filters
                if not isinstance(item, AccessLogQueryRedactionFilter)
            ]
            install_access_log_redaction()
            install_access_log_redaction()
            installed = sum(
                isinstance(item, AccessLogQueryRedactionFilter)
                for item in logger.filters
            )
            self.assertEqual(installed, 1)
        finally:
            logger.filters[:] = original_filters

    def test_redacts_telegram_webhook_secret_from_path(self):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            (
                "127.0.0.1:12345",
                "POST",
                "/webhook/sensitive-webhook-secret",
                "1.1",
                200,
            ),
            None,
        )

        self.assertTrue(self.filter.filter(record))
        self.assertEqual(record.args[2], "/webhook/[REDACTED]")
        self.assertNotIn("sensitive-webhook-secret", record.getMessage())

    def test_redact_helper_cleans_query_and_webhook_path(self):
        from safe_logging import redact_request_target

        self.assertEqual(
            redact_request_target("/webhook/private-secret?update_id=123"),
            "/webhook/[REDACTED]",
        )
        self.assertEqual(redact_request_target("/api/state?init_data=private"), "/api/state")

    def test_preserves_request_without_query_string(self):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:12345", "GET", "/health", "1.1", 200),
            None,
        )

        self.assertTrue(self.filter.filter(record))
        self.assertEqual(record.args[2], "/health")


if __name__ == "__main__":
    unittest.main()
