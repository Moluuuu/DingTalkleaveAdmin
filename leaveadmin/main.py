"""
公休余额管理后台 - FastAPI 主服务
端口 18001
"""
import hmac
import json
import os
import sys
import asyncio
from pathlib import Path
from datetime import datetime
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional, Any
from leaveadmin.env import load_dotenv, project_root, admin_password

from leaveadmin.database import (
    init_db, get_all_employees, get_quota_logs, get_cron_runs,
    get_quota_rules, update_quota_rule, get_employee_by_userid,
    get_snapshots, rollback_snapshot, get_snapshot_detail,
    get_depts, get_jobs, get_employees_by_filter, set_disabled,
    get_leave_balance, reset_leave_balance, get_all_leave_balances,
    get_balance_transactions, get_rule_days, cleanup_expired_snapshots,
    get_leave_operation_evidence,
    get_scheduled_tasks, add_scheduled_task, update_scheduled_task,
    delete_scheduled_task, get_departed_candidates,
    confirm_departed_candidate, ignore_departed_candidate,
    list_future_reservations
)
from leaveadmin.dingtalk_ops import (
    sync_contacts, refresh_all_balances, refresh_all_balances_async,
    get_task_progress, adjust_balance,
    batch_monthly_assign, token_manager, load_config, CONSTANTS,
    query_balance_realtime, refresh_balances_by_userids,
    fetch_balances, adjust_balance_batch, rollback_adjustment,
    dept_adjust_batch, annual_dept_reset, push_balances_to_dingtalk,
    scan_departed_candidates,
    check_leave_balance_with_future, deduct_leave_balance_with_future,
    refund_leave_balance_with_future, apply_future_reservations
)
import uuid

load_dotenv()
PROJECT_ROOT = project_root()
# 代码随发布目录切换，运行数据仍由 LEAVEADMIN_HOME 定位。
RUNNER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "run_dingpan_backup_cron.py"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    n = await cleanup_expired_snapshots()
    print(f"[App] 公休余额管理后台启动完成,清理过期快照{n}条")
    yield


