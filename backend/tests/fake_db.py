"""进程内假库：在没有 PostgreSQL 服务的环境里复演本服务用到的 SQL 行为。

仅覆盖本仓库各模块实际发出的语句，用于领域逻辑（船期筛选、问句任务、
报班事务）的端到端式测试；SQL 迁移本身仍以 migrations/*.sql 为准。
"""

import copy
from datetime import date, datetime

from domain.text_normalization import normalize


class FakeResult(list):
    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return list(self)


def _coerce(value):
    """把 psycopg 包装与 ISO 字符串还原成内存表使用的原生类型。"""
    value = getattr(value, "obj", value)
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return value
    return value


class FakeConn:
    def __init__(self):
        self.tables = {
            "users": [],
            "ferry_docks": [],
            "ferry_sailings": [],
            "ferry_aliases": [],
            "ferry_inquiries": [],
            "ferry_inquiry_matches": [],
            "ferry_sailing_logs": [],
            "ferry_bookings": [],
            "jobs": [],
        }
        self._ids = {}
        self._log = []
        self.fail_next = None
        self.committed = 0

    # -- 基础工具 ----------------------------------------------------------
    def _new_id(self, table):
        self._ids[table] = self._ids.get(table, 0) + 1
        return self._ids[table]

    def execute(self, sql, params=None):
        self._log.append((sql, params))
        if self.fail_next is not None:
            raise self.fail_next
        params = tuple(_coerce(value) for value in (params or ()))
        handler = _ROUTER.match(sql)
        return handler(self, params)

    @property
    def statements(self):
        return [sql for sql, _ in self._log]

    def transaction(self):
        outer = self

        class _Tx:
            def __enter__(self):
                self.snapshot = copy.deepcopy(outer.tables)
                self.ids = outer._ids.copy()
                return outer

            def __exit__(self, *exc):
                if exc[0] is None:
                    outer.committed += 1
                else:
                    # 回滚：恢复表数据与自增序列，模拟 PostgreSQL 事务原子性。
                    outer.tables = copy.deepcopy(self.snapshot)
                    outer._ids = self.ids.copy()
                return False

        return _Tx()

    # -- 测试辅助 ----------------------------------------------------------
    def seed_demo(self):
        docks = (
            ("SOUTH", "南湾渡口", "南湾"),
            ("STONE_E", "石港东码头", "海湾东岸"),
            ("STONE_I", "石港岛码头", "石岛"),
            ("WEST", "白汐客运码头", "海湾西岸"),
        )
        for code, label, municipality in docks:
            self.tables["ferry_docks"].append(
                {"code": code, "label": label, "municipality": municipality}
            )
        day = date(2026, 12, 4)
        sailings = (
            ("SW-E-000", "SOUTH", "STONE_E", day, 470, 28, 0, 4, "scheduled"),
            ("SW-E-081", "SOUTH", "STONE_E", day, 490, 24, 5, 0, "scheduled"),
            ("SW-E-082", "SOUTH", "STONE_E", day, 500, 24, 4, 2, "cancelled"),
            ("SW-E-091", "SOUTH", "STONE_E", day, 550, 0, 4, 0, "scheduled"),
            ("SW-E-132", "SOUTH", "STONE_E", day, 800, 22, 3, 0, "scheduled"),
            ("SW-I-085", "SOUTH", "STONE_I", day, 510, 21, 4, 0, "scheduled"),
            ("WT-E-094", "WEST", "STONE_E", day, 580, 12, 3, 1, "scheduled"),
            ("E-SW-112", "STONE_E", "SOUTH", day, 680, 35, 10, 0, "scheduled"),
        )
        for code, dep, arr, d, minute, pax, cyc, car, state in sailings:
            self.tables["ferry_sailings"].append({
                "code": code, "departure_dock": dep, "arrival_dock": arr,
                "sailing_day": d, "departure_minute": minute,
                "passenger_space": pax, "cycle_space": cyc, "car_space": car, "state": state,
            })
        # 演示词表；“南渡”在 README 晨班流程里由运营现场补提并审批，这里直接以
        # 已发布状态装入，便于偏好链测试复用同一出发俗称。
        for surface, dock, scope in (
            ("南岸", "SOUTH", "shared"),
            ("南渡", "SOUTH", "shared"),
            ("石港", "STONE_E", "bay"),
            ("石港", "STONE_I", "island"),
            ("石港东", "STONE_E", "shared"),
            ("白汐", "WEST", "shared"),
        ):
            self.tables["ferry_aliases"].append({
                "surface": surface, "alias_key": normalize(surface),
                "dock_code": dock, "scope": scope, "state": "approved",
            })

    def sailing(self, code):
        return next(row for row in self.tables["ferry_sailings"] if row["code"] == code)


