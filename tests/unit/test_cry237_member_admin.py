"""Kiểm thử đơn vị TDD cho CRY-237 (WP-01D / US-04):
- Ma trận phân quyền RBAC trên API (`/api/v1/members/permission-matrix`) và `/admin/members`.
- Thu hồi thành viên (`POST /api/v1/members/{id}/revoke`, `POST /admin/members/{id}/revoke`):
  kiểm tra RBAC, MFA gần đây, cấm tự thu hồi, cấm thu hồi/hạ quyền Owner ACTIVE cuối cùng,
  và thu hồi hiệu lực ngay ở request kế tiếp.
- Chấp nhận lời mời qua `create_app()` thật (tự nối `mfa_secret_provider`), kiểm tra chính sách
  mật khẩu, `accepted_at` và không lộ token/setup URI trong log/audit.
"""

from __future__ import annotations

import html
import logging
import re
from uuid import UUID

import pyotp
import pytest
from fastapi.testclient import TestClient
from tests.unit.test_sec09_12_session_lifecycle import (
    BASE_TIME,
    _auth_headers,
    _MemoryAsyncSession,
    _MemorySecrets,
    _MemoryStore,
    _seed_workspace_member,
    _VirtualClock,
)

from trading_bot.adapters.database.models import (
    SecretReference,
    UserInvitation,
)
from trading_bot.app import create_app
from trading_bot.auth.cookies import session_cookie_name
from trading_bot.auth.policy import ROLE_PERMISSIONS, Permission, Role
from trading_bot.auth.route_policy import assert_all_routes_have_policy
from trading_bot.config.settings import AppSettings


