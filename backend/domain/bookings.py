"""船期更新与报班确认：两者在同一事务内提交，并按原问句口径复核可乘性。"""

from core.errors import DomainError
from domain.schedule import chain_status
from domain.travel_contracts import InquiryState

_SPACE_COLUMNS = ("passenger_space", "cycle_space", "car_space")


def _root_id(conn, inquiry_id: int) -> int:
    row = conn.execute("SELECT previous_id FROM ferry_inquiries WHERE id=%s", (inquiry_id,)).fetchone()
    if row is None:
        raise DomainError(404, "查询不存在")
    return row["previous_id"] or inquiry_id


def _root_inquiry(conn, inquiry_id: int) -> dict:
    root_id = _root_id(conn, inquiry_id)
    root = conn.execute(
        """SELECT id,previous_id,utterance,service_day,context_scope,state,interpretation,created_at
           FROM ferry_inquiries WHERE id=%s""",
        (root_id,),
    ).fetchone()
    if root is None:
        raise DomainError(404, "原查询不存在")
    return root


def apply_sailing_updates(conn, sailing_code: str, updates: list[dict], actor: int) -> dict:
    """逐项锁船、更新并写留痕；没有实际变更也要显式报错，避免空更新混进报班事务。

    更新项可通过 sailing_code 指向同事务内的其他班次；缺省作用于报班班次本身。
    """
    target = None
    for update in updates:
        code = update.get("sailing_code") or sailing_code
        sailing = conn.execute(
            "SELECT * FROM ferry_sailings WHERE code=%s FOR UPDATE", (code,)
        ).fetchone()
        if sailing is None:
            raise DomainError(404, "船期更新中的班次不存在")
        before = {field: sailing[field] for field in ("state",) + _SPACE_COLUMNS}
        changed = False
        for field in ("state",) + _SPACE_COLUMNS:
            value = update.get(field)
            if value is None:
                continue
            if sailing[field] != value:
                changed = True
            sailing[field] = value
        if not changed:
            raise DomainError(422, f"班次 {code} 的船期更新没有任何变化，请核对后再报班")
        conn.execute(
            """UPDATE ferry_sailings SET state=%s,passenger_space=%s,cycle_space=%s,car_space=%s
               WHERE code=%s""",
            (sailing["state"], sailing["passenger_space"], sailing["cycle_space"],
             sailing["car_space"], code),
        )
        conn.execute(
            """INSERT INTO ferry_sailing_logs(sailing_code,old_state,new_state,
                        old_passenger_space,new_passenger_space,old_cycle_space,new_cycle_space,
                        old_car_space,new_car_space,changed_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (code, before["state"], sailing["state"],
             before["passenger_space"], sailing["passenger_space"],
             before["cycle_space"], sailing["cycle_space"],
             before["car_space"], sailing["car_space"], actor),
        )
        if code == sailing_code:
            target = sailing
    if target is None:
        target = conn.execute(
            "SELECT * FROM ferry_sailings WHERE code=%s", (sailing_code,)
        ).fetchone()
    return target


def _sailing_bookable(conn, sailing_code: str, intent: dict) -> dict | None:
    """按原出行日、时段和车位要求复核单个班次当前是否可乘。"""
    return conn.execute(
        """SELECT code FROM ferry_sailings WHERE code=%s AND sailing_day=%s
           AND departure_minute >= %s AND departure_minute < %s
           AND state='scheduled' AND passenger_space > 0
           AND (%s <> 'bicycle' OR cycle_space > 0) AND (%s <> 'car' OR car_space > 0)""",
        (sailing_code, intent["day"], intent["start_minute"], intent["end_minute"],
         intent["vehicle"], intent["vehicle"]),
    ).fetchone()


def confirm_booking(conn, inquiry_id: int, sailing_code: str, updates: list[dict], actor: int) -> dict:
    root = _root_inquiry(conn, inquiry_id)
    if root["interpretation"] is None:
        raise DomainError(409, "原查询仍在排队处理，暂不能报班")
    intent = root["interpretation"]
    if intent.get("clarifications"):
        raise DomainError(409, "原查询仍有待澄清码头，请先补充后再报班")

    existing = conn.execute(
        "SELECT * FROM ferry_bookings WHERE root_id=%s ORDER BY id", (root["id"],)
    ).fetchall()
    if existing:
        # 重试确认：不重复留答，已报班次与理由以问句接口中的记录为准。
        answer = existing[0]
        return {
            "booking_id": answer["id"], "inquiry_id": answer["inquiry_id"],
            "sailing_code": answer["sailing_code"], "arrival_dock": answer["arrival_dock"],
            "choice_reason": answer["choice_reason"], "idempotent_replay": True,
        }

    if root["state"] == InquiryState.NO_SAILING:
        raise DomainError(409, "原条件下没有可乘班次，船期更新后请重新发起查询再报班")

    # 先做船期更新并留痕，再在同一事务里按原问句的出行日、时段与车位口径复核。
    if updates:
        apply_sailing_updates(conn, sailing_code, updates, actor)

    target = conn.execute("SELECT * FROM ferry_sailings WHERE code=%s", (sailing_code,)).fetchone()
    if target is None:
        raise DomainError(404, "所选班次不存在")

    # 路线口径：出发码头必须与原问句一致；到达码头必须在原问句候选或偏好链上。
    origin = intent["docks"]["departure"]["selected"]
    allowed_arrivals = set(intent.get("arrival_chain") or [])
    allowed_arrivals.update(intent["docks"]["arrival"].get("candidates") or [])
    selected_arrival = intent["docks"]["arrival"].get("selected")
    if selected_arrival:
        allowed_arrivals.add(selected_arrival)
    if target["departure_dock"] != origin or target["arrival_dock"] not in allowed_arrivals:
        raise DomainError(409, "所选班次不在原问句的出发、到达码头范围内，请重新选择")

    if _sailing_bookable(conn, sailing_code, intent) is None:
        raise DomainError(409, "船期更新后所选班次已不可乘（取消、无乘客位或车位归零），请重新选择班次")

    # 偏好链复核：若首选码头在更新后出现合适的船，而旅客报的是备选，必须重选。
    status = chain_status(conn, intent)
    chain = [item["arrival"] for item in status]
    if target["arrival_dock"] in chain and chain.index(target["arrival_dock"]) > 0:
        preferred = next((item for item in status if item["eligible"]), None)
        if preferred and preferred["arrival"] != target["arrival_dock"]:
            raise DomainError(
                409,
                f"船期更新后首选码头{preferred['arrival']}已有合适的船，"
                "所选为备选班次，请重新选择",
            )

    # 记录挂在实际选出该班次的子问句上；被同事务更新“重新打开”的班次归属原问句。
    matched = conn.execute(
        """SELECT m.inquiry_id,m.sailing_code,m.rank,i.interpretation
           FROM ferry_inquiry_matches m
           JOIN ferry_inquiries i ON i.id=m.inquiry_id
           WHERE i.id=%s OR i.previous_id=%s
           ORDER BY m.inquiry_id,m.rank""",
        (inquiry_id, root["id"]),
    ).fetchall()
    chosen_inquiry = next(
        (row["inquiry_id"] for row in matched if row["sailing_code"] == sailing_code), root["id"]
    )
    chosen_intent = next(
        (row["interpretation"] for row in matched if row["sailing_code"] == sailing_code), intent
    )
    reason = chosen_intent.get("choice_reason") or intent.get("choice_reason") or "按原问句条件匹配报班"
    booking = conn.execute(
        """INSERT INTO ferry_bookings(inquiry_id,root_id,sailing_code,arrival_dock,
                                      choice_reason,booked_by)
           VALUES (%s,%s,%s,%s,%s,%s)
           RETURNING id,inquiry_id,sailing_code,arrival_dock,choice_reason""",
        (chosen_inquiry, root["id"], sailing_code, target["arrival_dock"], reason, actor),
    ).fetchone()
    # 报班成功：原问句与实际选中的子问句标记为 booked，链上其他问句保留原状态留痕。
    conn.execute(
        "UPDATE ferry_inquiries SET state=%s WHERE id IN (%s,%s)",
        (InquiryState.BOOKED.value, root["id"], chosen_inquiry),
    )
    return {**booking, "idempotent_replay": False}


def booking_detail(conn, inquiry_id: int) -> dict | None:
    root_id = _root_id(conn, inquiry_id)
    return conn.execute(
        """SELECT b.id,b.inquiry_id,b.sailing_code,b.arrival_dock,b.choice_reason,
                  b.booked_by,b.created_at,d.label AS arrival_label
           FROM ferry_bookings b
           JOIN ferry_docks d ON d.code=b.arrival_dock
           WHERE b.root_id=%s ORDER BY b.id""",
        (root_id,),
    ).fetchone()


def sailing_logs(conn, sailing_code: str) -> list[dict]:
    return conn.execute(
        """SELECT l.id,l.sailing_code,l.old_state,l.new_state,l.old_passenger_space,
                  l.new_passenger_space,l.old_cycle_space,l.new_cycle_space,
                  l.old_car_space,l.new_car_space,l.changed_by,l.created_at
           FROM ferry_sailing_logs l WHERE l.sailing_code=%s ORDER BY l.id""",
        (sailing_code,),
    ).fetchall()
