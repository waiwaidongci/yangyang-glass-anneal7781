# 白班快筛规则引擎（获批炉次教学 → 筛查单回读）

对应任务书：

> 用获批炉次教白班快筛。每炉最多点测两次，按一项斜率或温差是否过线决定下一步。
> 分支末端没有原批炉次或含复测炉，就送全检。原批至少能快放一炉才开筛。
> 计量班想少做点测，白班想少送几炉全检，按原批回放，一项能省且另一项不增就换走法。
> 待用探头停用使该步失效，沿已测分支用剩余次数重算，判不清就送全检。
> 点测与停用并发按确认先后算，凭筛查单回读实测路径。

实现位于 [`src/domain/screening.py`](src/domain/screening.py)，**仅依赖 Python 标准库**，
确定性、无随机、无外部服务；测试在 [`tests/test_screening.py`](tests/test_screening.py)
（36 条，逐条对应上述规则），可运行示例在 [`examples/`](examples/)。

## 1. 规则到实现的映射

| 任务书规则 | 实现位置 / 行为 |
|---|---|
| 每炉最多点测两次 | `MAX_POINT_TESTS = 2`；`validate_route` 拒绝深度 > 2 的走法；运行期 `_execute_walk` 有预算检查 |
| 一项斜率或温差是否过线决定下一步 | 四个指标 `early/middle/late_c_per_min`（三段斜率）与 `edge_core_gap_c`（边心温差）；`_normalize_test` + `is_crossed`，默认 `ge`（达到线即过线，**临界算过线**），另支持 `gt/le/lt` 与中文/别名键 |
| 分支末端没有原批炉次或含复测炉 → 全检 | `compile_route` 的叶判定：`快放 ⇔ n_original≥1 且 n_retest=0`；否则分别给 `empty_leaf_without_original` / `retest_only_support` / `contains_retest_furnace`，结论一律 `full_inspection` |
| 原批至少能快放一炉才开筛 | 教学报告 `gate.screening_opened = selected.quick_releases ≥ 1`；不通过时 `selected=null`、`fallback_action=full_inspection`，批量回读直接出 `gate_closed` 全检报告 |
| 两班诉求、按原批回放、一项能省另一项不增就换走法 | 每条走法在**原批炉次**上回放得到 `metrics.spot_tests`（点测总次数，计量班）与 `metrics.full_inspections`（全检炉数，白班）；`swap_accepted` 实现弱帕累托交换谓词；`teach_screening` 从现行走法出发，按候选固定顺序做首次改进交换搜索并记录 `swap_trail`，同时给 `swap_table`（对基线的全部比较）与 `pareto_frontier_route_ids` |
| 待用探头停用使该步失效 | `classify_measurements` 按事件确认时间/序号判定每条点测有效性；停用先于点测确认则该点测 `void`；`node_probe_unavailable` 识别待用步骤的探头已停用（事件或 `probes` 注册表） |
| 沿已测分支用剩余次数重算 | `resolve_sheet` 在主走法受阻后，保留已测前缀 `(指标, 过线分支)` 签名，`remaining = 2 − 已有效点测数`，在主走法 + 策略备选库中重放；要求前缀分支一致、总点测 ≤ 2、能到叶 |
| 判不清就送全检 | 无可行续路（`blocked_step_no_feasible_continuation`）、多条续路结论冲突（`conflicting_recomputed_paths_full_inspection`）、单据畸形，一律 `final_decision=full_inspection, outcome=unclear` |
| 点测与停用并发按确认先后算 | 事件排序键 `(confirmed_at UTC, seq, 单据内序号)`；同时间且双方都无序号（或序号相同）视为先后不可考 → `concurrent_confirmation_order_unclear` → 全检；有序号时序号决定先后 |
| 凭筛查单回读实测路径 | 报告含 `events_order`（排序后时间线）、`valid_measures`、`voided_steps`、`readback_path`（实际采用的步骤：指标/线/值/是否过线/分支/确认时间/探头）、`readback_route_id`、叶支持统计与 `recompute` 全过程 |

## 2. 数据契约

### 2.1 获批炉次（教学数据）

JSON 顶层可以是炉次数组，或 `{"records": [...]}` / `{"furnaces": [...]}` /
`{"batches": [{"batch_id", "furnaces": [...]}]}`；也接受 CSV（列名同字段，
另可有 `kind`/`is_retest` 列）。

```json
{
  "id": "O6",
  "batch_id": "L42-YUANPI",
  "kind": "original",
  "values": {
    "early_c_per_min": 11.0,
    "middle_c_per_min": 6.0,
    "late_c_per_min": 4.0,
    "edge_core_gap_c": 6.0
  }
}
```

