"""Extract interpretable travel slots and preserve ambiguity as explicit choices."""

import re

from domain.alias_catalog import identify_docks
from domain.periods import parse_service_window
from domain.text_normalization import normalize
from domain.travel_contracts import Vehicle

_DIRECTION_PREFIX = re.compile(r"(出发到|到达|前往|从|由|到|去|往)$")
_DEPARTURE_MARKS = {"从", "由"}
# 备选引导语：把“先看 A，没船就去 B”切成有序的偏好小句。
# 必须出现“没/无……船/班次/票”之类无船说法，或“就去/改到/换到”等明确改乘词；
# 普通方向词“去/到”不触发切分，以免“去石港”被误判成备选句。
_FALLBACK_MARK = re.compile(
    r"(?:(?:没有|没|若无|如无)[^，,。；;]{0,6}?(?:船|班次|航班|票)"
    r"[^，,。；;]{0,4}?(?:就|则|再|便)?(?:去|到|前往|改去|改到|换到|换去|换)?"
    r"|(?:就|则|再|便)(?:去|到)|改去|改到|换到|换去)"
)
_SEPARATORS = re.compile(r"[，,。；;、]+")
_VEHICLES = {
    "不带自行车": Vehicle.WALK, "不带单车": Vehicle.WALK, "不带车": Vehicle.WALK,
    "不骑车": Vehicle.WALK, "不开车": Vehicle.WALK, "步行": Vehicle.WALK,
    "自行车": Vehicle.BICYCLE, "单车": Vehicle.BICYCLE, "骑车": Vehicle.BICYCLE,
    "小汽车": Vehicle.CAR, "汽车": Vehicle.CAR, "轿车": Vehicle.CAR, "小车": Vehicle.CAR,
    "开车": Vehicle.CAR,
}
_VEHICLE_PATTERN = re.compile("|".join(sorted(_VEHICLES, key=lambda word: (-len(word), word))))


def dock_slots(text: str, dictionary: dict[str, tuple[str, ...]]) -> dict[str, list[str]]:
    slots = {"departure": set(), "arrival": set()}
    unmarked = []
    last = 0
    for mention in identify_docks(text, dictionary):
        marker = _DIRECTION_PREFIX.search(text[last:mention.start])
        if marker is None:
            unmarked.append(mention.codes)
        else:
            slot = "departure" if marker[0] in _DEPARTURE_MARKS else "arrival"
            slots[slot].update(mention.codes)
        last = mention.end
    missing = [slot for slot, codes in slots.items() if not codes]
    roles = missing + ["arrival"] * max(0, len(unmarked) - len(missing))
    for role, codes in zip(roles, unmarked):
        slots[role].update(codes)
    return {slot: sorted(codes) for slot, codes in slots.items()}


def split_preference(text: str) -> list[str]:
    """按备选引导语和标点切出有序小句；无备选时整句作为唯一小句。"""
    pieces = [piece for piece in _FALLBACK_MARK.split(text) if piece]
    clauses = []
    for piece in pieces or [text]:
        clauses.extend(part.strip() for part in _SEPARATORS.split(piece) if part.strip())
    return clauses or [text]


def preference_chain(
    text: str, dictionary: dict[str, tuple[str, ...]]
) -> tuple[list[str], list[dict[str, list[str]]]]:
    """解析“先首选、没船再备选”的到达偏好链。

    返回 (去重后的到达码头顺序, 每个小句的到/发槽位)。首个小句承担出发与首选
    到达；后续备选小句只补到达码头。任一小句出现一名多码的歧义说法（例如单说
    “石港”）时，对应槽位保留多个候选交给澄清流程。
    """
    clauses = split_preference(text)
    chain: list[str] = []
    clause_slots = []
    dock_clauses = 0
    ambiguous_mention = False
    for index, clause in enumerate(clauses):
        raw_slots = dock_slots(clause, dictionary)
        mentions = identify_docks(clause, dictionary)
        if any(len(mention.codes) > 1 for mention in mentions):
            ambiguous_mention = True
        if index > 0:
            # 备选小句里没有方向词的地名只能是到达，不允许抢占出发槽。
            arrivals = list(dict.fromkeys(code for mention in mentions for code in mention.codes))
            slots = {"departure": [], "arrival": arrivals}
        elif not any(
            _DIRECTION_PREFIX.search(clause[:mention.start]) and
            _DIRECTION_PREFIX.search(clause[:mention.start])[0] in _DEPARTURE_MARKS
            for mention in mentions
        ) and mentions:
            # 首选小句没有任何“从/由”出发标记时，其中地名一律视为首选到达。
            arrivals = list(dict.fromkeys(code for mention in mentions for code in mention.codes))
            slots = {"departure": [], "arrival": arrivals}
        else:
            slots = raw_slots
        if slots["departure"] or slots["arrival"]:
            dock_clauses += 1
        clause_slots.append(slots)
        for code in slots["arrival"]:
            if code not in chain:
                chain.append(code)
    if dock_clauses < 2:
        # 只有一个含码头的小句时（其余只是车辆、时间补充），按普通单句处理。
        return [], clause_slots, False
    return chain, clause_slots, ambiguous_mention


def interpret(utterance, service_day, dictionary) -> dict:
    text = normalize(utterance)
    problems = []
    try:
        day, start, end = parse_service_window(text, service_day)
    except (ValueError, OverflowError) as exc:
        day, start, end = service_day, 0, 1440
        problems.append(str(exc))
    modes = {_VEHICLES[token[0]] for token in _VEHICLE_PATTERN.finditer(text)}
    if len(modes) > 1:
        problems.append("携带车辆描述互相冲突")
    chain, clause_slots, ambiguous_mention = preference_chain(text, dictionary)
    if chain:
        # 备选句式：出发码头只取首个含码头小句，到达按偏好顺序排列。
        first = next(slots for slots in clause_slots if slots["departure"] or slots["arrival"])
        candidates = {
            "departure": first["departure"],
            "arrival": chain,
        }
    else:
        ambiguous_mention = False
        candidates = dock_slots(text, dictionary)
    docks = {}
    for role, codes in candidates.items():
        if role == "arrival" and chain:
            # 偏好链是旅客明确的有序选择：链首即首选，不再因“多候选”要求澄清；
            # 仅当某个小句里的说法本身一名多码（如备选写了“石港”）才保留澄清。
            selected = chain[0] if not ambiguous_mention else None
        else:
            selected = codes[0] if len(codes) == 1 else None
        docks[role] = {"candidates": codes, "selected": selected}
    return {
        "day": day.isoformat(), "start_minute": start, "end_minute": end,
        "vehicle": next(iter(modes)).value if len(modes) == 1 else Vehicle.WALK.value,
        "input_issues": problems,
        "arrival_chain": chain,
        "docks": docks,
    }


def finalize(interpretation: dict, departure: str | None, arrival: str | None) -> dict:
    issues = interpretation["input_issues"].copy()
    for role, chosen in (("departure", departure), ("arrival", arrival)):
        slot = interpretation["docks"][role]
        if chosen:
            slot["selected"] = chosen
        if slot["selected"] is None:
            direction = "出发" if role == "departure" else "到达"
            request = "存在多个候选，请选择" if slot["candidates"] else "未识别，请补充"
            issues.append(f"{direction}码头{request}")
    origin, destination = (interpretation["docks"][role]["selected"] for role in ("departure", "arrival"))
    if origin and origin == destination:
        issues.append("出发与到达码头相同，请重新提交路线")
    return {**interpretation, "clarifications": issues}
