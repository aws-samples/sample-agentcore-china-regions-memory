"""The presigned STS URL (a short-lived credential) must not be written to the logs."""
import logging

import httpx

from agentcore_cn_memory.auth import Authenticator
from agentcore_cn_memory.cli import configure_logging


def test_presigned_sts_url_is_not_logged(caplog, monkeypatch):
    configure_logging()
    url = "https://sts.cn-north-1.amazonaws.com.cn/?Action=GetCallerIdentity&X-Amz-Signature=secret-signature"
    transport = httpx.MockTransport(lambda request: httpx.Response(403))
    auth = Authenticator.__new__(Authenticator)
    auth.http = httpx.Client(transport=transport)
    with caplog.at_level(logging.INFO):
        auth.http.get(url)
    assert "secret-signature" not in caplog.text


def test_http_client_loggers_are_quiet():
    configure_logging()
    for name in ("httpx", "httpcore", "httpx2"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
