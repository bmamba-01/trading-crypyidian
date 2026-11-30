"""Unit test TDD cho CRY-79 / MI-5: Xác suất chế độ thị trường (HMM lọc, đã hiệu chuẩn)."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from trading_bot.app import create_app
from trading_bot.application.bot_reporting import BotReportError
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings
from trading_bot.domain.market.hmm_regime import (
    HMM_REGIME_MODEL_VERSION,
    REGIME_STATES,
    GaussianHMMParams,
    HMMRegimeSettings,
    assess_hmm_regime_series,
    compute_reliability_diagram,
    forward_filter_step,
)

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "btcusdt_1h_sig1_golden.json"
BOT_ID = UUID("11111111-1111-4111-8111-111111111111")
WORKSPACE_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
MEMBERSHIP_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


def _load_golden_bars() -> list[dict[str, Any]]:
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    bars: list[dict[str, Any]] = []
    for item in raw["bars"]:
        open_dt = datetime.fromisoformat(item["open_time"].replace("Z", "+00:00"))
        bars.append(
            {
                "time": int(open_dt.timestamp()),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "volume": float(item["volume"]),
            }
        )
    return bars


def _synthetic_regime_bars(total: int = 240) -> list[dict[str, Any]]:
    """Tạo chuỗi nến 3 chế độ rõ ràng: đi ngang -> xu hướng tăng -> biến động mạnh."""
    bars: list[dict[str, Any]] = []
    start = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    price = 50000.0
    for i in range(total):
        phase = (i // 40) % 3
        if phase == 0:
            # Đi ngang biên độ hẹp, dao động qua lại
            delta = 25.0 if i % 2 == 0 else -24.0
            spread = 45.0
        elif phase == 1:
            # Xu hướng tăng đều
            delta = 180.0
            spread = 90.0
        else:
            # Biến động mạnh đảo chiều liên tục
            delta = 650.0 if i % 2 == 0 else -640.0
            spread = 900.0
        open_p = price
        close_p = max(1000.0, open_p + delta)
        high_p = max(open_p, close_p) + spread * 0.5
        low_p = min(open_p, close_p) - spread * 0.5
        bars.append(
            {
                "time": int((start + timedelta(hours=i)).timestamp()),
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": 1000.0 + phase * 500.0,
            }
        )
        price = close_p
    return bars


def test_forward_filter_step_sums_to_one_and_is_causal() -> None:
    params = GaussianHMMParams(
        states=REGIME_STATES,
        initial_probs=(0.34, 0.33, 0.33),
        transition_matrix=(
            (0.8, 0.15, 0.05),
            (0.15, 0.75, 0.10),
            (0.10, 0.10, 0.80),
        ),
        means=(
            (0.005, 0.006, 0.65, 0.010),
            (0.001, 0.002, 0.15, 0.003),
            (0.015, 0.020, 0.35, 0.030),
        ),
        variances=(
            (1e-4, 1e-4, 0.05, 1e-4),
            (1e-4, 1e-4, 0.05, 1e-4),
            (1e-4, 1e-4, 0.05, 1e-4),
        ),
    )
    probs = forward_filter_step((0.34, 0.33, 0.33), (0.006, 0.005, 0.72, 0.011), params)
    assert len(probs) == 3
    assert math.isclose(sum(probs), 1.0, rel_tol=1e-9, abs_tol=1e-9)
    assert all(0.0 <= p <= 1.0 for p in probs)
    # Quan sát khớp đặc trưng TREND nên xác suất TREND chiếm ưu thế
    assert probs[0] > probs[1]
    assert probs[0] > probs[2]


def test_prefix_invariance_on_real_golden_btcusdt_bars() -> None:
    """Cắt chuỗi tại t cho ra đúng xác suất lọc, hạng và hiệu chuẩn tại t (không lookahead)."""
    bars = _load_golden_bars()
    settings = HMMRegimeSettings(
        vol_window=14,
        er_window=14,
        rolling_window=80,
        min_fit_bars=50,
        refit_every_bars=10,
        min_calibration_samples=25,
        max_ece=0.25,
    )
    full = assess_hmm_regime_series(bars, settings=settings)
    assert full.model_version == HMM_REGIME_MODEL_VERSION
    assert full.status == "OK"
    assert full.display_title_vi == "Xác suất chế độ thị trường"
    assert "quantum" not in full.display_title_vi.lower()

    by_index_full = {pt.index: pt for pt in full.history}
    for cut in (120, 160, 200):
        prefix = assess_hmm_regime_series(bars[:cut], settings=settings)
        assert prefix.status == "OK"
        assert prefix.latest is not None
        t_idx = cut - 1
        assert prefix.latest.index == t_idx
        ref = by_index_full[t_idx]
        for state in REGIME_STATES:
            assert math.isclose(
                prefix.latest.filtered_probabilities[state],
                ref.filtered_probabilities[state],
                rel_tol=1e-12,
                abs_tol=1e-12,
            )
        assert prefix.latest.tiers == ref.tiers
        assert prefix.latest.calibration.is_calibrated == ref.calibration.is_calibrated
        assert prefix.latest.display_probabilities == ref.display_probabilities
        assert prefix.latest.display_summary_vi == ref.display_summary_vi


def test_insufficient_data_fails_closed() -> None:
    bars = _synthetic_regime_bars(30)
    res = assess_hmm_regime_series(bars)
    assert res.status == "INSUFFICIENT_DATA"
    assert res.latest is None
    assert "quantum" not in json.dumps(res.to_dict(), ensure_ascii=False).lower()


def test_uncalibrated_hides_percentages_and_shows_tiers() -> None:
    """Khi chưa đủ mẫu hoặc ECE vượt ngưỡng, ẩn % và chỉ hiện hạng cao/trung bình/thấp."""
    bars = _synthetic_regime_bars(100)
    # Yêu cầu min_calibration_samples lớn để ép chưa hiệu chuẩn
    settings = HMMRegimeSettings(
        rolling_window=40,
        min_fit_bars=30,
        refit_every_bars=10,
        min_calibration_samples=500,
    )
    res = assess_hmm_regime_series(bars, settings=settings)
    assert res.status == "OK"
    assert res.latest is not None
    assert res.latest.calibration.is_calibrated is False
    assert res.latest.calibration.status_vi == "Chưa hiệu chuẩn"
    assert res.latest.display_probabilities is None
    assert "%" not in res.latest.display_summary_vi
    assert "Chưa hiệu chuẩn" in res.latest.display_summary_vi
    assert set(res.latest.tiers.values()).issubset({"cao", "trung bình", "thấp"})


def test_compute_reliability_diagram_and_calibrated_display() -> None:
    preds = [{"TREND": 0.85, "RANGE": 0.10, "HIGH_VOLATILITY": 0.05} for _ in range(20)] + [
        {"TREND": 0.10, "RANGE": 0.80, "HIGH_VOLATILITY": 0.10} for _ in range(20)
    ]
    # 17/20 TREND đúng (85%), 16/20 RANGE đúng (80%) -> rất khớp độ tự tin
    actuals = (["TREND"] * 17 + ["RANGE"] * 3) + (["RANGE"] * 16 + ["TREND"] * 4)
    report = compute_reliability_diagram(preds, actuals, num_bins=5, min_samples=30, max_ece=0.10)
    assert report.is_calibrated is True
    assert report.status_vi == "Đã hiệu chuẩn"
    assert report.sample_count == 40
    assert report.expected_calibration_error is not None
    assert report.expected_calibration_error <= 0.10
    assert report.brier_score is not None
    assert len(report.reliability_diagram) == 5
    assert sum(b.count for b in report.reliability_diagram) == 40

    # Kiểm tra end-to-end với chuỗi 3 chế độ tách biệt đủ dài
    bars = _synthetic_regime_bars(240)
    settings = HMMRegimeSettings(
        vol_window=10,
        er_window=10,
        rolling_window=60,
        min_fit_bars=40,
        refit_every_bars=10,
        min_calibration_samples=30,
        max_ece=0.35,
    )
    res = assess_hmm_regime_series(bars, settings=settings)
    assert res.status == "OK"
    assert res.latest is not None
    assert res.latest.calibration.is_calibrated is True
    assert res.latest.display_probabilities is not None
    assert sum(res.latest.display_probabilities.values()) == 100
    assert "%" in res.latest.display_summary_vi
    assert "quantum" not in json.dumps(res.to_dict(), ensure_ascii=False).lower()


class _RegimeReportingStub:
    def __init__(self, bars: list[dict[str, Any]], error: BotReportError | None = None) -> None:
        self.bars = bars
        self.error = error

    async def get_regime_probabilities(
        self,
        principal: Principal,
        *,
        bot_id: UUID,
        symbol: str,
        timeframe: str,
        limit: int = 240,
    ) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        assessment = assess_hmm_regime_series(self.bars[-limit:])
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            **assessment.to_dict(),
        }


class _AdminStub:
    async def list_bots(self, principal: Principal) -> list[dict[str, Any]]:
        return [{"id": str(BOT_ID), "name": "Bot BTC", "status": "ENABLED"}]


def test_regime_probabilities_api_endpoint_no_store_and_no_quantum() -> None:
    app = create_app(AppSettings(app_env="test"))
    principal = Principal(
        workspace_id=WORKSPACE_ID,
        membership_id=MEMBERSHIP_ID,
        user_id=UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=principal, email="owner@crypidian.test"
    )
    app.state.bot_admin_service = _AdminStub()
    app.state.bot_reporting_service = _RegimeReportingStub(_synthetic_regime_bars(240))
    client = TestClient(app)
    url = f"/admin/api/chart/regime-probabilities?bot_id={BOT_ID}&symbol=BTCUSDT&timeframe=1h"
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["status"] == "ok"
    assert body["model_version"] == HMM_REGIME_MODEL_VERSION
    assert body["display_title_vi"] == "Xác suất chế độ thị trường"
    assert "quantum" not in resp.text.lower()

    # Validate bad timeframe / missing symbol
    assert client.get(url.replace("1h", "2h")).status_code == 422
    assert (
        client.get(f"/admin/api/chart/regime-probabilities?bot_id={BOT_ID}&symbol=").status_code
        == 422
    )

    # Validate BotReportError mapping (404)
    app.state.bot_reporting_service = _RegimeReportingStub(
        [], error=BotReportError(404, "REPORT_NOT_FOUND", "Không tìm thấy báo cáo bot.")
    )
    assert client.get(url).status_code == 404