app = FastAPI(title="公休余额管理后台", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ========== 密码校验 ==========

AUTH_PASSWORD = admin_password()


class AuthRequest(BaseModel):
    password: str


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    # 放行: 页面、登录接口
    if path == "/" or path == "/api/auth":
        return await call_next(request)
    # 保护所有其他 API
    if path.startswith("/api/"):
        auth = request.headers.get("X-Auth", "")
        if auth != AUTH_PASSWORD:
            return JSONResponse(status_code=401, content={"code": 401, "message": "未授权"})
    return await call_next(request)


# ========== 页面 ==========

@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path(__file__).parent / "templates" / "admin.html"
    with open(html_path, "r", encoding="utf-8") as f:
        return f.read()


@app.post("/api/auth")
async def api_auth(req: AuthRequest):
    if req.password == AUTH_PASSWORD:
        return {"code": 200, "message": "认证成功"}
    return JSONResponse(status_code=401, content={"code": 401, "message": "密码错误"})


# ========== 人员 ==========

@app.get("/api/employees")
async def api_employees(dept: str = None, job: str = None):
    if dept or job:
        employees = await get_employees_by_filter(dept, job)
    else:
        employees = await get_all_employees()
    return {"code": 200, "data": employees, "total": len(employees)}


@app.get("/api/depts")
async def api_depts():
    return {"code": 200, "data": await get_depts()}


@app.get("/api/jobs")
async def api_jobs():
    return {"code": 200, "data": await get_jobs()}


@app.get("/api/balance/{userid}")
async def api_balance_realtime(userid: str):
    """单人实时查余额"""
    result = await query_balance_realtime(userid)
    return {"code": 200, "data": result}


class RefreshFilterRequest(BaseModel):
    userids: list


@app.post("/api/refresh-filtered")
async def api_refresh_filtered(req: RefreshFilterRequest):
    """刷新筛选结果的余额"""
    result = await refresh_balances_by_userids(req.userids)
    return {"code": 200, "data": result}


@app.post("/api/fetch-balances")
async def api_fetch_balances(req: RefreshFilterRequest):
    """查多人余额(预览用),返回{userid:balance}"""
    result = await fetch_balances(req.userids)
    return {"code": 200, "data": result}


class AdjustBatchRequest(BaseModel):
    userids: list
    delta: float
    reason: str = ""


@app.post("/api/adjust-batch")
async def api_adjust_batch(req: AdjustBatchRequest):
    """批量调整余额"""
    result = await adjust_balance_batch(req.userids, req.delta, req.reason)
    await cleanup_expired_snapshots()
    return {"code": 200, "data": result}


class DisableRequest(BaseModel):
    userid: str
    disabled: bool = True


@app.post("/api/disable")
async def api_disable(req: DisableRequest):
    """屏蔽/取消屏蔽人员(不删除,同步后保留状态)"""
    await set_disabled(req.userid, req.disabled)
    return {"code": 200, "message": "已屏蔽" if req.disabled else "已取消屏蔽"}


@app.post("/api/sync")
async def api_sync():
    """手动同步通讯录：只增/只更新，不做离职屏蔽。"""
    try:
        total = await sync_contacts()
        return {"code": 200, "message": f"同步完成，共 {total} 人；离职缺席已改为单独候选扫描，不在同步时自动屏蔽"}
    except Exception as e:
        return {"code": 500, "message": f"同步失败: {str(e)}"}


class DepartedScanRequest(BaseModel):
    auto_confirm: bool = False
    operator: str = "manual"


class CandidateActionRequest(BaseModel):
    operator: str = "manual"
    note: str = ""


@app.get("/api/departed-candidates")
async def api_departed_candidates(status: str = "pending", limit: int = 200):
    """离职/缺席候选列表。默认只看待确认。"""
    rows = await get_departed_candidates(status=status or None, limit=limit)
    return {"code": 200, "data": rows, "total": len(rows)}


@app.post("/api/departed-candidates/scan")
async def api_departed_candidates_scan(req: Request):
    """扫描离职/缺席候选。默认只生成候选，不屏蔽。"""
    body = {}
    try:
        body = await req.json()
    except Exception:
        body = {}
    result = await scan_departed_candidates(body, operator=body.get("operator", "manual"))
    return {"code": 200 if result.get("ok", True) else 500, "data": result, "message": result.get("message", "扫描完成")}


@app.post("/api/departed-candidates/auto-confirm-toggle")
async def api_departed_auto_confirm_toggle(req: Request):
    """自动屏蔽离职候选人开关。

    开启时: 更新「离职候选扫描」定时任务 config.auto_confirm=true,
    并立即执行一次全量屏蔽(确认所有 pending 候选)。
    关闭时: 仅更新 config, 不动现有候选。
    """
    body = {}
    try:
        body = await req.json()
    except Exception:
        body = {}
    enabled = bool(body.get("enabled"))

    tasks = await get_scheduled_tasks()
    target = None
    for t in tasks:
        if t.get("task_type") == "departed_scan":
            target = t
            break
    if not target:
        return {"code": 404, "data": None, "message": "未找到离职候选扫描定时任务"}

    cfg = {}
    try:
        cfg = json.loads(target.get("config") or "{}")
    except Exception:
        cfg = {}
    cfg["auto_confirm"] = enabled
    await update_scheduled_task(target["id"], config=json.dumps(cfg, ensure_ascii=False))

    confirmed = 0
    if enabled:
        result = await scan_departed_candidates({"auto_confirm": True}, operator="manual")
        confirmed = result.get("auto_confirmed", 0)

    msg = "已开启自动屏蔽离职候选人" if enabled else "已关闭自动屏蔽离职候选人"
    if enabled and confirmed:
        msg += f"，并立即屏蔽 {confirmed} 名候选"
    return {"code": 200, "data": {"enabled": enabled, "auto_confirmed": confirmed}, "message": msg}


@app.post("/api/departed-candidates/{candidate_id}/confirm")
async def api_departed_candidate_confirm(candidate_id: int, req: CandidateActionRequest):
    """人工确认离职候选，确认后才真正屏蔽 employees，并写审计。"""
    result = await confirm_departed_candidate(candidate_id, operator=req.operator or "manual", note=req.note or "人工确认离职")
    return {"code": 200 if result.get("ok") else 404, "data": result, "message": result.get("message", "")}


@app.post("/api/departed-candidates/{candidate_id}/ignore")
async def api_departed_candidate_ignore(candidate_id: int, req: CandidateActionRequest):
    """忽略离职候选，不修改 employees，但写审计。"""
    result = await ignore_departed_candidate(candidate_id, operator=req.operator or "manual", note=req.note or "人工忽略")
    return {"code": 200 if result.get("ok") else 404, "data": result, "message": result.get("message", "")}


@app.post("/api/refresh-balances")
async def api_refresh():
    """启动异步刷新余额任务"""
    task_id = str(uuid.uuid4())[:8]
    asyncio.create_task(refresh_all_balances_async(task_id))
    return {"code": 200, "data": {"task_id": task_id}}


@app.get("/api/refresh-progress")
async def api_refresh_progress(task_id: str):
    """查询刷新进度"""
    return {"code": 200, "data": get_task_progress(task_id)}


# ========== 余额调整 ==========

class AdjustRequest(BaseModel):
    userid: str
    delta: float
    reason: str = ""


@app.post("/api/adjust")
async def api_adjust(req: AdjustRequest):
    """调整单人余额(累加delta)"""
    result = await adjust_balance(req.userid, req.delta, req.reason or "手动调整")
    return {"code": 200 if result.get("success") else 500, "data": result}


class BatchMonthlyRequest(BaseModel):
    month_type: str = "normal"  # normal / special


@app.post("/api/batch-monthly")
async def api_batch_monthly(req: Request):
    """月初批量发放。兼容 JSON body 和 scheduler 的 query 参数。"""
    body = {}
    try:
        body = await req.json()
    except Exception:
        body = {}
    month_type = body.get("month_type") or req.query_params.get("month_type") or "normal"
    result = await batch_monthly_assign(month_type)
    return {"code": 200, "data": result}


@app.post("/api/annual-dept-reset")
async def api_annual_dept_reset(req: Request):
    """每年三月：国网/骑手重置99天，蔬果品类重置52天"""
    body = {}
    try:
        body = await req.json()
    except Exception:
        body = {}
    result = await annual_dept_reset(body)
    return {"code": 200, "data": result}


@app.post("/api/push-dingtalk")
async def api_push_dingtalk():
    """全量推送 leave_balances 到钉钉侧(凌晨3点cron调用,唯一推钉钉入口)"""
    result = await push_balances_to_dingtalk()
    return {"code": 200, "data": result}


@app.post("/api/dept-adjust")
async def api_dept_adjust(req: Request):
    """按部门/分类/人员批量调整额度(cron触发)"""
    body = await req.json()
    # 安全校验: 必须有筛选条件+delta
    if not any(body.get(k) for k in ("depts", "categories", "userids")):
        return {"code": 400, "message": "必须指定 depts/categories/userids 至少一项"}
    if not body.get("delta"):
        return {"code": 400, "message": "delta 不能为0"}
    result = await dept_adjust_batch(body)
    return {"code": 200, "data": result}


# ========== 规则 ==========

@app.get("/api/rules")
async def api_rules():
    rules = await get_quota_rules()
    return {"code": 200, "data": rules}


class RuleUpdateRequest(BaseModel):
    month_type: str
    category: str
    days: int


@app.post("/api/rules")
async def api_update_rule(req: RuleUpdateRequest):
    await update_quota_rule(req.month_type, req.category, req.days)
    return {"code": 200, "message": "规则已更新"}


# ========== 日志 ==========

@app.get("/api/quota-logs")
async def api_quota_logs(limit: int = 50):
    logs = await get_quota_logs(limit)
    return {"code": 200, "data": logs}


@app.get("/api/cron-logs")
async def api_cron_logs(limit: int = 30):
    logs = await get_cron_runs(limit)
    return {"code": 200, "data": logs}


# ========== token状态 ==========

@app.get("/api/token-status")
async def api_token_status():
    return token_manager.get_status() if hasattr(token_manager, "get_status") else {"has_token": token_manager._token is not None}


# ========== 余额快照 ==========

@app.get("/api/snapshots")
async def api_snapshots(limit: int = 20):
    snaps = await get_snapshots(limit)
    return {"code": 200, "data": snaps}


@app.get("/api/snapshots/{batch_id}")
async def api_snapshot_detail(batch_id: str):
    detail = await get_snapshot_detail(batch_id)
    return {"code": 200, "data": detail}


class RollbackRequest(BaseModel):
    batch_id: str


@app.post("/api/rollback")
async def api_rollback(req: RollbackRequest):
    """回滚某次快照(仅恢复本地DB余额,钉钉侧需手动另调)"""
    result = await rollback_snapshot(req.batch_id, operator="manual_rollback")
    if not result.get("ok"):
        return JSONResponse(
            status_code=400,
            content={"code": 400, "data": result, "message": result.get("message", "回滚被拒绝")}
        )
    count = result.get("success", 0)
    return {"code": 200, "data": result, "message": f"已回滚 {count} 人(本地DB),钉钉侧需手动恢复"}


@app.post("/api/cleanup-snapshots")
async def api_cleanup_snapshots():
    """清理过期快照(12小时前),cron每小时调"""
    n = await cleanup_expired_snapshots()
    return {"code": 200, "message": f"已清理{n}条过期快照"}


class RollbackAdjustRequest(BaseModel):
    batch_id: str


@app.post("/api/rollback-adjust")
async def api_rollback_adjust(req: RollbackAdjustRequest):
    """回滚某次调整: 把涉及人员余额恢复到快照值(真正撤销钉钉侧)"""
    result = await rollback_adjustment(req.batch_id)
    if not result.get("ok"):
        return JSONResponse(
            status_code=400,
            content={"code": 400, "data": result, "message": result.get("message", "回滚被拒绝")}
        )
    return {"code": 200, "data": result}


# ========== 自建余额API(宜搭将来对接) ==========
# 这套接口独立于钉钉额度,基于本地leave_balances表
# 宜搭改造时:didMount查余额调GET /api/leave/balance,审批通过扣减调POST /api/leave/deduct

@app.get("/api/leave/balance")
async def api_leave_balance(userid: str, period: str = None):
    """查单人余额(宜搭didMount调用)"""
    bal = await get_leave_balance(userid, period)
    return {"code": 200, "data": bal}


def _parse_oa_leave_range(start_time: str, end_time: str):
    """将首尾均计入的OA时段转换为100倍天数和开始日期。"""
    if not start_time or not end_time:
        raise ValueError("请同时提供公休开始时段和结束时段")
    leave_slots = []
    for label, value in (("开始", start_time), ("结束", end_time)):
        try:
            date_text, half_day = value.split(" ")
            leave_date = datetime.strptime(date_text, "%Y-%m-%d").date()
            if leave_date.isoformat() != date_text or half_day not in ("上午", "下午"):
                raise ValueError
        except ValueError:
            raise ValueError(
                f"公休{label}时段格式错误，请填写有效日期及上午或下午，例如：2026-10-09 上午"
            ) from None
        leave_slots.append((leave_date, 0 if half_day == "上午" else 1))
    (start_date, start_half), (end_date, end_half) = leave_slots
    half_days = (end_date - start_date).days * 2 + end_half - start_half + 1
    if half_days <= 0:
        raise ValueError("公休结束时段不能早于开始时段")
    if (start_date.year, start_date.month) != (end_date.year, end_date.month):
        raise ValueError("公休申请不能跨月，请按月份分别提交")
    return half_days * 50, start_date.isoformat()


@app.get("/api/leave/check")
async def api_leave_check(
    userid: str,
    days: Optional[float] = None,
    period: str = None,
    leave_start_date: Any = None,
    oa_start_time: Optional[str] = None,
    oa_end_time: Optional[str] = None,
):
    """校验公休余额；OA起止时段优先，首尾半天均计入，不允许跨月。"""
    oa_start_time = (oa_start_time or "").strip()
    oa_end_time = (oa_end_time or "").strip()
    if oa_start_time or oa_end_time:
        try:
            days, leave_start_date = _parse_oa_leave_range(oa_start_time, oa_end_time)
        except ValueError as exc:
            return {"code": 400, "data": {"ok": False, "msg": str(exc)}}
        period = leave_start_date[:7]
        # 下月由开始日期路由到预占校验；特殊部门仍查当前余额，避免提前结转。
        if period != datetime.now().strftime("%Y-%m"):
            period = None
    elif days is None:
        return {"code": 400, "data": {
            "ok": False, "msg": "请提供公休天数，或同时提供公休开始时段和结束时段",
        }}

    result = await check_leave_balance_with_future(userid, days, period, leave_start_date)
    if result.get("ok"):
        result["msg"] = ""
    elif result.get("mode") == "future" and "available" in result:
        result["msg"] = (
            f"下月公休额度不足：本次申请{result['need'] / 100:g}天，"
            f"可用{result['available'] / 100:g}天"
        )
    elif "balance" in result:
        result["msg"] = (
            f"公休余额不足：本次申请{result['need'] / 100:g}天，"
            f"可用{result['balance'] / 100:g}天"
        )
    else:
        result["msg"] = result.get("message") or "公休余额校验未通过，请核对申请信息"
    return {"code": 200 if result.get("ok") else 400, "data": result}


class DeductRequest(BaseModel):
    userid: str
    days: float
    reason: str = ""
    ref_id: str = ""
    leave_start_date: Any = None


class LeaveDeductRequest(BaseModel):
    userid: str
    days: Optional[float] = None
    reason: str = ""
    ref_id: str = ""
    leave_start_date: Any = None
    ost: Optional[str] = None
    oet: Optional[str] = None


@app.post("/api/leave/deduct")
async def api_leave_deduct(req: LeaveDeductRequest):
    """审批通过扣减；OA起止时段优先，下月仍写预占而不扣当前月。"""
    days = req.days
    leave_start_date = req.leave_start_date
    ost = (req.ost or "").strip()
    oet = (req.oet or "").strip()
    if ost or oet:
        try:
            days, leave_start_date = _parse_oa_leave_range(ost, oet)
        except ValueError as exc:
            return {"code": 400, "data": {"ok": False, "message": str(exc)}}
    elif days is None:
        return {"code": 400, "data": {
            "ok": False, "message": "请提供公休天数，或同时提供公休开始时段和结束时段",
        }}
    result = await deduct_leave_balance_with_future(
        req.userid, days, req.reason, req.ref_id, leave_start_date
    )
    return {"code": 200 if result["ok"] else 400, "data": result}


@app.post("/api/leave/refund")
async def api_leave_refund(req: DeductRequest):
    """回退余额(撤销/拒绝时调)。优先取消下月预占。"""
    result = await refund_leave_balance_with_future(req.userid, req.days, req.reason, req.ref_id, req.leave_start_date)
    return {"code": 200 if result.get("ok") else 400, "data": result}


class CancellationRefundRequest(BaseModel):
    userid: str
    days: float
    ref_id: str
    period: str
    cancellation_id: str


@app.post('/api/leave/refund-cancelled')
async def api_refund_cancelled(req: CancellationRefundRequest, request: Request):
    """Employee service attests its persisted cancel confirmation; Admin owns ledger checks."""
    from uuid import UUID
    from leaveadmin.database import refund_leave_balance, get_future_reservation_by_ref, cancel_future_reservation
    secret = os.getenv('LEAVEADMIN_CANCELLATION_AUTH', '')
    if (not secret or secret == AUTH_PASSWORD or not hmac.compare_digest(
            request.headers.get('X-Cancellation-Auth', '').encode(), secret.encode())):
        raise HTTPException(status_code=403, detail='销假返还服务凭据无效')
    allowed = os.getenv('LEAVEADMIN_CANCELLATION_USERIDS', '').split(',')
    if req.userid not in allowed:
        raise HTTPException(status_code=403, detail='不在销假返还范围')
    try:
        if not req.ref_id.startswith('employee:'):
            raise ValueError('非员工页原单')
        if str(UUID(req.ref_id[9:])) != req.ref_id[9:] or str(UUID(req.cancellation_id)) != req.cancellation_id:
            raise ValueError('原单或撤销标识格式不符')
        reservation = await get_future_reservation_by_ref(req.ref_id)
        if reservation is not None:
            result = await cancel_future_reservation(
                req.ref_id, 'OA整单撤销返还:' + req.cancellation_id, userid=req.userid,
                cancellation_period=req.period, cancellation_days=req.days)
            if result is None:
                raise ValueError('原预占记录发生变化，未退款')
        else:
            result = await refund_leave_balance(
                req.userid, req.days, 'OA整单撤销返还:' + req.cancellation_id, req.ref_id,
                period=req.period, expected_period=req.period)
    except ValueError as exc:
        return {'code': 409, 'data': {'ok': False, 'message': str(exc)}}
    return {'code': 200 if result.get('ok') else 409, 'data': result}


class ResetRequest(BaseModel):
    userid: str
    days: float
    month_type: str = "normal"


@app.post("/api/leave/reset")
async def api_leave_reset(req: ResetRequest):
    """重置单人余额(月初发放)"""
    result = await reset_leave_balance(req.userid, req.days, req.month_type)
    return {"code": 200, "data": result}


@app.post("/api/apply-future-reservations")
async def api_apply_future_reservations(period: str = None):
    """月初额度初始化后，应用下月公休预占扣减。"""
    result = await apply_future_reservations(period)
    return {"code": 200 if result.get("failed", 0) == 0 else 500, "data": result}


@app.get("/api/future-reservations")
async def api_future_reservations(period: str = None, status: str = None, limit: int = 500):
    """查看次月/指定月份公休预占明细。默认展示下个月全部状态。"""
    data = await list_future_reservations(period, status, limit)
    return {"code": 200, "data": data}

class RetryFutureReservation(BaseModel):
    ref_id: str = Field(min_length=1, max_length=200)
    period: str = Field(pattern=r'^\d{4}-\d{2}$')


@app.post('/api/future-reservations/retry')
async def api_retry_future_reservation(req: RetryFutureReservation):
    from .database import apply_future_reservation, add_cron_run, update_cron_run
    run_id = await add_cron_run('apply_future_reservations', 'running', '单笔失败预占补跑', 1)
    try:
        result = await apply_future_reservation(req.ref_id, req.period, retry_failed=True)
    except Exception:
        await update_cron_run(run_id, 'failed', '单笔补跑异常，请核实原单；未自动重试')
        raise
    await update_cron_run(run_id, 'success' if result.get('ok') else 'failed',
                          json.dumps({'ref_id': req.ref_id, 'period': req.period, 'result': result}, ensure_ascii=False),
                          total=1, success=int(bool(result.get('ok') and not result.get('skipped'))),
                          failed=int(not result.get('ok')), skipped=int(bool(result.get('skipped'))))
    return JSONResponse(status_code=200 if result.get('ok') else 409,
                        content={'code': 200 if result.get('ok') else 409, 'data': result})



@app.get("/api/leave/all")
async def api_leave_all(period: str = None):
    """查全员余额"""
    data = await get_all_leave_balances(period)
    return {"code": 200, "data": data, "total": len(data)}


@app.get("/api/leave/transactions")
async def api_leave_transactions(userid: str, limit: int = 50):
    """查某人余额变更流水"""
    data = await get_balance_transactions(userid, limit)
    return {"code": 200, "data": data}


@app.get("/api/leave/operation-evidence")
async def api_leave_operation_evidence(ref_id: str):
    """只读返回原单证据；查到记录不等于已核实或可以执行扣返。"""
    if not ref_id or ref_id != ref_id.strip():
        raise HTTPException(status_code=400, detail="ref_id不能为空或含首尾空白")
    evidence = await get_leave_operation_evidence(ref_id)
    return {"code": 200, "data": evidence}


def require_attendance_credential(request: Request):
    secret = os.getenv('LEAVEADMIN_ATTENDANCE_AUTH', '')
    if not secret or secret == AUTH_PASSWORD or not hmac.compare_digest(
            request.headers.get('X-Attendance-Auth', '').encode(), secret.encode()):
        raise HTTPException(status_code=403, detail='登记服务凭据无效')


@app.get('/api/leave/approval-detail')
async def api_leave_approval_detail(instance_id: str, request: Request,
                                   process_code: str = '', event_id: str = '', corp_id: str = ''):
    # 查询不再借用登记单号；非旧试点实例须受信Worker凭据、事件范围和人员范围。
    from leaveadmin.attendance_registration import (
        fetch_approval, require_attendance_scope, require_scoped_person)
    try:
        scoped = require_attendance_scope(instance_id=instance_id, process_code=process_code,
                                          event_id=event_id, corp_id=corp_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail='审批不在当前授权查询范围') from None
    if scoped:
        require_attendance_credential(request)
    try:
        response = await fetch_approval(instance_id)
    except Exception:
        raise HTTPException(status_code=502, detail='企业应用审批查询失败') from None
    if scoped:
        try:
            require_scoped_person(response)
        except PermissionError:
            raise HTTPException(status_code=403, detail='休假人不在授权查询范围') from None
        except (ValueError, KeyError, TypeError):
            raise HTTPException(status_code=409, detail='审批表单无法按公休契约核实') from None
    return {'code': 200, 'data': {'source': 'enterprise_app',
            'instance_id': instance_id, 'response': response}}


class ManualAttendanceRequest(BaseModel):
    instance_id: str
    business_id: str
    ref_id: str
    jump_url: str = ''
    process_code: str = ''
    event_id: str = ''


@app.post('/api/leave/attendance/register-manual')
async def api_register_manual_attendance(req: ManualAttendanceRequest, request: Request):
    """兼容旧单试点；连续处理必须启用模板/人员范围并使用独立服务凭据。"""
    corp_id = os.getenv('LEAVEADMIN_ATTENDANCE_CORP_ID', '')
    if not corp_id:
        raise HTTPException(status_code=503, detail='假勤登记未启用')
    require_attendance_credential(request)
    from leaveadmin.attendance_registration import register_manual_leave
    try:
        result = await register_manual_leave(corp_id=corp_id, instance_id=req.instance_id,
            business_id=req.business_id, ref_id=req.ref_id, jump_url=req.jump_url,
            process_code=req.process_code, event_id=req.event_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail='审批或人员不在授权处理范围') from None
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=409, detail='审批或原扣核验未通过，未确认登记成功') from None
    except Exception:
        # 发生异常可能已有发送占位，调用者应查记录而非换号重发。
        raise HTTPException(status_code=502, detail='登记结果未确认，请核查原单记录') from None
    return {'code': 200, 'data': result}

