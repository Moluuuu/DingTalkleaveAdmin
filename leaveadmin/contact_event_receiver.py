"""Authenticated, durable personnel notifications from the foundation service."""
import hmac
import os
import sqlite3
import re
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from leaveadmin.contact_event_store import ContactEventConflict, apply_contact_event
CONTACT_EVENT_PATH = "/api/internal/contacts/user-left"
router = APIRouter()


class ContactLeftEvent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    event_type: Literal["user_leave_org", "user_add_org", "user_modify_org"]
    event_id: str = Field(min_length=1, max_length=256, pattern=r"^\S+$")
    corp_id: str = Field(min_length=1, max_length=256, pattern=r"^\S+$")
    userid: str = Field(min_length=1, max_length=256, pattern=r"^\S+$")
    occurred_at: str = Field(min_length=1, max_length=64)

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value):
            raise ValueError("invalid_timestamp")
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value


def require_contact_event_auth(request: Request):
    token = os.getenv("LEAVEADMIN_CONTACT_EVENTS_TOKEN", "")
    corp_id = os.getenv("LEAVEADMIN_CONTACT_EVENTS_CORP_ID", "")
    if not token.strip() or not corp_id.strip():
        raise HTTPException(status_code=503, detail="contact_events_disabled")
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")
    return corp_id


@router.post(CONTACT_EVENT_PATH)
async def receive_user_left(request: Request, corp_id: str = Depends(require_contact_event_auth)):
    # Parse after authentication; validation details must not echo personnel data.
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid_event") from None
    event_type = payload.get("event_type") if isinstance(payload, dict) else None
    if isinstance(event_type, str) and event_type.startswith("org_dept_"):
        raise HTTPException(status_code=400, detail="department_events_not_subscribed")
    if isinstance(event_type, str) and event_type not in {"user_leave_org", "user_add_org", "user_modify_org"}:
        raise HTTPException(status_code=400, detail="unsupported_event_type")
    try:
        event = ContactLeftEvent.model_validate(payload)
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail="invalid_event") from None
    if event.corp_id != corp_id:
        raise HTTPException(status_code=403, detail="corp_mismatch")
    try:
        return await apply_contact_event(event.model_dump())
    except ContactEventConflict:
        raise HTTPException(status_code=409, detail="contact_event_conflict") from None
    except ValueError:
        raise HTTPException(status_code=503, detail="contact_projection_unavailable") from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="contact_event_storage_error") from None
