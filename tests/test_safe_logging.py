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