class TerminalLeaveRequest(ManualAttendanceRequest):
    observation: str


@app.post('/api/leave/release-terminal')
async def api_release_terminal(req: TerminalLeaveRequest, request: Request):
    require_attendance_credential(request)
    corp_id = os.getenv('LEAVEADMIN_ATTENDANCE_CORP_ID', '')
    if not corp_id:
        raise HTTPException(status_code=503, detail='终态处理未启用')
    from leaveadmin.attendance_registration import release_terminal_leave
    try:
        result = await release_terminal_leave(corp_id=corp_id, instance_id=req.instance_id,
            business_id=req.business_id, ref_id=req.ref_id, process_code=req.process_code,
            event_id=req.event_id, observation=req.observation)
    except PermissionError:
        raise HTTPException(status_code=403, detail='审批或人员不在授权处理范围') from None
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=409, detail='终态或原扣无法核实，转人工处理') from None
    except Exception:
        raise HTTPException(status_code=502, detail='终态返还结果未确认，请核查原单') from None
    return {'code': 200, 'data': result}



# ========== 定时任务管理 ==========

@app.get("/api/tasks")
async def api_get_tasks():
    tasks = await get_scheduled_tasks()
    return {"code": 200, "data": tasks}


class TaskRequest(BaseModel):
    name: str
    task_type: str
    cron_expr: str
    config: str = "{}"


