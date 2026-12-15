from __future__ import annotations

import hmac
import os
import secrets
from datetime import datetime, timezone
from html import escape
from typing import List, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic
from pydantic import EmailStr

from .db import session_scope
from .repositories.api_keys import ApiKeysRepository, connector_channel
from .repositories.tenants import TenantsRepository
from .mw.tenant import integration_access_mode
from .services import seller_memberships as sellers


_SHOW_INTERNAL = os.getenv("DOCS_INTERNAL", "0") == "1"
_basic = HTTPBasic(auto_error=False, realm="Core operator")
_demo_secret = secrets.token_bytes(32)


def _demo_mode() -> bool:
    return os.getenv("ENV") in {"dev", "test"}


async def _operator_secret(request: Request) -> bytes:
    request.state.operator_panel = True
    if _demo_mode():
        return _demo_secret

    password = os.getenv("CORE_OPERATOR_PASSWORD")
    if not password or not password.strip():
        raise HTTPException(status_code=404, detail="Not Found")

    credentials = await _basic(request)
    if (
        credentials is None
        or credentials.username != "operator"
        or not secrets.compare_digest(credentials.password.encode(), password.encode())
    ):
        raise HTTPException(
            status_code=401,
            detail="Operator credentials required",
            headers={"WWW-Authenticate": 'Basic realm="Core operator"'},
        )
    return password.encode()


def _csrf_token(secret: bytes) -> str:
    return hmac.digest(secret, b"core-operator-csrf", "sha256").hex()


def _csrf_field(secret: bytes) -> str:
    return f"<input type='hidden' name='csrf_token' value='{_csrf_token(secret)}'/>"


def _verify_csrf(
    request: Request,
    csrf_token: str = Form(default=""),
    secret: bytes = Depends(_operator_secret),
) -> None:
    # Preserve direct HTTP calls in the synthetic test environment.
    if os.getenv("ENV") == "test" and not csrf_token and not any(
        name in request.headers for name in ("origin", "referer", "sec-fetch-site")
    ):
        return
    if not secrets.compare_digest(csrf_token.encode(), _csrf_token(secret).encode()):
        raise HTTPException(status_code=403, detail="Invalid operator form token")


def _key_reference(key: str, secret: bytes) -> str:
    return hmac.digest(secret, b"core-operator-key:" + key.encode(), "sha256").hex()


router = APIRouter(include_in_schema=_SHOW_INTERNAL, dependencies=[Depends(_operator_secret)])


@router.get("/admin", response_class=HTMLResponse)
def admin_index() -> str:
    webhooks_link = "<li><a href='/admin/webhooks'>Webhooks</a></li>" if _demo_mode() else ""
    return (
        "<!doctype html>"
        "<html><head><meta charset='utf-8'><title>Admin portal</title>"
        "<style>body{font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,Arial;padding:24px;}"
        "h1{margin:0 0 12px;}ul{line-height:1.8}</style>"
        "</head><body>"
        "<h1>Admin portal</h1>"
        "<p>Навигация:</p>"
        "<ul>"
        "<li><a href='/metrics'>/metrics</a></li>"
        "<li><a href='/healthz'>/healthz</a></li>"
        "<li><a href='/readyz'>/readyz</a></li>"
        "<li><a href='/admin/keys'>API Keys</a></li>"
        "<li><a href='/admin/tenants'>Tenants</a></li>"
        f"{webhooks_link}"
        "<li><a href='/admin/audit'>Audit Logs</a></li>"
        "</ul>"
        "</body></html>"
    )


@router.get("/admin/keys", response_class=HTMLResponse)
def admin_keys(secret: bytes = Depends(_operator_secret)) -> str:
    with session_scope() as s:
        repo = ApiKeysRepository(s)
        keys: List[dict] = repo.list_all()
        tenants = TenantsRepository(s).list_all()
    csrf = _csrf_field(secret)
    rows = "".join(
        f"<tr><td>{escape(k['key']) if _demo_mode() else '••••'}</td><td>{escape(k['role'])}</td><td>{escape(k.get('tenant_id') or '')}</td><td>{'yes' if k['enabled'] else 'no'}</td>"
        f"<td><form method='post' action='/admin/keys/disable'><input type='hidden' name='key' value='{_key_reference(k['key'], secret)}'/>{csrf}"
        f"<button {'disabled' if not k['enabled'] else ''}>Disable</button></form></td></tr>"
        for k in keys
    )
    tenant_options = "".join(f"<option value='{escape(t['id'])}'>{escape(t['id'])}</option>" for t in tenants)
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>API Keys</title></head><body>"
        "<h1>API Keys</h1>"
        f"<form method='post' action='/admin/keys/create'>{csrf}"
        "Role: <select name='role'><option>read</option><option>write</option><option>readwrite</option><option>connector</option></select>"
        " Connector channel: <input name='channel' maxlength='48'/>"
        " Tenant: <select name='tenant_id'><option value=''>-</option>" + tenant_options + "</select>"
        "<button>Create</button></form>"
        "<table border='1' cellspacing='0' cellpadding='6'><thead><tr><th>Key</th><th>Role</th><th>Tenant</th><th>Enabled</th><th>Actions</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
        "<p><a href='/admin'>Back</a></p>"
        "</body></html>"
    )


