"""白班快筛规则引擎（用获批炉次教白班快筛）。

本模块只依赖 Python 标准库，把任务书里的每条规则落成可回放、可回读的
确定性计算：

1. 每炉最多点测两次；每一步只测一项——一段冷却斜率（``early/middle/late_c_per_min``）
   或边心温差（``edge_core_gap_c``）——按该项是否过线决定下一分支。
2. 分支末端（叶节点）的安全判定按获批炉次的构成回放：
   - 叶内至少有一炉**原批炉次**且没有**复测炉** → 该叶为 ``quick_release``（快放）；
   - 没有原批炉次（空叶或只有复测炉）或叶内含复测炉 → ``full_inspection``（送全检）。
3. 开筛闸门：选中的走法在原批回放中至少能快放一炉，才允许开筛；否则整批送全检。
4. 走法交换（计量班 vs 白班）：同一批原批回放得到两个计数
   ``spot_tests``（点测次数，计量班诉求）与 ``full_inspections``（全检炉数，白班诉求）。
   候选走法相对现行走法满足弱帕累托改进——一项严格省、另一项不增——才换走法；
   多次交换按候选固定顺序做首次改进搜索，直到没有可换的走法。
5. 运行期凭**筛查单**回读实测路径：点测与探头停用按确认先后（时间戳，再到确认序号）
   排序；待用探头先于点测确认停用，则该步失效，沿已测分支用剩余次数在候选走法库中
   重算；无法唯一确定安全结论时一律送全检。

数据交换格式见 ``backend/SCREENING.md`` 与 ``backend/examples/screening_case.json``。
命令行入口：``python3 backend/src/domain/screening.py --help``。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# 常量与别名
# ---------------------------------------------------------------------------

RULE_VERSION = "bingwu-day-shift-screen-1"
MAX_POINT_TESTS = 2

DECISION_RELEASE = "quick_release"
DECISION_INSPECT = "full_inspection"

KIND_ORIGINAL = "original"
KIND_RETEST = "retest"

#: 契约 ``Observation`` 的四个可测项；前三项是斜率，最后一项是温差。
INDICATORS: tuple[str, ...] = (
    "early_c_per_min",
    "middle_c_per_min",
    "late_c_per_min",
    "edge_core_gap_c",
)
SLOPE_INDICATORS: tuple[str, ...] = INDICATORS[:3]
GAP_INDICATOR = "edge_core_gap_c"

#: 与 backend/src/domain/contract.py 的取值范围保持一致，用于严格校验。
INDICATOR_RANGES: dict[str, tuple[float, float]] = {
    "early_c_per_min": (0.0, 38.0),
    "middle_c_per_min": (0.0, 38.0),
    "late_c_per_min": (0.0, 38.0),
    "edge_core_gap_c": (0.0, 80.0),
}

_INDICATOR_ALIASES: dict[str, str] = {
    "early_c_per_min": "early_c_per_min",
    "early": "early_c_per_min",
    "early_slope": "early_c_per_min",
    "first_slope": "early_c_per_min",
    "slope_early": "early_c_per_min",
    "首段斜率": "early_c_per_min",
    "前段斜率": "early_c_per_min",
    "早期斜率": "early_c_per_min",
    "第一段斜率": "early_c_per_min",
    "middle_c_per_min": "middle_c_per_min",
    "middle": "middle_c_per_min",
    "middle_slope": "middle_c_per_min",
    "mid_slope": "middle_c_per_min",
    "中段斜率": "middle_c_per_min",
    "中间段斜率": "middle_c_per_min",
    "late_c_per_min": "late_c_per_min",
    "late": "late_c_per_min",
    "late_slope": "late_c_per_min",
    "last_slope": "late_c_per_min",
    "末段斜率": "late_c_per_min",
    "后段斜率": "late_c_per_min",
    "最后段斜率": "late_c_per_min",
    "edge_core_gap_c": "edge_core_gap_c",
    "edge_core_gap": "edge_core_gap_c",
    "core_edge_gap": "edge_core_gap_c",
    "edge_gap": "edge_core_gap_c",
    "core_gap": "edge_core_gap_c",
    "gap": "edge_core_gap_c",
    "delta_t": "edge_core_gap_c",
    "dt": "edge_core_gap_c",
    "temperature_gap": "edge_core_gap_c",
    "temp_gap": "edge_core_gap_c",
    "温差": "edge_core_gap_c",
    "边心温差": "edge_core_gap_c",
    "边心温度差": "edge_core_gap_c",
    "核心温差": "edge_core_gap_c",
    # 任务书只说“一项斜率”，未指定段别；本线交接重点是首段跳变（见 README），
    # 因此泛称“斜率/slope”落到首段斜率。
    "slope": "early_c_per_min",
    "斜率": "early_c_per_min",
    "冷却斜率": "early_c_per_min",
}

_ORIGINAL_ALIASES = {
    "original", "orig", "origin", "primary", "first", "raw", "base",
    "原批", "原批炉", "原批炉次", "原批次", "首批", "原装",
}
_RETEST_ALIASES = {
    "retest", "re-test", "retested", "repeat", "repeated", "recheck",
    "re-check", "again", "复测", "复测炉", "复测炉次", "复测批次", "复检",
}

_RELEASE_ALIASES = {
    DECISION_RELEASE, "release", "released", "pass", "passed", "ok",
    "quick", "quick_release", "fast_release", "快放", "快放行", "快速放行",
    "直接放行", "放行",
}
_INSPECT_ALIASES = {
    DECISION_INSPECT, "inspect", "full_inspection", "full", "fullcheck",
    "full_check", "all_inspect", "review", "reject", "hold",
    "全检", "全检验", "送全检", "全面检查", "全检查",
}

_CROSS_OP_ALIASES = {
    "ge": "ge", ">=": "ge", "gte": "ge", "over": "ge", "cross": "ge",
    "过线": "ge", "不低于": "ge", "大于等于": "ge",
    "gt": "gt", ">": "gt", "greater": "gt", "strict_gt": "gt", "高于": "gt",
    "le": "le", "<=": "le", "lte": "le", "below": "le", "不高于": "le",
    "lt": "lt", "<": "lt", "less": "lt", "低于": "lt",
}


class ScreeningError(ValueError):
    """筛查输入或筛查单无法被唯一解释。"""


# ---------------------------------------------------------------------------
# 基础归一化
# ---------------------------------------------------------------------------

def canonical_indicator(name: Any) -> str:
    """把各种指标写法归一到契约字段；未知指标直接报错（不静默猜测）。"""
    if name is None:
        raise ScreeningError("缺少点测指标 indicator。")
    key = str(name).strip().lower().replace(" ", "").replace("-", "_")
    canonical = _INDICATOR_ALIASES.get(key)
    if canonical is None:
        # 中文别名不走 lower/替换后的同样路径，再用原文试一次。
        canonical = _INDICATOR_ALIASES.get(str(name).strip())
    if canonical is None:
        raise ScreeningError(
            f"未知点测指标 {name!r}；可选：{', '.join(INDICATORS)}（或“斜率/温差”）。"
        )
    return canonical


def canonical_decision(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip().lower().replace(" ", "_")
    if key in _RELEASE_ALIASES or str(value).strip() in _RELEASE_ALIASES:
        return DECISION_RELEASE
    if key in _INSPECT_ALIASES or str(value).strip() in _INSPECT_ALIASES:
        return DECISION_INSPECT
    raise ScreeningError(f"未知结论 {value!r}；应为 quick_release 或 full_inspection。")


def normalize_kind(record: dict[str, Any]) -> str:
    """识别炉次是原批炉次还是复测炉；缺省按原批炉次处理。"""
    for key in ("kind", "furnace_kind", "type", "category", "origin_type", "source"):
        raw = record.get(key)
        if raw is None:
            continue
        token = str(raw).strip().lower()
        if token in _RETEST_ALIASES or str(raw).strip() in _RETEST_ALIASES:
            return KIND_RETEST
        if token in _ORIGINAL_ALIASES or str(raw).strip() in _ORIGINAL_ALIASES:
            return KIND_ORIGINAL
    for key in ("is_retest", "retest", "retested", "is_repeat", "repeat"):
        flag = record.get(key)
        if isinstance(flag, bool):
            return KIND_RETEST if flag else KIND_ORIGINAL
        if isinstance(flag, (int, float)) and not isinstance(flag, bool):
            return KIND_RETEST if flag else KIND_ORIGINAL
        if isinstance(flag, str) and flag.strip().lower() in {"true", "1", "yes", "y", "是", "复测"}:
            return KIND_RETEST
    return KIND_ORIGINAL


def _finite_number(value: Any, what: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ScreeningError(f"{what} 不是数值：{value!r}。") from exc
    if not math.isfinite(number):
        raise ScreeningError(f"{what} 必须是有限数值，得到 {value!r}。")
    return number


def _with_canonical_indicator_keys(source: dict[str, Any]) -> dict[str, Any]:
    """把指标的中文/别名键统一成契约字段名（显式规范键优先）。"""
    normalized = dict(source)
    for alias, canonical in _INDICATOR_ALIASES.items():
        if alias in source and canonical not in normalized:
            normalized[canonical] = source[alias]
    return normalized


def record_values(record: dict[str, Any], *, strict_ranges: bool = True) -> dict[str, float]:
    """取一炉的四项实测值；支持 ``values`` 嵌套或字段平铺，键名可用中文/别名。"""
    nested = record.get("values")
    source = _with_canonical_indicator_keys(nested if isinstance(nested, dict) else record)
    values: dict[str, float] = {}
    for indicator in INDICATORS:
        if indicator not in source:
            continue
        number = _finite_number(source[indicator], f"指标 {indicator}")
        if strict_ranges:
            low, high = INDICATOR_RANGES[indicator]
            if not (low <= number <= high):
                raise ScreeningError(
                    f"指标 {indicator}={number} 超出契约范围 [{low}, {high}]。"
                )
        values[indicator] = number
    if not values:
        raise ScreeningError(
            f"炉次 {record.get('id', record.get('furnace_id', '?'))} 没有任何可用的斜率/温差值。"
        )
    return values


def normalize_record(record: dict[str, Any], *, strict_ranges: bool = True) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ScreeningError(f"炉次记录必须是对象，得到 {type(record).__name__}。")
    furnace_id = record.get("id") or record.get("furnace_id") or record.get("furnace")
    if furnace_id is None or str(furnace_id).strip() == "":
        raise ScreeningError("每条炉次记录都需要 id（或 furnace_id）。")
    return {
        "id": str(furnace_id),
        "batch_id": str(record.get("batch_id", record.get("batch", "")) or ""),
        "kind": normalize_kind(record),
        "values": record_values(record, strict_ranges=strict_ranges),
        "raw": record,
    }


def iter_records(payload: Any, *, strict_ranges: bool = True) -> list[dict[str, Any]]:
    """从多种装载形态里取出炉次列表。

    支持：裸列表；``{"records": [...]}``；``{"furnaces": [...]}``；
    ``{"batches": [{"batch_id": ..., "furnaces": [...]}]}``；以及 CSV 读入的行列表。
    """
    if payload is None:
        return []
    if isinstance(payload, dict) and "records" in payload and isinstance(payload["records"], list):
        items = payload["records"]
    elif isinstance(payload, dict) and isinstance(payload.get("furnaces"), list):
        items = payload["furnaces"]
    elif isinstance(payload, dict) and isinstance(payload.get("batches"), list):
        items: list[Any] = []
        for batch in payload["batches"]:
            batch_id = batch.get("batch_id") or batch.get("id")
            for furnace in batch.get("furnaces", batch.get("records", [])):
                if isinstance(furnace, dict):
                    furnace.setdefault("batch_id", batch_id)
                items.append(furnace)
    elif isinstance(payload, list):
        items = payload
    else:
        raise ScreeningError("无法识别的炉次数据形态：应为列表或含 records/batches 的对象。")
    return [normalize_record(item, strict_ranges=strict_ranges) for item in items]


def load_records(path: str | Path, *, strict_ranges: bool = True) -> list[dict[str, Any]]:
    """从 JSON 或 CSV 文件装载获批炉次。"""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".csv":
        rows = list(csv.DictReader(text.splitlines()))
        return iter_records(rows, strict_ranges=strict_ranges)
    return iter_records(json.loads(text), strict_ranges=strict_ranges)


# ---------------------------------------------------------------------------
# 走法（决策树）归一化、校验与回放
# ---------------------------------------------------------------------------

def normalize_cross_op(op: Any) -> str:
    if op is None:
        return "ge"
    key = str(op).strip().lower().replace(" ", "")
    mapped = _CROSS_OP_ALIASES.get(key) or _CROSS_OP_ALIASES.get(str(op).strip())
    if mapped is None:
        raise ScreeningError(f"未知过线判定算子 {op!r}；支持 ge/gt/le/lt。")
    return mapped


def is_crossed(value: float, test: dict[str, Any]) -> bool:
    """该项是否过线。默认 ``ge``：达到或超过线即过线（含等号，临界算过线）。"""
    line = float(test["line"])
    op = test.get("cross", "ge")
    if op == "ge":
        return value >= line
    if op == "gt":
        return value > line
    if op == "le":
        return value <= line
    if op == "lt":
        return value < line
    raise ScreeningError(f"未知过线算子 {op!r}。")


def _normalize_test(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScreeningError(f"点测步骤必须是对象，得到 {type(raw).__name__}。")
    indicator = canonical_indicator(raw.get("indicator") or raw.get("metric") or raw.get("field"))
    if "line" not in raw and "threshold" not in raw and "limit" not in raw:
        raise ScreeningError(f"指标 {indicator} 的点测缺少 line（过线阈值）。")
    line = _finite_number(
        raw.get("line", raw.get("threshold", raw.get("limit"))),
        f"指标 {indicator} 的阈值 line",
    )
    probe = raw.get("probe") or raw.get("probe_id")
    return {
        "indicator": indicator,
        "line": line,
        "cross": normalize_cross_op(raw.get("cross", raw.get("operator", "ge"))),
        "probe": str(probe) if probe is not None else None,
    }


def _normalize_node(raw: Any) -> dict[str, Any]:
    """把多种树写法归一为 ``{"kind": "leaf"|"test", ...}``。"""
    if raw is None:
        return {"kind": "leaf", "id": None, "decision": None}
    if isinstance(raw, str):
        decision = canonical_decision(raw)
        return {"kind": "leaf", "id": raw if decision is None else None, "decision": decision}
    if not isinstance(raw, dict):
        raise ScreeningError(f"树节点必须是对象，得到 {type(raw).__name__}。")

    has_test = "test" in raw or ("indicator" in raw and ("line" in raw or "threshold" in raw))
    if not has_test:
        leaf_id = raw.get("leaf") if isinstance(raw.get("leaf"), str) else raw.get("id") or raw.get("leaf_id")
        decision = canonical_decision(raw.get("decision") or raw.get("action"))
        return {"kind": "leaf", "id": str(leaf_id) if leaf_id is not None else None, "decision": decision}

    test_raw = raw["test"] if "test" in raw and isinstance(raw["test"], dict) else raw
    test = _normalize_test(test_raw)
    cross_raw = raw.get("cross", raw.get("on_cross", raw.get("yes", raw.get("true", raw.get("over")))))
    clear_raw = raw.get("clear", raw.get("on_clear", raw.get("no", raw.get("false", raw.get("under")))))
    if cross_raw is None or clear_raw is None:
        raise ScreeningError(
            f"指标 {test['indicator']}@{test['line']} 的分支必须同时给出 cross（过线）与 clear（未过线）子节点。"
        )
    return {
        "kind": "test",
        "test": test,
        "cross": _normalize_node(cross_raw),
        "clear": _normalize_node(clear_raw),
    }


def normalize_route(raw: dict[str, Any]) -> dict[str, Any]:
    """归一一条走法：``{"id": ..., "root": <node>}``。"""
    if not isinstance(raw, dict):
        raise ScreeningError("走法必须是 JSON 对象。")
    root_raw = raw["root"] if "root" in raw else raw
    root = _normalize_node(root_raw)
    route_id = raw.get("id") or raw.get("route_id") or raw.get("name")
    route = {"id": str(route_id) if route_id is not None else None, "root": root}
    validate_route(route)
    return route


def iter_test_nodes(node: dict[str, Any], node_path: str = "root") -> Iterable[tuple[str, dict[str, Any]]]:
    if node["kind"] == "test":
        yield node_path, node
        yield from iter_test_nodes(node["cross"], f"{node_path}.cross")
        yield from iter_test_nodes(node["clear"], f"{node_path}.clear")


def iter_leaves(node: dict[str, Any], leaf_prefix: str = "") -> Iterable[tuple[str, dict[str, Any]]]:
    if node["kind"] == "leaf":
        yield leaf_prefix or "root", node
        return
    yield from iter_leaves(node["cross"], f"{leaf_prefix}.cross" if leaf_prefix else "cross")
    yield from iter_leaves(node["clear"], f"{leaf_prefix}.clear" if leaf_prefix else "clear")


def route_test_depth(node: dict[str, Any]) -> int:
    if node["kind"] == "leaf":
        return 0
    return 1 + max(route_test_depth(node["cross"]), route_test_depth(node["clear"]))


def validate_route(route: dict[str, Any], *, max_tests: int = MAX_POINT_TESTS) -> None:
    depth = route_test_depth(route["root"])
    if depth > max_tests:
        raise ScreeningError(f"走法 {route.get('id')} 深度为 {depth} 次点测，超过每炉最多 {max_tests} 次。")
    for node_path, node in iter_test_nodes(route["root"]):
        test = node["test"]
        low, high = INDICATOR_RANGES[test["indicator"]]
        if not (low <= test["line"] <= high):
            raise ScreeningError(
                f"走法 {route.get('id')} 在 {node_path} 的阈值 "
                f"{test['indicator']}={test['line']} 超出范围 [{low}, {high}]。"
            )


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def stable_route_id(route: dict[str, Any]) -> str:
    return "route-" + sha1(canonical_json(route["root"]).encode("utf-8")).hexdigest()[:10]


def public_step(step: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in step.items() if not k.startswith("_")}


def walk_tree(
    root: dict[str, Any], values: dict[str, float]
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """按走法对一炉的完整归档值回放，返回（实测步骤、叶路径、叶节点）。"""
    steps: list[dict[str, Any]] = []

    def descend(node: dict[str, Any], node_path: str, leaf_prefix: str):
        if node["kind"] == "leaf":
            return leaf_prefix or "root", node
        test = node["test"]
        if test["indicator"] not in values:
            raise ScreeningError(
                f"回放缺少指标 {test['indicator']} 的实测值（炉次仅提供 {sorted(values)}）。"
            )
        value = values[test["indicator"]]
        crossed = is_crossed(value, test)
        branch = "cross" if crossed else "clear"
        steps.append({
            "node_path": node_path,
            "indicator": test["indicator"],
            "line": test["line"],
            "cross_op": test["cross"],
            "probe": test.get("probe"),
            "value": value,
            "crossed": crossed,
            "branch": branch,
        })
        child = node[branch]
        return descend(
            child,
            f"{node_path}.{branch}",
            f"{leaf_prefix}.{branch}" if leaf_prefix else branch,
        )

    leaf_id, leaf_node = descend(root, "root", "")
    return steps, leaf_id, leaf_node


# ---------------------------------------------------------------------------
# 编译走法：用获批炉次的叶构成给每个末端定结论，并按原批回放计数
# ---------------------------------------------------------------------------

def compile_route(
    route_raw: dict[str, Any],
    records: list[dict[str, Any]],
    replay: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把一条走法放到获批炉次上编译：叶安全判定 + 原批回放指标。

    ``records`` 是全部获批炉次（含复测炉），用于统计每个叶的构成；
    ``replay`` 是“按原批回放”的炉次，缺省取 ``records`` 中 kind=original 的炉次。
    """
    route = normalize_route(route_raw)
    route_id = route["id"] or stable_route_id(route)

    buckets: dict[str, list[dict[str, Any]]] = {
        leaf_id: [] for leaf_id, _ in iter_leaves(route["root"])
    }
    for rec in records:
        _, leaf_id, _ = walk_tree(route["root"], rec["values"])
        buckets.setdefault(leaf_id, []).append(rec)

    leaves: dict[str, dict[str, Any]] = {}
    leaf_decisions: dict[str, str] = {}
    for leaf_id, members in buckets.items():
        original_ids = [r["id"] for r in members if r["kind"] == KIND_ORIGINAL]
        retest_ids = [r["id"] for r in members if r["kind"] == KIND_RETEST]
        has_original = bool(original_ids)
        has_retest = bool(retest_ids)
        if has_original and not has_retest:
            decision, reason = DECISION_RELEASE, "clean_original_support"
        elif has_original and has_retest:
            decision, reason = DECISION_INSPECT, "contains_retest_furnace"
        elif has_retest:
            decision, reason = DECISION_INSPECT, "retest_only_support"
        else:
            decision, reason = DECISION_INSPECT, "empty_leaf_without_original"
        leaves[leaf_id] = {
            "decision": decision,
            "reason": reason,
            "n_original": len(original_ids),
            "n_retest": len(retest_ids),
            "original_ids": original_ids,
            "retest_ids": retest_ids,
        }
        leaf_decisions[leaf_id] = decision

    if replay is None:
        replay_records = [r for r in records if r["kind"] == KIND_ORIGINAL]
    else:
        replay_records = list(replay)

    rows: list[dict[str, Any]] = []
    spot_tests = 0
    full_inspections = 0
    quick_releases = 0
    for rec in replay_records:
        steps, leaf_id, _ = walk_tree(route["root"], rec["values"])
        decision = leaf_decisions[leaf_id]
        used = len(steps)
        spot_tests += used
        if decision == DECISION_RELEASE:
            quick_releases += 1
        else:
            full_inspections += 1
        rows.append({
            "furnace_id": rec["id"],
            "batch_id": rec.get("batch_id", ""),
            "kind": rec["kind"],
            "tests_used": used,
            "leaf_id": leaf_id,
            "decision": decision,
            "reason": leaves[leaf_id]["reason"],
            "path": [public_step(s) for s in steps],
        })

    n = len(replay_records)
    metrics = {
        "replay_furnaces": n,
        "spot_tests": spot_tests,
        "full_inspections": full_inspections,
        "quick_releases": quick_releases,
        "spot_tests_per_furnace": round(spot_tests / n, 6) if n else 0.0,
        "full_inspection_rate": round(full_inspections / n, 6) if n else 0.0,
    }
    return {
        "route_id": route_id,
        "route": {"id": route["id"], "root": route["root"]},
        "route_hash": stable_route_id(route),
        "leaf_decisions": leaf_decisions,
        "leaves": leaves,
        "replay_rows": rows,
        "metrics": metrics,
        "opens_screening": quick_releases >= 1,
    }


