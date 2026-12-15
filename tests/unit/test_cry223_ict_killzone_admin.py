"""Kiểm thử CRY-223: quy ước ICT, cửa sổ macro và bảng giờ killzone Admin (version + audit)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from trading_bot.app import create_app
from trading_bot.application.killzone_schedule import (
    KillzoneScheduleError,
    KillzoneScheduleService,
)
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings
from trading_bot.domain.market.ict import (
    DEFAULT_KILLZONES,
    KILLZONE_TABLE_VERSION,
    build_macro_windows,
    killzone_table_hash,
    parse_killzone_table,
)

WORKSPACE_ID = UUID("9b2299f1-a58e-45c7-b0ad-83feb0862510")
MEMBERSHIP_ID = UUID("a93c4b18-f76c-4cfb-9bad-9e0aee5ccadc")
USER_ID = UUID("d33fa90f-697d-43bd-8b8f-0a89f3e97f57")


def _identity(*roles: Role) -> AuthIdentity:
    return AuthIdentity(
        principal=Principal(
            user_id=USER_ID,
            membership_id=MEMBERSHIP_ID,
            workspace_id=WORKSPACE_ID,
            roles=frozenset(roles),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        ),
        email="owner@crypidian.test",
    )


def test_killzone_table_version_and_build_macro_windows() -> None:
    assert KILLZONE_TABLE_VERSION == "ck3-killzone-v2"
    macros = build_macro_windows([13, 9, 13])
    assert [m.key for m in macros] == ["macro_0950", "macro_1350"]
    assert macros[0].start == time(9, 50)
    assert macros[0].end == time(10, 10)
    assert macros[1].label_vi == "Macro 13:50–14:10"
    with pytest.raises(ValueError, match="0\\.\\.23"):
        build_macro_windows([24])


def test_parse_killzone_table_replaces_macros_and_hashes_deterministically() -> None:
    rows = [
        {
            "key": item.key,
            "label_vi": item.label_vi,
            "kind": item.kind,
            "start": item.start.strftime("%H:%M"),
            "end": item.end.strftime("%H:%M"),
        }
        for item in DEFAULT_KILLZONES
    ]
    parsed = parse_killzone_table(rows, macro_hours=[8, 14])
    macro_keys = [d.key for d in parsed if d.kind == "macro"]
    assert macro_keys == ["macro_0850", "macro_1450"]
    h1 = killzone_table_hash(parsed, version="ck3-killzone-v2.r1")
    h2 = killzone_table_hash(parsed, version="ck3-killzone-v2.r1")
    assert h1 == h2
    assert len(h1) == 64


@pytest.mark.asyncio
async def test_killzone_schedule_service_versions_persists_and_audits(tmp_path: Path) -> None:
    recorded: list[dict[str, Any]] = []

    class _FakeUnit:
        def record_audit(self, **kwargs: Any) -> None:
            recorded.append(kwargs)

    @asynccontextmanager
    async def _fake_uow(*args: Any, **kwargs: Any):
        yield _FakeUnit()

    state_file = tmp_path / "killzones.json"
    service = KillzoneScheduleService(
        sessions=object(),  # type: ignore[arg-type]
        state_path=state_file,
        unit_of_work=_fake_uow,
    )
    owner = _identity(Role.OWNER).principal
    operator = _identity(Role.OPERATOR).principal

    with pytest.raises(KillzoneScheduleError) as exc_info:
        await service.update_for_workspace(
            operator, rows=[], macro_hours=[9], reason="Operator không được sửa"
        )
    assert exc_info.value.status_code == 403

    base_rows = [
        {
            "key": item.key,
            "label_vi": item.label_vi,
            "kind": item.kind,
            "start": item.start.strftime("%H:%M"),
            "end": item.end.strftime("%H:%M"),
        }
        for item in DEFAULT_KILLZONES
        if item.kind != "macro"
    ]
    updated = await service.update_for_workspace(
        owner,
        rows=base_rows,
        macro_hours=[9, 13],
        reason="Bật thêm cửa sổ Macro 13:50–14:10",
    )
    assert updated.revision == 1
    assert updated.version == f"{KILLZONE_TABLE_VERSION}.r1"
    assert updated.macro_hours == (9, 13)
    assert len(recorded) == 1
    assert recorded[0]["action"] == "ict_killzone_table.update"
    assert recorded[0]["target_id"] == WORKSPACE_ID
    assert recorded[0]["reason"] == "Bật thêm cửa sổ Macro 13:50–14:10"

    reloaded = KillzoneScheduleService(state_path=state_file)
    restored = reloaded.get_for_workspace(WORKSPACE_ID)
    assert restored.version == updated.version
    assert restored.macro_hours == (9, 13)


class _StubAuthService:
    async def issue_csrf_token(self, _cookie: str | None) -> str:
        return "test-csrf-token"

    async def verify_csrf(self, _cookie: str | None, _token: str | None) -> None:
        return None


def test_admin_ict_killzones_routes_enforce_rbac_and_update() -> None:
    app = create_app(AppSettings(app_env="test", process_role="admin-web"))
    app.state.auth_service = _StubAuthService()
    owner = _identity(Role.OWNER)
    operator = _identity(Role.OPERATOR)

    app.dependency_overrides[current_identity] = lambda: operator
    app.dependency_overrides[require_csrf] = lambda: operator
    op_client = TestClient(app)
    assert op_client.get("/admin/ict-killzones").status_code == 403
    assert op_client.post("/admin/ict-killzones", data={"reason": "test"}).status_code == 403

    app.dependency_overrides[current_identity] = lambda: owner
    app.dependency_overrides[require_csrf] = lambda: owner
    client = TestClient(app)
    page = client.get("/admin/ict-killzones")
    assert page.status_code == 200
    assert "Bảng giờ Killzone ICT" in page.text
    assert KILLZONE_TABLE_VERSION in page.text

    post_data: list[tuple[str, str]] = []
    for item in DEFAULT_KILLZONES:
        if item.kind == "macro":
            continue
        post_data.extend(
            [
                ("kz_key", item.key),
                ("kz_label", item.label_vi),
                ("kz_kind", item.kind),
                ("kz_start", item.start.strftime("%H:%M")),
                ("kz_end", item.end.strftime("%H:%M")),
            ]
        )
    post_data.extend(
        [
            ("macro_hours", "9"),
            ("macro_hours", "14"),
            ("reason", "Cập nhật Macro 09:50 và 14:50"),
        ]
    )
    res = client.post(
        "/admin/ict-killzones",
        content=urlencode(post_data),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/admin/ict-killzones?notice=updated"

    updated_page = client.get("/admin/ict-killzones?notice=updated")
    assert updated_page.status_code == 200
    assert f"{KILLZONE_TABLE_VERSION}.r1" in updated_page.text
    assert "Đã cập nhật bảng giờ killzone ICT" in updated_page.text
