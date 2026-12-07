"""白班快筛规则引擎的 HTTP 入口。

与领域层 ``src.domain.screening`` 共用同一套确定性回放/回读逻辑；
所有接口要求分析员角色（与“导入观测、提交计算”同级）。
"""

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool

from src.domain import screening
from src.enums import Role
from src.errors import Problem
from src.principal import require

router = APIRouter(prefix="/screening", tags=["Day-shift quick screening"])


async def _json_body(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:  # JSON 解析失败
        raise Problem(400, "invalid_json", "Request body must be a JSON object.") from exc
    if not isinstance(payload, dict):
        raise Problem(400, "invalid_payload", "Request body must be a JSON object.")
    return payload


@router.post("/teach")
async def teach(
    request: Request,
    _user=Depends(require(Role.ANALYST)),
):
    """用获批炉次回放候选走法，按“一项能省且另一项不增”的规则选定走法。"""
    payload = await _json_body(request)
    try:
        return await run_in_threadpool(screening.teach_from_payload, payload)
    except screening.ScreeningError as exc:
        raise Problem(400, "screening_rule_error", str(exc)) from exc


@router.post("/resolve-sheets")
async def resolve_sheets(
    request: Request,
    _user=Depends(require(Role.ANALYST)),
):
    """凭筛查单回读实测路径，处理并发排序与探头停用重算，输出逐炉结论。"""
    payload = await _json_body(request)
    try:
        return await run_in_threadpool(screening.solve_sheets_payload, payload)
    except screening.ScreeningError as exc:
        raise Problem(400, "screening_rule_error", str(exc)) from exc
