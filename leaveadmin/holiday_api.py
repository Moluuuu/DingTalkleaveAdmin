"""Local HTTP v1 for the holiday-comp ledger.

Only the catalog is accessible while ``LEAVEADMIN_HOLIDAY_LEDGER`` is off.
Tables are created by the application lifespan, never from a request path.
Authentication is the existing ``X-Auth`` middleware in
:mod:`leaveadmin.main`; this module adds no exception and exposes neither
freezing nor batch granting. Handlers are synchronous so FastAPI runs their
SQLite work on the threadpool instead of the event loop.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from leaveadmin import database
from leaveadmin.holiday_ledger import HolidayLedger, HolidayLedgerError

LOG = logging.getLogger(__name__)
ENABLE_ENV = "LEAVEADMIN_HOLIDAY_LEDGER"
router = APIRouter(prefix="/api/leave/holiday")

_NOT_FOUND = {"rule_not_found", "reservation_not_found", "holiday_ledger_disabled"}
_UNPROCESSABLE = {
    "invalid_request", "invalid_id", "invalid_period", "invalid_half_days",
    "invalid_timestamp", "invalid_rule",
}
_CONFLICT = {
    "idempotency_conflict", "invalid_transition", "window_closed",
    "insufficient_balance", "grant_in_progress", "trusted_coverage_missing",
}
_STABLE = _NOT_FOUND | _UNPROCESSABLE | _CONFLICT
_IDENTITY_KEYS = ("request_id", "userid", "period", "half_days")


def enabled() -> bool:
    return os.getenv(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def initialize() -> None:
    """Create the ledger tables once, from the application lifespan."""
    HolidayLedger(database.DB_PATH).initialize_schema()


def _status(code: str) -> int:
    if code in _NOT_FOUND:
        return 404
    if code in _UNPROCESSABLE:
        return 422
    return 409


def _disabled() -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": {"code": "holiday_ledger_disabled"}})


def _reject(exc: HolidayLedgerError, endpoint: str) -> JSONResponse:
    if exc.code in _STABLE:
        return JSONResponse(status_code=_status(exc.code), content={"detail": {"code": exc.code}})
    LOG.error("holiday_api unexpected ledger code endpoint=%s code=%s", endpoint, exc.code)
    return _internal()


def _internal() -> JSONResponse:
    return JSONResponse(status_code=500, content={"detail": {"code": "internal_error"}})


def _data(payload) -> dict:
    return {"code": 200, "data": payload}


def _ledger() -> HolidayLedger:
    return HolidayLedger(database.DB_PATH)

def _object(payload) -> dict:
    if not isinstance(payload, dict):
        raise HolidayLedgerError("invalid_request")
    return payload


def _identity(body: dict) -> tuple[str, str, int]:
    """The immutable triple is mandatory on every HTTP transition."""
    for key in _IDENTITY_KEYS:
        if body.get(key) is None:
            raise HolidayLedgerError("invalid_request")
    return body["userid"], body["period"], body["half_days"]


def _moment(value) -> datetime:
    if not isinstance(value, str):
        raise HolidayLedgerError("invalid_timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise HolidayLedgerError("invalid_timestamp") from None


def _receipt(receipt) -> dict:
    return {
        "request_id": receipt.request_id,
        "userid": receipt.userid,
        "period": receipt.period,
        "half_days": receipt.half_days,
        "state": receipt.state,
        "allocations": [[holiday, half_days] for holiday, half_days in receipt.allocations],
    }


@router.get("/catalog")
def get_catalog():
    try:
        return _data({"items": _ledger().catalog(), "ledger_enabled": enabled()})
    except Exception:
        LOG.exception("holiday_api unexpected error endpoint=catalog_read")
        return _internal()


@router.post("/catalog")
def publish_catalog_rule(payload: Any = Body(None)):
    try:
        body = _object(payload)
        return _data(_ledger().publish_catalog_rule(
            body.get("holiday_id"), body.get("name"), body.get("date"),
            body.get("advance_days"), body.get("quota_half_days", 2), body.get("actor_id"),
        ))
    except HolidayLedgerError as exc:
        return _reject(exc, "catalog_publish")
    except Exception:
        LOG.exception("holiday_api unexpected error endpoint=catalog_publish")
        return _internal()


@router.get("/availability")
def availability(userid: str, period: str):
    if not enabled():
        return _disabled()
    try:
        return _data(_ledger().availability(userid, period))
    except HolidayLedgerError as exc:
        return _reject(exc, "availability")
    except Exception:
        LOG.exception("holiday_api unexpected error endpoint=availability")
        return _internal()


@router.post("/rules")
def register_rule(payload: Any = Body(None)):
    if not enabled():
        return _disabled()
    try:
        body = _object(payload)
        _ledger().register_rule(
            body.get("holiday_id"), body.get("period"),
            _moment(body.get("opens_at")), _moment(body.get("cutoff_at")),
            body.get("quota_half_days"),
        )
    except HolidayLedgerError as exc:
        return _reject(exc, "rules")
    except Exception:
        LOG.exception("holiday_api unexpected error endpoint=rules")
        return _internal()
    return _data({"holiday_id": body["holiday_id"]})


@router.post("/reserve")
def reserve(payload: Any = Body(None)):
    if not enabled():
        return _disabled()
    try:
        body = _object(payload)
        receipt = _ledger().reserve(
            body.get("request_id"), body.get("userid"), body.get("period"), body.get("half_days"),
        )
    except HolidayLedgerError as exc:
        return _reject(exc, "reserve")
    except Exception:
        LOG.exception("holiday_api unexpected error endpoint=reserve")
        return _internal()
    return _data(_receipt(receipt))


def _transition(endpoint: str, action):
    def handler(payload: Any = Body(None)):
        if not enabled():
            return _disabled()
        try:
            body = _object(payload)
            receipt = action(_ledger(), body.get("request_id"), _identity(body))
        except HolidayLedgerError as exc:
            return _reject(exc, endpoint)
        except Exception:
            LOG.exception("holiday_api unexpected error endpoint=%s", endpoint)
            return _internal()
        return _data(_receipt(receipt))
    return handler


router.post("/settle")(_transition(
    "settle", lambda ledger, request_id, expected: ledger.settle(request_id, expected=expected)))
router.post("/release")(_transition(
    "release", lambda ledger, request_id, expected: ledger.release(request_id, expected=expected)))
router.post("/refund")(_transition(
    "refund", lambda ledger, request_id, expected: ledger.refund(request_id, expected=expected)))


@router.get("/requests/{request_id}")
def get_request(request_id: str):
    if not enabled():
        return _disabled()
    try:
        receipt = _ledger().receipt(request_id)
    except HolidayLedgerError as exc:
        return _reject(exc, "read")
    except Exception:
        LOG.exception("holiday_api unexpected error endpoint=read")
        return _internal()
    return _data(_receipt(receipt))