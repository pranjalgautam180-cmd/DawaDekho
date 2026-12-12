import asyncio
import sys

import pytest
from fastapi.testclient import TestClient

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.main import app  # noqa: E402

AROGYA_ID = "30000000-0000-0000-0000-000000000001"
TELMA_40_ID = "20000000-0000-0000-0000-000000000005"
ATORVA_10_ID = "20000000-0000-0000-0000-000000000003"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _login(client, email: str, password: str) -> dict:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_reserve_order_lifecycle_and_rbac(client):
    # 1. Patient places a Click-and-Collect reservation at Arogya
    create = client.post(
        "/api/v1/orders",
        json={
            "pharmacy_id": AROGYA_ID,
            "patient_name": "Rohan Verma",
            "patient_phone": "9876543210",
            "fulfillment_type": "PICKUP",
            "items": [
                {"drug_id": TELMA_40_ID, "quantity": 2},
                {"drug_id": ATORVA_10_ID, "quantity": 1},
            ],
        },
    )
    assert create.status_code == 201, create.text
    order = create.json()
    code = order["order_code"]
    assert code.startswith("ORD-")
    assert order["status"] == "PLACED"
    assert len(order["items"]) == 2

    # 2. Public tracking by order_code works
    track = client.get(f"/api/v1/orders/{code}")
    assert track.status_code == 200
    assert track.json()["patient_name"] == "Rohan Verma"

    # 3. Cross-store merchant (Balaji) is blocked from Arogya's orders
    balaji_hdr = _login(client, "balaji@rxprice.local", "merchant123")
    assert client.get(f"/api/v1/pharmacies/{AROGYA_ID}/orders", headers=balaji_hdr).status_code == 403
    assert client.patch(
        f"/api/v1/orders/{code}/status",
        headers=balaji_hdr,
        json={"status": "PHARMACIST_APPROVED"},
    ).status_code == 403

    # 4. Owning merchant (Arogya) approves -> marks ready -> completes
    arogya_hdr = _login(client, "arogya@rxprice.local", "merchant123")
    queue = client.get(f"/api/v1/pharmacies/{AROGYA_ID}/orders", headers=arogya_hdr)
    assert queue.status_code == 200
    assert any(o["order_code"] == code for o in queue.json())

    for next_status in ("PHARMACIST_APPROVED", "READY_FOR_PICKUP", "COMPLETED"):
        upd = client.patch(
            f"/api/v1/orders/{code}/status",
            headers=arogya_hdr,
            json={"status": next_status, "pharmacist_note": f"Moved to {next_status}"},
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["status"] == next_status

    # 5. Terminal state (COMPLETED) cannot be transitioned again
    invalid = client.patch(
        f"/api/v1/orders/{code}/status",
        headers=arogya_hdr,
        json={"status": "REJECTED"},
    )
    assert invalid.status_code == 409