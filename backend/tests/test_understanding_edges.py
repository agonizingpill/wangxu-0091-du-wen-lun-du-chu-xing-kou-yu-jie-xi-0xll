"""偏好链切分与歧义保留的纯函数测试（不依赖数据库）。"""

from datetime import date

from domain.understanding import finalize, interpret, split_preference
from domain.text_normalization import normalize

DICTIONARY = {
    "南渡": ("SOUTH",),
    "南湾渡口": ("SOUTH",),
    "石港": ("STONE_E", "STONE_I"),
    "石港东": ("STONE_E",),
    "石港东码头": ("STONE_E",),
    "石港岛": ("STONE_I",),
    "石港岛码头": ("STONE_I",),
}
BASE = date(2026, 12, 3)


def _chain(utterance):
    return interpret(utterance, BASE, DICTIONARY)


def test_exact_traveler_wording_orders_preferred_first():
    intent = _chain("先看石港东，没船就去石港岛码头")
    assert intent["arrival_chain"] == ["STONE_E", "STONE_I"]
    assert intent["docks"]["arrival"]["selected"] == "STONE_E"
    # 未提出发码头时只追问出发，到达偏好不再要求澄清。
    clar = finalize(intent, None, None)["clarifications"]
    assert clar == ["出发码头未识别，请补充"]
    full = _chain("从南渡先看石港东，没船就去石港岛码头")
    assert finalize(full, None, None)["clarifications"] == []


def test_bare_shigang_always_clarifies_even_inside_chain():
    # 首选明确但备选只说“石港”：一名两码，必须问清而不是猜。
    intent = _chain("先看石港东，没船就去石港")
    assert intent["docks"]["arrival"]["selected"] is None
    clar = finalize(intent, None, None)["clarifications"]
    assert any("到达码头存在多个候选" in c for c in clar)


def test_bare_shigang_single_sentence_clarifies():
    intent = _chain("从南渡去石港")
    assert intent["arrival_chain"] == []
    assert intent["docks"]["arrival"]["selected"] is None
    clar = finalize(intent, None, None)["clarifications"]
    assert any("到达码头存在多个候选" in c for c in clar)


def test_plain_direction_words_do_not_open_chain():
    for wording in (
        "从南渡到石港东",
        "从南渡去石港东码头",
        "南渡到石港岛",
    ):
        assert split_preference(normalize(wording)) == [normalize(wording)]
        assert _chain(wording)["arrival_chain"] == []


def test_various_fallback_intro_words():
    for wording in (
        "先看石港东，没船就去石港岛码头",
        "先看石港东，没有合适的船就改到石港岛码头",
        "先看石港东，若无班次则前往石港岛码头",
        "先看石港东，没票再换到石港岛",
    ):
        intent = _chain(wording)
        assert intent["arrival_chain"] == ["STONE_E", "STONE_I"], wording


def test_chain_keeps_day_window_and_vehicle_separately():
    intent = _chain("明早8点前从南渡先看石港东，没船就去石港岛码头，带自行车")
    # 明早 06:00–12:00，8 点前把上界收窄到 08:00（半开区间不含 8:00）。
    assert intent["day"] == "2026-12-04"
    assert (intent["start_minute"], intent["end_minute"]) == (360, 480)
    assert intent["vehicle"] == "bicycle"
    assert intent["arrival_chain"] == ["STONE_E", "STONE_I"]


def test_three_level_chain_preserves_order():
    intent = _chain("先看石港东，没船去石港岛，再没船去白汐")
    # 白汐不在词表时仍保留前两级；在词表时三级齐全。
    assert intent["arrival_chain"][:2] == ["STONE_E", "STONE_I"]


def test_formal_dock_names_remain_recognized():
    intent = _chain("从南湾渡口到石港岛码头")
    assert intent["docks"]["departure"]["selected"] == "SOUTH"
    assert intent["docks"]["arrival"]["selected"] == "STONE_I"
    assert intent["arrival_chain"] == []


def test_resolve_explicit_choice_overrides_chain_head():
    intent = _chain("先看石港东，没船就去石港岛码头")
    finished = finalize(intent, None, "STONE_I")
    assert finished["docks"]["arrival"]["selected"] == "STONE_I"
    # 偏好链不被补充动作破坏，报班复核仍能看到首选。
    assert finished["arrival_chain"] == ["STONE_E", "STONE_I"]
