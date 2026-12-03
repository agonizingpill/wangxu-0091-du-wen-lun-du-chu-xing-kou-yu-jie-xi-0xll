"""旅客偏好链、报班同事务与留痕规则的行为测试（进程内假库）。"""

from contextlib import contextmanager
from datetime import date

import pytest

from core.errors import DomainError
from domain import bookings, inquiries, tasks
from domain.alias_catalog import read_dictionary
from domain.schedule import chain_status
from domain.understanding import finalize, interpret
from tests.fake_db import FakeConn

DAY = date(2026, 12, 4)
ACTOR = 1


@pytest.fixture
def conn():
    c = FakeConn()
    c.tables["users"].append({"id": ACTOR, "username": "operator", "role": "operator"})
    c.seed_demo()
    return c


@contextmanager
def transaction(conn):
    """与生产路由一致：把报班/更新包在同一事务里，失败即回滚。"""
    with conn.transaction():
        yield conn


def confirm(conn, inquiry_id, sailing_code, updates):
    with transaction(conn):
        return bookings.confirm_booking(conn, inquiry_id, sailing_code, updates, ACTOR)


def expect_reject(conn, inquiry_id, sailing_code, updates):
    with pytest.raises(DomainError) as exc:
        confirm(conn, inquiry_id, sailing_code, updates)
    return exc.value


def interpret_now(conn, utterance, base_day=date(2026, 12, 3), scope=None):
    dictionary = read_dictionary(conn, scope)
    return interpret(utterance, base_day, dictionary)


def create_and_run(conn, utterance, base_day=date(2026, 12, 3), scope=None,
                   departure=None, arrival=None, previous=None):
    row = inquiries.create(
        conn, utterance=utterance, service_day=base_day, context_scope=scope,
        actor=ACTOR, previous=previous, departure=departure, arrival=arrival,
    )
    job_id = row["job"]["id"]
    payload = next(j["payload"] for j in conn.tables["jobs"] if j["id"] == job_id)
    return tasks.run(conn, "interpret_ferry_question", payload)


# --------------------------------------------------------------------------
# 一、首选优先，没合适的船才看备选；原出行日、时段、车位口径不变。
# --------------------------------------------------------------------------
def test_preferred_dock_has_bicycle_sailing(conn):
    """明早南渡->石港东有带自行车位的 SW-E-081：直接给首选，不看石港岛。"""
    result = create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，带自行车")
    assert result["state"] == "ready"
    inquiry = conn.tables["ferry_inquiries"][-1]
    assert inquiry["interpretation"]["arrival_chain"] == ["STONE_E", "STONE_I"]
    assert inquiry["interpretation"]["selected_arrival"] == "STONE_E"
    assert "首选石港东码头" in inquiry["interpretation"]["choice_reason"]
    matches = [m["sailing_code"] for m in conn.tables["ferry_inquiry_matches"]
               if m["inquiry_id"] == inquiry["id"]]
    # 明早窗口为 06:00–12:00（360..720），13:20 的 SW-E-132 在窗口外。
    assert matches == ["SW-E-081"]
    assert all(conn.sailing(code)["arrival_dock"] == "STONE_E" for code in matches)


def test_fallback_when_preferred_has_no_bicycle_space(conn):
    """把首选两条早班的自行车位清零后，按原条件落到备选石港岛 SW-I-085。"""
    for code in ("SW-E-081", "SW-E-132"):
        conn.sailing(code)["cycle_space"] = 0
    result = create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，带自行车")
    assert result["state"] == "ready"
    inquiry = conn.tables["ferry_inquiries"][-1]
    assert inquiry["interpretation"]["selected_arrival"] == "STONE_I"
    reason = inquiry["interpretation"]["choice_reason"]
    assert "首选石港东码头" in reason and "没有合适的船" in reason and "备选石港岛码头" in reason
    matches = [m["sailing_code"] for m in conn.tables["ferry_inquiry_matches"]
               if m["inquiry_id"] == inquiry["id"]]
    assert matches == ["SW-I-085"]


def test_fallback_respects_original_window(conn):
    """备选也只在原时段（明早=360..720）内挑；石港岛只有 510 的一班，窗口外的不出现。"""
    for code in ("SW-E-081", "SW-E-132"):
        conn.sailing(code)["cycle_space"] = 0
    intent = interpret_now(conn, "明早从南渡先看石港东，没船就去石港岛码头，带自行车")
    intent = finalize(intent, None, "STONE_E")
    status = chain_status(conn, intent)
    assert status[0]["arrival"] == "STONE_E" and status[0]["eligible"] == []
    assert status[1]["arrival"] == "STONE_I" and status[1]["eligible"] == ["SW-I-085"]


