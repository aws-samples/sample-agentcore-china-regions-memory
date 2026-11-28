"""Route table: every Memory operation is routed, and unexpected errors become a 500 ServiceException."""
from fastapi.testclient import TestClient

from agentcore_cn_memory.app import ROUTES, create_app


class _Boom:
    def get_memory(self, memory_id):
        raise RuntimeError("boom")


def test_all_21_operations_are_routed():
    assert len(ROUTES) == 21 and len({r[2] for r in ROUTES}) == 21


def test_unexpected_error_returns_service_exception():
    client = TestClient(create_app(_Boom()), raise_server_exceptions=False)
    resp = client.get("/memories/mem-1/details")
    assert resp.status_code == 500
    assert resp.headers.get("x-amzn-errortype", "").startswith("ServiceException") or "ServiceException" in resp.text


def test_ping():
    assert TestClient(create_app(_Boom())).get("/ping").json() == {"status": "Healthy"}


def test_list_memories_without_trailing_slash_is_not_redirected():
    class _List:
        def list_memories(self, body):
            return {"memories": []}

    client = TestClient(create_app(_List()))
    for path in ("/memories/", "/memories"):
        resp = client.post(path, json={}, follow_redirects=False)
        assert resp.status_code == 200 and resp.json() == {"memories": []}