@router.post("/admin/keys/create", dependencies=[Depends(_verify_csrf)])
def admin_keys_create(role: str = Form(...), tenant_id: str = Form(default=""), channel: str = Form(default="")):
    from .services.saas_legal import require_store_policy

    key = secrets.token_urlsafe(24)
    if role == "connector":
        role = f"connector:{channel}"
        if connector_channel(role) is None:
            raise HTTPException(status_code=422, detail="invalid_connector_channel")
    with session_scope() as s:
        scoped_connector = connector_channel(role) is not None
        if scoped_connector or integration_access_mode() == "saas":
            if not scoped_connector and role not in {"read", "write", "readwrite"}:
                raise HTTPException(status_code=422, detail="invalid_role")
            if not tenant_id or not TenantsRepository(s).is_enabled(tenant_id):
                raise HTTPException(status_code=422, detail="active_tenant_required")
            require_store_policy(tenant_id)
        repo = ApiKeysRepository(s)
        repo.create(key, role, tenant_id or None)
        s.commit()
    if _demo_mode():
        return RedirectResponse(url="/admin/keys", status_code=303)
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><title>API key created</title>"
        f"<h1>API key created</h1><p><code>{escape(key)}</code></p>"
        "<p><a href='/admin/keys'>Back to API Keys</a></p>"
    )


@router.post("/admin/keys/disable", dependencies=[Depends(_verify_csrf)])
def admin_keys_disable(key: str = Form(...), secret: bytes = Depends(_operator_secret)):
    with session_scope() as s:
        repo = ApiKeysRepository(s)
        for entry in repo.list_all():
            if secrets.compare_digest(_key_reference(entry["key"], secret).encode(), key.encode()):
                repo.set_enabled(entry["key"], False)
                break
        else:
            raise HTTPException(status_code=404, detail="API key not found")
        s.commit()
    return RedirectResponse(url="/admin/keys", status_code=303)


@router.get("/admin/audit", response_class=HTMLResponse)
def admin_audit(
    level: Optional[str] = None,
    status: Optional[int] = None,
    path: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    page: int = 1,
    limit: int = 100,
) -> HTMLResponse:
    from sqlalchemy import MetaData, Table, select

    def _parse_dt(value: str) -> datetime:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    page = max(1, page)
    limit = max(1, min(500, limit))

    with session_scope() as s:
        t = Table("audit_logs", MetaData(), autoload_with=s.bind)
        stmt = select(t)
        if level:
            stmt = stmt.where(t.c.level == level)
        if status is not None:
            stmt = stmt.where(t.c.status == status)
        if path:
            stmt = stmt.where(t.c.path.ilike(f"%{path}%"))
        if since:
            try:
                stmt = stmt.where(t.c.created_at >= _parse_dt(since))
            except Exception:
                pass
        if until:
            try:
                stmt = stmt.where(t.c.created_at <= _parse_dt(until))
            except Exception:
                pass

        # Выбираем на один больше для определения наличия следующей страницы
        offset = (page - 1) * limit
        rows = s.execute(
            stmt.order_by(t.c.created_at.desc()).offset(offset).limit(limit + 1)
        ).mappings().all()

    has_next = len(rows) > limit
    rows = rows[:limit]

    def safe(v):
        return "" if v is None else escape(str(v))

    body_rows = "".join(
        f"<tr><td>{safe(r['created_at'])}</td><td>{safe(r['level'])}</td><td>{safe(r['status'])}</td><td>{safe(r['path'])}</td><td>{safe(r['trace_id'])}</td></tr>"
        for r in rows
    )

    # Навигация и экспорт
    base_params = {
        "level": level or "",
        "status": "" if status is None else str(status),
        "path": path or "",
        "since": since or "",
        "until": until or "",
        "limit": str(limit),
    }
    prev_link = (
        "/admin/audit?" + urlencode({**base_params, "page": page - 1}) if page > 1 else ""
    )
    next_link = (
        "/admin/audit?" + urlencode({**base_params, "page": page + 1}) if has_next else ""
    )
    export_link = "/admin/audit/export?" + urlencode({**base_params})

    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Audit Logs</title></head><body>"
        "<h1>Audit Logs</h1>"
        "<form method='get' action='/admin/audit'>"
        "Level: <input name='level' value='" + escape(level or "") + "'/> "
        "Status: <input name='status' value='" + (str(status) if status is not None else "") + "'/> "
        "Path: <input name='path' value='" + escape(path or "") + "'/> "
        "Since: <input name='since' placeholder='YYYY-MM-DDTHH:MM:SSZ' value='" + escape(since or "") + "'/> "
        "Until: <input name='until' placeholder='YYYY-MM-DDTHH:MM:SSZ' value='" + escape(until or "") + "'/> "
        "Limit: <input name='limit' size='3' value='" + str(limit) + "'/> "
        "<button>Filter</button> <a href='/admin/audit'>Reset</a> "
        f"<a href='{escape(export_link)}'>Export CSV</a>"
        "</form>"
        "<table border='1' cellspacing='0' cellpadding='6'><thead><tr><th>Time</th><th>Level</th><th>Status</th><th>Path</th><th>Trace</th></tr></thead>"
        f"<tbody>{body_rows}</tbody></table>"
        f"<p>Page {page}"
        + (f" · <a href='{escape(prev_link)}'>Prev</a>" if prev_link else "")
        + (f" · <a href='{escape(next_link)}'>Next</a>" if next_link else "")
        + "</p>"
        "<p><a href='/admin/audit/report'>Report</a> · <a href='/admin'>Back</a></p>"
        "</body></html>"
    )
    return HTMLResponse(content=html)


