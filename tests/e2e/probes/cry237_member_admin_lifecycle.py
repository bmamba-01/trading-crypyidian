# ruff: noqa: PT017, PT018
"""Probe CRY-237 (WP-01D/member-admin): vòng đời thành viên trên PostgreSQL thật.

Chạy trong container ``db-provisioner`` với login ``crypidian_admin_web`` (không superuser, không
BYPASSRLS), dùng ``AuthService`` thật (Argon2 + TOTP + session DB) và ASGI app thật:
mời → chấp nhận (đặt mật khẩu + kích hoạt TOTP) → đăng nhập MFA → đổi role có hiệu lực ngay →
thu hồi lời mời → khôi phục MFA → kiểm audit và không lộ token thô trong DB/audit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from uuid import UUID, uuid4

import pyotp
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    AuditEvent,
    MfaFactor,
    RoleBinding,
    SecretReference,
    UserAccount,
    UserInvitation,
    UserMembership,
    Workspace,
)
from trading_bot.app import create_app
from trading_bot.auth.password_policy import validate_password_policy  # noqa: F401
from trading_bot.auth.security import PasswordManager
from trading_bot.auth.service import AuthenticationFailure, AuthService
from trading_bot.config.settings import AppSettings

STATE = json.loads(os.environ["CRY237_STATE"])
WORKSPACE = UUID(STATE["workspace_id"])
SLUG = STATE["slug"]
ADMIN = "crypidian_admin_web"
OWNER_EMAIL = "owner-237@example.test"
OWNER_PASSWORD = "OwnerStrongPass#2026-A"
INVITEE_EMAIL = "newmember-237@example.test"
INVITEE_PASSWORD = "InviteeStrongPass#2026-B"
REVOKED_EMAIL = "revoked-237@example.test"


def engine(role: str | None = None):
    user = role or os.environ["TRADING_BOT_DATABASE_USER"]
    password_file = (
        f"/run/secrets/database_{role.removeprefix('crypidian_')}_password"
        if role
        else os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]
    )
    return create_async_engine(
        URL.create(
            "postgresql+psycopg",
            username=user,
            password=Path(password_file).read_text().strip(),
            host="postgres",
            database="crypidian",
        ),
        connect_args={"options": "-c timezone=UTC"},
    )


async def scope(session, workspace=WORKSPACE):
    await session.execute(
        text("SELECT set_config('app.workspace_id', :workspace, true)"),
        {"workspace": str(workspace)},
    )


class MemoryMfaSecretProvider:
    """Provider MFA trong RAM: container probe có filesystem chỉ đọc, không có thư mục tạm."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def store_mfa_secret(self, workspace_id: UUID, value: str) -> str:
        reference = f"memory-mfa:{uuid4()}"
        self._values[reference] = value
        return reference

    def resolve_mfa_secret(self, workspace_id: UUID, reference: str) -> str:
        return self._values[reference]

    def delete_mfa_secret(self, workspace_id: UUID, reference: str) -> None:
        self._values.pop(reference, None)


def make_provider() -> MemoryMfaSecretProvider:
    return MemoryMfaSecretProvider()


async def seed_owner(base, provider) -> str:
    """Seed Owner ACTIVE với TOTP đã xác minh; trả về secret TOTP của Owner."""
    owner_secret = pyotp.random_base32()
    async with base() as session, session.begin():
        session.add(Workspace(id=WORKSPACE, name="Member fixture", slug=SLUG, status="ACTIVE"))
        user = UserAccount(
            email_normalized=OWNER_EMAIL,
            password_hash=PasswordManager().hash(OWNER_PASSWORD),
            status="ACTIVE",
        )
        session.add(user)
        await session.flush()
        membership = UserMembership(workspace_id=WORKSPACE, user_id=user.id, status="ACTIVE")
        session.add(membership)
        await session.flush()
        session.add(RoleBinding(workspace_id=WORKSPACE, membership_id=membership.id, role="owner"))
        ref = provider.store_mfa_secret(WORKSPACE, owner_secret)
        session.add(
            SecretReference(
                workspace_id=WORKSPACE, provider="local_mfa", reference_key=ref, status="ACTIVE"
            )
        )
        session.add(
            MfaFactor(
                workspace_id=WORKSPACE,
                membership_id=membership.id,
                factor_type="TOTP",
                secret_reference=ref,
                verified_at=datetime.now(UTC),
            )
        )
    return owner_secret


class Actor:
    """Phiên đã đăng nhập thật bằng AuthService (mật khẩu + TOTP)."""

    def __init__(self, cookie: str, csrf: str) -> None:
        self.cookie = cookie
        self.csrf = csrf

    def headers(self) -> dict[str, str]:
        return {
            "Cookie": f"crypidian_session={self.cookie}",
            "X-CSRF-Token": self.csrf,
        }