def compile_structural_policy(route_raw: dict[str, Any]) -> dict[str, Any]:
    """没有获批样本时，按树叶子自带的 decision 构造运行期策略；缺省全检。"""
    route = normalize_route(route_raw)
    route_id = route["id"] or stable_route_id(route)
    leaf_decisions: dict[str, str] = {}
    leaves: dict[str, Any] = {}
    for leaf_id, node in iter_leaves(route["root"]):
        decision = node.get("decision") or DECISION_INSPECT
        leaf_decisions[leaf_id] = decision
        leaves[leaf_id] = {
            "decision": decision,
            "reason": "declared_leaf_decision" if node.get("decision") else "undeclared_leaf_defaults_full_inspection",
            "n_original": 0,
            "n_retest": 0,
            "original_ids": [],
            "retest_ids": [],
        }
    return {
        "route_id": route_id,
        "route": {"id": route["id"], "root": route["root"]},
        "route_hash": stable_route_id(route),
        "leaf_decisions": leaf_decisions,
        "leaves": leaves,
        "replay_rows": [],
        "metrics": None,
        "opens_screening": False,
    }


# ---------------------------------------------------------------------------
# 候选走法生成（“用获批炉次教”）
# ---------------------------------------------------------------------------

def candidate_lines(
    records: list[dict[str, Any]], indicator: str, line_limit: int | None = 16
) -> list[float]:
    """该指标在获批炉次上出现过的取值作为过线候选线（ge 语义下等价于全部数据切分）。

    取值过多时按有序等距分位抽稀，保证教学搜索有界且确定。
    """
    values = sorted({
        float(r["values"][indicator])
        for r in records
        if indicator in r.get("values", {})
    })
    if not values:
        return []
    if line_limit and len(values) > line_limit:
        if line_limit < 2:
            return [values[len(values) // 2]]
        indexes = sorted({round(i * (len(values) - 1) / (line_limit - 1)) for i in range(line_limit)})
        values = [values[i] for i in indexes]
    return values


def _line_token(line: float) -> str:
    return f"{line:g}"


def _leaf_marker(name: str) -> dict[str, str]:
    return {"leaf": name}


def enumerate_routes(
    records: list[dict[str, Any]],
    indicators: tuple[str, ...] = INDICATORS,
    line_limit: int = 16,
    shapes: tuple[str, ...] = ("single", "one_sided_cross", "one_sided_clear", "full"),
) -> list[dict[str, Any]]:
    """枚举深度不超过 2 的全部候选走法（确定性顺序）。

    形状：
    - ``single``：根节点一次点测，两侧都是末端（每炉 1 次点测）；
    - ``one_sided_cross``：根的“过线”支再测一项，“未过线”支直接末端；
    - ``one_sided_clear``：对称；
    - ``full``：根的两支各有一次第二点测（每炉最多 2 次）。
    """
    lines_by_indicator = {ind: candidate_lines(records, ind, line_limit) for ind in indicators}
    routes: list[dict[str, Any]] = []

    def add(route_id: str, root: dict[str, Any]) -> None:
        routes.append({"id": route_id, "root": root})

    for i0 in indicators:
        for l0 in lines_by_indicator[i0]:
            t0 = {"indicator": i0, "line": l0, "cross": "ge"}
            if "single" in shapes:
                add(
                    f"auto:single:{i0}:{_line_token(l0)}",
                    {"test": t0, "cross": _leaf_marker("cross-leaf"), "clear": _leaf_marker("clear-leaf")},
                )
            if "one_sided_cross" in shapes:
                for i1 in indicators:
                    for l1 in lines_by_indicator[i1]:
                        t1 = {"indicator": i1, "line": l1, "cross": "ge"}
                        add(
                            f"auto:one-sided-cross:{i0}:{_line_token(l0)}:"
                            f"then-cross:{i1}:{_line_token(l1)}",
                            {
                                "test": t0,
                                "cross": {
                                    "test": t1,
                                    "cross": _leaf_marker("cross-cross-leaf"),
                                    "clear": _leaf_marker("cross-clear-leaf"),
                                },
                                "clear": _leaf_marker("root-clear-leaf"),
                            },
                        )
            if "one_sided_clear" in shapes:
                for i1 in indicators:
                    for l1 in lines_by_indicator[i1]:
                        t1 = {"indicator": i1, "line": l1, "cross": "ge"}
                        add(
                            f"auto:one-sided-clear:{i0}:{_line_token(l0)}:"
                            f"then-clear:{i1}:{_line_token(l1)}",
                            {
                                "test": t0,
                                "cross": _leaf_marker("root-cross-leaf"),
                                "clear": {
                                    "test": t1,
                                    "cross": _leaf_marker("clear-cross-leaf"),
                                    "clear": _leaf_marker("clear-clear-leaf"),
                                },
                            },
                        )
            if "full" in shapes:
                for i1c in indicators:
                    for l1c in lines_by_indicator[i1c]:
                        tc = {"indicator": i1c, "line": l1c, "cross": "ge"}
                        for i1x in indicators:
                            for l1x in lines_by_indicator[i1x]:
                                tx = {"indicator": i1x, "line": l1x, "cross": "ge"}
                                add(
                                    f"auto:full:{i0}:{_line_token(l0)}:"
                                    f"cross-{i1c}:{_line_token(l1c)}:"
                                    f"clear-{i1x}:{_line_token(l1x)}",
                                    {
                                        "test": t0,
                                        "cross": {
                                            "test": tc,
                                            "cross": _leaf_marker("cross-cross-leaf"),
                                            "clear": _leaf_marker("cross-clear-leaf"),
                                        },
                                        "clear": {
                                            "test": tx,
                                            "cross": _leaf_marker("clear-cross-leaf"),
                                            "clear": _leaf_marker("clear-clear-leaf"),
                                        },
                                    },
                                )
    return routes


def default_baseline_route(records: list[dict[str, Any]], indicator: str = "early_c_per_min") -> dict[str, Any]:
    """没有显式现行走法时的保守基线：首段斜率取中位数为线的单点测走法。"""
    values = [r["values"][indicator] for r in records if indicator in r.get("values", {})]
    if not values:
        raise ScreeningError("无法构造默认基线：获批炉次中没有首段斜率数据。")
    line = statistics.median(values)
    return {
        "id": f"baseline:default:{indicator}:median:{_line_token(line)}",
        "root": {
            "test": {"indicator": indicator, "line": line, "cross": "ge"},
            "cross": {"leaf": "cross-leaf"},
            "clear": {"leaf": "clear-leaf"},
        },
    }


# ---------------------------------------------------------------------------
# 走法交换规则（两项计数的弱帕累托改进）
# ---------------------------------------------------------------------------

def swap_accepted(
    base_spot: int,
    base_full: int,
    cand_spot: int,
    cand_full: int,
) -> tuple[bool, int, int]:
    """是否允许把现行走法换成候选走法。

    返回 ``(是否换, 节省点测数, 节省全检炉数)``。规则原文：“一项能省且另一项不增
    就换走法”——即至少一项严格下降，另一项不得上升。
    """
    saved_spot = base_spot - cand_spot
    saved_full = base_full - cand_full
    accepted = (saved_spot > 0 and saved_full >= 0) or (saved_full > 0 and saved_spot >= 0)
    return accepted, saved_spot, saved_full


def metrics_brief(compiled: dict[str, Any]) -> dict[str, Any]:
    m = compiled.get("metrics") or {}
    return {
        "route_id": compiled["route_id"],
        "spot_tests": m.get("spot_tests", 0),
        "full_inspections": m.get("full_inspections", 0),
        "quick_releases": m.get("quick_releases", 0),
        "replay_furnaces": m.get("replay_furnaces", 0),
        "opens_screening": compiled.get("opens_screening", False),
    }


def _dedupe_compiled(evals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for ev in evals:
        key = ev["route_hash"]
        if key not in seen:
            seen[key] = ev
            order.append(key)
    return [seen[k] for k in order]


def pareto_frontier(evals: list[dict[str, Any]]) -> list[str]:
    """在可开筛走法中，按 (点测数, 全检数) 求非支配前沿（确定性顺序）。"""
    opening = [e for e in evals if e.get("opens_screening")]
    frontier: list[str] = []
    for i, ev in enumerate(opening):
        ms = ev["metrics"]
        dominated = False
        for j, other in enumerate(opening):
            if i == j:
                continue
            mo = other["metrics"]
            if (
                mo["spot_tests"] <= ms["spot_tests"]
                and mo["full_inspections"] <= ms["full_inspections"]
                and (mo["spot_tests"] < ms["spot_tests"] or mo["full_inspections"] < ms["full_inspections"])
            ):
                dominated = True
                break
        if not dominated:
            frontier.append(ev["route_id"])
    return frontier


def teach_screening(
    records: list[dict[str, Any]],
    baseline: dict[str, Any] | None = None,
    *,
    replay: list[dict[str, Any]] | None = None,
    indicators: tuple[str, ...] = INDICATORS,
    line_limit: int = 16,
    shapes: tuple[str, ...] = ("single", "one_sided_cross", "one_sided_clear"),
    extra_routes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """用获批炉次教白班快筛：枚举/接收候选走法 → 原批回放 → 交换搜索 → 开筛闸门。

    ``records`` 为归一化或原始炉次均可（内部统一归一）。``baseline`` 可传原始走法、
    已编译走法（含 ``leaf_decisions``）或 ``None``（用首段斜率中位数单点测基线）。
    """
    normalized = [r if "values" in r and isinstance(r.get("values"), dict) and "kind" in r else normalize_record(r) for r in records]
    replay_norm = [normalize_record(r) for r in replay] if replay is not None else None

    candidate_raw = enumerate_routes(normalized, indicators=indicators, line_limit=line_limit, shapes=shapes)
    if extra_routes:
        for route in extra_routes:
            candidate_raw.append(route if "root" in route or "test" in route else {"root": route})

    evals = _dedupe_compiled([
        compile_route(route, normalized, replay_norm) for route in candidate_raw
    ])

    # 现行走法
    if baseline is None:
        baseline_eval = compile_route(default_baseline_route(normalized), normalized, replay_norm)
    elif isinstance(baseline, dict) and "leaf_decisions" in baseline and "metrics" in baseline:
        baseline_eval = baseline  # 已是编译结果
    else:
        baseline_eval = compile_route(baseline, normalized, replay_norm)

    base_m = baseline_eval["metrics"] or {"spot_tests": 0, "full_inspections": 0, "quick_releases": 0}

    swap_table: list[dict[str, Any]] = []
    for ev in evals:
        m = ev["metrics"]
        accepted, saved_spot, saved_full = swap_accepted(
            base_m["spot_tests"], base_m["full_inspections"], m["spot_tests"], m["full_inspections"]
        )
        swap_table.append({
            "route_id": ev["route_id"],
            "route_hash": ev["route_hash"],
            **metrics_brief(ev),
            "saved_spot_tests": saved_spot,
            "saved_full_inspections": saved_full,
            "swap_accepted_vs_baseline": bool(accepted and ev["opens_screening"]),
        })

    # 确定性首次改进交换搜索：每轮按候选生成顺序找第一个满足交换规则且能开筛的走法。
    current = baseline_eval
    swap_trail: list[dict[str, Any]] = [{
        "step": 0,
        "route_id": current["route_id"],
        **metrics_brief(current),
        "note": "现行走法（回放起点）",
    }]
    while True:
        moved: dict[str, Any] | None = None
        for ev in evals:
            if ev["route_hash"] == current["route_hash"]:
                continue
            if not ev["opens_screening"]:
                continue  # 开筛硬闸门：不能快放一炉的走法不得采用
            m = ev["metrics"]
            cm = current["metrics"]
            accepted, saved_spot, saved_full = swap_accepted(
                cm["spot_tests"], cm["full_inspections"], m["spot_tests"], m["full_inspections"]
            )
            if accepted:
                moved = ev
                swap_trail.append({
                    "step": len(swap_trail),
                    "from_route_id": current["route_id"],
                    "route_id": ev["route_id"],
                    "saved_spot_tests": saved_spot,
                    "saved_full_inspections": saved_full,
                    **metrics_brief(ev),
                    "note": "一项能省且另一项不增，换走法",
                })
                break
        if moved is None:
            break
        current = moved

    screening_opened = bool(current.get("opens_screening"))
    selected = current if screening_opened else None

    original_count = sum(1 for r in normalized if r["kind"] == KIND_ORIGINAL)
    retest_count = sum(1 for r in normalized if r["kind"] == KIND_RETEST)
    replay_count = len(replay_norm) if replay_norm is not None else original_count

    return {
        "rule_version": RULE_VERSION,
        "max_point_tests": MAX_POINT_TESTS,
        "selection_rule": "weak_pareto_swap_one_side_saved_other_not_increased",
        "gate": {
            "rule": "原批至少能快放一炉才开筛",
            "min_quick_releases": 1,
            "baseline_quick_releases": base_m.get("quick_releases", 0),
            "selected_quick_releases": (current["metrics"] or {}).get("quick_releases", 0) if screening_opened else 0,
            "screening_opened": screening_opened,
            "fallback_action": DECISION_INSPECT if not screening_opened else None,
        },
        "corpus": {
            "total_furnaces": len(normalized),
            "original_furnaces": original_count,
            "retest_furnaces": retest_count,
            "replay_furnaces": replay_count,
        },
        "baseline": baseline_eval,
        "swap_trail": swap_trail,
        "swap_table": swap_table,
        "pareto_frontier_route_ids": pareto_frontier(evals),
        "selected": selected,
        "candidates": [metrics_brief(ev) for ev in evals],
        "candidate_count": len(evals),
        "teaching_config": {
            "indicators": list(indicators),
            "line_limit": line_limit,
            "shapes": list(shapes),
        },
    }


def runtime_policy_from_teach_report(
    report: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    """从教学报告 + 获批炉次重建运行期策略库。

    报告里的 ``candidates`` 只保留计数摘要（避免报告过大），重算需要完整走法树，
    因此按报告记录的教学配置重新枚举并编译；``selected`` 若是自定义/基线走法
    （不在自动枚举库中）则直接沿用报告里的完整编译结果。
    """
    selected = report.get("selected") or report.get("baseline")
    cfg = report.get("teaching_config") or {}
    raw_routes = enumerate_routes(
        records,
        indicators=tuple(cfg.get("indicators", INDICATORS)),
        line_limit=int(cfg.get("line_limit", 16)),
        shapes=tuple(cfg.get("shapes", ("single", "one_sided_cross", "one_sided_clear"))),
    )
    compiled = _dedupe_compiled([compile_route(route, records) for route in raw_routes])
    by_hash = {c["route_hash"]: c for c in compiled}
    if selected is not None and selected.get("route_hash") in by_hash:
        primary = by_hash[selected["route_hash"]]
    elif selected is not None and "leaf_decisions" in selected:
        primary = selected
    else:
        primary = compiled[0] if compiled else compile_structural_policy({"root": {"leaf": "root"}})
    alternatives = [c for c in compiled if c["route_hash"] != primary["route_hash"]]
    return {"primary": primary, "alternatives": alternatives}


def closed_gate_sheet_report(sheet: dict[str, Any]) -> dict[str, Any]:
    """开筛闸门未通过时的逐单结论：不开筛，全部送全检。"""
    return {
        "rule_version": RULE_VERSION,
        "sheet_id": str(sheet.get("sheet_id") or sheet.get("id") or ""),
        "furnace_id": str(sheet.get("furnace_id") or sheet.get("furnace") or sheet.get("id") or ""),
        "batch_id": str(sheet.get("batch_id") or sheet.get("batch") or ""),
        "budget": MAX_POINT_TESTS,
        "final_decision": DECISION_INSPECT,
        "outcome": "gate_closed",
        "reason_codes": ["screening_gate_closed_no_original_quick_release_all_full_inspection"],
        "readback_path": [],
        "readback_route_id": None,
        "readback_leaf_id": None,
        "tests_used": 0,
        "events_order": [],
        "valid_measures": [],
        "voided_steps": [],
        "ordering": {"concurrent_ambiguous": False},
        "recompute": None,
        "leaf_support": None,
    }


# ---------------------------------------------------------------------------
# 筛查单：事件时间线、并发排序与探头停用重算
# ---------------------------------------------------------------------------

@dataclass
class SheetEvent:
    kind: str
    index: int
    seq: int | None
    at: datetime | None
    confirmed_at: str | None
    probe_id: str | None
    indicator: str | None
    value: float | None
    raw: dict[str, Any]

    def order_key(self) -> tuple[Any, ...]:
        # 有时间按确认时间；时间相同或缺失时按确认序号；最后按单据内出现顺序兜底。
        epoch = self.at.timestamp() if self.at is not None else 10**30
        return (epoch, self.seq if self.seq is not None else 10**9, self.index)


def _parse_event_time(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ScreeningError(f"筛查单确认时间无法解析：{raw!r}（支持 ISO 8601）。") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _event_seq(raw: dict[str, Any]) -> int | None:
    for key in ("seq", "sequence", "order", "confirmation_seq", "confirm_seq"):
        if key in raw and raw[key] is not None:
            try:
                return int(raw[key])
            except (TypeError, ValueError):
                continue
    return None


_SHEET_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "sheet_id": ("sheet_id", "id", "筛查单号", "单号", "筛查单编号"),
    "furnace_id": ("furnace_id", "furnace", "炉次号", "炉号", "炉次编号"),
    "batch_id": ("batch_id", "batch", "批次号", "批号", "批"),
    "route_id": ("route_id", "policy_id", "route", "走法", "走法编号", "路线编号"),
    "events": ("events", "事件", "事件流", "确认记录"),
    "measures": ("measures", "measurements", "点测", "点测记录", "点测事件"),
    "deactivations": ("deactivations", "deactivation_events", "停用", "停用记录",
                     "停用事件", "探头停用记录"),
    "probes": ("probes", "探头", "探头注册表"),
}

_EVENT_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "type": ("type", "event", "类型", "事件类型"),
    "seq": ("seq", "sequence", "order", "confirmation_seq", "confirm_seq",
            "序号", "确认序号", "顺序"),
    "confirmed_at": ("confirmed_at", "time", "timestamp", "at",
                     "确认时间", "确认时刻", "时间"),
    "probe_id": ("probe_id", "probe", "探头", "探头编号", "探头id", "探头ID"),
    "indicator": ("indicator", "metric", "field", "指标", "项目", "检测项"),
    "value": ("value", "值", "实测值", "数值", "测量值"),
    "reason": ("reason", "原因", "停用原因"),
}

_PROBE_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "indicator": ("indicator", "指标", "检测项"),
    "active": ("active", "启用", "是否启用", "可用"),
}


def _remap_keys(obj: dict[str, Any], aliases: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    """把中文/别名键复制到规范键；规范键已有非空值时不覆盖。"""
    out = dict(obj)
    for canonical, keys in aliases.items():
        if out.get(canonical) not in (None, ""):
            continue
        for key in keys:
            if key in obj and obj[key] is not None:
                out[canonical] = obj[key]
                break
    return out


def normalize_sheet(sheet: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sheet, dict):
        raise ScreeningError("筛查单必须是 JSON 对象。")
    sheet = _remap_keys(sheet, _SHEET_KEY_ALIASES)
    raw_events: list[dict[str, Any]] = []
    for ev in sheet.get("events", []) or []:
        if isinstance(ev, dict):
            raw_events.append(ev)
    for m in sheet.get("measures", []) or []:
        if isinstance(m, dict):
            raw_events.append({**m, "type": m.get("type", "measure")})
    for d in sheet.get("deactivations", []) or []:
        if isinstance(d, dict):
            raw_events.append({**d, "type": d.get("type", "deactivate")})

    events: list[SheetEvent] = []
    malformed: list[str] = []
    for index, raw_ev in enumerate(raw_events):
        ev = _remap_keys(raw_ev, _EVENT_KEY_ALIASES)
        kind_raw = str(ev.get("type", ev.get("event", "measure"))).strip().lower()
        if kind_raw in {"deactivate", "deactivation", "disable", "disabled", "stop", "off",
                        "停用", "停用探头", "探头停用", "探头停用中"}:
            kind = "deactivate"
        else:
            kind = "measure"
        indicator = None
        if ev.get("indicator") or ev.get("metric") or ev.get("field"):
            try:
                indicator = canonical_indicator(ev.get("indicator") or ev.get("metric") or ev.get("field"))
            except ScreeningError as exc:
                malformed.append(str(exc))
        value = None
        if kind == "measure" and ev.get("value") is not None:
            try:
                value = _finite_number(ev.get("value"), "点测值")
            except ScreeningError as exc:
                malformed.append(str(exc))
        events.append(SheetEvent(
            kind=kind,
            index=index,
            seq=_event_seq(ev),
            at=_parse_event_time(ev.get("confirmed_at", ev.get("time", ev.get("timestamp", ev.get("at"))))),
            confirmed_at=ev.get("confirmed_at", ev.get("time", ev.get("timestamp", ev.get("at")))),
            probe_id=str(ev.get("probe_id") or ev.get("probe") or "").strip() or None,
            indicator=indicator,
            value=value,
            raw=ev,
        ))
    events.sort(key=SheetEvent.order_key)

    probes = sheet.get("probes") or {}
    if not isinstance(probes, dict):
        raise ScreeningError("筛查单的 probes 必须是对象：{probe_id: {indicator, active}}。")
    probe_registry: dict[str, dict[str, Any]] = {}
    for probe_id, info in probes.items():
        if isinstance(info, dict):
            entry = _remap_keys(info, _PROBE_KEY_ALIASES)
            if entry.get("indicator"):
                entry["indicator"] = canonical_indicator(entry["indicator"])
            active = entry.get("active", True)
            if isinstance(active, str):
                active = active.strip() in {"true", "1", "yes", "y", "是", "启用", "在线", "正常"}
            entry["active"] = bool(active)
        else:
            entry = {"indicator": None, "active": bool(info)}
        probe_registry[str(probe_id)] = entry

    return {
        "sheet_id": str(sheet.get("sheet_id") or sheet.get("id") or ""),
        "furnace_id": str(sheet.get("furnace_id") or sheet.get("furnace") or sheet.get("id") or ""),
        "batch_id": str(sheet.get("batch_id") or sheet.get("batch") or ""),
        "route_id": sheet.get("route_id") or sheet.get("policy_id"),
        "events": events,
        "probes": probe_registry,
        "malformed": malformed,
        "raw": sheet,
    }


def _targets_probe(event: SheetEvent, probe_id: str | None, indicator: str | None,
                   registry: dict[str, dict[str, Any]]) -> bool:
    if probe_id and event.probe_id == probe_id:
        return True
    if indicator and event.indicator == indicator:
        return True
    # 停用事件只写了 probe_id、而节点只指定指标时，靠探头注册表关联。
    if event.kind == "deactivate" and event.probe_id and indicator:
        info = registry.get(event.probe_id, {})
        return info.get("indicator") == indicator
    # 停用事件只写了指标、而点测只写了 probe_id 时同样关联。
    if event.kind == "deactivate" and event.indicator and probe_id:
        info = registry.get(probe_id, {})
        return info.get("indicator") == event.indicator
    if event.kind == "deactivate" and not event.probe_id and not event.indicator:
        return True  # 未指名的停用按全局停用处理（保守）
    return False


def _confirmation_ambiguous(a: SheetEvent, b: SheetEvent) -> bool:
    """两个并发确认事件是否分不出先后（同时间且都没有可用序号）。"""
    if a.at is not None and b.at is not None and a.at == b.at:
        if a.seq is None and b.seq is None:
            return True
        if a.seq is not None and b.seq is not None and a.seq == b.seq:
            return True
    return False


def classify_measurements(ctx: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """按确认先后判定每条点测是否有效。

    返回（有效点测的公开记录列表、被作废/歧义的点测记录、是否存在不可排序并发）。
    """
    events: list[SheetEvent] = ctx["events"]
    registry = ctx["probes"]
    deactivations = [e for e in events if e.kind == "deactivate"]
    valid: list[dict[str, Any]] = []
    voided: list[dict[str, Any]] = []
    ambiguous_order = False

    for m in (e for e in events if e.kind == "measure"):
        record = {
            "order_index": next(i for i, e in enumerate(events) if e is m),
            "seq": m.seq,
            "confirmed_at": m.confirmed_at,
            "probe_id": m.probe_id,
            "indicator": m.indicator,
            "value": m.value,
            "valid": True,
            "status": "valid",
            "note": None,
        }
        if m.indicator is None or m.value is None:
            record.update(valid=False, status="malformed", note="点测缺少可解析指标或数值")
            voided.append(record)
            continue
        # 注册表声明探头初始停用。
        if m.probe_id and m.probe_id in registry and registry[m.probe_id].get("active") is False:
            record.update(valid=False, status="void", note="probe_marked_inactive_in_registry")
            voided.append(record)
            continue
        for d in deactivations:
            if not _targets_probe(d, m.probe_id, m.indicator, registry):
                continue
            if _confirmation_ambiguous(m, d):
                ambiguous_order = True
                record.update({
                    "valid": False,
                    "status": "ambiguous",
                    "note": "measure_and_deactivation_concurrent_without_confirmation_order",
                    "deactivation_at": d.confirmed_at,
                })
                break
            if d.order_key() < m.order_key():
                record.update({
                    "valid": False,
                    "status": "void",
                    "note": "probe_deactivated_before_measurement_confirmed",
                    "deactivation_at": d.confirmed_at,
                })
                break
            # 点测确认在先：该步有效；之后的停用只影响后续待用步骤。
        if record["valid"]:
            valid.append(record)
        else:
            voided.append(record)
    return valid, voided, ambiguous_order


def node_probe_unavailable(test: dict[str, Any], ctx: dict[str, Any]) -> bool:
    """某待用步骤的探头在单据时间线里是否已被停用（或注册表声明停用）。"""
    registry = ctx["probes"]
    probe_id = test.get("probe")
    indicator = test["indicator"]
    if probe_id and probe_id in registry and registry[probe_id].get("active") is False:
        return True
    for d in ctx["events"]:
        if d.kind != "deactivate":
            continue
        if _targets_probe(d, probe_id, indicator, registry):
            return True
    return False


def _execute_walk(
    compiled: dict[str, Any],
    valid_measures: list[dict[str, Any]],
    ctx: dict[str, Any],
    *,
    max_tests: int = MAX_POINT_TESTS,
) -> dict[str, Any]:
    """用筛查单上的有效点测驱动一条已编译走法。

    匹配规则：按确认顺序消费与当前节点同指标的下一条有效点测；指标不符或无点测
    即停在该节点并给出阻塞原因。
    """
    route = compiled["route"]
    root = route["root"]
    pointer = 0
    path: list[dict[str, Any]] = []

    def descend(node: dict[str, Any], node_path: str, leaf_prefix: str):
        nonlocal pointer
        if node["kind"] == "leaf":
            return {"status": "completed", "leaf_id": leaf_prefix or "root", "leaf_node": node}
        test = node["test"]
        if len(path) >= max_tests:
            return {
                "status": "budget_exceeded", "node_path": node_path, "test": test,
                "remaining_attempts": 0,
            }
        if pointer >= len(valid_measures):
            reason = "probe_unavailable" if node_probe_unavailable(test, ctx) else "missing_measurement_on_sheet"
            return {
                "status": "blocked", "node_path": node_path, "test": test, "reason": reason,
                "remaining_attempts": max_tests - len(path),
            }
        measure = valid_measures[pointer]
        if measure["indicator"] != test["indicator"]:
            reason = "probe_unavailable" if node_probe_unavailable(test, ctx) else "measurement_indicator_mismatch"
            return {
                "status": "blocked", "node_path": node_path, "test": test, "reason": reason,
                "remaining_attempts": max_tests - len(path),
                "next_measure_indicator": measure["indicator"],
            }
        pointer += 1
        value = float(measure["value"])
        crossed = is_crossed(value, test)
        branch = "cross" if crossed else "clear"
        path.append({
            "step": len(path) + 1,
            "node_path": node_path,
            "indicator": test["indicator"],
            "line": test["line"],
            "cross_op": test["cross"],
            "probe": test.get("probe") or measure.get("probe_id"),
            "value": value,
            "crossed": crossed,
            "branch": branch,
            "confirmed_at": measure.get("confirmed_at"),
            "probe_id": measure.get("probe_id"),
        })
        child = node[branch]
        return descend(
            child,
            f"{node_path}.{branch}",
            f"{leaf_prefix}.{branch}" if leaf_prefix else branch,
        )

    outcome = descend(root, "root", "")
    if outcome["status"] == "completed":
        leaf_id = outcome["leaf_id"]
        decision = compiled.get("leaf_decisions", {}).get(leaf_id)
        if decision is None:
            declared = outcome["leaf_node"].get("decision")
            decision = canonical_decision(declared) or DECISION_INSPECT
        return {
            "status": "completed",
            "route_id": compiled["route_id"],
            "path": path,
            "leaf_id": leaf_id,
            "decision": decision,
            "tests_used": len(path),
        }
    return {
        "status": outcome["status"],
        "route_id": compiled["route_id"],
        "path": path,
        "block": {k: v for k, v in outcome.items() if k not in {"status", "path"}},
        "tests_used": len(path),
        "remaining_attempts": outcome.get("remaining_attempts", max_tests - len(path)),
    }


def coerce_policy(policy: Any, corpus: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """把多种策略形态统一为 ``{"primary": compiled, "alternatives": [compiled,...]}``。"""
    if policy is None:
        raise ScreeningError("筛查单解析需要策略（已教学的走法报告或走法文件）。")

    def as_compiled(item: Any) -> dict[str, Any]:
        if isinstance(item, dict) and "leaf_decisions" in item and "route" in item:
            return item
        if isinstance(item, dict) and "selected" in item and isinstance(item["selected"], dict):
            return as_compiled(item["selected"])
        route_raw = item
        if corpus is not None:
            return compile_route(route_raw, corpus)
        return compile_structural_policy(route_raw)

    if isinstance(policy, dict) and "selected" in policy and isinstance(policy["selected"], dict):
        primary = as_compiled(policy["selected"])
        alts = [as_compiled(c) for c in policy.get("candidates", []) or []]
    elif isinstance(policy, dict) and "primary" in policy:
        primary = as_compiled(policy["primary"])
        alts = [as_compiled(a) for a in (policy.get("alternatives", []) or [])]
    elif isinstance(policy, dict) and "leaf_decisions" in policy and "route" in policy:
        primary = policy
        alts = [as_compiled(a) for a in (policy.get("alternatives", []) or [])]
    elif isinstance(policy, dict) and ("root" in policy or "test" in policy or "indicator" in policy):
        primary = as_compiled(policy)
        alts = [as_compiled(a) for a in (policy.get("alternatives", []) or [])] if "alternatives" in policy else []
    else:
        raise ScreeningError("无法识别的策略形态：应为 teach 报告、编译策略或 {primary, alternatives}。")

    # 备选里去掉与主走法同结构的重复项。
    seen = {primary["route_hash"]}
    unique_alts: list[dict[str, Any]] = []
    for alt in alts:
        if alt["route_hash"] in seen:
            continue
        seen.add(alt["route_hash"])
        unique_alts.append(alt)
    return {"primary": primary, "alternatives": unique_alts}


def resolve_sheet(
    sheet: dict[str, Any],
    policy: dict[str, Any],
    *,
    corpus: list[dict[str, Any]] | None = None,
    max_tests: int = MAX_POINT_TESTS,
) -> dict[str, Any]:
    """凭筛查单回读实测路径并给出本炉结论。

    流程严格对应任务书末三句：事件按确认先后排序 → 并发分不清就全检 →
    待用探头停用使该步失效 → 沿已测分支用剩余次数在备选走法中重算 →
    仍判不清或结论冲突就送全检。
    """
    ctx = normalize_sheet(sheet)
    policy_bundle = coerce_policy(policy, corpus)
    primary = policy_bundle["primary"]
    alternatives = policy_bundle["alternatives"]

    # 筛查单若写明实际执行的走法编号，就以该走法为主路径回读（“凭筛查单回读实测路径”）。
    if ctx["route_id"] and ctx["route_id"] != primary["route_id"]:
        match = next((a for a in alternatives if a["route_id"] == ctx["route_id"]), None)
        if match is not None:
            alternatives = [primary] + [a for a in alternatives if a["route_id"] != ctx["route_id"]]
            primary = match

    valid_measures, voided_measures, ambiguous_order = classify_measurements(ctx)

    report: dict[str, Any] = {
        "rule_version": RULE_VERSION,
        "sheet_id": ctx["sheet_id"],
        "furnace_id": ctx["furnace_id"],
        "batch_id": ctx["batch_id"],
        "budget": max_tests,
        "final_decision": DECISION_INSPECT,
        "outcome": "unclear",
        "reason_codes": [],
        "readback_path": [],
        "readback_route_id": None,
        "readback_leaf_id": None,
        "tests_used": 0,
        "events_order": [
            {
                "order": i,
                "kind": e.kind,
                "seq": e.seq,
                "confirmed_at": e.confirmed_at,
                "probe_id": e.probe_id,
                "indicator": e.indicator,
                "value": e.value,
            }
            for i, e in enumerate(ctx["events"])
        ],
        "valid_measures": valid_measures,
        "voided_steps": voided_measures,
        "ordering": {"concurrent_ambiguous": ambiguous_order},
        "recompute": None,
        "leaf_support": None,
    }

    if ctx["malformed"]:
        report["reason_codes"].append("malformed_screening_sheet")
        report["detail"] = ctx["malformed"]
        return report

    if ambiguous_order:
        # 点测与停用并发且确认先后不可考：判不清 → 全检；已确认的前段路径仍回读。
        report["reason_codes"].append("concurrent_confirmation_order_unclear")
        primary_exec = _execute_walk(primary, valid_measures, ctx, max_tests=max_tests)
        report["readback_path"] = primary_exec.get("path", [])
        report["tests_used"] = primary_exec.get("tests_used", 0)
        if primary_exec["status"] == "completed":
            report["readback_route_id"] = primary_exec["route_id"]
            report["readback_leaf_id"] = primary_exec["leaf_id"]
            report["leaf_support"] = primary.get("leaves", {}).get(primary_exec["leaf_id"])
        else:
            report["recompute"] = {
                "trigger": "concurrent_order_ambiguous",
                "block": primary_exec.get("block"),
                "prefix": [public_step(s) for s in primary_exec.get("path", [])],
            }
        return report

    primary_exec = _execute_walk(primary, valid_measures, ctx, max_tests=max_tests)

    if primary_exec["status"] == "completed":
        decision = primary_exec["decision"]
        report.update({
            "final_decision": decision,
            "outcome": "resolved",
            "readback_path": primary_exec["path"],
            "readback_route_id": primary_exec["route_id"],
            "readback_leaf_id": primary_exec["leaf_id"],
            "tests_used": primary_exec["tests_used"],
            "leaf_support": primary.get("leaves", {}).get(primary_exec["leaf_id"]),
        })
        if decision == DECISION_INSPECT:
            leaf = primary.get("leaves", {}).get(primary_exec["leaf_id"], {})
            report["reason_codes"].append(leaf.get("reason", "leaf_rule_full_inspection"))
        else:
            report["reason_codes"].append("normal_path_quick_release")
        return report

    # 主走法在某一步受阻（多为待用探头停用）：沿已测分支用剩余次数重算。
    prefix = primary_exec["path"]
    prefix_signature = [(step["indicator"], step["branch"]) for step in prefix]
    remaining = max_tests - len(prefix)
    block = primary_exec.get("block", {})

    recompute: dict[str, Any] = {
        "trigger": "blocked_step",
        "blocked_node_path": block.get("node_path"),
        "blocked_test": block.get("test"),
        "cause": block.get("reason"),
        "prefix": [public_step(s) for s in prefix],
        "prefix_signature": prefix_signature,
        "remaining_attempts": remaining,
        "candidates_checked": [],
        "feasible_routes": [],
        "chosen_route_id": None,
        "conflicting_decisions": [],
    }

    feasible: list[tuple[dict[str, Any], dict[str, Any]]] = []
    # 主走法本身也再试一次（例如阻塞原因是单据缺测而非探头；结论以重算为准）。
    for order_index, compiled in enumerate([primary, *alternatives]):
        exec_result = _execute_walk(compiled, valid_measures, ctx, max_tests=max_tests)
        entry = {
            "route_id": compiled["route_id"],
            "order": order_index,
            "status": exec_result["status"],
            "tests_used": exec_result.get("tests_used", 0),
            "leaf_id": exec_result.get("leaf_id"),
            "decision": exec_result.get("decision"),
        }
        recompute["candidates_checked"].append(entry)
        if exec_result["status"] != "completed":
            continue
        if exec_result["tests_used"] > max_tests:
            continue
        actual_signature = [(s["indicator"], s["branch"]) for s in exec_result["path"][: len(prefix_signature)]]
        if actual_signature != prefix_signature:
            entry["rejected"] = "prefix_branch_mismatch_with_read_back"
            continue
        feasible.append((compiled, exec_result))
        recompute["feasible_routes"].append({
            "route_id": compiled["route_id"],
            "decision": exec_result["decision"],
            "tests_used": exec_result["tests_used"],
            "path": [public_step(s) for s in exec_result["path"]],
        })

    decisions = {exec_result["decision"] for _, exec_result in feasible}
    recompute["conflicting_decisions"] = sorted(decisions)

    if not feasible:
        report["reason_codes"].append("blocked_step_no_feasible_continuation")
        report["reason_codes"].append(block.get("reason", "unresolved_step"))
        report["recompute"] = recompute
        report["readback_path"] = prefix
        report["tests_used"] = len(prefix)
        return report

    if len(decisions) > 1:
        report["reason_codes"].append("conflicting_recomputed_paths_full_inspection")
        report["recompute"] = recompute
        report["readback_path"] = prefix
        report["tests_used"] = len(prefix)
        return report

    # 结论一致：确定性选择（主走法优先，其次点测少，再按策略库顺序与 route_id）。
    chosen_compiled, chosen_exec = min(
        feasible,
        key=lambda pair: (
            pair[0]["route_id"] != primary["route_id"],
            chosen_tests_key(pair[1]),
            [a["route_id"] for a in alternatives].index(pair[0]["route_id"])
            if pair[0]["route_id"] in [a["route_id"] for a in alternatives] else 10**9,
            pair[0]["route_id"],
        ),
    )
    recompute["chosen_route_id"] = chosen_compiled["route_id"]
    decision = chosen_exec["decision"]
    report.update({
        "final_decision": decision,
        "outcome": "resolved_via_recompute",
        "readback_path": chosen_exec["path"],
        "readback_route_id": chosen_compiled["route_id"],
        "readback_leaf_id": chosen_exec["leaf_id"],
        "tests_used": chosen_exec["tests_used"],
        "leaf_support": chosen_compiled.get("leaves", {}).get(chosen_exec["leaf_id"]),
        "recompute": recompute,
    })
    if decision == DECISION_RELEASE:
        report["reason_codes"].append("recomputed_continuation_quick_release")
    else:
        leaf = chosen_compiled.get("leaves", {}).get(chosen_exec["leaf_id"], {})
        report["reason_codes"].append(leaf.get("reason", "recomputed_leaf_full_inspection"))
    return report


def chosen_tests_key(exec_result: dict[str, Any]) -> int:
    return int(exec_result.get("tests_used", 0))


def resolve_sheets(
    sheets: list[dict[str, Any]],
    policy: dict[str, Any],
    *,
    corpus: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # 筛查单可自带 policy（例如该炉实际执行的是另一条走法），优先于批量策略。
    reports = [
        resolve_sheet(sheet, sheet.get("policy") if isinstance(sheet, dict) and sheet.get("policy") else policy,
                      corpus=corpus)
        for sheet in sheets
    ]
    aggregate = {
        "sheets": len(reports),
        "quick_release": sum(1 for r in reports if r["final_decision"] == DECISION_RELEASE),
        "full_inspection": sum(1 for r in reports if r["final_decision"] == DECISION_INSPECT),
        "unclear": sum(1 for r in reports if r["outcome"] == "unclear"),
        "resolved_via_recompute": sum(1 for r in reports if r["outcome"] == "resolved_via_recompute"),
        "spot_tests_used": sum(int(r.get("tests_used", 0)) for r in reports),
    }
    return {"rule_version": RULE_VERSION, "aggregate": aggregate, "reports": reports}


# ---------------------------------------------------------------------------
# 命令行 / HTTP 共用的载荷编排
# ---------------------------------------------------------------------------

def teach_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """从 JSON 请求体/场景片段执行教学回放。"""
    records = iter_records(payload.get("approved", payload.get("records", [])))
    shapes = payload.get("shapes", ("single", "one_sided_cross", "one_sided_clear"))
    if isinstance(shapes, str):
        shapes = tuple(s.strip() for s in shapes.split(",") if s.strip())
    else:
        shapes = tuple(shapes)
    return teach_screening(
        records,
        payload.get("baseline"),
        line_limit=int(payload.get("line_limit", 16)),
        shapes=shapes,
        extra_routes=payload.get("extra_routes") or payload.get("candidate_routes"),
    )


def solve_sheets_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """批量回读筛查单。请求体：``{policy, sheets|sheet, corpus|approved|records}``。"""
    if isinstance(payload.get("sheets"), list):
        sheets = payload["sheets"]
    elif isinstance(payload.get("sheet"), dict):
        sheets = [payload["sheet"]]
    else:
        raise ScreeningError("请求需要 sheets 数组（或单个 sheet 对象）。")
    corpus_payload = payload.get("corpus", payload.get("approved", payload.get("records")))
    corpus = iter_records(corpus_payload) if corpus_payload is not None else None
    policy = payload.get("policy")
    if policy is None:
        raise ScreeningError("请求缺少 policy（教学报告、编译策略或 {primary, alternatives}）。")
    if isinstance(policy, dict) and "teaching_config" in policy and corpus is not None:
        policy = runtime_policy_from_teach_report(policy, corpus)
    if isinstance(policy, dict) and policy.get("gate", {}).get("screening_opened") is False:
        return {
            "rule_version": RULE_VERSION,
            "aggregate": {
                "sheets": len(sheets),
                "quick_release": 0,
                "full_inspection": len(sheets),
                "unclear": 0,
                "resolved_via_recompute": 0,
                "spot_tests_used": 0,
            },
            "reports": [closed_gate_sheet_report(s) for s in sheets],
        }
    return resolve_sheets(sheets, policy, corpus=corpus)


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(path: str | Path | None, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    if path:
        Path(path).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _cmd_teach(args: argparse.Namespace) -> int:
    records = load_records(args.data, strict_ranges=not args.lenient)
    baseline = _read_json(args.baseline) if args.baseline else None
    shapes = tuple(s.strip() for s in args.shapes.split(",") if s.strip())
    report = teach_screening(
        records,
        baseline,
        line_limit=args.line_limit,
        shapes=shapes,
    )
    _write_json(args.out, report)
    sel = report["selected"]
    if sel is None:
        print(f"[teach] 开筛闸门未通过：{report['corpus']} 中没有走法能快放至少一炉；全部送全检。", file=sys.stderr)
    else:
        m = sel["metrics"]
        print(
            f"[teach] 开筛={report['gate']['screening_opened']} "
            f"选定 {sel['route_id']}：点测 {m['spot_tests']} 次，"
            f"全检 {m['full_inspections']} 炉，快放 {m['quick_releases']} 炉；"
            f"交换步数 {len(report['swap_trail']) - 1}。",
            file=sys.stderr,
        )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    records = load_records(args.data, strict_ranges=not args.lenient)
    routes_payload = _read_json(args.routes)
    if isinstance(routes_payload, dict) and "routes" in routes_payload:
        routes = routes_payload["routes"]
    elif isinstance(routes_payload, dict) and "candidate_routes" in routes_payload:
        routes = routes_payload["candidate_routes"]
    elif isinstance(routes_payload, list):
        routes = routes_payload
    else:
        routes = [routes_payload]
    compiled = [compile_route(route, records) for route in routes]
    _write_json(args.out, {"rule_version": RULE_VERSION, "evaluations": compiled})
    return 0


def _cmd_sheet(args: argparse.Namespace) -> int:
    sheet_payload = _read_json(args.sheet)
    corpus = load_records(args.corpus, strict_ranges=not args.lenient) if args.corpus else None
    if isinstance(sheet_payload, dict) and isinstance(sheet_payload.get("sheets"), list):
        sheets = sheet_payload["sheets"]
        embedded_policy = sheet_payload.get("policy")
    else:
        sheets = [sheet_payload]
        embedded_policy = sheet_payload.get("policy") if isinstance(sheet_payload, dict) else None
    policy = _read_json(args.policy) if args.policy else embedded_policy
    if policy is None:
        raise ScreeningError("sheet 命令需要 --policy 教学报告/策略文件（或在筛查单 JSON 内嵌 policy）。")
    if isinstance(policy, dict) and "teaching_config" in policy and corpus is not None:
        policy = runtime_policy_from_teach_report(policy, corpus)
    if isinstance(policy, dict) and policy.get("gate", {}).get("screening_opened") is False:
        result = {
            "rule_version": RULE_VERSION,
            "aggregate": {
                "sheets": len(sheets),
                "quick_release": 0,
                "full_inspection": len(sheets),
                "unclear": 0,
                "resolved_via_recompute": 0,
                "spot_tests_used": 0,
            },
            "reports": [closed_gate_sheet_report(s) for s in sheets],
        }
    else:
        result = resolve_sheets(sheets, policy, corpus=corpus)
    _write_json(args.out, result)
    agg = result["aggregate"]
    print(
        f"[sheet] 共 {agg['sheets']} 单：快放 {agg['quick_release']}，"
        f"全检 {agg['full_inspection']}（判不清 {agg['unclear']}，"
        f"重算生效 {agg['resolved_via_recompute']}），实测点测 {agg['spot_tests_used']} 次。",
        file=sys.stderr,
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    scenario = _read_json(args.scenario)
    records = iter_records(scenario.get("approved", scenario.get("records", [])),
                           strict_ranges=not args.lenient)
    baseline = scenario.get("baseline")
    extra = scenario.get("extra_routes") or scenario.get("candidate_routes")
    shapes = tuple(scenario.get("shapes", ("single", "one_sided_cross", "one_sided_clear")))
    teach_report = teach_screening(
        records, baseline,
        line_limit=int(scenario.get("line_limit", 16)),
        shapes=shapes,
        extra_routes=extra,
    )

    sheets = scenario.get("sheets", []) or []
    runtime_routes = scenario.get("runtime_routes")
    if sheets:
        if not teach_report["gate"]["screening_opened"]:
            sheet_result = {
                "rule_version": RULE_VERSION,
                "aggregate": {
                    "sheets": len(sheets),
                    "quick_release": 0,
                    "full_inspection": len(sheets),
                    "unclear": 0,
                    "resolved_via_recompute": 0,
                    "spot_tests_used": 0,
                },
                "reports": [closed_gate_sheet_report(s) for s in sheets],
            }
        elif runtime_routes:
            bundle = coerce_policy(runtime_routes, records)
            runtime_policy = {"selected": bundle["primary"], "candidates": bundle["alternatives"]}
            sheet_result = resolve_sheets(sheets, runtime_policy, corpus=records)
        else:
            runtime_policy = runtime_policy_from_teach_report(teach_report, records)
            sheet_result = resolve_sheets(sheets, runtime_policy, corpus=records)
    else:
        sheet_result = None
    output = {"teach": teach_report, "sheets": sheet_result}
    _write_json(args.out, output)
    gate = teach_report["gate"]["screening_opened"]
    print(f"[run] 教学完成，开筛={gate}，候选 {teach_report['candidate_count']} 条。", file=sys.stderr)
    if sheet_result:
        agg = sheet_result["aggregate"]
        print(
            f"[run] 筛查单 {agg['sheets']}：快放 {agg['quick_release']}，全检 {agg['full_inspection']}，"
            f"判不清 {agg['unclear']}，重算 {agg['resolved_via_recompute']}。",
            file=sys.stderr,
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="screening.py",
        description="中空玻璃退火线·白班快筛规则引擎（获批炉次回放教学 + 筛查单回读）。",
    )
    parser.add_argument("--lenient", action="store_true", help="跳过契约取值范围校验")
    sub = parser.add_subparsers(dest="command", required=True)

    p_teach = sub.add_parser("teach", help="用获批炉次枚举候选走法、回放并按交换规则选定走法")
    p_teach.add_argument("--data", required=True, help="获批炉次 JSON/CSV")
    p_teach.add_argument("--baseline", help="现行走法 JSON（缺省：首段斜率中位数单点测）")
    p_teach.add_argument("--line-limit", type=int, default=16, help="每指标候选线最多条数（默认 16）")
    p_teach.add_argument("--shapes", default="single,one_sided_cross,one_sided_clear",
                         help="逗号分隔的树形状：single,one_sided_cross,one_sided_clear,full")
    p_teach.add_argument("--out", help="报告输出 JSON（缺省 stdout）")
    p_teach.set_defaults(func=_cmd_teach)

    p_replay = sub.add_parser("replay", help="用指定走法对获批炉次回放并输出逐炉路径")
    p_replay.add_argument("--data", required=True)
    p_replay.add_argument("--routes", required=True, help="走法 JSON：单条、列表或 {routes:[...]}")
    p_replay.add_argument("--out")
    p_replay.set_defaults(func=_cmd_replay)

    p_sheet = sub.add_parser("sheet", help="回读筛查单，处理并发排序与探头停用重算")
    p_sheet.add_argument("--sheet", required=True, help="筛查单 JSON 或 {sheets:[...]}")
    p_sheet.add_argument("--policy", help="teach 报告 / 编译策略 / {primary,alternatives}")
    p_sheet.add_argument("--corpus", help="策略为原始走法时，用获批炉次编译叶结论")
    p_sheet.add_argument("--out")
    p_sheet.set_defaults(func=_cmd_sheet)

    p_run = sub.add_parser("run", help="一键场景：教学 + 逐单回读（场景 JSON 含 approved/baseline/sheets）")
    p_run.add_argument("--scenario", required=True)
    p_run.add_argument("--out")
    p_run.set_defaults(func=_cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ScreeningError as exc:
        print(json.dumps({"error": "ScreeningError", "detail": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except (FileNotFoundError, json.JSONDecodeError, OSError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
