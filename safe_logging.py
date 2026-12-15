"""Privacy-safe logging helpers for the SnapEat application."""

import logging
import re


def redact_request_target(value: str) -> str:
    """Remove query strings and Telegram webhook secrets from request targets."""
    clean_path = (value or "").partition("?")[0]
    return re.sub(r"(?<=/webhook/)[^/?]+", "[REDACTED]", clean_path)


class AccessLogQueryRedactionFilter(logging.Filter):
    """Remove credentials from Uvicorn access-log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            request_target = args[2]
            if isinstance(request_target, str):
                record.args = (
                    *args[:2],
                    redact_request_target(request_target),
                    *args[3:],
                )
        return True


def install_access_log_redaction() -> None:
    """Install query-string redaction on Uvicorn's access logger."""
    logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(item, AccessLogQueryRedactionFilter)
        for item in logger.filters
    ):
        logger.addFilter(AccessLogQueryRedactionFilter())


def csv_safe_cell(value: object) -> str:
    """Return a quoted CSV cell safe from spreadsheet formula execution."""
    text = "" if value is None else str(value)
    first_non_space = text.lstrip(" \t\r\n")
    if text.startswith(("\t", "\r")) or first_non_space.startswith(("=", "+", "-", "@")):
        text = "'" + text
    return '"' + text.replace('"', '""') + '"'