# --------------------------------------------------------------------------
# 极简 SQL 路由：按特征片段匹配，参数顺序与各模块现有语句保持一致。
# --------------------------------------------------------------------------
class _Router:
    def __init__(self):
        self.rules = []

    def match(self, sql):
        compact = " ".join(sql.split())
        for needle, handler in self.rules:
            if needle in compact:
                return handler
        raise AssertionError(f"假库未覆盖的 SQL: {compact}")


_ROUTER = _Router()


def _handle(needle):
    def register(fn):
        _ROUTER.rules.append((needle, fn))
        return fn
    return register


@_handle("SELECT code,label FROM ferry_docks")
def _dock_labels(conn, params):
    return FakeResult({"code": d["code"], "label": d["label"]} for d in conn.tables["ferry_docks"])


@_handle("SELECT code,label,municipality FROM ferry_docks")
def _dock_all(conn, params):
    return FakeResult(iter(conn.tables["ferry_docks"]))


@_handle("SELECT 1 FROM ferry_docks WHERE code")
def _dock_exists(conn, params):
    return FakeResult([{"1": 1}] if any(d["code"] == params[0] for d in conn.tables["ferry_docks"]) else [])


@_handle("SELECT code FROM ferry_sailings WHERE sailing_day")
def _eligible(conn, params):
    day, origin, destination, start, end, vehicle, _vehicle = params
    rows = []
    for s in conn.tables["ferry_sailings"]:
        if not (s["sailing_day"] == day and s["departure_dock"] == origin
                and s["arrival_dock"] == destination
                and start <= s["departure_minute"] < end
                and s["state"] == "scheduled" and s["passenger_space"] > 0):
            continue
        if vehicle == "bicycle" and s["cycle_space"] <= 0:
            continue
        if vehicle == "car" and s["car_space"] <= 0:
            continue
        rows.append({"code": s["code"]})
    rows.sort(key=lambda r: (next(s["departure_minute"] for s in conn.tables["ferry_sailings"]
                                  if s["code"] == r["code"]), r["code"]))
    return FakeResult(rows[:12])


@_handle("SELECT * FROM ferry_sailings WHERE code")
def _sailing_for_update(conn, params):
    row = next((s.copy() for s in conn.tables["ferry_sailings"] if s["code"] == params[0]), None)
    return FakeResult([row] if row else [])


@_handle("UPDATE ferry_sailings SET state")
def _sailing_update(conn, params):
    state, pax, cyc, car, code = params
    row = conn.sailing(code)
    row.update(state=state, passenger_space=pax, cycle_space=cyc, car_space=car)
    return FakeResult()


@_handle("INSERT INTO ferry_sailing_logs")
def _log_insert(conn, params):
    conn.tables["ferry_sailing_logs"].append(dict(zip(
        ("sailing_code", "old_state", "new_state", "old_passenger_space",
         "new_passenger_space", "old_cycle_space", "new_cycle_space",
         "old_car_space", "new_car_space", "changed_by"), params)))
    return FakeResult()