def test_no_sailing_when_chain_exhausted(conn):
    """首选、备选都没有合适的船 -> no_sailing，而不是擅自放宽条件。"""
    for code in ("SW-E-081", "SW-E-132", "SW-I-085"):
        conn.sailing(code)["cycle_space"] = 0
    result = create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，带自行车")
    assert result["state"] == "no_sailing"
    assert conn.tables["ferry_inquiry_matches"] == []


def test_car_requirement_kept_across_chain(conn):
    """汽车位要求同时约束首选与备选：两条线汽车位都归零后才 no_sailing，不会放宽口径。"""
    # 首选仅 SW-E-000（07:50）有 4 个汽车位，备选石港岛 SW-I-085 无汽车位。
    result = create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，开车")
    assert result["state"] == "ready"
    assert conn.tables["ferry_inquiries"][-1]["interpretation"]["selected_arrival"] == "STONE_E"
    first_matches = [m["sailing_code"] for m in conn.tables["ferry_inquiry_matches"]]
    assert first_matches == ["SW-E-000"]

    # 首选汽车位归零后，备选也无汽车位 -> no_sailing，而不是退回无汽车位的班次。
    conn.sailing("SW-E-000")["car_space"] = 0
    result2 = create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，开车")
    assert result2["state"] == "no_sailing"
    second_id = result2["inquiry_id"]
    assert [m for m in conn.tables["ferry_inquiry_matches"] if m["inquiry_id"] == second_id] == []


# --------------------------------------------------------------------------
# 二、单说“石港”仍有歧义，必须问清，不做静默二选一。
# --------------------------------------------------------------------------
def test_bare_shigang_remains_ambiguous(conn):
    result = create_and_run(conn, "明早从南渡去石港，带自行车")
    assert result["state"] == "clarify"
    inquiry = conn.tables["ferry_inquiries"][-1]
    slot = inquiry["interpretation"]["docks"]["arrival"]
    assert set(slot["candidates"]) == {"STONE_E", "STONE_I"}
    assert slot["selected"] is None
    assert any("到达码头存在多个候选" in c for c in inquiry["interpretation"]["clarifications"])


def test_ambiguous_fallback_dock_also_clarifies(conn):
    result = create_and_run(conn, "明早从南渡先看石港东，没船就去石港")
    assert result["state"] == "clarify"
    inquiry = conn.tables["ferry_inquiries"][-1]
    assert set(inquiry["interpretation"]["docks"]["arrival"]["candidates"]) == {"STONE_E", "STONE_I"}


def test_resolve_ambiguous_then_chain_query(conn):
    """问清后用 resolve 补 STONE_E，沿用原问句槽位产生子问句并正常出班。"""
    first = create_and_run(conn, "明早从南渡去石港，带自行车")
    parent_id = conn.tables["ferry_inquiries"][-1]["id"]
    assert first["state"] == "clarify"
    child = inquiries.resolve(conn, parent_id, None, "STONE_E", ACTOR)
    result = tasks.run(conn, "interpret_ferry_question",
                       next(j["payload"] for j in conn.tables["jobs"]
                            if j["id"] == child["job"]["id"]))
    assert result["state"] == "ready"
    rows = inquiries.inquiry_detail(conn, result["inquiry_id"])
    assert rows["inquiry"]["previous_id"] == parent_id
    assert rows["inquiry"]["utterance"] == "明早从南渡去石港，带自行车"
    assert [m["code"] for m in rows["matches"]] == ["SW-E-081"]


# --------------------------------------------------------------------------
# 三、报班与船期更新同一事务；先更新导致不可乘 / 首选有船却选备选 -> 请重选。
# --------------------------------------------------------------------------
def _ready_chain_inquiry(conn):
    for code in ("SW-E-081", "SW-E-132"):
        conn.sailing(code)["cycle_space"] = 0
    create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，带自行车")
    return conn.tables["ferry_inquiries"][-1]


def test_booking_and_update_commit_together_and_log(conn):
    inquiry = _ready_chain_inquiry(conn)
    # 报班同时把备选班次的自行车位从 4 调成 3（仍可乘）。
    answer = confirm(conn, inquiry["id"], "SW-I-085", [{"cycle_space": 3}])
    assert answer["idempotent_replay"] is False
    assert answer["arrival_dock"] == "STONE_I"
    assert conn.sailing("SW-I-085")["cycle_space"] == 3
    log = conn.tables["ferry_sailing_logs"][-1]
    assert (log["old_cycle_space"], log["new_cycle_space"]) == (4, 3)
    stored = inquiries.inquiry_detail(conn, inquiry["id"])["booking"]
    assert stored["sailing_code"] == "SW-I-085"
    assert "没有合适的船" in stored["choice_reason"]
    assert conn.tables["ferry_inquiries"][-1]["state"] == "booked"