@router.get("/admin/webhooks", response_class=HTMLResponse)
def admin_webhooks(channel: str | None = None, payload: str | None = None) -> str:
    if not _demo_mode():
        raise HTTPException(status_code=404, detail="Not Found")

    # Страница отладки показывает настроенные каналы и позволяет сгенерировать подпись
    from hashlib import sha256
    from .api.webhooks import _load_channel_secrets, _resolve_secret

    secrets_map = _load_channel_secrets()
    html_rows = "".join(
        f"<tr><td>{escape(channel_name)}</td><td>***</td></tr>"
        for channel_name, secret in secrets_map.items() if secret
    ) or "<tr><td colspan='2'>(none)</td></tr>"

    signature = ""
    if channel and payload is not None:
        secret = _resolve_secret(channel)
        if secret is not None:
            signature = hmac.new(secret.encode("utf-8"), msg=payload.encode("utf-8"), digestmod=sha256).hexdigest()

    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Webhooks Debug</title></head><body>"
        "<h1>Webhooks Debug</h1>"
        "<h2>Configured Secrets</h2>"
        "<table border='1' cellspacing='0' cellpadding='6'><thead><tr><th>Channel</th><th>Secret</th></tr></thead>"
        f"<tbody>{html_rows}</tbody></table>"
        "<h2>Sign payload</h2>"
        "<form method='get' action='/admin/webhooks'>"
        "Channel: <input name='channel' value='" + escape(channel or "") + "'/> "
        "Payload: <input name='payload' value='" + escape(payload or "") + "' size='60'/> "
        "<button>Sign</button>"
        "</form>"
        f"<p>Signature: <code>{signature}</code></p>"
        "<p><a href='/admin'>Back</a></p>"
        "</body></html>"
    )


@router.get("/admin/audit/report", response_class=HTMLResponse)
def admin_audit_report() -> HTMLResponse:
    from sqlalchemy import MetaData, Table, select, func

    with session_scope() as s:
        t = Table("audit_logs", MetaData(), autoload_with=s.bind)
        rows = s.execute(select(t.c.status, func.count().label("cnt")).group_by(t.c.status).order_by(t.c.status)).all()
    body_rows = "".join(f"<tr><td>{r.status}</td><td>{r.cnt}</td></tr>" for r in rows)
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Audit Report</title></head><body>"
        "<h1>Audit Report</h1>"
        "<table border='1' cellspacing='0' cellpadding='6'><thead><tr><th>Status</th><th>Count</th></tr></thead>"
        f"<tbody>{body_rows}</tbody></table>"
        "<p><a href='/admin/audit'>Back to audit</a></p>"
        "</body></html>"
    )
    return HTMLResponse(content=html)


