"""通过 FastAPI 测试客户端验证报班接口的请求契约与权限口径。

领域事务逻辑在 test_travel_preferences.py 中用假库验证；这里用依赖注入替换
数据库事务，重点核对 Pydantic 契约、角色权限与状态码。
"""

import pytest
from fastapi.testclient import TestClient

from domain import travel_routes
from domain.travel_contracts import BookingConfirmation, SpaceUpdate


class _RecordingConn:
    def __init__(self):
        self.bookings = []
        self.updates_seen = None

    def transaction(self):
        outer = self

        class _Tx:
            def __enter__(self):
                return outer

            def __exit__(self, *exc):
                return False

        return _Tx()


@pytest.fixture
def client(monkeypatch):
    from main import app

    fake = _RecordingConn()

    def fake_confirm(conn, inquiry_id, sailing_code, updates, actor):
        fake.updates_seen = updates
        record = {
            "booking_id": 7, "inquiry_id": inquiry_id, "sailing_code": sailing_code,
            "arrival_dock": "STONE_I", "choice_reason": "首选无船改乘备选",
            "idempotent_replay": False,
        }
        fake.bookings.append(record)
        return record

    monkeypatch.setattr(travel_routes.bookings, "confirm_booking", fake_confirm)
    # 路由模块通过 `from core.db import transaction` 拿到事务函数，需替换其命名空间内的引用。
    monkeypatch.setattr(travel_routes, "transaction", lambda: fake.transaction())
    monkeypatch.setattr(
        "domain.inquiries.transaction", lambda: fake.transaction(), raising=False
    )

    # 绕过 JWT：直接给身份依赖返回固定用户。
    from core import access
    operator = {"id": 1, "username": "operator", "role": "operator"}
    viewer = {"id": 2, "username": "viewer", "role": "viewer"}
    app.dependency_overrides[access.identity] = lambda: operator
    app.state._viewer = viewer
    yield TestClient(app), fake, operator, viewer
    app.dependency_overrides.clear()


def test_booking_contract_accepts_co_submitted_updates(client):
    http, fake, _, _ = client
    resp = http.post(
        "/inquiries/3/booking",
        json={
            "sailing_code": "SW-I-085",
            "updates": [
                {"sailing_code": "SW-E-081", "cycle_space": 2},
                {"passenger_space": 20},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["sailing_code"] == "SW-I-085"
    assert fake.updates_seen == [
        {"sailing_code": "SW-E-081", "cycle_space": 2},
        {"passenger_space": 20},
    ]


def test_booking_contract_defaults_empty_updates(client):
    http, fake, _, _ = client
    resp = http.post("/inquiries/3/booking", json={"sailing_code": "SW-I-085"})
    assert resp.status_code == 201
    assert fake.updates_seen == []


def test_booking_contract_rejects_bad_space_and_code(client):
    http, _, _, _ = client
    bad = http.post(
        "/inquiries/3/booking",
        json={"sailing_code": "SW-I-085", "updates": [{"cycle_space": -1}]},
    )
    assert bad.status_code == 422
    # 班次码至少两个字符且只能含字母数字、下划线、连字符。
    bad_code = http.post(
        "/inquiries/3/booking",
        json={"sailing_code": "a", "updates": []},
    )
    assert bad_code.status_code == 422
    bad_code2 = http.post(
        "/inquiries/3/booking",
        json={"sailing_code": "SW-I-085!", "updates": []},
    )
    assert bad_code2.status_code == 422
    too_many = http.post(
        "/inquiries/3/booking",
        json={"sailing_code": "SW-I-085", "updates": [{} for _ in range(11)]},
    )
    assert too_many.status_code == 422
    bad_state = http.post(
        "/inquiries/3/booking",
        json={"sailing_code": "SW-I-085", "updates": [{"state": "delayed"}]},
    )
    assert bad_state.status_code == 422


def test_booking_requires_operator_role(client, monkeypatch):
    http, _, _, viewer = client
    from main import app
    from core import access
    monkeypatch.setitem(app.dependency_overrides, access.identity, lambda: viewer)
    resp = http.post("/inquiries/3/booking", json={"sailing_code": "SW-I-085"})
    assert resp.status_code == 403


def test_booking_get_is_reader_visible(client, monkeypatch):
    http, _, _, viewer = client
    from main import app
    from core import access

    monkeypatch.setattr(
        travel_routes.bookings, "booking_detail",
        lambda conn, inquiry_id: {"sailing_code": "SW-I-085", "choice_reason": "x"},
    )
    monkeypatch.setitem(app.dependency_overrides, access.identity, lambda: viewer)
    resp = http.get("/inquiries/3/booking")
    assert resp.status_code == 200
    assert resp.json()["booking"]["sailing_code"] == "SW-I-085"


def test_contract_models_validate_update_payloads():
    payload = BookingConfirmation(
        sailing_code="SW-I-085",
        updates=[SpaceUpdate(sailing_code="SW-E-081", cycle_space=2),
                 SpaceUpdate(passenger_space=20)],
    )
    dumped = [u.model_dump(exclude_none=True) for u in payload.updates]
    assert dumped == [
        {"sailing_code": "SW-E-081", "cycle_space": 2},
        {"passenger_space": 20},
    ]
    assert payload.updates[0].state is None
