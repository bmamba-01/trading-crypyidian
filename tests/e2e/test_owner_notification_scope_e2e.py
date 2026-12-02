# ruff: noqa: E501
"""PostgreSQL/Compose E2E cho CRY-483: API Owner-only, RLS và cách ly workspace."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_api_workspace_scope_and_effective_grants_e2e() -> None:
    """Kiểm tra API thật qua role Admin Web trên PostgreSQL Compose, không dùng Telegram."""
    repo_root = Path(__file__).resolve().parents[2]
    project_name = f"crypidian-cry483-scope-{uuid4().hex[:10]}"
    env = os.environ.copy()
    env.setdefault("APP_IMAGE", build_image_reference(repo_root))
    env["CRYPIDIAN_APP_IMAGE"] = env["APP_IMAGE"]
    env["COMPOSE_PROJECT_NAME"] = project_name
    compose = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project_name,
        "-f",
        str(repo_root / "compose.yaml"),
    ]
    mounts = [
        "-v",
        f"{repo_root / 'migrations'}:/app/migrations:ro",
        "-v",
        f"{repo_root / 'src/trading_bot'}:/app/src/trading_bot:ro",
        "-v",
        f"{repo_root / '.secrets'}:/run/secrets:ro",
    ]

    ensure_image_available(repo_root, env["APP_IMAGE"])
    subprocess.run(
        [sys.executable, str(repo_root / "scripts/prepare_local_secrets.py")],
        cwd=repo_root,
        check=True,
    )

    drill = r"""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.app import create_app
from trading_bot.config.settings import AppSettings
from urllib.parse import urlencode

WS_A, WS_B = uuid4(), uuid4()
USER_A1, USER_A2, USER_OP, USER_ANALYST, USER_B1 = (uuid4() for _ in range(5))
MEM_A1, MEM_A2, MEM_OP, MEM_ANALYST, MEM_B1 = (uuid4() for _ in range(5))
BIND_A1, BIND_A2, BIND_B1 = (uuid4() for _ in range(3))
EVENT_A = [uuid4() for _ in range(22)]
EVENT_B = uuid4()
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)

def identity(user_id, workspace_id, membership_id, role):
    return AuthIdentity(
        principal=Principal(
            user_id=user_id,
            workspace_id=workspace_id,
            membership_id=membership_id,
            roles=frozenset({role}),
            mfa_verified_at=NOW,
            mfa_method=MfaMethod.TOTP,
        ),
        email=f"{str(user_id)[:8]}@e2e.test",
    )

class _HttpResponse:
    def __init__(self, status_code, headers, body):
        self.status_code = status_code
        self.headers = headers
        self.text = body.decode("utf-8")
        self._body = body

    def json(self):
        return json.loads(self._body)

async def asgi_get(app, path, params=None):
    messages = []
    request_sent = False
    query_string = urlencode(params or {}).encode("ascii")

    async def receive():
        nonlocal request_sent
        if request_sent:
            return {"type": "http.disconnect"}
        request_sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "root_path": "",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "state": {},
    }
    await app(scope, receive, send)
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in start["headers"]}
    return _HttpResponse(start["status"], headers, body)