@app.post("/api/tasks")
async def api_add_task(req: TaskRequest):
    task_id = await add_scheduled_task(req.name, req.task_type, req.cron_expr, req.config)
    return {"code": 200, "message": "已添加,约30秒后自动生效"}


@app.put("/api/tasks/{task_id}")
async def api_update_task(task_id: int, req: TaskRequest):
    await update_scheduled_task(task_id, name=req.name, cron_expr=req.cron_expr, config=req.config)
    return {"code": 200, "message": "已更新,约30秒后自动生效"}


class TaskToggleRequest(BaseModel):
    enabled: bool


@app.post("/api/tasks/{task_id}/toggle")
async def api_toggle_task(task_id: int, req: TaskToggleRequest):
    await update_scheduled_task(task_id, enabled=req.enabled)
    return {"code": 200, "message": "已" + ("启用" if req.enabled else "禁用")}


@app.delete("/api/tasks/{task_id}")
async def api_delete_task(task_id: int):
    await delete_scheduled_task(task_id)
    return {"code": 200, "message": "已删除"}


class TaskRunRequest(BaseModel):
    task_id: int


@app.post("/api/tasks/run")
async def api_run_task(req: TaskRunRequest):
    """手动触发定时任务(立即执行)"""
    tasks = await get_scheduled_tasks()
    task = next((t for t in tasks if t["id"] == req.task_id), None)
    if not task:
        return {"code": 404, "message": "任务不存在"}
    ttype = task["task_type"]
    cmd = ["curl", "-s", "-X", "POST", "-H", f"X-Auth:{AUTH_PASSWORD}"]
    if ttype == "refresh_all":
        path = "/api/refresh-balances"
    elif ttype == "cleanup_snapshots":
        path = "/api/cleanup-snapshots"
    elif ttype == "monthly_assign":
        path = "/api/batch-monthly"
    elif ttype == "apply_future_reservations":
        path = "/api/apply-future-reservations"
    elif ttype == "sync_contacts":
        path = "/api/sync"
    elif ttype == "departed_scan":
        path = "/api/departed-candidates/scan"
        cmd += ["-H", "Content-Type:application/json", "-d", task.get("config") or "{}"]
    elif ttype == "push_dingtalk":
        path = "/api/push-dingtalk"
    elif ttype == "annual_dept_reset":
        path = "/api/annual-dept-reset"
    elif ttype == "dingpan_backup":
        import subprocess
        subprocess.Popen(
            [sys.executable, str(RUNNER_SCRIPT)],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"code": 200, "message": "已触发钉盘备份"}
    elif ttype == "dept_adjust":
        path = "/api/dept-adjust"
        cmd += ["-H", "Content-Type:application/json", "-d", task.get("config") or "{}"]
    else:
        return {"code": 400, "message": "不支持手动触发此类型"}
    import subprocess
    cmd += [f"http://localhost:18001{path}"]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"code": 200, "message": "已触发"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("leaveadmin.main:app", host="0.0.0.0", port=18001, reload=False)
