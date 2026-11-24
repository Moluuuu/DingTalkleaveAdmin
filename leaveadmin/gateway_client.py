"""Read-only gateway access; HMAC contract from identity-worker/gateway_client.py."""
import hashlib
import hmac
import logging
import os
import secrets
import time
from urllib.parse import quote
import httpx

LOG = logging.getLogger('leaveadmin.gateway_client')


def _config():
    base = (os.getenv("GATEWAY_BASE_URL") or "").strip()
    client_id = (os.getenv("GATEWAY_CLIENT_ID") or "").strip()
    secret = (os.getenv("GATEWAY_CLIENT_SECRET") or "").strip()
    if not base or not client_id or not secret:
        LOG.error('gateway_not_configured missing=%s', ','.join(
            name for name, value in (
                ('GATEWAY_BASE_URL', base),
                ('GATEWAY_CLIENT_ID', client_id),
                ('GATEWAY_CLIENT_SECRET', secret),
            ) if not value))
        raise ValueError("gateway_not_configured")
    return base.rstrip("/"), client_id, secret


def _headers(method, path, client_id, secret, body=b""):
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(8)
    digest = hashlib.sha256(body).hexdigest()
    message = "\n".join((method.upper(), path, timestamp, nonce, digest))
    signature = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return {"X-Client-Id": client_id, "X-Timestamp": timestamp,
            "X-Nonce": nonce, "X-Signature": signature}


async def _get(http, path, params=None):
    base, client_id, secret = _config()
    url = base + path
    headers = _headers("GET", httpx.URL(url).path, client_id, secret)
    log_path = "/contacts/users/{userid}" if path.startswith("/contacts/users/") else path
    try:
        response = await http.get(url, params=params, headers=headers)
    except httpx.RequestError as error:
        LOG.warning('gateway_transport_error path=%s type=%s', log_path, type(error).__name__)
        raise ValueError("gateway_transport_error") from None
    if response.status_code != 200:
        LOG.warning('gateway_http_error path=%s status=%s', log_path, response.status_code)
        raise ValueError("gateway_http_%s" % response.status_code)
    try:
        return response.json()
    except ValueError:
        LOG.warning('gateway_bad_envelope path=%s status=%s', log_path, response.status_code)
        raise ValueError("gateway_bad_envelope") from None


def _validate_user(data):
    if (not isinstance(data, dict) or not isinstance(data.get("userid"), str)
            or not data["userid"] or not isinstance(data.get("name"), str)
            or data.get("status") not in ("active", "resigned")
            or "deleted_at" not in data or "hired_date" not in data
            or not isinstance(data.get("dept_ids"), list)
            or any(type(value) is not int for value in data["dept_ids"])):
        raise ValueError("gateway_bad_contact")
    return data


async def departments(http):
    data = await _get(http, "/contacts/departments")
    if not isinstance(data, list) or any(
            not isinstance(item, dict) or type(item.get("dept_id")) is not int
            or "parent_id" not in item or "deleted_at" not in item
            or not isinstance(item.get("name"), str) for item in data):
        raise ValueError("gateway_bad_departments")
    return data


async def users(http, cursor=None):
    params = {"limit": 200}
    if cursor is not None:
        params["cursor"] = cursor
    data = await _get(http, "/contacts/users", params=params)
    if (not isinstance(data, dict) or not isinstance(data.get("items"), list)
            or "next_cursor" not in data
            or (data["next_cursor"] is not None
                and (not isinstance(data["next_cursor"], str) or not data["next_cursor"]))):
        raise ValueError("gateway_bad_contacts_page")
    for item in data["items"]:
        _validate_user(item)
    return data


async def user(http, userid):
    data = _validate_user(await _get(http, "/contacts/users/" + quote(userid, safe="")))
    if data["userid"] != userid:
        raise ValueError("gateway_contact_mismatch")
    return data


async def approval(http, instance_id):
    data = await _get(http, "/approvals/" + quote(instance_id, safe=""))
    if (not isinstance(data, dict) or type(data.get("success")) is not bool
            or (data["success"] and not isinstance(data.get("result"), dict))):
        raise ValueError("gateway_bad_envelope")
    return data
