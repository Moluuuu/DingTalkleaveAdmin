"""LA holiday-comp administration: read-only month console, batch retry, adjustments.

Mounted behind main's X-Auth middleware. The shared-admin password is the only
authentication and the audit row records that as ``admin-password`` instead of
pretending to be a DingTalk identity. Writes also require the holiday ledger
switch, a same-origin browser request and an explicit preview digest.
"""
from __future__ import annotations

import hmac
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from leaveadmin import database
from leaveadmin.env import admin_password
from leaveadmin.holiday_api import enabled
from leaveadmin.holiday_ledger import HolidayLedger, HolidayLedgerError

LOG = logging.getLogger(__name__)
ACTOR = "shared-admin"
AUTH_TYPE = "admin-password"
router = APIRouter(prefix="/api/admin/holiday")

_NOT_FOUND = {"rule_not_found"}
_CONFLICT = {
    "window_closed", "insufficient_balance", "trusted_coverage_missing",
    "preview_stale", "idempotency_conflict", "holiday_ledger_disabled", "manual_schema_required",
}
_UNPROCESSABLE = {
    "invalid_reason", "invalid_adjustment", "invalid_half_days", "invalid_id",
    "invalid_period", "not_granted", "invalid_timestamp", "invalid_request",
}


def _fail(status: int, code: str, message: str) -> None:
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def _status(code: str) -> int:
    if code in _NOT_FOUND:
        return 404
    if code in _CONFLICT:
        return 409
    return 422


def _reject(exc: HolidayLedgerError, endpoint: str) -> JSONResponse:
    if exc.code in _NOT_FOUND | _CONFLICT | _UNPROCESSABLE:
        return JSONResponse(status_code=_status(exc.code), content={"detail": {"code": exc.code}})
    LOG.error("holiday_admin unexpected ledger code endpoint=%s code=%s", endpoint, exc.code)
    return JSONResponse(status_code=500, content={"detail": {"code": "internal_error"}})


def _ledger() -> HolidayLedger:
    return HolidayLedger(database.DB_PATH)


def _month(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value):
        _fail(422, "invalid_period", "月份必须为 YYYY-MM")
    return value


async def _require_admin(request: Request) -> None:
    # Same shared-admin boundary as main and the annual console.
    supplied = request.headers.get("X-Auth", "").encode("utf-8")
    if not hmac.compare_digest(supplied, admin_password().encode("utf-8")):
        _fail(401, "unauthorized", "未授权")


# Keep the boundary even when this router is mounted in isolation.
router.dependencies.append(Depends(_require_admin))


def _same_origin(request: Request) -> None:
    origin = request.headers.get('origin') or request.headers.get('referer') or ''
    try:
        source = urlsplit(origin)
        target = request.url
        if (source.scheme, source.netloc.lower()) == (target.scheme, target.netloc.lower()):
            return
    except ValueError:
        pass
    _fail(403, 'cross_origin_write', '写操作必须来自同源页面')


def _require_write(request: Request) -> None:
    _same_origin(request)
    if not enabled():
        _fail(409, "holiday_ledger_disabled", "调休账本当前关闭，只允许查账")


def _object(payload: Any) -> dict:
    if not isinstance(payload, dict):
        _fail(422, "invalid_request", "请求体必须为 JSON 对象")
    return payload


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value or value != value.strip():
        _fail(422, "invalid_request", f"{key} 必须为非空文本")
    return value


def _data(payload: dict) -> dict:
    return {"code": 200, "data": payload}


@router.get("/months/{period}")
def month_view(period: str):
    try:
        return _data({**_ledger().month_view(_month(period)), 'ledger_enabled': enabled()})
    except HolidayLedgerError as exc:
        return _reject(exc, "month_view")
    except Exception:
        LOG.exception("holiday_admin unexpected error endpoint=month_view")
        return JSONResponse(status_code=500, content={"detail": {"code": "internal_error"}})


@router.post("/batches/{holiday_id}/retry")
def retry_batch(holiday_id: str, request: Request, payload: Any = Body(None)):
    _require_write(request)
    try:
        body = _object(payload)
        result = _ledger().retry_grant(holiday_id, body.get("reason"), ACTOR, AUTH_TYPE)
    except HolidayLedgerError as exc:
        return _reject(exc, "batch_retry")
    except Exception:
        LOG.exception("holiday_admin unexpected error endpoint=batch_retry")
        return JSONResponse(status_code=500, content={"detail": {"code": "internal_error"}})
    return _data(result)


@router.post("/adjustments/preview")
def adjustment_preview(request: Request, payload: Any = Body(None)):
    _require_write(request)
    try:
        body = _object(payload)
        return _data(_ledger().adjust_preview(
            _text(body, "userid"), body.get("period"), body.get("mode"), body.get("half_days"),
        ))
    except HolidayLedgerError as exc:
        return _reject(exc, "adjustment_preview")
    except Exception:
        LOG.exception("holiday_admin unexpected error endpoint=adjustment_preview")
        return JSONResponse(status_code=500, content={"detail": {"code": "internal_error"}})


@router.post("/adjustments/confirm")
def adjustment_confirm(request: Request, payload: Any = Body(None)):
    _require_write(request)
    try:
        body = _object(payload)
        return _data(_ledger().adjust_confirm(
            _text(body, "operation_id"), _text(body, "userid"), body.get("period"),
            body.get("mode"), body.get("half_days"), _text(body, "reason"), body.get("digest"),
            ACTOR, AUTH_TYPE,
        ))
    except HolidayLedgerError as exc:
        return _reject(exc, "adjustment_confirm")
    except Exception:
        LOG.exception("holiday_admin unexpected error endpoint=adjustment_confirm")
        return JSONResponse(status_code=500, content={"detail": {"code": "internal_error"}})