@router.get("/admin/audit/export")
def admin_audit_export(
    response: Response,
    level: Optional[str] = None,
    status: Optional[int] = None,
    path: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = 1000,
) -> Response:
    from sqlalchemy import MetaData, Table, select

    def _parse_dt(value: str) -> datetime:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    limit = max(1, min(10000, limit))

    with session_scope() as s:
        t = Table("audit_logs", MetaData(), autoload_with=s.bind)
        stmt = select(t)
        if level:
            stmt = stmt.where(t.c.level == level)
        if status is not None:
            stmt = stmt.where(t.c.status == status)
        if path:
            stmt = stmt.where(t.c.path.ilike(f"%{path}%"))
        if since:
            try:
                stmt = stmt.where(t.c.created_at >= _parse_dt(since))
            except Exception:
                pass
        if until:
            try:
                stmt = stmt.where(t.c.created_at <= _parse_dt(until))
            except Exception:
                pass
        rows = s.execute(
            stmt.order_by(t.c.created_at.desc()).limit(limit)
        ).mappings().all()

    # CSV экспорт с простыми колонками
    lines = ["time,level,status,path,trace_id"]
    def _csv_safe(v: Optional[str]) -> str:
        if v is None:
            return ""
        s = str(v)
        return s.replace(",", " ")
    for r in rows:
        lines.append(
            ",".join(
                [
                    _csv_safe(r.get("created_at")),
                    _csv_safe(r.get("level")),
                    _csv_safe(r.get("status")),
                    _csv_safe(r.get("path")),
                    _csv_safe(r.get("trace_id")),
                ]
            )
        )
    data = ("\n".join(lines) + "\n").encode("utf-8")
    return Response(content=data, media_type="text/csv")


@router.get("/admin/tenants", response_class=HTMLResponse)
def admin_tenants(secret: bytes = Depends(_operator_secret)) -> str:
    with session_scope() as s:
        tenants = TenantsRepository(s).list_all()
    csrf = _csrf_field(secret)
    rows = "".join(
        f"<tr><td>{escape(t['id'])}</td><td>{escape(t['name'])}</td><td>{'yes' if t['enabled'] else 'no'}</td>"
        "<td><form method='post' action='/admin/tenants/state'>"
        f"{csrf}<input type='hidden' name='tenant_id' value='{escape(t['id'])}'/>"
        f"<input type='hidden' name='enabled' value='{'false' if t['enabled'] else 'true'}'/>"
        f"<button>{'Disable' if t['enabled'] else 'Enable'}</button></form></td></tr>"
        for t in tenants
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Tenants</title></head><body>"
        "<h1>Tenants</h1>"
        f"<form method='post' action='/admin/tenants/create'>{csrf}ID: <input name='id'/> Name: <input name='name'/> <button>Create</button></form>"
        "<h2>Invite first shop owner</h2>"
        f"<form method='post' action='/admin/seller/invitations'>{csrf}"
        "Tenant: <input name='tenant_id' required maxlength='128'/> "
        "Email: <input name='email' type='email' required/> <button>Issue invitation</button></form>"
        "<table border='1' cellspacing='0' cellpadding='6'>"
        "<thead><tr><th>ID</th><th>Name</th><th>Enabled</th><th>Action</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
        "<p><a href='/admin'>Back</a></p>"
        "</body></html>"
    )


@router.post("/admin/tenants/create", dependencies=[Depends(_verify_csrf)])
def admin_tenants_create(id: str = Form(...), name: str = Form(...)):
    with session_scope() as s:
        TenantsRepository(s).create(id, name)
        s.commit()
    return RedirectResponse(url="/admin/tenants", status_code=303)



@router.post("/admin/tenants/state", dependencies=[Depends(_verify_csrf)])
def admin_tenants_state(tenant_id: str = Form(min_length=1, max_length=128), enabled: bool = Form(...)):
    with session_scope() as s:
        if not TenantsRepository(s).set_enabled(tenant_id, enabled):
            raise HTTPException(status_code=404, detail="tenant_not_found")
    return RedirectResponse(url="/admin/tenants", status_code=303)


@router.post("/admin/seller/invitations", dependencies=[Depends(_verify_csrf)], status_code=201)
def invite_shop_owner(email: EmailStr = Form(...), tenant_id: str = Form(min_length=1, max_length=128)):
    from .services.saas_legal import require_store_policy

    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_no_owner(session, tenant_id)
        require_store_policy(tenant_id)
        return sellers.issue_invitation(session, tenant_id, email, "owner")


# Only this router uses operator authentication. JSON APIs under /admin keep their own auth.
OPERATOR_PATHS = frozenset(route.path for route in router.routes)
