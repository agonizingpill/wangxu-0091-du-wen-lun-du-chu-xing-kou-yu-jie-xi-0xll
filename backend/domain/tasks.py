"""Interpret a queued question and commit its state and matched sailings together."""

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.alias_catalog import read_dictionary
from domain.schedule import eligible_sailings
from domain.travel_contracts import InquiryState
from domain.understanding import finalize, interpret


def _dock_labels(conn) -> dict[str, str]:
    return {row["code"]: row["label"] for row in conn.execute("SELECT code,label FROM ferry_docks")}


def run(conn, kind, payload):
    if kind != "interpret_ferry_question":
        raise DomainError(422, "未知的轮渡查询任务")
    row = conn.execute(
        """SELECT id,utterance,service_day,context_scope,previous_id,
                  explicit_departure,explicit_arrival,state,interpretation
           FROM ferry_inquiries WHERE id=%s FOR UPDATE""",
        (payload["inquiry"],),
    ).fetchone()
    if row is None or row["state"] != InquiryState.QUEUED:
        raise DomainError(409, "查询已经处理或已撤回")
    if row["previous_id"]:
        intent = conn.execute(
            "SELECT interpretation FROM ferry_inquiries WHERE id=%s", (row["previous_id"],)
        ).fetchone()["interpretation"]
    else:
        dictionary = read_dictionary(conn, row["context_scope"])
        intent = interpret(row["utterance"], row["service_day"], dictionary)
    intent = finalize(intent, row["explicit_departure"], row["explicit_arrival"])
    codes = [] if intent["clarifications"] else eligible_sailings(conn, intent)
    if intent["clarifications"]:
        state = InquiryState.CLARIFY
    else:
        state = InquiryState.READY if codes else InquiryState.NO_SAILING
    if state == InquiryState.READY:
        labels = _dock_labels(conn)
        chosen_arrival = conn.execute(
            "SELECT arrival_dock FROM ferry_sailings WHERE code=%s", (codes[0],)
        ).fetchone()["arrival_dock"]
        chain = intent.get("arrival_chain") or []
        if chosen_arrival in chain and chain.index(chosen_arrival) > 0:
            reason = f"首选{labels[chain[0]]}在原出行日、时段和车位要求下没有合适的船，改乘备选{labels[chosen_arrival]}"
        elif len(chain) > 1:
            reason = f"按旅客偏好首选{labels[chosen_arrival]}，该码头有合适的船"
        else:
            reason = f"按旅客指定到达{labels[chosen_arrival]}匹配可乘班次"
        intent["selected_arrival"] = chosen_arrival
        intent["choice_reason"] = reason
    for rank, code in enumerate(codes, start=1):
        conn.execute(
            "INSERT INTO ferry_inquiry_matches(inquiry_id,sailing_code,rank) VALUES (%s,%s,%s)",
            (row["id"], code, rank),
        )
    conn.execute(
        "UPDATE ferry_inquiries SET state=%s,interpretation=%s WHERE id=%s",
        (state.value, Jsonb(intent), row["id"]),
    )
    return {"inquiry_id": row["id"], "state": state.value, "match_count": len(codes)}
