"""HTTP client chatter stays out of the service logs."""
import logging

from agentcore_cn_memory.cli import configure_logging


def test_http_client_loggers_are_quiet():
    configure_logging()
    for name in ("httpx", "httpcore", "httpx2"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
