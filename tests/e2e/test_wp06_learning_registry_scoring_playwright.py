"""Playwright E2E cho Cụm 3B Learning: models registry, scoring và model card."""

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
from trading_bot.admin.learning_model_registry_page_router import (
    router as model_registry_page_router,
)
from trading_bot.admin.learning_scorer_model_card_router import (
    router as scorer_model_card_router,
)
from trading_bot.admin.learning_scoring_page_router import (
    router as scoring_page_router,
)
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import SharedAuthRateLimiter
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings
from trading_bot.domain.learning.scorer_model_card import (
    ScorerActionLatencySummary,
    ScorerLatencyStageSummary,
)
from trading_bot.domain.learning.scorer_report_summary import ScorerReportSummary
from trading_bot.domain.learning.scorer_score_event_summary import ScorerScoreEventPage
from trading_bot.domain.learning.scoring_deployment import (
    ScorerDeploymentAdminSnapshot,
    ScorerDeploymentHealth,
    ScorerDeploymentMode,
)

pytestmark = pytest.mark.usefixtures("browser_violations")

OWNER_COOKIE = "learning-registry-owner"
CSRF_TOKEN = "csrf-learning-registry"
WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
REPORT_ID = UUID("d1f2a6cc-d185-4a16-949b-844688cd4edb")
ENTRY_ID = UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee1")
ARTIFACT_ID = UUID("ffffffff-ffff-ffff-ffff-fffffffffff1")
BOT_ID = UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 12, 10, 4, 30, tzinfo=UTC)


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != OWNER_COOKIE:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=WORKSPACE_ID,
            user_id=UUID("33333333-3333-3333-3333-333333333333"),
            membership_id=UUID("44444444-4444-4444-4444-444444444444"),
            roles=frozenset({Role.OWNER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="owner@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "CSRF không hợp lệ")


class _StubModelRegistryService:
    def for_principal(self, principal: Principal) -> _StubModelRegistryService:
        del principal
        return self

    async def list_entries(self) -> tuple[SimpleNamespace, ...]:
        return (
            SimpleNamespace(
                id=ENTRY_ID,
                artifact_id=ARTIFACT_ID,
                artifact_hash="a" * 64,
                manifest_hash="b" * 64,
                fold_plan_hash="c" * 64,
                evaluation_report_id=REPORT_ID,
                state=SimpleNamespace(value="evaluated"),
                revision=1,
                created_at=NOW - timedelta(hours=3),
            ),
        )

    async def count_entries(self, *, state=None) -> int:
        del state
        return 1

    async def list_entries_page(self, *, offset: int, limit: int) -> tuple[SimpleNamespace, ...]:
        del offset, limit
        return await self.list_entries()

    async def get_active_pointer(self) -> SimpleNamespace:
        return SimpleNamespace(registry_id=None, version=0)

    async def list_events(self, entry_id: UUID) -> tuple[SimpleNamespace, ...]:
        del entry_id
        return (
            SimpleNamespace(
                sequence=1,
                action=SimpleNamespace(value="register"),
                from_state=None,
                to_state=SimpleNamespace(value="draft"),
                actor_membership_id=UUID("44444444-4444-4444-4444-444444444444"),
                reason_code="MANUAL_REGISTER",
                mfa_verified_at=NOW - timedelta(hours=3),
                reason="Đăng ký artifact từ pipeline huấn luyện",
                created_at=NOW - timedelta(hours=3),
            ),
        )

    async def list_events_for_entries(
        self, registry_ids: tuple[UUID, ...], *, per_entry_limit: int = 20
    ) -> dict[UUID, tuple[SimpleNamespace, ...]]:
        del per_entry_limit
        return {registry_id: await self.list_events(registry_id) for registry_id in registry_ids}


def _report_summary() -> ScorerReportSummary:
    return ScorerReportSummary(
        evaluation_report_id=REPORT_ID,
        created_at=NOW - timedelta(hours=1),
        evaluated_at=NOW - timedelta(hours=1),
        status="INCONCLUSIVE",
        report_hash="a" * 64,
        proof_hash="b" * 64,
        scorer_artifact_hash="c" * 64,
        base_artifact_hash="d" * 64,
        policy_hash="e" * 64,
        policy_version="test-policy-v1",
        manifest_hash="f" * 64,
        fold_plan_hash="1" * 64,
        fold_id="fold-test-01",
        vector_schema_version="scorer-vector-v2",
        vector_schema_hash="2" * 64,
        candidate_completeness_verified=False,
        scored_candidate_coverage_verified=False,
        test_sample_count=9,
        opportunity_count=90,
        class_support=((-1, 3), (0, 2), (1, 4)),
        confusion_matrix=((1, 0, 1, 1), (0, 2, 0, 0), (0, 0, 3, 1)),
        coverage=0.75,
        abstain_count=2,
        log_loss=0.41,
        brier_score=0.18,
        expected_calibration_error=0.08,
        false_veto_count=1,
        false_veto_rate=0.25,
        candidate_retention=0.67,
        candidate_count=6,
        scored_candidate_count=4,
        approved_candidate_count=3,
        no_candidate_count=80,
        input_excluded_count=2,
        not_run_count=2,
    )


class _StubScoringDeploymentService:
    def for_principal(self, principal: Principal) -> _StubScoringDeploymentService:
        del principal
        return self

    async def load_admin_scoring_deployment(self) -> ScorerDeploymentAdminSnapshot:
        return ScorerDeploymentAdminSnapshot(
            workspace_id=WORKSPACE_ID,
            mode=ScorerDeploymentMode.DISABLED,
            deployment_event_id=None,
            deployment_revision=0,
            active_pointer_version=0,
            health=ScorerDeploymentHealth.DISABLED,
            runtime_usable=False,
        )


class _StubReportReadModel:
    async def load_latest_summary(self, workspace_id: UUID) -> ScorerReportSummary:
        del workspace_id
        return _report_summary()

    async def load_report_summary(
        self, workspace_id: UUID, report_id: UUID
    ) -> ScorerReportSummary | None:
        del workspace_id
        return _report_summary() if report_id == REPORT_ID else None


class _StubScoreEventReadModel:
    async def load_page(self, workspace_id: UUID, *, page: int = 1) -> ScorerScoreEventPage:
        del workspace_id
        return ScorerScoreEventPage(items=(), page=page, has_next=False)


class _StubBotService:
    async def list_bots(self, principal: Principal) -> list[dict[str, object]]:
        del principal
        return [{"id": str(BOT_ID), "name": "main-a", "account": {"mode": "PAPER"}}]


class _StubModelCardReadModel:
    async def load_action_latency(
        self,
        *,
        principal: Principal,
        bot_id: UUID,
        report: ScorerReportSummary,
        window_code: str,
    ) -> ScorerActionLatencySummary:
        del principal, report
        return ScorerActionLatencySummary(
            bot_id=bot_id,
            window_code=window_code,
            window_start=NOW - timedelta(days=7),
            as_of=NOW,
            candidate_decision_count=130,
            candidate_no_intent_count=1,
            future_intent_count=0,
            stages=(
                ScorerLatencyStageSummary(
                    stage="signal_available_to_intent",
                    valid_sample_count=11,
                    invalid_timestamp_count=0,
                    p50_ms=None,
                    p95_ms=None,
                ),
                ScorerLatencyStageSummary(
                    stage="evidence_persisted_to_intent",
                    valid_sample_count=120,
                    invalid_timestamp_count=0,
                    p50_ms=42,
                    p95_ms=110,
                ),
                ScorerLatencyStageSummary(
                    stage="decision_persisted_to_intent",
                    valid_sample_count=120,
                    invalid_timestamp_count=0,
                    p50_ms=18,
                    p95_ms=55,
                ),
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


def test_learning_registry_scoring_and_model_card_playwright() -> None:
    """Playwright E2E cho models registry, scoring và model card (desktop + mobile 360px)."""
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.learning_model_registry_service = _StubModelRegistryService()
    app.state.learning_scoring_deployment_service = _StubScoringDeploymentService()
    app.state.learning_scoring_report_read_model = _StubReportReadModel()
    app.state.learning_scoring_score_event_read_model = _StubScoreEventReadModel()
    app.state.bot_admin_service = _StubBotService()
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.learning_scorer_model_card_read_model = _StubModelCardReadModel()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    install_security_headers(app)
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    app.include_router(model_registry_page_router)
    app.include_router(scoring_page_router)
    app.include_router(scorer_model_card_router)

    port = _free_port()
    server, thread = _run_server(app, port)
    base_url = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            context.add_cookies(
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
            page = context.new_page()
            watch_browser_violations(page)

            # 1. Model Registry (/admin/learning/models?artifact_id=...).
            page.goto(
                f"{base_url}/admin/learning/models?artifact_id={ARTIFACT_ID}",
                wait_until="networkidle",
            )
            expect(page.get_by_role("heading", name="Quản lý mô hình học")).to_be_visible()
            expect(page.get_by_role("textbox", name="Mã artifact")).to_have_value(str(ARTIFACT_ID))
            page.get_by_text("Thao tác quản trị").click()
            expect(page.get_by_role("button", name="Duyệt mô hình")).to_be_visible()
            page.get_by_role("button", name="Sao chép mã registry").first.click()
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            # 2. Scoring (/admin/learning/scoring): INCONCLUSIVE, ma trận nhầm lẫn, model card.
            page.set_viewport_size({"width": 1280, "height": 800})
            page.goto(f"{base_url}/admin/learning/scoring", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Điều phối chấm điểm mô hình")).to_be_visible()
            expect(page.locator("#learning-scoring-inconclusive-note")).to_be_visible()
            expect(page.locator("#learning-scoring-confusion-matrix")).to_be_visible()
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            # 3. Model Card (/admin/learning/model-card?report_id=...) qua link từ scoring.
            page.set_viewport_size({"width": 1280, "height": 800})
            page.get_by_role("link", name="Mở thẻ mô hình và độ trễ PAPER").click()
            expect(page).to_have_url(f"{base_url}/admin/learning/model-card?report_id={REPORT_ID}")
            expect(page.get_by_role("heading", name="Thẻ thông tin bộ chấm điểm")).to_be_visible()
            expect(page.locator("#model-card-inconclusive-note")).to_be_visible()

            # Query rỗng từ form (bot_id="") không bị lỗi 422.
            page.goto(
                f"{base_url}/admin/learning/model-card?report_id={REPORT_ID}&bot_id=&window=7d",
                wait_until="networkidle",
            )
            expect(page.get_by_role("heading", name="Thẻ thông tin bộ chấm điểm")).to_be_visible()

            page.get_by_label("Bot PAPER (mô phỏng)").select_option(str(BOT_ID))
            page.get_by_label("Khoảng thời gian").select_option("7d")
            page.get_by_role("button", name="Xem thống kê độ trễ").click()
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Chưa đủ mẫu để công bố percentile (11 / 100).")
            ).to_be_visible()

            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
