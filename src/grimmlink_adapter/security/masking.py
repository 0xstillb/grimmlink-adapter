"""Logging filter and utilities to guarantee secrets are never logged.

Non-negotiable rule: Passwords, tokens, Bearer headers, and MD5 keys must never
leak into logs at any log level (DEBUG through CRITICAL).
"""

import logging
import re
from collections.abc import Mapping
from typing import Any

_FIELD = (
    r"password|(?:device|access|refresh|session|bearer)?[_-]?token|secret|key|md5_key|auth_key|"
    r"x[_-]auth[_-](?:key|user)|x-api-key|x[_-]reader[_-](?:proof|nonce)|pair(?:ing)?[_-]?code"
)
# Handle quoted JSON and repr(dict) values, including escaped quotes and spaces.
SENSITIVE_PATTERNS = [
    (re.compile(r"\bglr_[A-Za-z0-9_-]{32,}"), "[REDACTED]"),
    (re.compile(r"(https?://)[^/\s@]+@", re.I), r"\1[REDACTED]@"),
    (re.compile(r"""(\bcode['"]?\s*[:=]\s*['"]?)\d{6}\b""", re.I), r"\1[REDACTED]"),
    (re.compile(r"(\b(?:Bearer|Basic)\s+)[^\s,'\"]+", re.I), r"\1[REDACTED]"),
    (re.compile(r"""(\b(?:set-)?cookie['"]?\s*[:=]\s*)[^\r\n]+""", re.I), r"\1[REDACTED]"),
    (
        re.compile(
            rf"""(\b(?:{_FIELD})['"]?\s*[:=]\s*)(?:(["'])(?:\\.|(?!\2)[^\\\r\n])*(?:\2|$)|[^\s&,'"]+)""",
            re.I | re.M,
        ),
        r"\1\2[REDACTED]\2",
    ),
    # 32-character hexadecimal MD5 auth tokens if preceded by key-like indicators
    (
        re.compile(r"((?:md5|auth_hash|key_hash)\s*[:=]\s*)[a-fA-F0-9]{32}", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
]

SENSITIVE_HEADER_KEYS = frozenset({
    "authorization",
    "x-auth-key",
    "cookie",
    "set-cookie",
    "x-api-key",
    "proxy-authorization",
    "x-reader-proof",
    "x-reader-nonce",
    "x-auth-user",
})


def redact_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Return a dictionary of headers with sensitive values masked."""
    if not headers:
        return {}
    redacted: dict[str, str] = {}
    for k, v in headers.items():
        k_lower = str(k).lower()
        val_str = str(v)
        if k_lower in SENSITIVE_HEADER_KEYS or any(
            term in k_lower for term in ("token", "secret", "auth-key", "password")
        ):
            if k_lower == "authorization" and val_str.lower().startswith("bearer "):
                redacted[str(k)] = "Bearer [REDACTED]"
            else:
                redacted[str(k)] = "[REDACTED]"
        else:
            redacted[str(k)] = val_str
    return redacted


def mask_secret(text: str) -> str:
    """Mask any sensitive credentials within a string."""
    if not text:
        return text
    result = text
    for pattern, replacement in SENSITIVE_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


_PRIVATE_PATH = re.compile(r"(/device/(?:route|receipts)/|/progress/)[^/?\s{}]+")
_URL_QUERY = re.compile(r"""(https?://[^\s?'"]+)\?[^\s'"]+""", re.I)


def _safe_log_text(text: str) -> str:
    text = _URL_QUERY.sub(r"\1?[REDACTED]", text)
    return mask_secret(_PRIVATE_PATH.sub(r"\1[REDACTED]", text))


class SecretMaskingFilter(logging.Filter):
    """Logging filter that scrubs sensitive credentials from all log records.

    Formats message arguments first, then scrubs all sensitive credentials across
    the entire formatted string, and empties record.args to eliminate any leak
    of raw argument tuples or dicts to stderr or subsequent handlers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            record.exc_text = _safe_log_text(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            # AccessFormatter unpacks this tuple, including the numeric status code.
            client, method, path, version, code = record.args
            record.args = (client, method, _safe_log_text(str(path).partition("?")[0]), version, code)
            return True
        try:
            formatted = record.getMessage()
        except Exception:
            # Fallback in case argument formatting fails
            formatted = f"{record.msg} args={record.args}"

        record.msg = _safe_log_text(formatted)
        record.args = ()
        return True


def setup_secure_logging(level_name: str = "INFO") -> None:
    """Configure root logger with the SecretMaskingFilter attached to all handlers."""
    numeric_level = getattr(logging, level_name.upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    masking_filter = SecretMaskingFilter()
    # Uvicorn uses its own handlers and can disable propagation to the root.
    for target in (logging.getLogger("uvicorn.access"), logging.getLogger("uvicorn.error"), *root_logger.handlers):
        if not any(isinstance(f, SecretMaskingFilter) for f in target.filters):
            target.addFilter(masking_filter)

    # Ensure at least one stdout handler exists
    if not root_logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        handler.addFilter(masking_filter)
        root_logger.addHandler(handler)
