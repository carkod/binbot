from fastapi.testclient import TestClient
from api.main import app

app_client = TestClient(app)


def test_store_balance_needs_a_signed_in_user():
    response = app_client.get("/account/store-balance")
    assert response.status_code == 401


def test_store_balance(client: TestClient):
    response = client.get("/account/store-balance")
    assert response.status_code == 200
    content = response.json()
    assert "message" in content
