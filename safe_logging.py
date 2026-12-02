"""Privacy-safe logging helpers for the SnapEat application."""

import logging
import re


class AccessLogQueryRedactionFilter(logging.Filter):
    """Remove query strings from Uvicorn access-log records.

    Query parameters can contain Telegram WebApp init_data, signed tokens,
    personal data, and other credentials. Keep method, path, status, and timing
    visibility without persisting the query string.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            request_target = args[2]
            if isinstance(request_target, str):
                clean_path = request_target.partition("?")[0]
                clean_path = re.sub(
                    r"(?<=/webhook/)[^/?]+",
                    "[REDACTED]",
                    clean_path,
                )
                record.args = (*args[:2], clean_path, *args[3:])
        return True


def install_access_log_redaction() -> None:
    """Install query-string redaction on Uvicorn's access logger."""
    logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(item, AccessLogQueryRedactionFilter)
        for item in logger.filters
    ):
        logger.addFilter(AccessLogQueryRedactionFilter())
