"""Internal annual ledger API. All routes use the existing LA X-Auth boundary."""
from __future__ import annotations

import os
from typing import Literal

from fastapi import APIRouter, Depends

from leaveadmin import annual_round2
from leaveadmin.annual_admin import _connection, _require_admin, _require_schema, _write_transaction, _year


def _require_enabled():
    if os.getenv("LEAVEADMIN_ANNUAL_LEDGER") != "1":
        annual_round2._fail(404, "annual_ledger_disabled", "年假联动账本未启用")


router = APIRouter(prefix="/api/leave/annual", dependencies=[Depends(_require_admin), Depends(_require_enabled)])


def _require_id(value, field: str):
    if not annual_round2.valid_ledger_id(value) or (field == "request_id" and "/" in value):
        annual_round2._fail(422, "invalid_request", f"{field} 无效")


@router.get("/balance")
async def balance(userid: str):
    _require_id(userid, "userid")
    async with _connection() as db:
        await _require_schema(db)
        period = f"{annual_round2.current_period()['year']:04d}"
        row = await annual_round2.balance_row(db, period, userid)
        units = None
        if row is not None:
            if not annual_round2._exact_balance(row["balance"]):
                annual_round2._ledger_invalid()
            units = int(row["balance"])
    return {"code": 200, "data": {"userid": userid, "period": period, "remaining_units": units}}


@router.get("/requests/{request_id}")
async def request_receipt(request_id: str):
    _require_id(request_id, "request_id")
    async with _connection() as db:
        await _require_schema(db)
        receipt = await annual_round2.business_request(db, request_id)
    if receipt is None:
        annual_round2._fail(404, "reservation_not_found", "未找到原年假预占")
    return {"code": 200, "data": receipt}


@router.post("/{action}")
async def transition(action: Literal["reserve", "settle", "release", "refund"], payload: dict):
    request_id, userid, period, units = (payload.get(key) for key in ("request_id", "userid", "period", "amount_units"))
    _require_id(request_id, "request_id")
    _require_id(userid, "userid")
    if not isinstance(period, str) or type(units) is not int or not 0 < units <= annual_round2.MAX_EXACT_UNITS:
        annual_round2._fail(422, "invalid_request", "年假账期或金额无效")
    identity = dict(request_id=request_id, userid=userid, period=_year(period), amount_units=units)
    async with _write_transaction() as db:
        receipt = await annual_round2.business_transition(db, action, identity)
    return {"code": 200, "data": receipt}
