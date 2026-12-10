"""Playwright E2E cho nhóm trang Pipeline Learning: observations, splits và training."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import expect, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401 - fixture nạp qua usefixtures
    install_security_headers,
    watch_browser_violations,
)
from trading_bot.admin.learning_observations_page_router import (
    router as observations_page_router,
)
from trading_bot.admin.learning_split_page_router import router as split_page_router
from trading_bot.admin.learning_training_page_router import router as training_page_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import SharedAuthRateLimiter
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

OWNER_COOKIE = "learning-pipeline-owner"
REVIEWER_COOKIE = "learning-pipeline-reviewer"
CSRF_TOKEN = "csrf-learning-pipeline"
WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
NOW = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value == OWNER_COOKIE:
            role = Role.OWNER
            email = "owner@crypidian.io"
        elif cookie_value == REVIEWER_COOKIE:
            role = Role.ANALYST_REVIEWER
            email = "reviewer@crypidian.io"
        else:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=WORKSPACE_ID,
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({role}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email=email, principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "CSRF không hợp lệ")


class _StubObservationsService:
    def for_principal(self, principal: Principal) -> _StubObservationsService:
        del principal
        return self

    async def list_recent(self, *, limit: int = 50) -> tuple[SimpleNamespace, ...]:
        del limit
        return (
            SimpleNamespace(
                kind="observation",
                record_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1"),
                status="ABSTAIN",
                occurred_at=NOW,
                metadata={
                    "challenger_registry_id": "reg-001",
                    "challenger_revision": 2,
                    "challenger_reason": "paper_abstain",
                    "incumbent_status": "active",
                    "snapshot_coverage": 0.98,
                    "snapshot_quality_ok": True,
                    "schema_compatible": True,
                },
            ),
        )


class _StubIncidentHoldService:
    def for_principal(self, principal: Principal) -> _StubIncidentHoldService:
        del principal
        return self

    async def list_history(self, *, limit: int = 200) -> tuple[object, ...]:
        del limit
        return ()

    async def list_open_holds(self, *, limit: int = 100) -> tuple[object, ...]:
        del limit
        return ()

    async def list_actionable_proposals(self, *, limit: int = 20) -> tuple[object, ...]:
        del limit
        return ()


class _StubSplitAdminService:
    def for_principal(self, principal: Principal) -> _StubSplitAdminService:
        del principal
        return self

    async def list_candidates(self) -> tuple[SimpleNamespace, ...]:
        fold_window = SimpleNamespace(
            train=SimpleNamespace(
                start="2026-10-01T00:00+00:00", end="2026-11-15T00:00+00:00", count=1200
            ),
            validation=SimpleNamespace(
                start="2026-11-15T00:00+00:00", end="2026-11-25T00:00+00:00", count=300
            ),
            test=SimpleNamespace(
                start="2026-11-25T00:00+00:00", end="2026-12-01T00:00+00:00", count=250
            ),
        )
        preview = SimpleNamespace(
            data_start="2026-10-01T00:00+00:00",
            data_end="2026-12-01T00:00+00:00",
            symbols=("BTCUSDT", "ETHUSDT"),
            sample_count=1750,
            development_count=1500,
            holdout_count=250,
            exclusion_count=12,
            folds=(fold_window,),
        )
        return (
            SimpleNamespace(
                candidate_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1"),
                trial_record_id=UUID("cccccccc-cccc-cccc-cccc-ccccccccccc1"),
                created_at=NOW - timedelta(hours=2),
                evaluation_cutoff=NOW - timedelta(days=1),
                approved_at=None,
                split_policy_version="split-v2",
                manifest_hash="a" * 64,
                fold_plan_hash="b" * 64,
                preview=preview,
            ),
            SimpleNamespace(
                candidate_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2"),
                trial_record_id=UUID("cccccccc-cccc-cccc-cccc-ccccccccccc2"),
                created_at=NOW - timedelta(days=1),
                evaluation_cutoff=NOW - timedelta(days=2),
                approved_at=NOW - timedelta(hours=6),
                split_policy_version="split-v2",
                manifest_hash="c" * 64,
                fold_plan_hash="d" * 64,
                preview=preview,
            ),
        )


class _StubTrainingAdminService:
    def for_principal(self, principal: Principal) -> _StubTrainingAdminService:
        del principal
        return self

    async def list_eligible_folds(self) -> tuple[SimpleNamespace, ...]:
        return (
            SimpleNamespace(
                normalized_dataset_id="ds-001",
                fold_id="fold-001-abcdef",
                manifest_hash="e" * 64,
                training_samples=1200,
                validation_samples=300,
                feature_count=42,
            ),
        )

    async def list_jobs(self) -> tuple[SimpleNamespace, ...]:
        artifact = SimpleNamespace(
            artifact_id="art-001-998877",
            artifact_hash="f" * 64,
            trainer_version="cpu-trainer-v2",
            artifact_schema_version="v1",
            approval_hash="1" * 64,
            batch_hash="2" * 64,
            feature_schema_hash="3" * 64,
            attempt_content_hash="4" * 64,
        )
        return (
            SimpleNamespace(
                job_id="job-succeeded-001",
                attempt_id="attempt-001",
                status="succeeded",
                stage="complete",
                progress=100,
                manifest_hash="e" * 64,
                fold_id="fold-001-abcdef",
                normalized_dataset_id="ds-001",
                fold_plan_hash="b" * 64,
                training_samples=1200,
                validation_samples=300,
                feature_count=42,
                attempt_count=1,
                lease_generation=1,
                error_code=None,
                cancel_requested=False,
                artifact_result=artifact,
            ),
            SimpleNamespace(
                job_id="job-queued-002",
                attempt_id="attempt-002",
                status="queued",
                stage="queued",
                progress=15,
                manifest_hash="e" * 64,
                fold_id="fold-001-abcdef",
                normalized_dataset_id="ds-001",
                fold_plan_hash="b" * 64,
                training_samples=1200,
                validation_samples=300,
                feature_count=42,
                attempt_count=1,
                lease_generation=1,
                error_code=None,
                cancel_requested=False,
                artifact_result=None,
            ),
        )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_server(app: FastAPI, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    return server, thread


def test_learning_pipeline_pages_observations_splits_training_playwright() -> None:
    """Playwright E2E cho observations, splits và training (desktop + mobile 360px + a11y)."""
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.learning_observations_admin_service = _StubObservationsService()
    app.state.learning_incident_entry_hold_service = _StubIncidentHoldService()
    app.state.learning_split_admin_service = _StubSplitAdminService()
    app.state.learning_training_admin_service = _StubTrainingAdminService()
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    install_security_headers(app)
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    app.include_router(observations_page_router)
    app.include_router(split_page_router)
    app.include_router(training_page_router)

    port = _free_port()
    server, thread = _run_server(app, port)
    base_url = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()

            # 1. Reviewer trên /admin/learning/observations: chỉ đọc, không có tab sự cố.
            rev_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            rev_ctx.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": REVIEWER_COOKIE,
                        "url": base_url,
                        "httpOnly": True,
                        "sameSite": "Strict",
                    }
                ]
            )
            rev_page = rev_ctx.new_page()
            watch_browser_violations(rev_page)
            rev_page.goto(f"{base_url}/admin/learning/observations", wait_until="networkidle")
            expect(
                rev_page.get_by_role("heading", name="Quan sát mô hình và chất lượng dữ liệu")
            ).to_be_visible()
            expect(rev_page.get_by_role("tab", name="Tạm chặn lệnh vào")).to_have_count(0)
            expect(
                rev_page.get_by_text("Mô hình thử nghiệm đang ở trạng thái ABSTAIN", exact=False)
            ).to_be_visible()
            rev_ctx.close()

            # 2. Owner trên cả 3 trang: Desktop 1280px và Mobile 360px.
            owner_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            owner_ctx.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": OWNER_COOKIE,
                        "url": base_url,
                        "httpOnly": True,
                        "sameSite": "Strict",
                    }
                ]
            )
            page = owner_ctx.new_page()
            watch_browser_violations(page)

            # 2a. Observations với 2 tab.
            page.goto(f"{base_url}/admin/learning/observations", wait_until="networkidle")
            expect(page.get_by_role("tab", name="Dữ liệu và đề xuất")).to_be_visible()
            incident_tab = page.get_by_role("tab", name="Tạm chặn lệnh vào")
            expect(incident_tab).to_be_visible()
            incident_tab.click()
            expect(
                page.get_by_role("heading", name="Sự cố dữ liệu và tạm chặn lệnh vào")
            ).to_be_visible()
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            # 2b. Splits: candidate chờ duyệt, bảng fold, trạng thái đã duyệt, sao chép hash.
            page.set_viewport_size({"width": 1280, "height": 800})
            page.goto(f"{base_url}/admin/learning/splits", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Duyệt phân chia dữ liệu")).to_be_visible()
            expect(page.get_by_text("Fold 1", exact=True).first).to_be_visible()
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Đã phê duyệt lúc")
            ).to_be_visible()
            page.get_by_role("button", name="Sao chép hash bản kê").first.click()
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            # 2c. Training: KPI, form chọn fold, card succeeded + details artifact, card queued.
            page.set_viewport_size({"width": 1280, "height": 800})
            page.goto(f"{base_url}/admin/learning/training", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Hàng đợi huấn luyện")).to_be_visible()
            expect(page.get_by_label("Lát dữ liệu đã duyệt")).to_be_visible()
            expect(page.get_by_role("link", name="Mở biểu mẫu đăng ký artifact")).to_be_visible()
            expect(page.get_by_role("button", name="Yêu cầu dừng")).to_be_visible()
            page.get_by_text("Nguồn gốc dữ liệu và lượt chạy").click()
            expect(page.get_by_text("Hash phê duyệt", exact=True)).to_be_visible()
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            owner_ctx.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