- `kind`：`original`（原批炉次）或 `retest`（复测炉）；接受中文 `原批炉次/复测炉`、
  `is_retest` 布尔等别名；**缺省按原批炉次**。
- 四个值可平铺在记录上，也可放在 `values` 里；取值范围与
  [`contract.py`](src/domain/contract.py) 一致（斜率 0–38，温差 0–80），
  CLI 可用 `--lenient` 关闭范围校验。
- 教学时叶构成统计使用**全部获批炉次（含复测）**；回放计数默认只取 `kind=original`
  的原批炉次（`teach_screening(..., replay=...)` 可显式指定回放集）。

### 2.2 走法（决策树）

深度 ≤ 2 的二叉树，每个测试节点指定一项指标、一条线和过线算子，两个分支分别给
`cross`（过线）与 `clear`（未过线）子节点；末端用 `{"leaf": "名称"}` 标记。

```json
{
  "id": "D-E11-G24",
  "root": {
    "test": {"indicator": "early_c_per_min", "line": 11.0, "cross": "ge", "probe": "P-E1"},
    "cross": {
      "test": {"indicator": "edge_core_gap_c", "line": 24.0, "probe": "P-G1"},
      "cross": {"leaf": "g-high"},
      "clear": {"leaf": "g-low"}
    },
    "clear": {"leaf": "e-low"}
  }
}
```

`indicator` 支持中文/别名（`温差→edge_core_gap_c`、`首段斜率→early_c_per_min`、
泛称 `斜率/slope` 落到本线重点关注的首段斜率）。`probe` 可选，用于和筛查单的
探头/停用事件关联；不写时通过筛查单 `probes` 注册表按指标关联。

### 2.3 筛查单

```json
{
  "sheet_id": "S2",
  "furnace_id": "F-B2",
  "route_id": "D-E11-G24",
  "probes": {
    "P-E1": {"indicator": "early_c_per_min", "active": true},
    "P-G1": {"indicator": "edge_core_gap_c", "active": true},
    "P-L1": {"indicator": "late_c_per_min", "active": true}
  },
  "events": [
    {"type": "measure", "seq": 1, "confirmed_at": "2026-12-07T08:31:00+08:00",
     "probe_id": "P-E1", "indicator": "early_c_per_min", "value": 11.0},
    {"type": "deactivate", "seq": 2, "confirmed_at": "2026-12-07T08:31:40+08:00",
     "probe_id": "P-G1", "reason": "calibration"},
    {"type": "measure", "seq": 3, "confirmed_at": "2026-12-07T08:33:05+08:00",
     "probe_id": "P-L1", "indicator": "late_c_per_min", "value": 4.0}
  ]
}
```

事件也可以用顶层 `measures` / `deactivations` 简写；时间支持 ISO 8601（含 `Z`、
带时区或 naive，naive 按 UTC 处理）或 epoch 秒。一张单据可自带 `policy`
（`{primary, alternatives}`）覆盖批量策略；`route_id` 命中策略库中的走法时，
回读以该走法为主路径。

### 2.4 策略形态

`resolve_sheet(sheet, policy, corpus=None)` 的 `policy` 接受：

1. `teach_screening` 的完整报告（`selected` 为编译走法；配合 `corpus` 时
   `runtime_policy_from_teach_report` 按教学配置重建完整候选库供重算）；
2. 已编译策略（含 `route` 与 `leaf_decisions`）；
3. `{"primary": <走法>, "alternatives": [<走法>, ...]}`，原始走法需传 `corpus`
   由获批炉次编译叶结论，否则按叶自带 `decision` 结构编译、缺省全检；
4. 单条原始走法。

## 3. 教学搜索（“教白班”）

`enumerate_routes` 生成确定性候选族：

- `single`：根节点一次点测、两侧皆末端（每炉 1 次）；
- `one_sided_cross` / `one_sided_clear`：仅一个分支做第二次点测（1 或 2 次/炉）；
- `full`：两支各做第二次点测（每炉 2 次）。

候选线取各指标在获批炉次上的出现值（`ge` 语义下覆盖全部数据切分）；取值过多时
按等距分位抽稀（`line_limit`，默认 16）。可通过 `extra_routes` 传入班组指定走法。

选择流程：编译全部候选 → 原批回放计数 → 以显式 `baseline`（缺省为首段斜率中位数
单点测）为起点做交换搜索：每轮按候选生成顺序取**第一个**满足
`(省点测>0 且 全检不增) 或 (省全检>0 且 点测不增)` 且能开筛的走法切换，
直到无可换走法。计数为整数且每步至少一项严格下降，搜索必然终止，终点即帕累托
非支配走法。若没有任何能快放 ≥1 炉的走法，开筛闸门关闭，不产出快放策略。