class _ExtendedStore(_MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.invitations: dict[UUID, UserInvitation] = {}
        self.secret_refs: list[SecretReference] = []


class _ExtendedSession(_MemoryAsyncSession):
    def __init__(self, store: _ExtendedStore, clock: _VirtualClock) -> None:
        super().__init__(store, clock)
        self._ext_store = store

    async def commit(self) -> None:
        for row in list(self._pending_add):
            if isinstance(row, UserInvitation):
                self._ext_store.invitations[row.id] = row
                self._pending_add.remove(row)
            elif isinstance(row, SecretReference):
                self._ext_store.secret_refs.append(row)
                self._pending_add.remove(row)
        await super().commit()

    def _query_rows(self, stmt: object) -> list[object]:
        from tests.unit.test_sec09_12_session_lifecycle import (
            _extract_filter_predicates,
            _matches_predicates,
        )

        descs = getattr(stmt, "column_descriptions", [])
        preds = _extract_filter_predicates(stmt)
        entity = descs[0]["entity"] if descs else None
        if entity is UserInvitation:
            return [
                inv
                for inv in self._ext_store.invitations.values()
                if _matches_predicates(inv, "user_invitation", preds)
            ]
        return super()._query_rows(stmt)


class _ExtendedSessionFactory:
    def __init__(self, store: _ExtendedStore, clock: _VirtualClock) -> None:
        self._store = store
        self._clock = clock

    def __call__(self) -> _ExtendedSession:
        return _ExtendedSession(self._store, self._clock)


def _build_test_harness() -> tuple[TestClient, _ExtendedStore, _MemorySecrets, _VirtualClock, str]:
    clock = _VirtualClock(BASE_TIME)
    store = _ExtendedStore()
    secrets_provider = _MemorySecrets()
    sessions = _ExtendedSessionFactory(store, clock)
    settings = AppSettings(app_env="test", process_role="admin-web")
    app = create_app(
        settings,
        session_factory=sessions,  # type: ignore[arg-type]
        secret_provider=secrets_provider,
    )
    client = TestClient(app)
    client.__enter__()
    # Gắn đồng hồ ảo cho auth_service sau khi lifespan chạy.
    app.state.auth_service._clock = clock
    cookie_name = session_cookie_name(settings)
    return client, store, secrets_provider, clock, cookie_name


def _login(
    client: TestClient,
    *,
    slug: str,
    email: str,
    password: str,
    totp_secret: str,
    clock: _VirtualClock,
    cookie_name: str,
) -> tuple[str, str]:
    code = pyotp.TOTP(totp_secret).at(clock())
    resp = client.post(
        "/api/v1/auth/login",
        json={"workspace_slug": slug, "email": email, "password": password, "code": code},
    )
    assert resp.status_code == 200, resp.text
    cookie_val = resp.cookies.get(cookie_name)
    assert cookie_val is not None
    csrf = resp.json()["csrf_token"]
    return cookie_val, csrf


def test_permission_matrix_api_and_html_match_role_permissions_authoritatively() -> None:
    """Ma trận phân quyền trên API và /admin/members khớp tuyệt đối ROLE_PERMISSIONS."""
    client, store, secrets_provider, clock, cookie_name = _build_test_harness()
    try:
        assert_all_routes_have_policy(client.app)  # type: ignore[arg-type]
        pw = "Correct Horse Battery Staple 2026!"
        ws, _, _, owner_totp = _seed_workspace_member(
            store, secrets_provider, role=Role.OWNER, slug="matrix-ws", password=pw, now=clock()
        )
        cookie_val, _ = _login(
            client,
            slug=ws.slug,
            email="owner@example.test",
            password=pw,
            totp_secret=owner_totp,
            clock=clock,
            cookie_name=cookie_name,
        )

        api_resp = client.get(
            "/api/v1/members/permission-matrix",
            headers=_auth_headers(cookie_name, cookie_val),
        )
        assert api_resp.status_code == 200, api_resp.text
        assert api_resp.headers.get("cache-control") == "no-store"
        payload = api_resp.json()
        roles_meta = {item["role"]: item["label"] for item in payload["roles"]}
        assert set(roles_meta) == {r.value for r in Role}
        rows_by_perm = {item["permission"]: item for item in payload["permissions"]}
        assert set(rows_by_perm) == {p.value for p in Permission}
        for perm in Permission:
            row = rows_by_perm[perm.value]
            assert row["label_vi"].strip()
            expected_roles = sorted(
                role.value for role, perms in ROLE_PERMISSIONS.items() if perm in perms
            )
            assert sorted(row["allowed_roles"]) == expected_roles

        # Kiểm tra /admin/members hiển thị bảng ma trận quyền đầy đủ trên giao diện HTML.
        from trading_bot.admin.members_web_router import _ROLE_LABEL_MAP

        client.app.state.member_admin_web_service = type(  # type: ignore[union-attr]
            "_StubDir",
            (),
            {"list_workspace_directory": staticmethod(lambda _ws_id: _async_pair([], []))},
        )()
        html_resp = client.get("/admin/members", headers=_auth_headers(cookie_name, cookie_val))
        assert html_resp.status_code == 200
        assert 'id="rbac-matrix-heading"' in html_resp.text
        for perm in Permission:
            assert perm.value in html_resp.text
        for role_label in _ROLE_LABEL_MAP.values():
            assert html.escape(role_label) in html_resp.text
    finally:
        client.__exit__(None, None, None)


async def _async_pair(a: list[object], b: list[object]) -> tuple[list[object], list[object]]:
    return a, b


def test_revoke_member_api_enforces_guards_and_takes_effect_on_next_request() -> None:
    """Thu hồi thành viên kiểm tra RBAC, MFA, self-revoke, last-active-owner và thu hồi tức thì."""
    client, store, secrets_provider, clock, cookie_name = _build_test_harness()
    try:
        pw = "Correct Horse Battery Staple 2026!"
        ws, _, owner_mem, owner_totp = _seed_workspace_member(
            store, secrets_provider, role=Role.OWNER, slug="revoke-ws", password=pw, now=clock()
        )
        # Thêm thành viên operator vào cùng workspace
        from uuid import uuid4

        from trading_bot.adapters.database.models import (
            MfaFactor,
            RoleBinding,
            UserAccount,
            UserMembership,
        )
        from trading_bot.auth.security import PasswordManager

        op_user = UserAccount(
            id=uuid4(),
            email_normalized="op@example.test",
            password_hash=PasswordManager().hash(pw),
            status="ACTIVE",
        )
        store.users[op_user.id] = op_user
        op_mem = UserMembership(id=uuid4(), workspace_id=ws.id, user_id=op_user.id, status="ACTIVE")
        op_mem.created_at = clock()
        store.memberships[op_mem.id] = op_mem
        store.roles.append(
            RoleBinding(id=uuid4(), workspace_id=ws.id, membership_id=op_mem.id, role="operator")
        )
        op_totp = pyotp.random_base32()
        op_ref = secrets_provider.store_mfa_secret(ws.id, op_totp)
        store.factors.append(
            MfaFactor(
                id=uuid4(),
                workspace_id=ws.id,
                membership_id=op_mem.id,
                factor_type="TOTP",
                secret_reference=op_ref,
                verified_at=clock(),
            )
        )

        # Owner thứ hai đã REVOKED: không được tính là Owner đang hoạt động.
        revoked_owner_user = UserAccount(
            id=uuid4(),
            email_normalized="ex-owner@example.test",
            password_hash=PasswordManager().hash(pw),
            status="ACTIVE",
        )
        store.users[revoked_owner_user.id] = revoked_owner_user
        revoked_owner_mem = UserMembership(
            id=uuid4(), workspace_id=ws.id, user_id=revoked_owner_user.id, status="REVOKED"
        )
        revoked_owner_mem.created_at = clock()
        store.memberships[revoked_owner_mem.id] = revoked_owner_mem
        store.roles.append(
            RoleBinding(
                id=uuid4(), workspace_id=ws.id, membership_id=revoked_owner_mem.id, role="owner"
            )
        )

        owner_cookie, owner_csrf = _login(
            client,
            slug=ws.slug,
            email="owner@example.test",
            password=pw,
            totp_secret=owner_totp,
            clock=clock,
            cookie_name=cookie_name,
        )
        op_cookie, op_csrf = _login(
            client,
            slug=ws.slug,
            email="op@example.test",
            password=pw,
            totp_secret=op_totp,
            clock=clock,
            cookie_name=cookie_name,
        )

        # 1. Operator không có quyền thu hồi thành viên -> 403
        deny_resp = client.post(
            f"/api/v1/members/{owner_mem.id}/revoke",
            headers=_auth_headers(cookie_name, op_cookie, op_csrf),
            json={"reason": "Operator cố thu hồi owner"},
        )
        assert deny_resp.status_code == 403

        # 2. Owner không được tự thu hồi chính mình -> 409
        self_resp = client.post(
            f"/api/v1/members/{owner_mem.id}/revoke",
            headers=_auth_headers(cookie_name, owner_cookie, owner_csrf),
            json={"reason": "Tự thu hồi nhầm"},
        )
        assert self_resp.status_code == 409

        # 3. Owner ACTIVE cuối cùng không thể tự hạ quyền dù có 1 bản ghi owner đã REVOKED -> 409
        demote_last_active = client.patch(
            f"/api/v1/members/{owner_mem.id}/role",
            headers=_auth_headers(cookie_name, owner_cookie, owner_csrf),
            json={"role": "operator", "reason": "Thử hạ quyền owner cuối"},
        )
        assert demote_last_active.status_code == 409

        # 4. Quá hạn recent MFA (> 15 phút) -> 403
        clock.advance(minutes=16)
        stale_mfa = client.post(
            f"/api/v1/members/{op_mem.id}/revoke",
            headers=_auth_headers(cookie_name, owner_cookie, owner_csrf),
            json={"reason": "Thu hồi khi MFA đã quá 15 phút"},
        )
        assert stale_mfa.status_code == 403

        # Đăng nhập lại để có MFA mới rồi thu hồi operator
        owner_cookie, owner_csrf = _login(
            client,
            slug=ws.slug,
            email="owner@example.test",
            password=pw,
            totp_secret=owner_totp,
            clock=clock,
            cookie_name=cookie_name,
        )
        ok_resp = client.post(
            f"/api/v1/members/{op_mem.id}/revoke",
            headers=_auth_headers(cookie_name, owner_cookie, owner_csrf),
            json={"reason": "Thành viên chuyển bộ phận"},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        body = ok_resp.json()
        assert body["status"] == "REVOKED"
        assert body["revoked_sessions"] >= 1
        assert store.memberships[op_mem.id].status == "REVOKED"
        assert any(a.action == "member.revoked" and a.target_id == op_mem.id for a in store.audits)

        # 5. Có hiệu lực ngay ở request kế tiếp của operator -> 401
        next_req = client.get("/api/v1/auth/me", headers=_auth_headers(cookie_name, op_cookie))
        assert next_req.status_code == 401
    finally:
        client.__exit__(None, None, None)


def test_invite_accept_wires_app_secret_provider_and_never_logs_tokens_or_setup_uri(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """create_app nối mfa_secret_provider cho /admin/invite, gán accepted_at, không lộ bí mật."""
    caplog.set_level(logging.DEBUG)
    client, store, secrets_provider, clock, cookie_name = _build_test_harness()
    try:
        pw = "Correct Horse Battery Staple 2026!"
        ws, _, _, owner_totp = _seed_workspace_member(
            store, secrets_provider, role=Role.OWNER, slug="invite-ws", password=pw, now=clock()
        )
        owner_cookie, owner_csrf = _login(
            client,
            slug=ws.slug,
            email="owner@example.test",
            password=pw,
            totp_secret=owner_totp,
            clock=clock,
            cookie_name=cookie_name,
        )

        # Luồng approval của lời mời đã có test riêng (SEC-21); ở đây tập trung accept + log safety.
        client.app.state.approval_service = None  # type: ignore[union-attr]
        # Tạo lời mời qua API (lưu SHA-256 digest, trả raw token đúng 1 lần)
        inv_resp = client.post(
            "/api/v1/members/invitations",
            headers=_auth_headers(cookie_name, owner_cookie, owner_csrf),
            json={
                "email": "new-analyst@example.test",
                "role": "analyst_reviewer",
                "expires_hours": 24,
                "reason": "Mời chuyên viên phân tích mới",
            },
        )
        assert inv_resp.status_code == 201, inv_resp.text
        raw_token = inv_resp.json()["invitation"]["invite_token"]
        inv_id = UUID(inv_resp.json()["invitation"]["id"])
        stored_inv = store.invitations[inv_id]
        assert stored_inv.token_hash != raw_token
        assert len(stored_inv.token_hash) == 64

        # GET /admin/invite để lấy signed_totp_secret & login CSRF cookie
        page = client.get(f"/admin/invite?workspace={ws.id}&token={raw_token}")
        assert page.status_code == 200
        csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
        secret_match = re.search(r'name="signed_totp_secret"\s+value="([^"]+)"', page.text)
        assert csrf_match
        assert secret_match
        form_csrf = csrf_match.group(1)
        signed_secret = secret_match.group(1)
        totp_secret = signed_secret.split(".", 1)[0]

        # Thử mật khẩu vi phạm password_policy (dài >= 14 nhưng toàn ký tự lặp) -> 422
        weak_resp = client.post(
            "/admin/invite",
            data={
                "csrf_token": form_csrf,
                "workspace": str(ws.id),
                "invite_token": raw_token,
                "password": "aaaaaaaaaaaaaaaa",
                "confirm_password": "aaaaaaaaaaaaaaaa",
                "totp_code": pyotp.TOTP(totp_secret).now(),
                "signed_totp_secret": signed_secret,
            },
        )
        assert weak_resp.status_code == 422
        # Trang lỗi phát lại token CSRF mới (cookie xoay) và secret TOTP đã ký; dùng lại bản mới.
        csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', weak_resp.text)
        secret_match = re.search(r'name="signed_totp_secret"\s+value="([^"]+)"', weak_resp.text)
        assert csrf_match
        assert secret_match
        form_csrf = csrf_match.group(1)
        signed_secret = secret_match.group(1)
        totp_secret = signed_secret.split(".", 1)[0]

        # Gửi mật khẩu mạnh + TOTP hợp lệ -> 303 sang /admin/login?invited=1
        strong_pw = "Analyst Secure Passphrase 2026!"
        accept_resp = client.post(
            "/admin/invite",
            data={
                "csrf_token": form_csrf,
                "workspace": str(ws.id),
                "invite_token": raw_token,
                "password": strong_pw,
                "confirm_password": strong_pw,
                "totp_code": pyotp.TOTP(totp_secret).now(),
                "signed_totp_secret": signed_secret,
            },
            follow_redirects=False,
        )
        assert accept_resp.status_code == 303, accept_resp.text
        assert store.invitations[inv_id].status == "ACCEPTED"
        assert store.invitations[inv_id].accepted_at is not None

        # Kiểm tra không lộ raw_token, totp_secret hay otpauth:// trong log và audit_event
        combined_logs = "\n".join(record.getMessage() for record in caplog.records)
        assert raw_token not in combined_logs
        assert totp_secret not in combined_logs
        assert "otpauth://" not in combined_logs
        for audit in store.audits:
            audit_blob = f"{audit.reason or ''}|{audit.before_hash or ''}|{audit.after_hash or ''}"
            assert raw_token not in audit_blob
            assert totp_secret not in audit_blob
            assert "otpauth://" not in audit_blob
    finally:
        client.__exit__(None, None, None)
