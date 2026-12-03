"""Enforce route, service-day, departure time and vehicle capacity together."""

from datetime import date


def _sailings_for_route(conn, intent: dict, origin: str, destination: str) -> list[dict]:
    """同一出行日、时段与车位口径下，查指定路线仍可乘的班次。"""
    return conn.execute(
        """SELECT code FROM ferry_sailings WHERE sailing_day=%s AND departure_dock=%s
           AND arrival_dock=%s AND departure_minute >= %s AND departure_minute < %s
           AND state='scheduled' AND passenger_space > 0
           AND (%s <> 'bicycle' OR cycle_space > 0) AND (%s <> 'car' OR car_space > 0)
           ORDER BY departure_minute,code LIMIT 12""",
        (
            date.fromisoformat(intent["day"]), origin, destination,
            intent["start_minute"], intent["end_minute"], intent["vehicle"], intent["vehicle"],
        ),
    ).fetchall()


def eligible_sailings(conn, intent: dict) -> list[str]:
    """按到达偏好顺序逐档查找：首选有合适的船就不看备选。"""
    origin = intent["docks"]["departure"]["selected"]
    arrival_slot = intent["docks"]["arrival"]
    chain = intent.get("arrival_chain") or [arrival_slot["selected"]]
    # 显式补充的到达码头若不在原链上（澄清场景），作为唯一选择。
    selected = arrival_slot["selected"]
    if selected and selected not in chain:
        chain = [selected]
    for destination in chain:
        rows = _sailings_for_route(conn, intent, origin, destination)
        if rows:
            return [row["code"] for row in rows]
    return []


def chain_status(conn, intent: dict) -> list[dict]:
    """返回偏好链上每个到达码头在原条件下的可乘情况，供报班核对使用。"""
    origin = intent["docks"]["departure"]["selected"]
    chain = intent.get("arrival_chain") or [intent["docks"]["arrival"]["selected"]]
    result = []
    for destination in chain:
        codes = [row["code"] for row in _sailings_for_route(conn, intent, origin, destination)]
        result.append({"arrival": destination, "eligible": codes})
    return result
