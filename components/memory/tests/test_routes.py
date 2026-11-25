"""Route table: every Memory operation is routed, and unexpected errors become a 500 ServiceException."""
from fastapi.testclient import TestClient

from agentcore_cn_memory.app import ROUTES, create_app


class _Allow:
    def authenticate(self, header):
        return "arn:aws-cn:sts::123456789012:assumed-role/Test/s"


class _Boom:
    def get_memory(self, memory_id):
        raise RuntimeError("boom")


def test_all_21_operations_are_routed():
    assert len(ROUTES) == 21 and len({r[2] for r in ROUTES}) == 21


def test_unexpected_error_returns_service_exception():
    client = TestClient(create_app(_Boom(), _Allow()), raise_server_exceptions=False)
    resp = client.get("/memories/mem-1/details")
    assert resp.status_code == 500
    assert resp.headers.get("x-amzn-errortype", "").startswith("ServiceException") or "ServiceException" in resp.text


def test_ping_needs_no_identity():
    assert TestClient(create_app(_Boom(), _Allow())).get("/ping").json() == {"status": "Healthy"}
