from fastapi.testclient import TestClient

from ledger.config import Settings
from ledger.main import create_app


def test_health_ok_when_db_reachable(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "ok"}


def test_health_503_when_db_unreachable() -> None:
    # Port 1 on localhost: nothing listens there, so the connection is refused fast.
    app = create_app(
        Settings(database_url="postgresql+psycopg://u:p@127.0.0.1:1/none", rate_limit_enabled=False)
    )
    with TestClient(app) as c:
        resp = c.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "unavailable", "database": "unreachable"}
