"""Unit tests verifying the critical security invariant: secrets are never logged."""

import logging

import httpx
import pytest
from uvicorn.logging import AccessFormatter

from grimmlink_adapter.main import create_app
from grimmlink_adapter.security.auth_extractor import ClientCredentials
from grimmlink_adapter.security.masking import SecretMaskingFilter, mask_secret, redact_headers


def test_mask_reader_request_headers_and_pairing_secrets() -> None:
    headers = {"X-Reader-Proof": "private1", "x-reader-nonce": "private2",
               "Authorization": "Basic private3", "Cookie": "session=private4; foo=private5"}
    assert "private" not in str(redact_headers(headers))
    assert "private" not in mask_secret(str(headers))
    assert "private" not in mask_secret('{"pairingCode":"private6","password":"a\\"private7"}')
    assert "private" not in mask_secret("Bearer private8 x-reader-proof=private9")
    assert "private" not in mask_secret('{"bearer_token":"private10')
    assert "private" not in mask_secret("https://reader:private11@example.org/test")
    assert "123456" not in mask_secret('{"code":"123456"}')


def test_masking_filter_handles_tracebacks_and_preserves_access_log_arguments() -> None:
    try:
        raise ValueError("token=private1")
    except ValueError as exc:
        record = logging.LogRecord("app", 40, "", 0, "failed", (), (type(exc), exc, exc.__traceback__))
    SecretMaskingFilter().filter(record)
    output = logging.Formatter().format(record)
    assert "private" not in output and "ValueError" in output
    path = "/api/grimmlink/v2/device/route/private2?token=private3"
    args = ("127.0.0.1", "GET", path, "1.1", 200)
    record = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)
    SecretMaskingFilter().filter(record)
    assert record.args and len(record.args) == 5
    assert "private" not in record.getMessage()
    assert "/device/route/" in record.getMessage() and "200" in record.getMessage()
    line = AccessFormatter("%(request_line)s %(status_code)s", use_colors=False).format(record)
    assert "private" not in line and "200" in line


@pytest.mark.asyncio
async def test_errors_do_not_echo_arbitrary_upstream_text_or_private_paths(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app()

    @app.get("/test/{reader}")
    async def fail() -> None:
        raise RuntimeError("private upstream text")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/test/private-reader")
    assert response.status_code == 500
    assert response.json()["error"] == "internal_error"
    assert "private" not in response.text
    errors = [r.getMessage() for r in caplog.records if r.name == "grimmlink_adapter.main"]
    assert any("/test/{reader}" in msg and "RuntimeError" in msg for msg in errors)
    assert all("private" not in msg for msg in errors)


def test_mask_secret_bearer_token() -> None:
    raw = "Request header Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.xyz"
    masked = mask_secret(raw)
    assert "Bearer [REDACTED]" in masked
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in masked


def test_mask_secret_x_auth_key() -> None:
    raw = "Client sent header x-auth-key: 5f4dcc3b5aa765d61d8327deb882cf99"
    masked = mask_secret(raw)
    assert "x-auth-key: [REDACTED]" in masked
    assert "5f4dcc3b5aa765d61d8327deb882cf99" not in masked


def test_mask_secret_json_body() -> None:
    raw = '{"username": "admin", "password": "supersecretpassword123", "token": "abcde"}'
    masked = mask_secret(raw)
    assert '"password": "[REDACTED]"' in masked
    assert '"token": "[REDACTED]"' in masked
    assert "supersecretpassword123" not in masked
    assert "abcde" not in masked
    assert '"username": "admin"' in masked


def test_client_credentials_repr_redaction() -> None:
    creds = ClientCredentials(
        username="reader_user",
        md5_key="e10adc3949ba59abbe56e057f20f883e",
        bearer_token="secret_jwt_token_value",
    )
    rep = repr(creds)
    assert "reader_user" in rep
    assert "e10adc3949ba59abbe56e057f20f883e" not in rep
    assert "secret_jwt_token_value" not in rep
    assert "[REDACTED]" in rep


def test_logging_filter_scrubs_records_without_args() -> None:
    filter_obj = SecretMaskingFilter()
    record = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="Login failed with Authorization: Bearer secret_token_12345",
        args=(),
        exc_info=None,
    )
    filter_obj.filter(record)
    assert "secret_token_12345" not in record.msg
    assert "Bearer [REDACTED]" in record.msg
    assert record.args == ()


def test_logging_filter_scrubs_records_with_positional_args() -> None:
    """Issue 3 fix verification: %s format strings must not break or leak raw args."""
    filter_obj = SecretMaskingFilter()

    # Case 1: msg contains Authorization header prefix, token passed in args
    record1 = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="Request headers: Authorization: Bearer %s",
        args=("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.token_payload",),
        exc_info=None,
    )
    assert filter_obj.filter(record1) is True
    assert "token_payload" not in record1.msg
    assert "Bearer [REDACTED]" in record1.msg
    # Ensure args is cleared so stderr output handler never receives raw token
    assert record1.args == ()

    # Case 2: msg contains key header prefix, MD5 passed in args
    record2 = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="User %s supplied x-auth-key: %s",
        args=("john_doe", "098f6bcd4621d373cade4e832627b4f6"),
        exc_info=None,
    )
    assert filter_obj.filter(record2) is True
    assert "john_doe" in record2.msg
    assert "098f6bcd4621d373cade4e832627b4f6" not in record2.msg
    assert "x-auth-key: [REDACTED]" in record2.msg
    assert record2.args == ()


def test_logging_filter_scrubs_records_with_dict_args() -> None:
    """Issue 3 fix verification: %(key)s format strings must evaluate and scrub."""
    filter_obj = SecretMaskingFilter()
    record = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="User %(user)s sent password=%(pwd)s",
        args={"user": "admin", "pwd": "unmasked_secret_password"},
        exc_info=None,
    )
    assert filter_obj.filter(record) is True
    assert "admin" in record.msg
    assert "unmasked_secret_password" not in record.msg
    assert "password=[REDACTED]" in record.msg
    assert record.args == ()