@_handle("SELECT l.id,l.sailing_code")
def _log_read(conn, params):
    return FakeResult(d for d in conn.tables["ferry_sailing_logs"] if d["sailing_code"] == params[0])


@_handle("SELECT alias_key, dock_code, scope FROM ferry_aliases")
def _dictionary(conn, params):
    # SQL: (%s::text IS NULL OR scope='shared' OR scope=%s)
    scope = params[1] if len(params) > 1 else params[0]
    rows = [a for a in conn.tables["ferry_aliases"]
            if a["state"] == "approved"
            and (scope is None or a["scope"] == "shared" or a["scope"] == scope)]
    return FakeResult(iter(rows))


@_handle("INSERT INTO jobs")
def _job_insert(conn, params):
    kind, payload = params
    new_id = conn._new_id("jobs")
    record = {"id": new_id, "kind": kind, "status": "queued", "payload": payload}
    conn.tables["jobs"].append(record)
    return FakeResult([{"id": new_id, "kind": kind, "status": "queued"}])


@_handle("INSERT INTO ferry_inquiries")
def _inquiry_insert(conn, params):
    utterance, service_day, context_scope, requested_by, previous, dep, arr = params
    new_id = conn._new_id("ferry_inquiries")
    conn.tables["ferry_inquiries"].append({
        "id": new_id, "previous_id": previous, "utterance": utterance,
        "service_day": service_day, "context_scope": context_scope,
        "explicit_departure": dep, "explicit_arrival": arr,
        "requested_by": requested_by, "state": "queued", "interpretation": None,
    })
    return FakeResult([{"id": new_id, "state": "queued",
                        "job": {"id": new_id, "kind": "interpret_ferry_question", "status": "queued"}}])


@_handle("SELECT id,utterance,service_day,context_scope,previous_id")
def _inquiry_lock(conn, params):
    row = next((r for r in conn.tables["ferry_inquiries"] if r["id"] == params[0]), None)
    return FakeResult([row] if row else [])


@_handle("SELECT interpretation FROM ferry_inquiries WHERE id")
def _inquiry_interpretation(conn, params):
    row = next(r for r in conn.tables["ferry_inquiries"] if r["id"] == params[0])
    return FakeResult([{"interpretation": row["interpretation"]}])


@_handle("UPDATE ferry_inquiries SET state")
def _inquiry_state(conn, params):
    if len(params) == 3 and isinstance(params[1], (dict, type(None))):
        # 任务处理器：state, interpretation(jsonb), id
        state, interpretation, inquiry_id = params
        row = next(r for r in conn.tables["ferry_inquiries"] if r["id"] == inquiry_id)
        row["state"] = state
        row["interpretation"] = interpretation
    else:
        # 报班：state, id, id
        state, first_id, second_id = params
        for r in conn.tables["ferry_inquiries"]:
            if r["id"] in {first_id, second_id}:
                r["state"] = state
    return FakeResult()


@_handle("INSERT INTO ferry_inquiry_matches")
def _match_insert(conn, params):
    inquiry_id, sailing_code, rank = params
    conn.tables["ferry_inquiry_matches"].append(
        {"inquiry_id": inquiry_id, "sailing_code": sailing_code, "rank": rank})
    return FakeResult()


@_handle("SELECT m.rank,")
def _inquiry_match_rows(conn, params):
    inquiry_id = params[0]
    docks = {d["code"]: d for d in conn.tables["ferry_docks"]}
    rows = []
    for m in conn.tables["ferry_inquiry_matches"]:
        if m["inquiry_id"] != inquiry_id:
            continue
        s = conn.sailing(m["sailing_code"])
        rows.append({
            "rank": m["rank"], "code": s["code"], "sailing_day": s["sailing_day"],
            "departure_minute": s["departure_minute"], "passenger_space": s["passenger_space"],
            "cycle_space": s["cycle_space"], "car_space": s["car_space"], "state": s["state"],
            "departure_dock": s["departure_dock"], "arrival_dock": s["arrival_dock"],
            "departure_label": docks[s["departure_dock"]]["label"],
            "arrival_label": docks[s["arrival_dock"]]["label"],
        })
    rows.sort(key=lambda r: r["rank"])
    return FakeResult(rows)