def test_update_makes_chosen_sailing_unboardable_forces_reselect(conn):
    inquiry = _ready_chain_inquiry(conn)
    # 同事务里先把自行车位改成 0：所选班次立即不可乘，整笔回滚。
    exc = expect_reject(conn, inquiry["id"], "SW-I-085", [{"cycle_space": 0}])
    assert "不可乘" in exc.detail and "重新选择" in exc.detail
    assert conn.tables["ferry_bookings"] == []
    assert conn.tables["ferry_sailing_logs"] == []
    assert conn.sailing("SW-I-085")["cycle_space"] == 4


def test_cancel_update_forces_reselect(conn):
    inquiry = _ready_chain_inquiry(conn)
    exc = expect_reject(conn, inquiry["id"], "SW-I-085", [{"state": "cancelled"}])
    assert "不可乘" in exc.detail
    assert conn.sailing("SW-I-085")["state"] == "scheduled"
    assert conn.tables["ferry_bookings"] == []


def test_preferred_reopens_must_reselect_fallback(conn):
    """同事务更新后若首选重新有船，却仍报备选 -> 请重选；改报首选则成功。"""
    inquiry = _ready_chain_inquiry(conn)

    # 场景 A：同事务先让首选 SW-E-081 恢复自行车位，报班却仍选备选 SW-I-085。
    exc = expect_reject(
        conn, inquiry["id"], "SW-I-085",
        [{"sailing_code": "SW-E-081", "cycle_space": 2},
         {"passenger_space": 20}],
    )
    assert "首选" in exc.detail and "重新选择" in exc.detail
    assert conn.tables["ferry_bookings"] == []
    # 整笔回滚：首选的自行车位仍为 0，备选乘客位仍是 21，也没有留痕。
    assert conn.sailing("SW-E-081")["cycle_space"] == 0
    assert conn.sailing("SW-I-085")["passenger_space"] == 21
    assert conn.tables["ferry_sailing_logs"] == []

    # 场景 B：同样的更新下改报首选，应当成功并留痕。
    answer = confirm(conn, inquiry["id"], "SW-E-081", [{"cycle_space": 2}])
    assert answer["sailing_code"] == "SW-E-081"
    assert conn.sailing("SW-E-081")["cycle_space"] == 2
    assert conn.tables["ferry_bookings"][0]["arrival_dock"] == "STONE_E"


def test_update_can_target_preferred_sailing_same_transaction(conn):
    """船期更新可以作用在首选班次上：恢复首选后直接报首选应当成功。"""
    inquiry = _ready_chain_inquiry(conn)
    answer = confirm(conn, inquiry["id"], "SW-E-081", [{"cycle_space": 2}])
    assert answer["sailing_code"] == "SW-E-081"
    assert conn.sailing("SW-E-081")["cycle_space"] == 2
    assert conn.tables["ferry_bookings"][0]["arrival_dock"] == "STONE_E"


def test_retry_confirmation_is_idempotent(conn):
    inquiry = _ready_chain_inquiry(conn)
    first = confirm(conn, inquiry["id"], "SW-I-085", [{"cycle_space": 3}])
    again = confirm(conn, inquiry["id"], "SW-I-085", [{"cycle_space": 9}])
    assert again["idempotent_replay"] is True
    assert again["booking_id"] == first["booking_id"]
    assert again["sailing_code"] == "SW-I-085"
    # 重试不重复留答、不重复写更新。
    assert len(conn.tables["ferry_bookings"]) == 1
    assert len(conn.tables["ferry_sailing_logs"]) == 1
    assert conn.sailing("SW-I-085")["cycle_space"] == 3
    detail = inquiries.inquiry_detail(conn, inquiry["id"])
    assert detail["booking"]["choice_reason"] == first["choice_reason"]


def test_booking_rejects_sailing_outside_matches(conn):
    inquiry = _ready_chain_inquiry(conn)
    # WT-E-094 从白汐出发，不在原问句的南湾出发、石港到达范围内。
    exc = expect_reject(conn, inquiry["id"], "WT-E-094", [])
    assert "码头范围" in exc.detail
    assert conn.tables["ferry_bookings"] == []


def test_no_change_update_is_rejected(conn):
    inquiry = _ready_chain_inquiry(conn)
    exc = expect_reject(conn, inquiry["id"], "SW-I-085", [{"cycle_space": 4}])
    assert "没有任何变化" in exc.detail


def test_booking_on_no_sailing_inquiry_requires_new_query(conn):
    for code in ("SW-E-081", "SW-E-132", "SW-I-085"):
        conn.sailing(code)["cycle_space"] = 0
    create_and_run(conn, "明早从南渡先看石港东，没船就去石港岛码头，带自行车")
    inquiry = conn.tables["ferry_inquiries"][-1]
    exc = expect_reject(conn, inquiry["id"], "SW-I-085", [{"cycle_space": 2}])
    assert "重新发起查询" in exc.detail