async def login(
    auth: AuthService,
    email: str,
    password: str,
    secret: str,
    *,
    clock_now: list[datetime],
    step_seconds: int = 35,
):
    clock_now[0] = clock_now[0] + timedelta(seconds=step_seconds)
    code = pyotp.TOTP(secret).at(clock_now[0].timestamp())
    result = await auth.login(workspace_slug=SLUG, email=email, password=password, code=code)
    return Actor(result.cookie_value, result.csrf_token)


async def run() -> dict[str, object]:
    provider = make_provider()
    base_engine, admin_engine = engine(), engine(ADMIN)
    base = async_sessionmaker(base_engine, expire_on_commit=False)
    admin = async_sessionmaker(admin_engine, expire_on_commit=False)
    clock_now = [datetime.now(UTC)]
    results: dict[str, object] = {}
    try:
        async with admin() as session:
            flags = (
                await session.execute(
                    text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")
                )
            ).one()
            assert flags == (False, False)
        owner_secret = await seed_owner(base, provider)
        auth = AuthService(admin, provider, clock=lambda: clock_now[0])

        app = create_app(AppSettings(app_env="test"))
        app.state.auth_service = auth
        app.state.session_factory = admin
        app.state.mfa_secret_provider = provider
        app.state.approval_service = None
        app.state.member_admin_web_service = None

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            owner = await login(
                auth, OWNER_EMAIL, OWNER_PASSWORD, owner_secret, clock_now=clock_now
            )
            results["owner_real_login_totp"] = True

            # 1. Owner mời thành viên (vai trò owner để kiểm hạ quyền sau khi có owner thứ hai).
            created = await client.post(
                "/api/v1/members/invitations",
                headers=owner.headers(),
                json={
                    "email": INVITEE_EMAIL,
                    "role": "owner",
                    "expires_hours": 24,
                    "reason": "Bổ sung owner dự phòng cho E2E",
                },
            )
            assert created.status_code == 201, created.text
            invite = created.json()["invitation"]
            raw_token = invite["invite_token"]
            assert created.headers["cache-control"] == "no-store"

            listed = await client.get("/api/v1/members/invitations", headers=owner.headers())
            assert listed.status_code == 200
            assert raw_token not in listed.text and "invite_token" not in listed.text
            results["token_not_listed"] = True

            async with admin() as session, session.begin():
                await scope(session)
                row = await session.scalar(
                    select(UserInvitation).where(UserInvitation.email == INVITEE_EMAIL)
                )
                assert row is not None
                assert row.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
                assert row.status == "PENDING" and row.expires_at > datetime.now(UTC)
                invitation_id = row.id
                dump = " ".join(
                    str(value) for value in (row.token_hash, row.email, row.role, row.status)
                )
                assert raw_token not in dump
                audits = (
                    await session.scalars(
                        select(AuditEvent).where(
                            AuditEvent.workspace_id == WORKSPACE,
                            AuditEvent.action == "member.invitation_created",
                        )
                    )
                ).all()
                assert len(audits) == 1
                audit_text = " ".join(
                    str(value)
                    for item in audits
                    for value in (item.reason, item.after_hash, item.before_hash)
                )
                assert raw_token not in audit_text
            results["invite_hash_ttl_audit_no_raw_token"] = True

            # 2. Người được mời mở link, đặt mật khẩu + kích hoạt TOTP.
            page = await client.get(
                "/admin/invite", params={"workspace": str(WORKSPACE), "token": raw_token}
            )
            assert page.status_code == 200
            html = page.text

            def extract_invite_form(html_text: str) -> tuple[str, str, str]:
                s = unescape(
                    re.search(r'name="signed_totp_secret" value="([^"]+)"', html_text).group(1)
                )
                c = unescape(re.search(r'name="csrf_token" value="([^"]+)"', html_text).group(1))
                sec = re.search(r'id="invite-totp-secret"[^>]*>([A-Z2-7]+)<', html_text).group(1)
                return s, c, sec

            signed, form_csrf, invitee_secret = extract_invite_form(html)
            assert raw_token not in (page.headers.get("referrer-policy", ""))

            def accept_form(token: str, totp_code: str, password: str = INVITEE_PASSWORD) -> dict:
                return {
                    "csrf_token": form_csrf,
                    "signed_totp_secret": signed,
                    "workspace": str(WORKSPACE),
                    "invite_token": token,
                    "password": password,
                    "confirm_password": password,
                    "totp_code": totp_code,
                }

            bad = await client.post(
                "/admin/invite",
                data=accept_form(raw_token, "000000"),
                follow_redirects=False,
            )
            assert bad.status_code == 422, bad.status_code
            signed, form_csrf, invitee_secret = extract_invite_form(bad.text)
            weak = await client.post(
                "/admin/invite",
                data=accept_form(raw_token, pyotp.TOTP(invitee_secret).now(), "short"),
                follow_redirects=False,
            )
            assert weak.status_code == 422, weak.status_code
            signed, form_csrf, invitee_secret = extract_invite_form(weak.text)
            async with admin() as session, session.begin():
                await scope(session)
                still_pending = await session.scalar(
                    select(UserInvitation.status).where(UserInvitation.id == invitation_id)
                )
                assert still_pending == "PENDING"
                assert (
                    await session.scalar(
                        select(UserAccount.id).where(UserAccount.email_normalized == INVITEE_EMAIL)
                    )
                ) is None
            results["accept_rejects_bad_totp_and_weak_password_without_activation"] = True

            ok = await client.post(
                "/admin/invite",
                data=accept_form(raw_token, pyotp.TOTP(invitee_secret).now()),
                follow_redirects=False,
            )
            assert ok.status_code == 303, (ok.status_code, ok.text[:300])
            assert ok.headers["location"] == "/admin/login?invited=1"

            replay_page = await client.get(
                "/admin/invite", params={"workspace": str(WORKSPACE), "token": raw_token}
            )
            assert replay_page.status_code == 200
            r_signed, r_csrf, r_secret = extract_invite_form(replay_page.text)
            replay = await client.post(
                "/admin/invite",
                data={
                    "csrf_token": r_csrf,
                    "signed_totp_secret": r_signed,
                    "workspace": str(WORKSPACE),
                    "invite_token": raw_token,
                    "password": INVITEE_PASSWORD,
                    "confirm_password": INVITEE_PASSWORD,
                    "totp_code": pyotp.TOTP(r_secret).now(),
                },
                follow_redirects=False,
            )
            assert replay.status_code == 404, replay.status_code
            async with admin() as session, session.begin():
                await scope(session)
                accepted = await session.scalar(
                    select(UserInvitation.status).where(UserInvitation.id == invitation_id)
                )
                assert accepted == "ACCEPTED"
                user = await session.scalar(
                    select(UserAccount).where(UserAccount.email_normalized == INVITEE_EMAIL)
                )
                assert user is not None and user.status == "ACTIVE"
                assert user.password_hash != INVITEE_PASSWORD
                membership = await session.scalar(
                    select(UserMembership).where(
                        UserMembership.workspace_id == WORKSPACE,
                        UserMembership.user_id == user.id,
                    )
                )
                assert membership is not None and membership.status == "ACTIVE"
                invitee_membership = membership.id
                factor = await session.scalar(
                    select(MfaFactor).where(
                        MfaFactor.workspace_id == WORKSPACE,
                        MfaFactor.membership_id == invitee_membership,
                    )
                )
                assert factor is not None and factor.verified_at is not None
                roles = (
                    await session.scalars(
                        select(RoleBinding.role).where(
                            RoleBinding.membership_id == invitee_membership
                        )
                    )
                ).all()
                assert roles == ["owner"]
            results["accept_activates_after_totp_and_blocks_replay"] = True

            # 3. Đăng nhập thật bằng mật khẩu mới + TOTP vừa kích hoạt.
            try:
                await auth.login(
                    workspace_slug=SLUG,
                    email=INVITEE_EMAIL,
                    password="WrongPassword#2026-X",
                    code=pyotp.TOTP(invitee_secret).now(),
                )
            except AuthenticationFailure as error:
                assert error.status_code == 401
            else:
                raise AssertionError("Sai mật khẩu vẫn đăng nhập được")
            invitee = await login(
                auth, INVITEE_EMAIL, INVITEE_PASSWORD, invitee_secret, clock_now=clock_now
            )
            probe_owner_api = await client.get("/api/v1/members", headers=invitee.headers())
            assert probe_owner_api.status_code == 200, probe_owner_api.text
            results["invitee_login_with_totp_owner_access"] = True

            # 4. Đổi role (hạ quyền) có hiệu lực ngay ở request kế tiếp, thu hồi phiên cũ.
            changed = await client.patch(
                f"/api/v1/members/{invitee_membership}/role",
                headers=owner.headers(),
                json={"role": "operator", "reason": "Hạ quyền sau diễn tập E2E"},
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["revoked_sessions"] >= 1
            stale = await client.get("/api/v1/members", headers=invitee.headers())
            assert stale.status_code == 401, stale.status_code
            invitee2 = await login(
                auth, INVITEE_EMAIL, INVITEE_PASSWORD, invitee_secret, clock_now=clock_now
            )
            forbidden = await client.post(
                "/api/v1/members/invitations",
                headers=invitee2.headers(),
                json={"email": REVOKED_EMAIL, "role": "operator", "reason": "Không đủ quyền"},
            )
            assert forbidden.status_code == 403, forbidden.status_code
            results["role_change_effective_next_request"] = True

            # Không cho hạ quyền owner cuối cùng.
            sole = await client.patch(
                f"/api/v1/members/{invitee_membership}/role",
                headers=owner.headers(),
                json={"role": "owner", "reason": "Khôi phục owner (cần phê duyệt)"},
            )
            results["upgrade_without_approval_service_status"] = sole.status_code

            # 5. Thu hồi lời mời PENDING rồi chứng minh không thể chấp nhận.
            second = await client.post(
                "/api/v1/members/invitations",
                headers=owner.headers(),
                json={
                    "email": REVOKED_EMAIL,
                    "role": "operator",
                    "expires_hours": 24,
                    "reason": "Mời để thu hồi",
                },
            )
            assert second.status_code == 201, second.text
            second_inv = second.json()["invitation"]
            revoked = await client.post(
                f"/api/v1/members/invitations/{second_inv['id']}/revoke",
                headers=owner.headers(),
                json={"reason": "Thu hồi lời mời đã gửi nhầm"},
            )
            assert revoked.status_code == 200 and revoked.json()["status"] == "REVOKED"
            again = await client.post(
                f"/api/v1/members/invitations/{second_inv['id']}/revoke",
                headers=owner.headers(),
                json={"reason": "Thu hồi lần hai"},
            )
            assert again.status_code == 409
            page2 = await client.get(
                "/admin/invite",
                params={"workspace": str(WORKSPACE), "token": second_inv["invite_token"]},
            )
            signed2 = unescape(
                re.search(r'name="signed_totp_secret" value="([^"]+)"', page2.text).group(1)
            )
            csrf2 = unescape(re.search(r'name="csrf_token" value="([^"]+)"', page2.text).group(1))
            secret2 = re.search(r'id="invite-totp-secret"[^>]*>([A-Z2-7]+)<', page2.text).group(1)
            denied = await client.post(
                "/admin/invite",
                data={
                    "csrf_token": csrf2,
                    "signed_totp_secret": signed2,
                    "workspace": str(WORKSPACE),
                    "invite_token": second_inv["invite_token"],
                    "password": INVITEE_PASSWORD,
                    "confirm_password": INVITEE_PASSWORD,
                    "totp_code": pyotp.TOTP(secret2).now(),
                },
                follow_redirects=False,
            )
            assert denied.status_code == 404
            async with admin() as session, session.begin():
                await scope(session)
                assert (
                    await session.scalar(
                        select(UserAccount.id).where(UserAccount.email_normalized == REVOKED_EMAIL)
                    )
                ) is None
            results["revoked_invitation_cannot_be_accepted"] = True

            # 6. Khôi phục MFA có kiểm soát: vô hiệu yếu tố cũ, thu hồi phiên, ghi audit.
            invitee3 = await login(
                auth, INVITEE_EMAIL, INVITEE_PASSWORD, invitee_secret, clock_now=clock_now
            )
            reset = await client.post(
                "/api/v1/members/recovery/mfa-reset",
                headers=owner.headers(),
                json={
                    "membership_id": str(invitee_membership),
                    "reason": "Thành viên mất thiết bị Authenticator",
                },
            )
            assert reset.status_code == 200, reset.text
            assert reset.json()["disabled_factors"] == 1
            stale_after_reset = await client.get("/api/v1/members", headers=invitee3.headers())
            assert stale_after_reset.status_code == 401
            try:
                await login(
                    auth, INVITEE_EMAIL, INVITEE_PASSWORD, invitee_secret, clock_now=clock_now
                )
            except AuthenticationFailure as error:
                assert error.status_code == 401
            else:
                raise AssertionError("MFA đã reset nhưng vẫn đăng nhập được")
            results["mfa_reset_disables_factor_and_sessions"] = True

            # 7. Audit đầy đủ, không chứa token thô.
            async with admin() as session, session.begin():
                await scope(session)
                actions = set(
                    (
                        await session.scalars(
                            select(AuditEvent.action).where(AuditEvent.workspace_id == WORKSPACE)
                        )
                    ).all()
                )
                expected = {
                    "member.invitation_created",
                    "member.invitation_accepted",
                    "member.role_updated",
                    "member.invitation_revoked",
                    "member.mfa_recovery_reset",
                }
                assert expected <= actions, expected - actions
                dumps = (
                    (
                        await session.execute(
                            text(
                                "SELECT coalesce(reason,'') || coalesce(after_hash,'') "
                                "FROM audit_event"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert all(raw_token not in item for item in dumps)
                assert all(second_inv["invite_token"] not in item for item in dumps)
            results["audit_complete_no_raw_token"] = True
        return results
    finally:
        await base_engine.dispose()
        await admin_engine.dispose()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run()), sort_keys=True))
    _ = uuid4