async def main():
    admin_pw = Path("/run/secrets/postgres_password").read_text(encoding="utf-8").strip()
    web_pw = Path("/run/secrets/database_admin_web_password").read_text(encoding="utf-8").strip()
    admin_engine = create_async_engine(f"postgresql+psycopg://crypidian_admin:{admin_pw}@postgres:5432/crypidian")
    web_engine = create_async_engine(f"postgresql+psycopg://crypidian_admin_web:{web_pw}@postgres:5432/crypidian")
    web_sessions = async_sessionmaker(web_engine, expire_on_commit=False)

    # Seed hai tenant, hai Owner A, Owner B, Operator/Analyst và 23 event.
    async with admin_engine.begin() as conn:
        for ws, slug in ((WS_A, f"cry483-a-{WS_A.hex[:8]}"), (WS_B, f"cry483-b-{WS_B.hex[:8]}")):
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        accounts = (
            (USER_A1, "a1"), (USER_A2, "a2"), (USER_OP, "operator"),
            (USER_ANALYST, "analyst"), (USER_B1, "b1"),
        )
        for user_id, label in accounts:
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :email, 'hash', 'ACTIVE')"),
                {"id": user_id, "email": f"{label}-{user_id.hex[:8]}@cry483.test"},
            )
        memberships = (
            (MEM_A1, WS_A, USER_A1, "owner"),
            (MEM_A2, WS_A, USER_A2, "owner"),
            (MEM_OP, WS_A, USER_OP, "operator"),
            (MEM_ANALYST, WS_A, USER_ANALYST, "analyst_reviewer"),
            (MEM_B1, WS_B, USER_B1, "owner"),
        )
        for membership_id, ws, user_id, role in memberships:
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": membership_id, "ws": ws, "uid": user_id},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, :role)"),
                {"id": uuid4(), "ws": ws, "mid": membership_id, "role": role},
            )
        for binding_id, ws, membership_id, tg_id in (
            (BIND_A1, WS_A, MEM_A1, "700001"),
            (BIND_A2, WS_A, MEM_A2, "700002"),
            (BIND_B1, WS_B, MEM_B1, "700003"),
        ):
            await conn.execute(
                text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, :tg, :now)"),
                {"id": binding_id, "ws": ws, "mid": membership_id, "tg": tg_id, "now": NOW},
            )

        for index, event_id in enumerate(EVENT_A):
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                    "correlation_id, idempotency_key, schema_version, payload, status, attempts, created_at) "
                    "VALUES (:id, :ws, 'approval.requested', 'approval_request', :agg, :now, :corr, :key, 1, "
                    "CAST(:payload AS jsonb), 'PENDING', 0, :created)"
                ),
                {
                    "id": event_id,
                    "ws": WS_A,
                    "agg": uuid4(),
                    "now": NOW + timedelta(seconds=index),
                    "corr": uuid4(),
                    "key": f"cry483-a-{index}-{event_id.hex}",
                    "payload": json.dumps({
                        "reason": "Owner review; password=super-secret-value",
                        "status": "PENDING",
                        "telegram_chat_id": "700001",
                        "raw_diff": {"secret": "must-not-leak"},
                    }),
                    "created": NOW + timedelta(seconds=index),
                },
            )
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, created_at) "
                "VALUES (:id, :ws, 'bot.paused', 'bot', :agg, :now, :corr, 'cry483-event-b', 1, '{}'::jsonb, 'PENDING', 0, :now)"
            ),
            {"id": EVENT_B, "ws": WS_B, "agg": uuid4(), "now": NOW, "corr": uuid4()},
        )
        manifest_a, manifest_b = uuid4(), uuid4()
        await conn.execute(
            text("INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, recipient_count, resolved_at) VALUES (:id, :ws, :event, 2, :now)"),
            {"id": manifest_a, "ws": WS_A, "event": EVENT_A[0], "now": NOW},
        )
        await conn.execute(
            text("INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, recipient_count, resolved_at) VALUES (:id, :ws, :event, 1, :now)"),
            {"id": manifest_b, "ws": WS_B, "event": EVENT_B, "now": NOW},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts, available_at, completed_at) "
                "VALUES (:id1, :ws, :manifest, :event, :bind1, :mem1, 'SENT', 1, :now, :now), "
                "(:id2, :ws, :manifest, :event, :bind2, :mem2, 'PENDING', 0, :now, NULL)"
            ),
            {"id1": uuid4(), "id2": uuid4(), "ws": WS_A, "manifest": manifest_a, "event": EVENT_A[0],
             "bind1": BIND_A1, "mem1": MEM_A1, "bind2": BIND_A2, "mem2": MEM_A2, "now": NOW},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts, available_at, completed_at) "
                "VALUES (:id, :ws, :manifest, :event, :bind, :mem, 'SENT', 1, :now, :now)"
            ),
            {"id": uuid4(), "ws": WS_B, "manifest": manifest_b, "event": EVENT_B, "bind": BIND_B1, "mem": MEM_B1, "now": NOW},
        )

    # ACL thật: không có table-level SELECT, không đọc cột trạng thái tổng quát hay manifest.
    async with web_engine.connect() as conn:
        assert await conn.scalar(text("SELECT has_table_privilege(current_user, 'public.outbox_event', 'SELECT')")) is False
        assert await conn.scalar(text("SELECT has_column_privilege(current_user, 'public.outbox_event', 'payload', 'SELECT')")) is False
        assert await conn.scalar(text("SELECT has_column_privilege(current_user, 'public.outbox_event', 'status', 'SELECT')")) is False
        assert await conn.scalar(text("SELECT has_table_privilege(current_user, 'public.owner_notification_recipient_manifest', 'SELECT')")) is False
        assert await conn.scalar(text("SELECT has_table_privilege(current_user, 'public.owner_notification_delivery', 'SELECT')")) is False

    # Owner A1 chỉ nhận trạng thái của mình qua projection, không truy vấn trực tiếp ledger.
    async with UnitOfWork(web_sessions, workspace_id=WS_A, actor_membership_id=MEM_A1, snapshot_read_only=True) as unit:
        from trading_bot.application.owner_notifications import get_owner_notification

        own_a1 = await get_owner_notification(
            unit.session, workspace_id=WS_A, membership_id=MEM_A1, event_id=EVENT_A[0]
        )
        assert own_a1 is not None and own_a1["delivery_status"] == "SENT", own_a1

    app = create_app(AppSettings(app_env="test", process_role="admin-web"), session_factory=web_sessions)
    app.state.session_factory = web_sessions
    app.dependency_overrides[current_identity] = lambda: identity(USER_A1, WS_A, MEM_A1, Role.OWNER)
    first = await asgi_get(app, "/api/v1/owner-notifications")
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    first_page = first.json()
    assert len(first_page["items"]) == 20, first_page
    assert first_page["next_cursor"]
    all_ids = {item["event_id"] for item in first_page["items"]}
    second = await asgi_get(
        app,
        "/api/v1/owner-notifications",
        params={"cursor": first_page["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    all_ids.update(item["event_id"] for item in second.json()["items"])
    assert all_ids == {str(event_id) for event_id in EVENT_A}, all_ids
    assert not any("700001" in json.dumps(item) for item in first_page["items"])
    assert all("payload" not in item and "raw_diff" not in item for item in first_page["items"])
    assert any("[ĐÃ ẨN BÍ MẬT]" in item["reason"] for item in first_page["items"] if item["reason"])

    # Current Owner chỉ thấy status của mình; A2 không bị gộp vào response của A1.
    detail_a1 = await asgi_get(app, f"/api/v1/owner-notifications/{EVENT_A[0]}")
    assert detail_a1.status_code == 200, detail_a1.text
    assert detail_a1.json()["notification"]["delivery_status"] == "SENT"
    assert "membership_id" not in detail_a1.text and "telegram_binding_id" not in detail_a1.text
    assert "700002" not in detail_a1.text

    # Workspace B không phân biệt ID thuộc tenant khác với ID không tồn tại.
    app.dependency_overrides[current_identity] = lambda: identity(USER_B1, WS_B, MEM_B1, Role.OWNER)
    cross = await asgi_get(app, f"/api/v1/owner-notifications/{EVENT_A[0]}")
    missing = await asgi_get(app, f"/api/v1/owner-notifications/{uuid4()}")
    assert cross.status_code == missing.status_code == 404
    assert cross.json() == missing.json()
    assert cross.headers["cache-control"] == "no-store"
    own_b = await asgi_get(app, f"/api/v1/owner-notifications/{EVENT_B}")
    assert own_b.status_code == 200 and own_b.json()["notification"]["event_id"] == str(EVENT_B)

    # Operator và Analyst bị từ chối ở route policy trước khi đọc outbox.
    app.dependency_overrides[current_identity] = lambda: identity(USER_OP, WS_A, MEM_OP, Role.OPERATOR)
    operator = await asgi_get(app, "/api/v1/owner-notifications")
    app.dependency_overrides[current_identity] = lambda: identity(USER_ANALYST, WS_A, MEM_ANALYST, Role.ANALYST_REVIEWER)
    analyst = await asgi_get(app, "/api/v1/owner-notifications")
    assert operator.status_code == analyst.status_code == 403
    assert operator.headers["cache-control"] == analyst.headers["cache-control"] == "no-store"

    await admin_engine.dispose()
    await web_engine.dispose()
    print(json.dumps({"ok": True, "workspace_a_events": len(all_ids), "workspace_b_event": str(EVENT_B)}))

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*compose, "up", "--detach", "--wait", "--wait-timeout", "180", "postgres"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [*compose, "run", "--rm", "--no-deps", "db-provisioner"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *mounts,
                "migrator",
                "alembic",
                "upgrade",
                "head",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *mounts,
                "migrator",
                "alembic",
                "check",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        heads = subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *mounts,
                "migrator",
                "alembic",
                "heads",
            ],
            env=env,
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
        assert heads.stdout.strip() == "o1b2c3d4e5f6 (head)", heads.stdout
        result = subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *mounts,
                "migrator",
                "python",
                "-c",
                drill,
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
        assert '"ok": true' in result.stdout, result.stdout
    finally:
        subprocess.run(
            [*compose, "down", "-v", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
        )
