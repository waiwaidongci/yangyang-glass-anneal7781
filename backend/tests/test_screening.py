"""白班快筛规则引擎的规格测试。

每条测试对应任务书的一句话规则，并用 backend/examples/screening_case.json
做端到端回放与筛查单回读。运行：

    cd backend && python3 -m pytest tests/ -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from src.domain import screening as sc  # noqa: E402

EXAMPLES = BACKEND / "examples"


# ---------------------------------------------------------------------------
# 固定小样本：6 原批 + 2 复测，边界刻意重叠，用于验证叶安全规则与走法交换
# ---------------------------------------------------------------------------

CORPUS = [
    {"id": "O1", "batch_id": "B", "kind": "original",
     "values": {"early_c_per_min": 4.0, "middle_c_per_min": 7.0, "late_c_per_min": 10.0, "edge_core_gap_c": 6.0}},
    {"id": "O2", "batch_id": "B", "kind": "original",
     "values": {"early_c_per_min": 4.0, "middle_c_per_min": 7.5, "late_c_per_min": 10.5, "edge_core_gap_c": 7.0}},
    {"id": "O3", "batch_id": "B", "kind": "original",
     "values": {"early_c_per_min": 5.0, "middle_c_per_min": 8.0, "late_c_per_min": 11.0, "edge_core_gap_c": 6.0}},
    {"id": "O4", "batch_id": "B", "kind": "original",
     "values": {"early_c_per_min": 4.0, "middle_c_per_min": 8.0, "late_c_per_min": 12.0, "edge_core_gap_c": 24.0}},
    {"id": "O5", "batch_id": "B", "kind": "original",
     "values": {"early_c_per_min": 5.0, "middle_c_per_min": 8.5, "late_c_per_min": 12.5, "edge_core_gap_c": 25.0}},
    {"id": "O6", "batch_id": "B", "kind": "original",
     "values": {"early_c_per_min": 11.0, "middle_c_per_min": 6.0, "late_c_per_min": 4.0, "edge_core_gap_c": 6.0}},
    {"id": "R1", "batch_id": "B-R", "kind": "retest",
     "values": {"early_c_per_min": 11.0, "middle_c_per_min": 12.0, "late_c_per_min": 12.0, "edge_core_gap_c": 24.0}},
    {"id": "R2", "batch_id": "B-R", "kind": "retest",
     "values": {"early_c_per_min": 12.0, "middle_c_per_min": 13.0, "late_c_per_min": 13.0, "edge_core_gap_c": 25.0}},
]

BASELINE_B = {
    "id": "baseline-B",
    "root": {
        "test": {"indicator": "early_c_per_min", "line": 8.0},
        "cross": {
            "test": {"indicator": "edge_core_gap_c", "line": 15.0},
            "cross": {"leaf": "gc"}, "clear": {"leaf": "gn"},
        },
        "clear": {
            "test": {"indicator": "edge_core_gap_c", "line": 15.0},
            "cross": {"leaf": "ec"}, "clear": {"leaf": "en"},
        },
    },
}

ROUTE_D = {
    "id": "D-E11-G24",
    "root": {
        "test": {"indicator": "early_c_per_min", "line": 11.0, "probe": "P-E1"},
        "cross": {
            "test": {"indicator": "edge_core_gap_c", "line": 24.0, "probe": "P-G1"},
            "cross": {"leaf": "d-gc"}, "clear": {"leaf": "d-gn"},
        },
        "clear": {"leaf": "d-ec"},
    },
}

ROUTE_D2 = {
    "id": "D2-E11-L12",
    "root": {
        "test": {"indicator": "early_c_per_min", "line": 11.0, "probe": "P-E1"},
        "cross": {
            "test": {"indicator": "late_c_per_min", "line": 12.0, "probe": "P-L1"},
            "cross": {"leaf": "d2-lc"}, "clear": {"leaf": "d2-ln"},
        },
        "clear": {"leaf": "d2-ec"},
    },
}

PROBES = {
    "P-E1": {"indicator": "early_c_per_min", "active": True},
    "P-G1": {"indicator": "edge_core_gap_c", "active": True},
    "P-L1": {"indicator": "late_c_per_min", "active": True},
}


@pytest.fixture(scope="module")
def records():
    return sc.iter_records(CORPUS)


def sheet(events, sheet_id="t", probes=None, route_id=None, policy=None):
    doc = {
        "sheet_id": sheet_id, "furnace_id": "F-T", "batch_id": "B",
        "probes": probes if probes is not None else PROBES, "events": events,
    }
    if route_id:
        doc["route_id"] = route_id
    if policy is not None:
        doc["policy"] = policy
    return doc


def measure(seq, at, probe, indicator, value):
    return {"type": "measure", "seq": seq, "confirmed_at": at,
            "probe_id": probe, "indicator": indicator, "value": value}


def deactivate(seq, at, probe):
    return {"type": "deactivate", "seq": seq, "confirmed_at": at, "probe_id": probe}


# ---------------------------------------------------------------------------
# 1. 归一化与过线语义
# ---------------------------------------------------------------------------

def test_indicator_aliases_cover_slope_and_gap():
    assert sc.canonical_indicator("温差") == "edge_core_gap_c"
    assert sc.canonical_indicator("边心温差") == "edge_core_gap_c"
    assert sc.canonical_indicator("首段斜率") == "early_c_per_min"
    assert sc.canonical_indicator("中段斜率") == "middle_c_per_min"
    assert sc.canonical_indicator("末段斜率") == "late_c_per_min"
    assert sc.canonical_indicator("slope") == "early_c_per_min"
    assert sc.canonical_indicator("EDGE_CORE_GAP_C") == "edge_core_gap_c"
    with pytest.raises(sc.ScreeningError):
        sc.canonical_indicator("风量")


def test_kind_aliases_and_flags():
    assert sc.normalize_kind({"kind": "复测炉次"}) == sc.KIND_RETEST
    assert sc.normalize_kind({"type": "原批炉次"}) == sc.KIND_ORIGINAL
    assert sc.normalize_kind({"is_retest": True}) == sc.KIND_RETEST
    assert sc.normalize_kind({"retest": False}) == sc.KIND_ORIGINAL
    assert sc.normalize_kind({}) == sc.KIND_ORIGINAL


@pytest.mark.parametrize("value,line,op,expected", [
    (11.0, 11.0, "ge", True),    # 临界算过线（含等号）
    (10.999, 11.0, "ge", False),
    (11.0, 11.0, "gt", False),
    (11.0, 11.0, "le", True),
    (10.0, 11.0, "lt", True),
    (24.0, 24.0, ">=", True),
])
def test_crossing_predicate(value, line, op, expected):
    assert sc.is_crossed(value, {"line": line, "cross": sc.normalize_cross_op(op)}) is expected


def test_route_death_over_two_point_tests_rejected():
    deep = {
        "id": "too-deep",
        "root": {
            "test": {"indicator": "early_c_per_min", "line": 5},
            "cross": {
                "test": {"indicator": "middle_c_per_min", "line": 8},
                "cross": {
                    "test": {"indicator": "late_c_per_min", "line": 10},
                    "cross": {"leaf": "a"}, "clear": {"leaf": "b"},
                },
                "clear": {"leaf": "c"},
            },
            "clear": {"leaf": "d"},
        },
    }
    with pytest.raises(sc.ScreeningError, match="最多 2 次"):
        sc.normalize_route(deep)


# ---------------------------------------------------------------------------
# 2. 分支末端安全规则：没有原批炉次或含复测炉 → 全检
# ---------------------------------------------------------------------------

def test_leaf_safety_truth_table():
    route = {"id": "single-e10",
             "root": {"test": {"indicator": "early_c_per_min", "line": 10},
                      "cross": {"leaf": "x"}, "clear": {"leaf": "o"}}}

    # 2a 叶内只有原批 → 快放（线取 5：E=3 在 clear 叶，E=9 在 cross 叶，各一炉原批）
    route_clean = {"id": "single-e5",
                   "root": {"test": {"indicator": "early_c_per_min", "line": 5},
                            "cross": {"leaf": "x"}, "clear": {"leaf": "o"}}}
    comp = sc.compile_route(route_clean, [
        sc.normalize_record({"id": "a", "kind": "original",
                             "values": {"early_c_per_min": 3, "middle_c_per_min": 1,
                                        "late_c_per_min": 1, "edge_core_gap_c": 1}}),
        sc.normalize_record({"id": "b", "kind": "original",
                             "values": {"early_c_per_min": 9, "middle_c_per_min": 1,
                                        "late_c_per_min": 1, "edge_core_gap_c": 1}}),
    ])
    assert comp["leaf_decisions"]["cross"] == sc.DECISION_RELEASE
    assert comp["leaf_decisions"]["clear"] == sc.DECISION_RELEASE

    # 2b 叶内原批 + 复测 → 全检（含复测炉）
    comp = sc.compile_route(route, [
        sc.normalize_record({"id": "o", "kind": "original",
                             "values": {"early_c_per_min": 12, "middle_c_per_min": 1,
                                        "late_c_per_min": 1, "edge_core_gap_c": 1}}),
        sc.normalize_record({"id": "r", "kind": "retest",
                             "values": {"early_c_per_min": 13, "middle_c_per_min": 1,
                                        "late_c_per_min": 1, "edge_core_gap_c": 1}}),
    ])
    leaf = comp["leaves"]["cross"]
    assert leaf["decision"] == sc.DECISION_INSPECT
    assert leaf["reason"] == "contains_retest_furnace"

    # 2c 叶内只有复测 → 全检（没有原批炉次）
    comp = sc.compile_route(route, [
        sc.normalize_record({"id": "r", "kind": "retest",
                             "values": {"early_c_per_min": 20, "middle_c_per_min": 1,
                                        "late_c_per_min": 1, "edge_core_gap_c": 1}}),
    ])
    assert comp["leaves"]["cross"]["decision"] == sc.DECISION_INSPECT
    assert comp["leaves"]["cross"]["reason"] == "retest_only_support"

    # 2d 空叶 → 全检
    far_line = {"id": "far",
                "root": {"test": {"indicator": "early_c_per_min", "line": 38},
                         "cross": {"leaf": "empty-cross"}, "clear": {"leaf": "ok"}}}
    comp = sc.compile_route(far_line, [
        sc.normalize_record({"id": "o", "kind": "original",
                             "values": {"early_c_per_min": 5, "middle_c_per_min": 1,
                                        "late_c_per_min": 1, "edge_core_gap_c": 1}}),
    ])
    assert comp["leaves"]["cross"]["decision"] == sc.DECISION_INSPECT
    assert comp["leaves"]["cross"]["reason"] == "empty_leaf_without_original"


def test_baseline_b_replay_counts(records):
    comp = sc.compile_route(BASELINE_B, records)
    assert comp["metrics"] == {
        "replay_furnaces": 6,
        "spot_tests": 12,          # 每炉两次点测
        "full_inspections": 0,     # 三个原批叶都只有原批
        "quick_releases": 6,
        "spot_tests_per_furnace": 2.0,
        "full_inspection_rate": 0.0,
    }
    assert comp["opens_screening"] is True
    # O6 走 E-cross→G-clear（G=6<15），落在仅含 O6 的干净叶
    o6 = next(r for r in comp["replay_rows"] if r["furnace_id"] == "O6")
    assert o6["leaf_id"] == "cross.clear" and o6["decision"] == sc.DECISION_RELEASE
    assert o6["tests_used"] == 2


def test_gate_closed_when_no_original_can_release():
    only_retest = sc.iter_records([
        {"id": "R1", "kind": "retest", "values": {"early_c_per_min": 20, "middle_c_per_min": 20,
                                                   "late_c_per_min": 20, "edge_core_gap_c": 40}},
        {"id": "R2", "kind": "retest", "values": {"early_c_per_min": 21, "middle_c_per_min": 21,
                                                   "late_c_per_min": 21, "edge_core_gap_c": 41}},
    ])
    report = sc.teach_screening(only_retest, shapes=("single",))
    assert report["gate"]["screening_opened"] is False
    assert report["selected"] is None
    assert report["gate"]["fallback_action"] == sc.DECISION_INSPECT


# ---------------------------------------------------------------------------
# 3. 走法交换规则：一项能省且另一项不增
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("b_spot,b_full,c_spot,c_full,accepted,saved_spot,saved_full", [
    (10, 5, 8, 5, True, 2, 0),    # 省点测，全检不增
    (10, 5, 10, 3, True, 0, 2),   # 省全检，点测不增
    (10, 5, 9, 5, True, 1, 0),    # 两项都不增，一项严格省
    (10, 5, 8, 6, False, 2, -1),  # 省点测但全检增加 → 不换
    (10, 5, 12, 3, False, -2, 2), # 省全检但点测增加 → 不换
    (10, 5, 10, 5, False, 0, 0),  # 都没省 → 不换
    (10, 5, 11, 6, False, -1, -1),
])
def test_swap_predicate(b_spot, b_full, c_spot, c_full, accepted, saved_spot, saved_full):
    ok, ss, sf = sc.swap_accepted(b_spot, b_full, c_spot, c_full)
    assert ok is accepted
    assert ss == saved_spot and sf == saved_full


def test_teach_swap_search_finds_single_middle_line(records):
    report = sc.teach_screening(
        CORPUS, BASELINE_B,
        shapes=("single", "one_sided_cross", "one_sided_clear"),
        line_limit=16,
    )
    assert report["gate"]["screening_opened"] is True
    assert report["selected"]["route_id"] == "auto:single:middle_c_per_min:12"
    m = report["selected"]["metrics"]
    assert (m["spot_tests"], m["full_inspections"], m["quick_releases"]) == (6, 0, 6)

    # 交换轨迹每一步都满足交换规则，且两项计数单调不增、至少一项严格下降
    for a, b in zip(report["swap_trail"], report["swap_trail"][1:]):
        assert b["spot_tests"] <= a["spot_tests"]
        assert b["full_inspections"] <= a["full_inspections"]
        assert (b["spot_tests"] < a["spot_tests"] or b["full_inspections"] < a["full_inspections"])

    table = {row["route_id"]: row for row in report["swap_table"]}
    winner = table["auto:single:middle_c_per_min:12"]
    assert winner["swap_accepted_vs_baseline"] is True
    # 单点 E 线 11 虽把点测从 12 省到 6，但 O6 与复测炉同叶 → 多 1 炉全检，不得换
    rejected = table["auto:single:early_c_per_min:11"]
    assert (rejected["spot_tests"], rejected["full_inspections"]) == (6, 1)
    assert rejected["swap_accepted_vs_baseline"] is False

    # 选定走法位于帕累托前沿
    assert report["selected"]["route_id"] in report["pareto_frontier_route_ids"]


def test_candidate_enumeration_is_deterministic_and_bounded():
    routes_a = sc.enumerate_routes(sc.iter_records(CORPUS), line_limit=16)
    routes_b = sc.enumerate_routes(sc.iter_records(CORPUS), line_limit=16)
    assert [r["id"] for r in routes_a] == [r["id"] for r in routes_b]
    assert len(routes_a) > 100
    for route in routes_a:
        sc.validate_route(sc.normalize_route(route))  # 深度 ≤ 2、阈值在范围内


# ---------------------------------------------------------------------------
# 4. 筛查单回读：并发排序、探头停用重算、判不清全检
# ---------------------------------------------------------------------------

def test_normal_two_test_path_readback(records):
    doc = sheet([
        measure(1, "2026-12-07T08:31:00+08:00", "P-E1", "early_c_per_min", 11.0),
        measure(2, "2026-12-07T08:32:00+08:00", "P-G1", "edge_core_gap_c", 6.0),
    ], sheet_id="normal", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": [ROUTE_D2]}, corpus=records)
    assert out["final_decision"] == sc.DECISION_RELEASE
    assert out["outcome"] == "resolved"
    assert out["readback_route_id"] == ROUTE_D["id"]
    assert [p["indicator"] for p in out["readback_path"]] == [
        "early_c_per_min", "edge_core_gap_c"]
    assert out["tests_used"] == 2


def test_probe_deactivation_triggers_recompute_to_alternative(records):
    doc = sheet([
        measure(1, "2026-12-07T08:31:00+08:00", "P-E1", "early_c_per_min", 11.0),
        deactivate(2, "2026-12-07T08:31:40+08:00", "P-G1"),
        measure(3, "2026-12-07T08:33:05+08:00", "P-L1", "late_c_per_min", 4.0),
    ], sheet_id="recompute", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": [ROUTE_D2]}, corpus=records)
    assert out["final_decision"] == sc.DECISION_RELEASE
    assert out["outcome"] == "resolved_via_recompute"
    assert out["readback_route_id"] == ROUTE_D2["id"]
    assert out["tests_used"] == 2
    assert out["recompute"]["remaining_attempts"] == 1
    assert out["recompute"]["cause"] == "probe_unavailable"
    assert [p["indicator"] for p in out["readback_path"]] == [
        "early_c_per_min", "late_c_per_min"]


def test_blocked_step_without_continuation_goes_full_inspection(records):
    doc = sheet([
        measure(1, "2026-12-07T08:35:00+08:00", "P-E1", "early_c_per_min", 11.0),
        deactivate(2, "2026-12-07T08:35:40+08:00", "P-G1"),
    ], sheet_id="no-cont", route_id=ROUTE_D["id"], policy={"primary": ROUTE_D, "alternatives": []})
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out["final_decision"] == sc.DECISION_INSPECT
    assert out["outcome"] == "unclear"
    assert "blocked_step_no_feasible_continuation" in out["reason_codes"]
    assert out["tests_used"] == 1  # 已测的首步仍回读计数


def test_concurrent_order_decided_by_confirmation_sequence(records):
    # 同一时间戳：停用序号 2 早于点测序号 3 → 停用在先，点测作废 → 全检
    doc_deact_first = sheet([
        measure(1, "2026-12-07T08:41:00+08:00", "P-E1", "early_c_per_min", 11.0),
        measure(3, "2026-12-07T08:42:00+08:00", "P-G1", "edge_core_gap_c", 6.0),
        deactivate(2, "2026-12-07T08:42:00+08:00", "P-G1"),
    ], sheet_id="seq-deact-first", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc_deact_first, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out["final_decision"] == sc.DECISION_INSPECT
    assert any(v["status"] == "void" and
               v["note"] == "probe_deactivated_before_measurement_confirmed"
               for v in out["voided_steps"])

    # 同时间戳但点测序号 2 早于停用序号 3 → 点测有效，正常走到干净叶快放
    doc_measure_first = sheet([
        measure(1, "2026-12-07T08:41:00+08:00", "P-E1", "early_c_per_min", 11.0),
        measure(2, "2026-12-07T08:42:00+08:00", "P-G1", "edge_core_gap_c", 6.0),
        deactivate(3, "2026-12-07T08:42:00+08:00", "P-G1"),
    ], sheet_id="seq-measure-first", route_id=ROUTE_D["id"])
    out2 = sc.resolve_sheet(doc_measure_first, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out2["final_decision"] == sc.DECISION_RELEASE
    assert out2["outcome"] == "resolved"
    assert out2["tests_used"] == 2


def test_concurrent_without_order_is_unclear_full_inspection(records):
    doc = sheet([
        measure(1, "2026-12-07T08:39:00+08:00", "P-E1", "early_c_per_min", 11.0),
        {"type": "measure", "confirmed_at": "2026-12-07T08:40:00+08:00",
         "probe_id": "P-G1", "indicator": "edge_core_gap_c", "value": 6.0},
        {"type": "deactivate", "confirmed_at": "2026-12-07T08:40:00+08:00", "probe_id": "P-G1"},
    ], sheet_id="ambiguous", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": [ROUTE_D2]}, corpus=records)
    assert out["final_decision"] == sc.DECISION_INSPECT
    assert out["outcome"] == "unclear"
    assert "concurrent_confirmation_order_unclear" in out["reason_codes"]
    assert out["ordering"]["concurrent_ambiguous"] is True


def test_measurement_after_deactivation_on_same_probe_is_void(records):
    doc = sheet([
        measure(1, "2026-12-07T08:43:00+08:00", "P-E1", "early_c_per_min", 11.0),
        deactivate(2, "2026-12-07T08:43:40+08:00", "P-G1"),
        measure(3, "2026-12-07T08:44:00+08:00", "P-G1", "edge_core_gap_c", 6.0),
    ], sheet_id="late-reading", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out["final_decision"] == sc.DECISION_INSPECT
    assert len(out["voided_steps"]) == 1
    assert out["voided_steps"][0]["status"] == "void"
    assert out["tests_used"] == 1


def test_registry_marked_inactive_probe_blocks_step(records):
    probes = dict(PROBES)
    probes["P-G1"] = {"indicator": "edge_core_gap_c", "active": False}
    doc = sheet([
        measure(1, "2026-12-07T09:00:00+08:00", "P-E1", "early_c_per_min", 11.0),
        measure(2, "2026-12-07T09:01:00+08:00", "P-G1", "edge_core_gap_c", 6.0),
    ], sheet_id="registry-down", probes=probes)
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out["final_decision"] == sc.DECISION_INSPECT
    assert any(v["note"] == "probe_marked_inactive_in_registry" for v in out["voided_steps"])


def test_retest_supported_leaf_forces_full_inspection_live(records):
    # E=11 过线，G=24 恰好等于线（含等号）→ 进入仅含 R1/R2 的复测叶
    doc = sheet([
        measure(1, "2026-12-07T08:45:00+08:00", "P-E1", "early_c_per_min", 11.0),
        measure(2, "2026-12-07T08:46:00+08:00", "P-G1", "edge_core_gap_c", 24.0),
    ], sheet_id="retest-leaf", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out["final_decision"] == sc.DECISION_INSPECT
    assert out["reason_codes"] == ["retest_only_support"]


def test_single_test_clean_leaf_releases_with_one_measurement(records):
    doc = sheet([
        measure(1, "2026-12-07T08:47:00+08:00", "P-E1", "early_c_per_min", 4.0),
    ], sheet_id="one-test", route_id=ROUTE_D["id"])
    out = sc.resolve_sheet(doc, {"primary": ROUTE_D, "alternatives": []}, corpus=records)
    assert out["final_decision"] == sc.DECISION_RELEASE
    assert out["tests_used"] == 1
    assert out["readback_leaf_id"] == "clear"


# ---------------------------------------------------------------------------
# 5. 示例场景端到端 + CLI + CSV 装载
# ---------------------------------------------------------------------------

def test_shipped_example_scenario_end_to_end(tmp_path):
    scenario = EXAMPLES / "screening_case.json"
    out_path = tmp_path / "report.json"
    rc = sc.main(["run", "--scenario", str(scenario), "--out", str(out_path)])
    assert rc == 0
    report = json.loads(out_path.read_text(encoding="utf-8"))
    agg = report["sheets"]["aggregate"]
    assert agg == {
        "sheets": 8,
        "quick_release": 4,
        "full_inspection": 4,
        "unclear": 3,
        "resolved_via_recompute": 1,
        "spot_tests_used": 12,
    }
    by_id = {r["sheet_id"]: r for r in report["sheets"]["reports"]}
    expected = {
        "S1-normal-release": (sc.DECISION_RELEASE, "resolved"),
        "S2-probe-down-recompute-via-late": (sc.DECISION_RELEASE, "resolved_via_recompute"),
        "S3-probe-down-no-continuation": (sc.DECISION_INSPECT, "unclear"),
        "S4-concurrent-ambiguous-order": (sc.DECISION_INSPECT, "unclear"),
        "S5-concurrent-measure-confirmed-first": (sc.DECISION_RELEASE, "resolved"),
        "S6-deactivation-first-late-reading-void": (sc.DECISION_INSPECT, "unclear"),
        "S7-retest-supported-leaf-full-inspection": (sc.DECISION_INSPECT, "resolved"),
        "S8-one-test-clean-leaf-release": (sc.DECISION_RELEASE, "resolved"),
    }
    for sheet_id, (decision, outcome) in expected.items():
        assert by_id[sheet_id]["final_decision"] == decision, sheet_id
        assert by_id[sheet_id]["outcome"] == outcome, sheet_id
    # 教学段：基线 12 点测/0 全检 → 选定单点测 M12：6 点测/0 全检
    teach = report["teach"]
    assert teach["gate"]["screening_opened"] is True
    assert teach["selected"]["route_id"] == "auto:single:middle_c_per_min:12"


def test_shipped_sheet_cli_with_runtime_policy(tmp_path):
    out_path = tmp_path / "sheet-report.json"
    rc = sc.main([
        "sheet",
        "--sheet", str(EXAMPLES / "sheets_batch.json"),
        "--policy", str(EXAMPLES / "runtime_policy.json"),
        "--corpus", str(EXAMPLES / "approved_furnaces.json"),
        "--out", str(out_path),
    ])
    assert rc == 0
    agg = json.loads(out_path.read_text(encoding="utf-8"))["aggregate"]
    assert agg["quick_release"] == 4 and agg["full_inspection"] == 4
    assert agg["unclear"] == 3 and agg["resolved_via_recompute"] == 1


def test_teach_cli_writes_report(tmp_path):
    data = tmp_path / "approved.json"
    data.write_text(json.dumps(CORPUS, ensure_ascii=False), encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps(BASELINE_B, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "teach.json"
    rc = sc.main(["teach", "--data", str(data), "--baseline", str(baseline),
                  "--shapes", "single,one_sided_cross,one_sided_clear",
                  "--out", str(out)])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["selected"]["route_id"] == "auto:single:middle_c_per_min:12"


def test_csv_and_batches_loading(tmp_path):
    csv_path = tmp_path / "furnaces.csv"
    csv_path.write_text(
        "id,kind,early_c_per_min,middle_c_per_min,late_c_per_min,edge_core_gap_c\n"
        "C1,original,4.0,7.0,10.0,6.0\n"
        "C2,复测,20.0,12.0,13.0,25.0\n",
        encoding="utf-8",
    )
    rows = sc.load_records(csv_path)
    assert {r["id"] for r in rows} == {"C1", "C2"}
    assert rows[0]["kind"] == sc.KIND_ORIGINAL
    assert rows[1]["kind"] == sc.KIND_RETEST

    batches = {"batches": [{"batch_id": "B9", "furnaces": [
        {"id": "b1", "values": {"early_c_per_min": 1, "middle_c_per_min": 1,
                                 "late_c_per_min": 1, "edge_core_gap_c": 1}}]}]}
    loaded = sc.iter_records(batches)
    assert loaded[0]["batch_id"] == "B9" and loaded[0]["id"] == "b1"


def test_cli_rejects_bad_scenario_with_exit_code_2(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    rc = sc.main(["run", "--scenario", str(bad)])
    assert rc == 2


def test_chinese_keyed_records_and_sheet(records):
    # 嵌套 values 用中文指标键；筛查单用中文事件键，语义应与英文契约完全一致。
    chinese_corpus = sc.iter_records([
        {"id": "C-O1", "kind": "原批炉次", "values": {
            "首段斜率": 4.0, "中段斜率": 7.0, "末段斜率": 10.0, "温差": 6.0}},
        {"id": "C-O2", "kind": "原批炉次", "values": {
            "首段斜率": 11.0, "中段斜率": 6.0, "末段斜率": 4.0, "温差": 6.0}},
        {"id": "C-R1", "kind": "复测炉", "values": {
            "首段斜率": 11.0, "中段斜率": 12.0, "末段斜率": 12.0, "温差": 24.0}},
    ])
    assert chinese_corpus[0]["values"]["early_c_per_min"] == 4.0
    assert chinese_corpus[2]["kind"] == sc.KIND_RETEST

    chinese_sheet = {
        "筛查单号": "CN-1", "炉次号": "F-CN", "走法": ROUTE_D["id"],
        "探头": {
            "P-E1": {"指标": "首段斜率", "启用": "是"},
            "P-G1": {"指标": "温差", "启用": "是"},
        },
        "事件": [
            {"类型": "点测", "序号": 1, "确认时间": "2026-12-07T09:10:00+08:00",
             "探头编号": "P-E1", "指标": "首段斜率", "实测值": 11.0},
            {"类型": "点测", "序号": 2, "确认时间": "2026-12-07T09:11:00+08:00",
             "探头编号": "P-G1", "指标": "温差", "实测值": 6.0},
        ],
    }
    out = sc.resolve_sheet(chinese_sheet, {"primary": ROUTE_D, "alternatives": []},
                           corpus=chinese_corpus)
    # E=11 过线；G=6<24 进入 cross.clear，该叶在中文语料里只有 C-O1（原批）→ 快放
    assert out["final_decision"] == sc.DECISION_RELEASE
    assert out["sheet_id"] == "CN-1" and out["furnace_id"] == "F-CN"
    assert [p["indicator"] for p in out["readback_path"]] == [
        "early_c_per_min", "edge_core_gap_c"]