@_handle("SELECT m.inquiry_id,m.sailing_code,m.rank,i.interpretation")
def _match_chain(conn, params):
    inquiry_id, root_id = params
    chain_ids = {root_id, inquiry_id}
    chain_ids |= {r["id"] for r in conn.tables["ferry_inquiries"] if r["previous_id"] == root_id}
    interp = {r["id"]: r["interpretation"] for r in conn.tables["ferry_inquiries"]}
    return FakeResult({
        "inquiry_id": m["inquiry_id"], "sailing_code": m["sailing_code"],
        "rank": m["rank"], "interpretation": interp.get(m["inquiry_id"]),
    } for m in conn.tables["ferry_inquiry_matches"] if m["inquiry_id"] in chain_ids)


@_handle("SELECT id,previous_id,utterance,service_day,context_scope,state,interpretation,created_at")
def _inquiry_detail(conn, params):
    row = next((r for r in conn.tables["ferry_inquiries"] if r["id"] == params[0]), None)
    return FakeResult([row] if row else [])


@_handle("SELECT id,utterance,service_day,context_scope,state,interpretation")
def _inquiry_resolve_view(conn, params):
    row = next((r for r in conn.tables["ferry_inquiries"] if r["id"] == params[0]), None)
    return FakeResult([row] if row else [])


@_handle("SELECT previous_id FROM ferry_inquiries")
def _inquiry_previous(conn, params):
    row = next((r for r in conn.tables["ferry_inquiries"] if r["id"] == params[0]), None)
    return FakeResult([row] if row else [])


@_handle("SELECT * FROM ferry_bookings WHERE root_id")
def _booking_by_root(conn, params):
    return FakeResult(d for d in conn.tables["ferry_bookings"] if d["root_id"] == params[0])


@_handle("INSERT INTO ferry_bookings")
def _booking_insert(conn, params):
    inquiry_id, root_id, sailing_code, arrival, reason, actor = params
    new_id = conn._new_id("ferry_bookings")
    record = {"id": new_id, "booking_id": new_id, "inquiry_id": inquiry_id, "root_id": root_id,
              "sailing_code": sailing_code, "arrival_dock": arrival,
              "choice_reason": reason, "booked_by": actor}
    conn.tables["ferry_bookings"].append(record)
    return FakeResult([record])


@_handle("SELECT b.id,b.inquiry_id,b.sailing_code,b.arrival_dock,b.choice_reason")
def _booking_detail(conn, params):
    root_id = params[0]
    out = []
    for b in conn.tables["ferry_bookings"]:
        if b["root_id"] != root_id:
            continue
        label = next(d["label"] for d in conn.tables["ferry_docks"]
                     if d["code"] == b["arrival_dock"])
        out.append({**b, "arrival_label": label})
    return FakeResult(out)


@_handle("SELECT arrival_dock FROM ferry_sailings WHERE code")
def _arrival_of_sailing(conn, params):
    return FakeResult([{"arrival_dock": conn.sailing(params[0])["arrival_dock"]}])


@_handle("SELECT code FROM ferry_sailings WHERE code")
def _bookable_check(conn, params):
    code, day, start, end, vehicle, _vehicle = params
    s = next((row for row in conn.tables["ferry_sailings"] if row["code"] == code), None)
    ok = (s is not None and s["sailing_day"] == day and start <= s["departure_minute"] < end
          and s["state"] == "scheduled" and s["passenger_space"] > 0
          and (vehicle != "bicycle" or s["cycle_space"] > 0)
          and (vehicle != "car" or s["car_space"] > 0))
    return FakeResult([{"code": code}] if ok else [])
