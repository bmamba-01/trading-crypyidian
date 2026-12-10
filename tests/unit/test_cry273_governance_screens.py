"""Kiểm thử đơn vị CRY-273: màn hình /admin/settings và /admin/secrets (RBAC, CSRF, no-store)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.governance_web_router import router as governance_web_router
from trading_bot.admin.settings_service import SettingsAdminError
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
V1_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
V2_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
SEC_ID = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


@dataclass
class _StubAuthService:
    role: Role = Role.OWNER
    csrf_token: str = "cry273-csrf"
    mfa_recent: bool = True

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != "valid-cookie":
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        mfa_time = datetime.now(UTC) if self.mfa_recent else datetime.now(UTC) - timedelta(hours=2)
        principal = Principal(
            workspace_id=WORKSPACE_ID,
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({self.role}),
            session_id=uuid4(),
            mfa_verified_at=mfa_time,
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email=f"{self.role.value}@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return self.csrf_token

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != self.csrf_token:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")


@dataclass
class _StubSettingsService:
    versions: list[dict[str, object]] = field(
        default_factory=lambda: [
            {
                "id": str(V1_ID),
                "version": 1,
                "status": "PUBLISHED",
                "revision": 1,
                "published_at": "2026-12-03T10:00:00+00:00",
                "settings": {"trading_mode": "PAPER"},
            },
            {
                "id": str(V2_ID),
                "version": 2,
                "status": "DRAFT",
                "revision": 1,
                "published_at": None,
                "settings": {"trading_mode": "PAPER"},
            },
        ]
    )
    require_approval_on_publish: bool = False

    async def get_current(self, principal: Principal) -> dict[str, object] | None:
        del principal
        return next((v for v in self.versions if v["status"] == "PUBLISHED"), None)

    async def list_versions(self, principal: Principal) -> list[dict[str, object]]:
        del principal
        return list(self.versions)

    async def create_draft(
        self,
        principal: Principal,
        *,
        settings: object | None,
        expected_parent_version_id: UUID | None,
    ) -> dict[str, object]:
        del principal, settings, expected_parent_version_id
        return {"id": str(uuid4()), "version": 3, "status": "DRAFT", "revision": 1}

    async def propose_draft(
        self,
        principal: Principal,
        *,
        draft_id: UUID,
        expected_revision: int,
        reason: str,
    ) -> dict[str, object]:
        del principal, draft_id, expected_revision, reason
        return {"id": str(V2_ID), "version": 2, "status": "PROPOSED", "revision": 2}

    async def publish_draft(
        self,
        principal: Principal,
        *,
        draft_id: UUID,
        expected_revision: int,
        approval_id: UUID | None,
        reason: str,
    ) -> dict[str, object]:
        del principal, draft_id, expected_revision, reason
        if self.require_approval_on_publish and approval_id is None:
            raise SettingsAdminError(
                409, "Thay đổi rủi ro cần mã phê duyệt approval_id.", code="APPROVAL_REQUIRED"
            )
        return {"id": str(V2_ID), "version": 2, "status": "PUBLISHED", "revision": 2}

    async def rollback(
        self,
        principal: Principal,
        *,
        version: int,
        approval_id: UUID | None,
        reason: str,
    ) -> dict[str, object]:
        del principal, version, approval_id, reason
        return {"id": str(uuid4()), "version": 3, "status": "PUBLISHED", "revision": 1}


@dataclass
class _StubSecretService:
    items: list[dict[str, object]] = field(
        default_factory=lambda: [
            {
                "id": str(SEC_ID),
                "provider": "ENV_FILE",
                "reference_key": "binance-demo-key-v1",
                "status": "ACTIVE",
                "created_at_text": "03/12 10:00",
            }
        ]
    )

    async def list_secret_references(self, workspace_id: UUID) -> list[dict[str, object]]:
        del workspace_id
        return list(self.items)

    async def create_secret_reference(
        self,
        principal: Principal,
        *,
        provider: str,
        reference_key: str,
        reason: str,
    ) -> None:
        del principal, reason
        self.items.insert(
            0,
            {
                "id": str(uuid4()),
                "provider": provider,
                "reference_key": reference_key,
                "status": "ACTIVE",
                "created_at_text": "10/12 15:30",
            },
        )

    async def rotate_secret(
        self,
        principal: Principal,
        *,
        secret_reference_id: UUID,
        new_reference_key: str,
        new_provider: str | None,
        reason: str,
    ) -> None:
        del principal, reason
        for item in self.items:
            if item["id"] == str(secret_reference_id):
                item["reference_key"] = new_reference_key
                if new_provider:
                    item["provider"] = new_provider
                return
        raise LookupError("Không tìm thấy tham chiếu khóa")


def _build_client(
    role: Role = Role.OWNER, *, mfa_recent: bool = True, require_approval: bool = False
) -> tuple[TestClient, _StubSecretService]:
    app = FastAPI()
    secret_service = _StubSecretService()
    app.state.auth_service = _StubAuthService(role=role, mfa_recent=mfa_recent)
    app.state.settings_admin_service = _StubSettingsService(
        require_approval_on_publish=require_approval
    )
    app.state.secret_admin_web_service = secret_service
    app.state.settings = AppSettings(app_env="local", auth_test_totp_enabled=False, _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.include_router(governance_web_router)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")
    return client, secret_service


def test_settings_page_rbac_and_lifecycle() -> None:
    """Operator bị 403 trên /admin/settings; Strategy Admin xem được; Owner tạo/publish được."""
    op_client, _ = _build_client(role=Role.OPERATOR)
    assert op_client.get("/admin/settings").status_code == 403

    denied = op_client.post(
        "/admin/settings/drafts",
        data={"csrf_token": "cry273-csrf", "expected_parent_version_id": str(V1_ID)},
    )
    assert denied.status_code == 403

    strat_client, _ = _build_client(role=Role.STRATEGY_ADMIN)
    view_resp = strat_client.get("/admin/settings")
    assert view_resp.status_code == 200
    assert view_resp.headers.get("cache-control") == "no-store"
    assert view_resp.headers.get("referrer-policy") == "no-referrer"
    assert "v1 (PUBLISHED)" in view_resp.text

    owner_client, _ = _build_client(role=Role.OWNER, require_approval=True)
    draft_resp = owner_client.post(
        "/admin/settings/drafts",
        data={"csrf_token": "cry273-csrf", "expected_parent_version_id": str(V1_ID)},
    )
    assert draft_resp.status_code == 200
    assert "Đã tạo bản nháp cấu hình v3" in draft_resp.text

    need_app = owner_client.post(
        f"/admin/settings/versions/{V2_ID}/publish",
        data={
            "csrf_token": "cry273-csrf",
            "expected_revision": "1",
            "approval_id": "",
            "reason": "Thử publish thiếu approval",
        },
    )
    assert need_app.status_code == 409
    assert "APPROVAL" in need_app.text or "approval_id" in need_app.text

    ok_pub = owner_client.post(
        f"/admin/settings/versions/{V2_ID}/publish",
        data={
            "csrf_token": "cry273-csrf",
            "expected_revision": "1",
            "approval_id": str(uuid4()),
            "reason": "Phát hành có phê duyệt",
        },
    )
    assert ok_pub.status_code == 200
    assert "Đã phát hành cấu hình v2" in ok_pub.text


def test_secrets_page_owner_only_and_rotate() -> None:
    """Chỉ Owner được vào /admin/secrets, tạo & xoay tham chiếu với MFA gần đây."""
    risk_client, _ = _build_client(role=Role.RISK_ADMIN)
    assert risk_client.get("/admin/secrets").status_code == 403

    stale_mfa_client, _ = _build_client(role=Role.OWNER, mfa_recent=False)
    stale_post = stale_mfa_client.post(
        "/admin/secrets",
        data={
            "csrf_token": "cry273-csrf",
            "provider": "ENV_FILE",
            "reference_key": "new-ref-1",
            "reason": "Thêm khóa",
        },
    )
    assert stale_post.status_code == 403

    owner_client, secret_service = _build_client(role=Role.OWNER)
    get_resp = owner_client.get("/admin/secrets")
    assert get_resp.status_code == 200
    assert get_resp.headers.get("cache-control") == "no-store"
    assert "binance-demo-key-v1" in get_resp.text

    create_resp = owner_client.post(
        "/admin/secrets",
        data={
            "csrf_token": "cry273-csrf",
            "provider": "VAULT",
            "reference_key": "vault/crypidian/demo-v2",
            "reason": "Khai báo tham chiếu Vault",
        },
    )
    assert create_resp.status_code == 200
    assert "vault/crypidian/demo-v2" in create_resp.text

    rot_resp = owner_client.post(
        f"/admin/secrets/{SEC_ID}/rotate",
        data={
            "csrf_token": "cry273-csrf",
            "new_reference_key": "binance-demo-key-v2",
            "new_provider": "BINANCE_DEMO",
            "reason": "Xoay khóa định kỳ",
        },
    )
    assert rot_resp.status_code == 200
    assert "Đã xoay tham chiếu khóa sang binance-demo-key-v2" in rot_resp.text
    assert any(i["reference_key"] == "binance-demo-key-v2" for i in secret_service.items)