示例数据上的结果（`examples/screening_case.json`，8 炉含 2 复测）：

- 现行走法 `baseline-B-full-E8-G15`：每炉 2 次点测 → **12 次点测、0 炉全检、6 炉快放**；
- 交换轨迹：`B(12,0) → E5+M12 单侧(9,0) → E11+M7 单侧(7,0) → single-M12(6,0)`；
- 选定 `auto:single:middle_c_per_min:12`：**6 次点测、0 炉全检**；
- 反例 `single-E11` 虽然也是 6 次点测，但 O6 与复测炉 R1/R2 同叶 → **1 炉全检**，
  违反“另一项不增”，`swap_accepted_vs_baseline=false`，不换。

## 4. 筛查单回读与探头失效重算

- 先把全部确认事件按确认先后排序，并把每条点测与针对同一探头/指标的停用事件比对，
  标记 `valid / void / ambiguous / malformed`。
- 用有效点测驱动主走法：按顺序消费同指标点测并判定过线分支；到达叶即取编译结论。
- 主走法在节点受阻（无点测、指标不符、探头已停用）时：
  1. 固定已测前缀的 `(指标, 实际分支)` 签名与剩余次数 `2 − 已有效点测数`
     （作废的点测不计入点测次数）；
  2. 依次重放主走法与备选库，只接受前缀签名一致、预算内到叶的续路；
  3. 所有可行续路结论一致 → 确定性选路（主走法优先、点测少者优先、库顺序、route_id）
     并输出 `resolved_via_recompute`；
  4. 无可行续路或结论冲突 → 全检。
- 点测与停用确认时刻相同且缺少可排序序号时，不臆测先后，直接全检。

示例 8 张单的回读结果：`S1/S5` 正常路径快放；`S2` 第二测温差探头停用，改用备选
`D2-E11-L12` 的末段斜率续路（剩 1 次）快放；`S3/S6` 探头停用且无有效续路/迟到读数
作废 → 全检；`S4` 并发先后不可考 → 全检；`S7` 进入复测支持叶 → 全检；`S8` 首测未过线
到干净叶，仅 1 次点测即快放。汇总：快放 4、全检 4（其中判不清 3、重算生效 1），
实测点测合计 12 次。

## 5. 命令行

在 `backend/` 目录下：

```bash
# 一键场景（教学 + 全部筛查单回读），报告写 examples/screening_report.json
python3 src/domain/screening.py run \
  --scenario examples/screening_case.json \
  --out examples/screening_report.json

# 只教学：产出完整 teach 报告（含 selected 编译走法、swap_table、交换轨迹）
python3 src/domain/screening.py teach \
  --data examples/approved_furnaces.json \
  --baseline examples/baseline_route.json \
  --out examples/teach_report.json

# 只回放指定走法，输出每炉路径与计数
python3 src/domain/screening.py replay \
  --data examples/approved_furnaces.json \
  --routes examples/runtime_policy.json

# 回读筛查单（策略用 {primary,alternatives} 束，原始走法用获批炉次编译）
python3 src/domain/screening.py sheet \
  --sheet examples/sheets_batch.json \
  --policy examples/runtime_policy.json \
  --corpus examples/approved_furnaces.json \
  --out examples/sheet_report.json
```

`--help` 查看全部参数；规则输入错误以退出码 2 + `{"error":"ScreeningError",...}` 返回。
用仓库自带 180 行合成样本（`src/domain/fixture.py`）导出 CSV 后，默认候选族
（8256 条走法）在本机约 8 秒完成。

## 6. HTTP 接口（随 FastAPI 服务）

路由挂在 `/api/screening` 下，与其他业务接口一样需要 `analyst` 角色的 Bearer 令牌：

- `POST /api/screening/teach`：请求体
  `{"approved": [...], "baseline": <route>, "shapes": [...], "line_limit": 16}`
  → 教学报告；
- `POST /api/screening/resolve-sheets`：请求体
  `{"policy": <teach报告|编译策略|{primary,alternatives}>, "sheets": [...],
   "corpus": [...]}` → `{aggregate, reports}`。

规则不合法返回 `400 {"code":"screening_rule_error","detail":...}`。

## 7. 测试

```bash
cd backend && python3 -m pytest tests/ -q
# 36 passed
```

测试覆盖：别名与过线边界、深度限制、叶安全真值表、回放计数与开筛闸门、交换谓词
全部分支、教学选路与反例拒绝、候选枚举确定性、八类筛查单情形（正常/停用重算/
无续路/序号排序/并发不可考/停用后迟到读数/注册表停用/复测叶/单点测）、
示例场景端到端、CLI 子命令与 CSV/批次装载。
