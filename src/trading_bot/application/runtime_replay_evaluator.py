"""Bộ chuyển context replay sang các thành phần quyết định và PAPER runtime dùng chung."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, ClassVar, cast

from trading_bot.application.backtest import (
    BacktestRunner,
    EvaluationReport,
    ReplayEvaluator,
    ReplayManifest,
    ReplayObservation,
    ReplayRejected,
)
from trading_bot.application.backtest_decision_opportunities import (
    DecisionOutcome,
    ReplayDecisionOpportunity,
    metadata_hash,
)
from trading_bot.application.backtest_sensitivity import (
    SensitivityRun,
    SensitivityScenario,
    run_sensitivity,
)
from trading_bot.application.decision_snapshot_builder import build_decision_snapshot_from_bars
from trading_bot.application.learning_feature_vector import (
    LearningFeatureVectorBuildError,
    build_learning_feature_vector,
)
from trading_bot.application.paper_decision_cycle import (
    DecisionCycleOutcome,
    DecisionCycleResult,
    PaperDecisionCycle,
)
from trading_bot.application.strategy_market_requirements import entry_timeframe_for_release
from trading_bot.config.workspace_settings import PublishedWorkspaceSettings
from trading_bot.domain.execution.funding import (
    FUNDING_AMOUNT_QUANTUM,
    FundingSettlement,
    settled_funding_amount,
)
from trading_bot.domain.execution.paper import (
    OrderStatus,
    PaperBar,
    PaperExecutionGateway,
    PaperPosition,
)
from trading_bot.domain.learning.evaluation import EvaluationTrade, calculate_entry_features_hash
from trading_bot.domain.learning.feature_vector import LearningFeatureVector
from trading_bot.domain.risk.drawdown_breaker import (
    ClosedTradePnl,
    drawdown_policy_for,
    evaluate_drawdown_breaker,
)
from trading_bot.domain.risk.engine import RiskDecision, RiskState
from trading_bot.domain.risk.planner import (
    AccountSnapshot,
    CostModel,
    OpenExposure,
    PlannerSettings,
    PlanRejected,
    TradePlan,
)
from trading_bot.domain.risk.risk_windows import (
    RealizedTradePnlEvent,
    calculate_loss_windows,
    loss_window_policy_for,
)
from trading_bot.domain.strategy.contracts import (
    DecisionSnapshot,
    FeatureQuality,
    NoTrade,
    StrategyCandidate,
)
from trading_bot.domain.strategy.exit_override import ExitOverride
from trading_bot.domain.strategy.registry import StrategyRegistry
from trading_bot.domain.strategy.rules_fx8 import exit_evidence_spec

ZERO = Decimal("0")
ONE = Decimal("1")


class ReplayEvaluationContextError(ValueError):
    """Từ chối replay khi thiếu state hoặc lineage đã ghim."""


@dataclass(frozen=True, slots=True)
class ReplayExitEvidence:
    """Bằng chứng thoát lệnh point-in-time của một recipe tại một execution bar.

    `channel_low`/`channel_high` là đáy thấp nhất/đỉnh cao nhất của N nến chiến lược đã đóng
    trước khi execution bar mở. `feature_value` chỉ có khi execution bar đóng cùng lúc với
    một nến chiến lược, vì feature được tính trên nến chiến lược đã đóng.
    """

    symbol: str
    bar_key: str
    recipe_id: str
    strategy_bar_closed: bool
    channel_low: Decimal | None = None
    channel_high: Decimal | None = None
    feature_value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ReplayEvaluationContext:
    """Trạng thái point-in-time và sự kiện PAPER mới mà composition root cung cấp."""

    published_settings: PublishedWorkspaceSettings
    evaluated_at: datetime
    planner_settings: PlannerSettings
    account: AccountSnapshot
    risk_state: RiskState
    open_exposures: tuple[OpenExposure, ...]
    cost_model: CostModel
    feature_schema_hash: str
    pipeline_content_hash: str
    execution_events: tuple[PaperBar, ...]
    reserve_risk: Callable[[RiskDecision, str], bool]
    opposing_signal: bool | None = None
    atr_by_symbol: tuple[tuple[str, Decimal], ...] = ()
    atr_by_bar: tuple[tuple[str, str, Decimal], ...] = ()
    opposing_signal_by_bar: tuple[tuple[str, str, bool | None], ...] = ()
    exit_evidence_by_bar: tuple[ReplayExitEvidence, ...] = ()
    # FX-3 lát 3b: kỳ funding đã chốt từ bundle (mốc <= quyết định hiện tại), tăng dần theo mốc.
    funding_settlements: tuple[FundingSettlement, ...] = ()
    # CRY-544: chỉ nhân khoản funding phải trả; không khuếch đại khoản được nhận.
    funding_cost_multiplier: Decimal = Decimal("1")


ContextProvider = Callable[[DecisionSnapshot], ReplayEvaluationContext]


@dataclass(frozen=True, slots=True)
class _ReplayReservation:
    """Ngân sách risk của intent PAPER, được reducer đối soát từ gateway."""

    plan: TradePlan
    decision: RiskDecision


class ReplayAccountState:
    """Reducer vốn, exposure và reservation từ các sự kiện gateway PAPER."""

    def __init__(self, context: ReplayEvaluationContext) -> None:
        self._initial_equity = context.account.equity
        self._initial_margin = context.account.available_margin
        self._initial_exposures = context.open_exposures
        self._initial_position_count = context.risk_state.open_position_count
        self._initial_pending_risk = context.risk_state.pending_reservation_risk
        self._initial_pending_notional = context.risk_state.pending_reservation_notional
        self._initial_pending_symbol_notional = (
            context.risk_state.pending_symbol_reservation_notional
        )
        self._initial_pending_margin = context.risk_state.pending_reservation_initial_margin
        self._initial_pending_count = context.risk_state.pending_reservation_count
        self._initial_realized_loss_today = context.risk_state.realized_loss_today
        self._initial_realized_loss_rolling = context.risk_state.realized_loss_rolling
        self._seed_captured_at = context.account.captured_at
        self._closed_pnl: dict[str, Decimal] = {}
        self._closed_at: dict[str, datetime] = {}
        self._unrealized_pnl: Decimal = ZERO

    def record_close(self, position_id: str, closed_at: datetime) -> None:
        """Ghi mốc đóng vị thế (giờ đóng của execution bar) để xếp lỗ vào đúng cửa sổ."""
        self._closed_at.setdefault(position_id, closed_at)

    @property
    def unrealized_pnl(self) -> Decimal:
        """Tổng PnL chưa hiện thực (Mark-to-Market) của các vị thế đang mở."""
        return self._unrealized_pnl

    @property
    def realized_pnl(self) -> Decimal:
        """Tổng PnL đã chốt của các vị thế đã đóng."""
        return sum(self._closed_pnl.values(), ZERO)

    def project(
        self,
        context: ReplayEvaluationContext,
        gateway: PaperExecutionGateway,
        reservations: dict[str, _ReplayReservation],
        *,
        candidate_symbol: str,
        mark_prices: Mapping[str, Decimal] | None = None,
    ) -> tuple[AccountSnapshot, RiskState, tuple[OpenExposure, ...]]:
        """Tạo snapshot point-in-time, bỏ qua số dư/exposure provider trả lại."""
        workspace_id = context.account.workspace_id
        account_id = context.account.account_id
        open_exposures = list(self._initial_exposures)
        open_count = self._initial_position_count
        pending_risk = self._initial_pending_risk
        pending_notional = self._initial_pending_notional
        pending_symbol_notional = self._initial_pending_symbol_notional
        pending_margin = self._initial_pending_margin
        pending_count = self._initial_pending_count
        allocated_margin = ZERO
        unrealized_pnl = ZERO

        for intent_id, reservation in reservations.items():
            plan = reservation.plan
            order = gateway.order(intent_id)
            position = gateway.position(intent_id)
            requested = plan.quantity
            filled_fraction = order.filled_quantity / requested
            remaining_fraction = order.remaining_quantity / requested
            if position is not None and not position.is_closed and position.quantity > ZERO:
                filled_fraction = min(Decimal("1"), position.quantity / requested)
                open_exposures.append(
                    OpenExposure(
                        workspace_id=workspace_id,
                        account_id=account_id,
                        symbol=plan.symbol,
                        notional=plan.notional * filled_fraction,
                        risk_amount=plan.estimated_loss * filled_fraction,
                    )
                )
                open_count += 1
                allocated_margin += plan.initial_margin * filled_fraction
                if mark_prices is not None:
                    mark = mark_prices.get(plan.symbol)
                    if type(mark) is not Decimal or not mark.is_finite() or mark <= ZERO:
                        raise ReplayEvaluationContextError(
                            "MTM_MARK_PRICE_MISSING: thiếu hoặc sai giá mark cho vị thế mở "
                            f"{plan.symbol}."
                        )
                    direction_sign = ONE if position.direction == "long" else -ONE
                    pos_unrealized = (
                        (mark - position.entry_execution_price)
                        * position.quantity
                        * position.contract_multiplier
                        * direction_sign
                    )
                    unrealized_pnl += pos_unrealized
            elif position is not None and position.is_closed:
                self._closed_pnl[position.position_id] = position.net_realized_pnl
                # Vị thế đóng ngoài vòng monitor: lấy mốc đánh giá hiện tại, không lùi về quá khứ.
                self._closed_at.setdefault(position.position_id, context.evaluated_at)

            if (
                order.status
                in {
                    OrderStatus.ACCEPTED,
                    OrderStatus.PARTIALLY_FILLED,
                    OrderStatus.UNKNOWN,
                }
                and order.remaining_quantity > ZERO
            ):
                if position is None or position.is_closed:
                    pending_count += 1
                pending_risk += reservation.decision.requested_risk * remaining_fraction
                pending_notional += plan.notional * remaining_fraction
                if plan.symbol == candidate_symbol:
                    pending_symbol_notional += plan.notional * remaining_fraction
                pending_margin += plan.initial_margin * remaining_fraction

        self._unrealized_pnl = unrealized_pnl
        realized_pnl = sum(self._closed_pnl.values(), ZERO)
        # Lỗ ngày reset theo múi giờ cấu hình workspace (mặc định 00:00 UTC) và lỗ trượt 24 giờ,
        # dùng cùng một hàm với runtime (CRY-197 / FX-2).
        risk_cfg = context.published_settings.settings.risk
        loss_policy = loss_window_policy_for(risk_cfg.loss_window_timezone)
        windows = calculate_loss_windows(
            (
                RealizedTradePnlEvent(
                    trade_id=position_id,
                    closed_at=self._closed_at[position_id],
                    net_pnl=amount,
                )
                for position_id, amount in self._closed_pnl.items()
            ),
            as_of=context.evaluated_at,
            policy=loss_policy,
        )
        # Lỗ có sẵn trong seed không có mốc từng lệnh: tính vào cửa sổ chứa thời điểm chụp seed.
        seed_loss_today = (
            self._initial_realized_loss_today
            if self._seed_captured_at >= windows.daily_window_start
            else ZERO
        )
        seed_loss_rolling = (
            self._initial_realized_loss_rolling
            if self._seed_captured_at >= windows.rolling_window_start
            else ZERO
        )
        # Snapshot tài khoản replay được dựng lại hoàn toàn từ gateway tại lượt này, nên mốc chụp
        # là mốc dữ liệu thị trường của lượt (không muộn hơn decision_time). Trước 16/11/2026 mốc
        # giữ nguyên lúc seed: sau ``max_account_age`` (1 ngày) mọi candidate bị loại
        # ACCOUNT_STATE_STALE nên backtest dài ngày gần như không có lệnh (phát hiện ở AI-3).
        captured_at = max(context.account.captured_at, context.risk_state.market_data_as_of)
        account = replace(
            context.account,
            captured_at=captured_at,
            equity=self._initial_equity + realized_pnl + unrealized_pnl,
            available_margin=self._initial_margin - allocated_margin,
        )
        # CRY-197 (FX-2): replay áp ngắt mạch drawdown đồng nhất với runtime PAPER.
        drawdown_tripped = context.risk_state.drawdown_breaker_tripped
        if not drawdown_tripped and self._initial_equity > ZERO:
            drawdown_state = evaluate_drawdown_breaker(
                seed_equity=self._initial_equity,
                closed_trades=(
                    ClosedTradePnl(closed_at=self._closed_at[position_id], net_pnl=amount)
                    for position_id, amount in self._closed_pnl.items()
                ),
                current_equity=account.equity,
                baseline_at=None,
                policy=drawdown_policy_for(risk_cfg.max_drawdown_fraction),
            )
            drawdown_tripped = drawdown_state.tripped
        risk_state = replace(
            context.risk_state,
            account_captured_at=captured_at,
            equity=account.equity,
            available_margin=account.available_margin,
            open_exposures=tuple(open_exposures),
            realized_loss_today=seed_loss_today + windows.realized_loss_today,
            realized_loss_rolling=seed_loss_rolling + windows.realized_loss_rolling,
            open_position_count=open_count,
            pending_reservation_initial_margin=pending_margin,
            pending_reservation_risk=pending_risk,
            pending_reservation_notional=pending_notional,
            pending_symbol_reservation_notional=pending_symbol_notional,
            pending_reservation_count=pending_count,
            drawdown_breaker_tripped=drawdown_tripped,
        )
        return account, risk_state, tuple(open_exposures)


@dataclass(frozen=True, slots=True)
class RuntimePaperReplayRun:
    """Kết quả BASE và các trade đóng theo hợp đồng repository hiện có."""

    sensitivity_run: SensitivityRun
    trade_outcomes: tuple[EvaluationTrade, ...]
    partial_trade_count: int = 0
    opportunities: tuple[ReplayDecisionOpportunity, ...] = ()

    def __post_init__(self) -> None:
        if type(self.opportunities) is not tuple:
            raise ValueError("opportunities phải là tuple bất biến.")
        if len({item.event_id for item in self.opportunities}) != len(self.opportunities):
            raise ValueError("Opportunity event bị trùng trong run.")
        if any(
            item.manifest_hash != self.sensitivity_run.manifest.content_hash
            for item in self.opportunities
        ):
            raise ValueError("Opportunity lệch manifest của run.")
        result = self.sensitivity_run.result
        if isinstance(result, ReplayRejected) and self.opportunities:
            raise ValueError("Replay chưa hoàn tất không được cấp opportunity proof metadata.")
        if isinstance(result, EvaluationReport):
            if len(self.trade_outcomes) != result.trade_count or self.partial_trade_count:
                raise ValueError("Completed replay phải có đúng số outcome như report.")
        elif self.trade_outcomes:
            raise ValueError("Replay chưa hoàn tất không được trả outcome để lưu cùng report.")
        elif self.partial_trade_count < 0:
            raise ValueError("partial_trade_count không được âm.")


@dataclass(frozen=True, slots=True)
class _EntryDecisionProvenance:
    """Bằng chứng entry đóng băng theo intent, không lấy từ observation exit."""

    snapshot_id: str
    decision_at: datetime
    schema_hash: str
    features: tuple[tuple[str, float], ...]
    features_hash: str
    symbol: str
    opportunity_event_id: str | None = None
    candidate_id: str | None = None
    vector_hash: str | None = None


class RuntimeReplayEvaluator:
    """Evaluator đồng bộ strategy/planner/risk/fill/monitor với PAPER runtime.

    Context/state progression và việc ghi reservation vẫn thuộc composition root;
    adapter này tự fail-closed nếu context không ghim đúng run manifest.
    """

    emits_trade_on_close: ClassVar[bool] = True

    def __init__(
        self,
        *,
        cycle: PaperDecisionCycle,
        strategies: StrategyRegistry,
        gateway: PaperExecutionGateway,
        manifest: ReplayManifest,
        context_provider: ContextProvider,
        scenario: SensitivityScenario | None = None,
        mark_to_market: bool = False,
        exit_override: ExitOverride | None = None,
    ) -> None:
        if cycle.paper_gateway is not gateway:
            raise ReplayEvaluationContextError(
                "PaperDecisionCycle và RuntimeReplayEvaluator phải dùng cùng gateway riêng."
            )
        self._cycle = cycle
        self._strategies = strategies
        self._gateway = gateway
        self._manifest = manifest
        self._mark_to_market = mark_to_market
        self.scenario = scenario or SensitivityScenario("base", "BASE")
        self.strategy_parameters = _runtime_parameters(self.scenario)
        # CRY-428: ghi đè thoát theo bot cho backtest bản nháp (cùng đường áp với runtime).
        self.exit_override = exit_override
        self.context_provider = context_provider
        self._intent_plans: dict[str, TradePlan] = {}
        self._intent_entry_provenance: dict[str, _EntryDecisionProvenance | None] = {}
        self._reservations: dict[str, _ReplayReservation] = {}
        self._account_state: ReplayAccountState | None = None
        self._seen_events: set[tuple[str, str]] = set()
        self._emitted_trades: set[str] = set()
        self._opportunities: dict[str, ReplayDecisionOpportunity] = {}

    @property
    def manifest_hash(self) -> str:
        """Hash manifest mà evaluator đã ghim khi tạo."""
        return self._manifest.content_hash

    @property
    def mark_to_market(self) -> bool:
        """Trả True nếu evaluator bật định giá vốn theo thị trường (MTM)."""
        return self._mark_to_market

    @property
    def gateway(self) -> PaperExecutionGateway:
        """Gateway PAPER riêng của evaluator để điều phối kiểm tra cách ly scenario."""
        return self._gateway

    @property
    def opportunities(self) -> tuple[ReplayDecisionOpportunity, ...]:
        """Trả metadata theo ordinal nguồn, kể cả hook loại input chạy trước evaluator."""
        return tuple(sorted(self._opportunities.values(), key=lambda item: item.decision_ordinal))

    def _opportunity_source(
        self, snapshot: DecisionSnapshot
    ) -> tuple[ReplayObservation, int] | None:
        if self.scenario.kind != "BASE" or self._manifest.learning_intent != "TRAINING_BASE":
            return None
        lookup = getattr(self.context_provider, "opportunity_source_for", None)
        if not callable(lookup):
            return None
        source = cast(tuple[ReplayObservation, int] | None, lookup(snapshot))
        if source is not None and source[0].snapshot != snapshot:
            raise ReplayEvaluationContextError("Opportunity không trỏ đúng observation nguồn.")
        return source

    def record_input_excluded(self, observation: ReplayObservation, reason_code: str) -> None:
        """Hook trước readiness skip; không tạo quyền/lineage cho nguồn legacy."""
        source = self._opportunity_source(observation.snapshot)
        if source is not None:
            if source[0] != observation:
                raise ReplayEvaluationContextError("Hook input-excluded lệch event nguồn đã ghim.")
            self._record_opportunity(source, reason_code=reason_code)

    def _record_opportunity(
        self,
        source: tuple[ReplayObservation, int] | None,
        *,
        runtime_snapshot: DecisionSnapshot | None = None,
        vector: LearningFeatureVector | None = None,
        result: DecisionCycleResult | None = None,
        reason_code: str | None = None,
    ) -> ReplayDecisionOpportunity | None:
        if source is None:
            return None
        observation, ordinal = source
        snapshot = observation.snapshot
        lineage = vector.timeframe_lineage if vector is not None else snapshot.timeframe_lineage
        if not lineage or any(not item.source_identity_pinned for item in lineage):
            raise ReplayEvaluationContextError("Opportunity thiếu exact source lineage đã ghim.")
        candidate_id = None
        invoked = False
        outcome: DecisionOutcome = "NO_TRADE"
        if result is not None:
            invoked = result.strategy_invoked
            candidate_id = (
                result.strategy_result.candidate_id
                if isinstance(result.strategy_result, StrategyCandidate)
                else result.candidate_id
            )
            outcome = result.outcome.value
            if result.risk_decision is not None:
                reason_code = result.risk_decision.reason_code
            elif isinstance(result.plan, PlanRejected):
                reason_code = result.plan.reason_code
            elif isinstance(result.strategy_result, NoTrade):
                reason_code = result.strategy_result.code
            else:
                reason_code = result.strategy_result.reason_code
        if reason_code is None:
            raise ReplayEvaluationContextError("Opportunity thiếu reason_code.")
        feature_values_hash = None
        if vector is not None and runtime_snapshot is not None:
            vector_features = tuple(
                (feature.key, float(feature.value)) for feature in vector.features
            )
            feature_values_hash = calculate_entry_features_hash(
                runtime_snapshot.snapshot_id,
                runtime_snapshot.decision_time,
                vector.feature_schema_hash,
                vector_features,
            )
        item = ReplayDecisionOpportunity(
            workspace_id=lineage[0].workspace_id,
            manifest_hash=self._manifest.content_hash,
            bundle_hash=self._manifest.dataset_hash,
            scenario_id=self.scenario.scenario_id,
            symbol=snapshot.symbol,
            strategy_release_id=self._manifest.strategy_release_id,
            strategy_content_hash=self._manifest.strategy_content_hash,
            decision_timeframe=entry_timeframe_for_release(self._manifest.strategy_release_id)
            or "",
            evaluation_start=self._manifest.range_start,
            range_end=self._manifest.range_end,
            event_id=observation.event_id,
            decision_ordinal=ordinal,
            event_at=observation.event_at,
            available_at=observation.available_at,
            decision_at=snapshot.decision_time,
            snapshot_id=snapshot.snapshot_id,
            runtime_snapshot_id=runtime_snapshot.snapshot_id
            if runtime_snapshot is not None
            else None,
            feature_snapshot_ids=tuple(
                (part.timeframe, part.feature_snapshot_id) for part in lineage
            ),
            source_event_digests=tuple(
                (part.timeframe, part.source_event_digest) for part in lineage
            ),
            source_refs_digest=metadata_hash(
                [
                    {"timeframe": part.timeframe, "source_event_digest": part.source_event_digest}
                    for part in lineage
                ]
            ),
            feature_schema_hash=vector.feature_schema_hash if vector is not None else None,
            vector_hash=vector.vector_hash if vector is not None else None,
            feature_values_hash=feature_values_hash,
            input_state="EVALUATED" if result is not None else "INPUT_EXCLUDED",
            strategy_state="CANDIDATE"
            if candidate_id is not None
            else "NO_CANDIDATE"
            if invoked
            else "NOT_RUN",
            decision_outcome=outcome,
            reason_code=reason_code,
            candidate_id=candidate_id,
        )
        previous = self._opportunities.get(item.event_id)
        if previous is not None and previous != item:
            raise ReplayEvaluationContextError(
                "Opportunity retry có cùng event nhưng khác nội dung."
            )
        self._opportunities[item.event_id] = item
        return item

    def _extract_mark_prices(
        self, snapshot: DecisionSnapshot, context: ReplayEvaluationContext
    ) -> dict[str, Decimal]:
        """Trích xuất giá mark mới nhất theo symbol từ execution events và market series."""
        prices: dict[str, Decimal] = {}
        for event in context.execution_events:
            if hasattr(event, "symbol") and hasattr(event, "close"):
                prices[event.symbol] = event.close
        for series in snapshot.series:
            if series.bars and hasattr(series.bars[-1], "close"):
                prices[snapshot.symbol] = series.bars[-1].close
        return prices

    def __call__(self, snapshot: DecisionSnapshot) -> EvaluationTrade | None:
        """Đánh giá một observation rồi áp dụng event đã available theo thứ tự ổn định."""
        context = self.context_provider(snapshot)
        self._validate_context(context, snapshot)
        if self._account_state is None:
            self._account_state = ReplayAccountState(context)
        closed_trade = self._advance_execution(context, snapshot)
        assert self._account_state is not None
        mark_prices = self._extract_mark_prices(snapshot, context) if self._mark_to_market else None
        account, risk_state, open_exposures = self._account_state.project(
            context,
            self._gateway,
            self._reservations,
            candidate_symbol=snapshot.symbol,
            mark_prices=mark_prices,
        )
        source = self._opportunity_source(snapshot)
        vector = None
        if source is not None:
            try:
                build_learning_feature_vector(
                    snapshot,
                    strategy_release_id=self._manifest.strategy_release_id,
                    strategy_release_content_hash=self._manifest.strategy_content_hash,
                )
            except LearningFeatureVectorBuildError as error:
                self._record_opportunity(
                    source, reason_code=f"FEATURE_VECTOR_{error.reason_code.value}"
                )
                return closed_trade
        runtime_snapshot = self._runtime_snapshot(snapshot, account, risk_state, open_exposures)
        if source is not None:
            vector = build_learning_feature_vector(
                runtime_snapshot,
                strategy_release_id=self._manifest.strategy_release_id,
                strategy_release_content_hash=self._manifest.strategy_content_hash,
            )
            if vector.feature_schema_hash != self._manifest.feature_schema_hash:
                self._record_opportunity(source, reason_code="FEATURE_SCHEMA_MISMATCH")
                return closed_trade
        result = self._cycle.prepare_published(
            published_settings=context.published_settings,
            snapshot=runtime_snapshot,
            evaluated_at=context.evaluated_at,
            planner_settings=context.planner_settings,
            account=account,
            risk_state=risk_state,
            open_exposures=open_exposures,
            cost_model=context.cost_model,
            strategy_parameters=self.strategy_parameters,
            exit_override=self.exit_override,
        )

        if result.outcome is DecisionCycleOutcome.RISK_APPROVED:
            assert result.risk_decision is not None
            idempotency_key = (
                f"replay:{runtime_snapshot.snapshot_id}:{self._manifest.strategy_release_id}"
            )
            if not context.reserve_risk(result.risk_decision, idempotency_key):
                raise ReplayEvaluationContextError(
                    "Không ghi nhận được reservation trước khi tạo PAPER intent."
                )
            submitted = self._cycle.submit_approved(
                result,
                evaluated_at=context.evaluated_at,
                idempotency_key=idempotency_key,
            )
            if submitted.order is None or not isinstance(submitted.plan, TradePlan):
                raise ReplayEvaluationContextError("PAPER submit thiếu order hoặc TradePlan.")
            opportunity = self._record_opportunity(
                source, runtime_snapshot=runtime_snapshot, vector=vector, result=submitted
            )
            if submitted.order.intent_id not in self._intent_entry_provenance:
                self._intent_entry_provenance[submitted.order.intent_id] = (
                    self._capture_entry_provenance(
                        runtime_snapshot, vector=vector, opportunity=opportunity
                    )
                )
            self._intent_plans[submitted.order.intent_id] = submitted.plan
            self._reservations[submitted.order.intent_id] = _ReplayReservation(
                submitted.plan, result.risk_decision
            )

        else:
            self._record_opportunity(
                source, runtime_snapshot=runtime_snapshot, vector=vector, result=result
            )
        return closed_trade

    def _capture_entry_provenance(
        self,
        snapshot: DecisionSnapshot,
        *,
        vector: LearningFeatureVector | None = None,
        opportunity: ReplayDecisionOpportunity | None = None,
    ) -> _EntryDecisionProvenance | None:
        """Chụp feature READY; thiếu hoặc không biểu diễn được thì bỏ provenance."""
        try:
            features = tuple(
                sorted(
                    (f"{item.timeframe}:{item.name}", float(item.value))
                    for item in snapshot.features
                    if item.quality is FeatureQuality.READY and item.value is not None
                )
            )
            if not features:
                return None
            schema_hash = (
                vector.feature_schema_hash
                if vector is not None
                else self._manifest.feature_schema_hash
            )
            return _EntryDecisionProvenance(
                snapshot.snapshot_id,
                snapshot.decision_time,
                schema_hash,
                features,
                calculate_entry_features_hash(
                    snapshot.snapshot_id,
                    snapshot.decision_time,
                    schema_hash,
                    features,
                ),
                snapshot.symbol,
                opportunity.event_id if opportunity is not None else None,
                opportunity.candidate_id if opportunity is not None else None,
                opportunity.vector_hash if opportunity is not None else None,
            )
        except ValueError, TypeError, ArithmeticError:
            # Bỏ provenance tùy chọn không hợp lệ, giữ luồng ghi nhận trạng thái PAPER.
            return None

    def _runtime_snapshot(
        self,
        snapshot: DecisionSnapshot,
        account: AccountSnapshot,
        risk_state: RiskState,
        open_exposures: tuple[OpenExposure, ...],
    ) -> DecisionSnapshot:
        """Gắn trạng thái portfolio đã reducer tính vào snapshot strategy."""
        symbol_open = any(
            exposure.symbol == snapshot.symbol and exposure.notional > ZERO
            for exposure in open_exposures
        )
        order_open = any(order.symbol == snapshot.symbol for order in self._gateway.open_orders())
        position_open = any(
            position.symbol == snapshot.symbol for position in self._gateway.open_positions()
        )
        position_is_flat = not (symbol_open or order_open or position_open)
        if snapshot.timeframe_lineage and all(
            item.source_identity_pinned for item in snapshot.timeframe_lineage
        ):

            def rebuild(flat: bool | None) -> DecisionSnapshot:
                return build_decision_snapshot_from_bars(
                    workspace_id=snapshot.timeframe_lineage[0].workspace_id,
                    symbol=snapshot.symbol,
                    strategy_release_id=self._manifest.strategy_release_id,
                    decision_time=snapshot.decision_time,
                    series_quality_as_of=snapshot.freshness_as_of or snapshot.decision_time,
                    bars_by_timeframe={series.timeframe: series.bars for series in snapshot.series},
                    position_is_flat=flat,
                    macro_blackout=snapshot.macro_blackout,
                    macro_evidence_ids=snapshot.macro_evidence_ids,
                    macro_evidence_available_at=snapshot.macro_evidence_available_at,
                    macro_is_fresh=snapshot.macro_is_fresh,
                    source_identity_required=True,
                )

            original = rebuild(snapshot.position_is_flat)
            if original != snapshot:
                raise ReplayEvaluationContextError(
                    "Snapshot pinned không khớp envelope canonical trước runtime rebuild."
                )
            return (
                snapshot
                if snapshot.position_is_flat == position_is_flat
                else rebuild(position_is_flat)
            )
        # Legacy không có content identity pinned vẫn giữ namespace cũ, không cấp opportunity proof.
        runtime_state_hash = _hash_payload(
            {
                "source_snapshot_id": snapshot.snapshot_id,
                "position_is_flat": position_is_flat,
                "equity": str(account.equity),
                "available_margin": str(account.available_margin),
                "open_position_count": risk_state.open_position_count,
                "pending_reservation_count": risk_state.pending_reservation_count,
                "pending_reservation_risk": str(risk_state.pending_reservation_risk),
                "pending_reservation_notional": str(risk_state.pending_reservation_notional),
                "pending_symbol_reservation_notional": str(
                    risk_state.pending_symbol_reservation_notional
                ),
                "pending_reservation_initial_margin": str(
                    risk_state.pending_reservation_initial_margin
                ),
                "realized_loss_today": str(risk_state.realized_loss_today),
                "realized_loss_rolling": str(risk_state.realized_loss_rolling),
                "open_exposures": sorted(
                    (
                        item.symbol,
                        str(item.notional),
                        str(item.risk_amount),
                    )
                    for item in open_exposures
                ),
            }
        )
        return replace(
            snapshot,
            snapshot_id=f"{snapshot.snapshot_id}:runtime:{runtime_state_hash}",
            position_is_flat=position_is_flat,
        )

    def _validate_context(
        self, context: ReplayEvaluationContext, snapshot: DecisionSnapshot
    ) -> None:
        """So khớp settings, release, risk state, costs và dữ liệu theo manifest."""
        manifest = self._manifest
        published = context.published_settings
        planner = context.planner_settings
        account = context.account
        state = context.risk_state
        release_id = manifest.strategy_release_id
        try:
            release = self._strategies.get_release(release_id)
        except LookupError as error:
            raise ReplayEvaluationContextError(
                "Strategy release không có trong registry."
            ) from error

        if (
            str(published.settings_version_id) != manifest.settings_version_id
            or planner.settings_version_id != manifest.settings_version_id
            or account.settings_version_id != manifest.settings_version_id
            or state.settings_version_id != manifest.settings_version_id
            or published.settings_hash != planner.settings_hash
            or str(published.workspace_id) != planner.workspace_id
            or account.workspace_id != planner.workspace_id
            or state.workspace_id != planner.workspace_id
            or account.account_id != state.account_id
            or state.risk_profile_version_id != manifest.risk_profile_version_id
            or planner.risk_profile_version_id != manifest.risk_profile_version_id
        ):
            raise ReplayEvaluationContextError(
                "Workspace/account/settings/risk lineage không khớp."
            )
        if not planner.published or published.settings.runtime.mode != "PAPER":
            raise ReplayEvaluationContextError("Replay chỉ nhận settings đã publish ở PAPER mode.")
        effective_strategy_hash = release.content_hash
        if self.scenario.kind == "PARAMETER":
            effective_strategy_hash = _hash_payload(
                {
                    "base_strategy_content_hash": release.content_hash,
                    "parameter_overrides": [
                        [key, _decimal_parameter(value)]
                        for key, value in sorted(self.scenario.parameter_overrides)
                    ],
                }
            )
        if (
            published.settings.strategy.default_release != release_id
            or planner.active_release_ids != (release_id,)
            or effective_strategy_hash != manifest.strategy_content_hash
            or dict(planner.release_content_hashes).get(release_id) != release.content_hash
        ):
            raise ReplayEvaluationContextError("Strategy release/hash không khớp manifest.")
        if (
            context.feature_schema_hash != manifest.feature_schema_hash
            or context.pipeline_content_hash != manifest.pipeline_content_hash
        ):
            raise ReplayEvaluationContextError("Feature/pipeline hash không khớp manifest.")
        if not account.is_known or not state.is_known:
            raise ReplayEvaluationContextError("Account hoặc RiskState chưa được xác nhận.")
        if state.equity != account.equity or state.available_margin != account.available_margin:
            raise ReplayEvaluationContextError("Account và RiskState lệch equity/margin.")
        if (
            context.evaluated_at < snapshot.decision_time
            or state.evaluated_at != context.evaluated_at
            or account.captured_at > snapshot.decision_time
            or state.account_captured_at != account.captured_at
            or state.market_data_as_of > snapshot.decision_time
        ):
            raise ReplayEvaluationContextError("Runtime state không cùng mốc point-in-time.")
        if self._gateway.policy.version_id != manifest.fill_model_version:
            raise ReplayEvaluationContextError("Fill policy version không khớp manifest.")
        if context.cost_model.version_id == "":
            raise ReplayEvaluationContextError("Cost model thiếu version.")
        cost_values = {
            "entry_fee_rate": str(context.cost_model.entry_fee_rate),
            "exit_fee_rate": str(context.cost_model.exit_fee_rate),
            "adverse_funding_per_unit": str(context.cost_model.adverse_funding_per_unit),
            "entry_slippage_rate": str(context.cost_model.entry_slippage_rate),
            "exit_slippage_rate": str(context.cost_model.exit_slippage_rate),
        }
        manifest_costs = dict(manifest.cost_assumptions)
        allowed_extra = {
            "spread_rate",
            "adverse_funding_rate",
            "funding_cost_multiplier",
            "leverage",
        }
        funding_cost_multiplier = context.funding_cost_multiplier
        if (
            not isinstance(funding_cost_multiplier, Decimal)
            or not funding_cost_multiplier.is_finite()
            or funding_cost_multiplier < Decimal("1")
            or manifest_costs.get("funding_cost_multiplier", "1") != str(funding_cost_multiplier)
        ):
            raise ReplayEvaluationContextError(
                "Funding cost multiplier không khớp manifest hoặc nhỏ hơn một."
            )
        if manifest_costs.get(
            "adverse_funding_rate", str(context.cost_model.adverse_funding_rate)
        ) != str(context.cost_model.adverse_funding_rate):
            raise ReplayEvaluationContextError("Adverse funding rate không khớp manifest.")
        if (
            not set(cost_values).issubset(manifest_costs)
            or not set(manifest_costs).issubset(set(cost_values) | allowed_extra)
            or "spread_rate" not in manifest_costs
            or {key: manifest_costs.get(key) for key in cost_values} != cost_values
            or manifest_costs.get("spread_rate") != str(self._gateway.policy.spread_rate)
        ):
            raise ReplayEvaluationContextError("Cost assumptions không khớp cost model runtime.")
        if context.cost_model.entry_fee_rate != context.cost_model.exit_fee_rate:
            raise ReplayEvaluationContextError(
                "Replay PAPER hiện chỉ hỗ trợ fee entry/exit bằng nhau."
            )
        if self._gateway.policy.fee_rate != context.cost_model.entry_fee_rate:
            raise ReplayEvaluationContextError(
                "Fee của PAPER fill policy không khớp Planner CostModel."
            )
        expected_slippage = self._gateway.policy.spread_rate + self._gateway.policy.slippage_rate
        if (
            context.cost_model.entry_slippage_rate != context.cost_model.exit_slippage_rate
            or expected_slippage != context.cost_model.entry_slippage_rate
        ):
            raise ReplayEvaluationContextError(
                "Replay PAPER yêu cầu spread + slippage của Planner/fill đối xứng, khớp nhau."
            )
        if any(event.available_at > snapshot.decision_time for event in context.execution_events):
            raise ReplayEvaluationContextError("Execution event chưa available tại decision time.")
        if any(event.symbol != snapshot.symbol for event in context.execution_events):
            raise ReplayEvaluationContextError("Execution event khác symbol của snapshot.")
        if len({(event.symbol, event.bar_key) for event in context.execution_events}) != len(
            context.execution_events
        ):
            raise ReplayEvaluationContextError("Execution event bị trùng trong một context.")
        event_keys = {(event.symbol, event.bar_key) for event in context.execution_events}
        atr_keys = tuple((symbol, bar_key) for symbol, bar_key, _ in context.atr_by_bar)
        opposing_keys = tuple(
            (symbol, bar_key) for symbol, bar_key, _ in context.opposing_signal_by_bar
        )
        if len(atr_keys) != len(set(atr_keys)) or not set(atr_keys) <= event_keys:
            raise ReplayEvaluationContextError("ATR theo bar bị trùng hoặc không thuộc event.")
        if len(opposing_keys) != len(set(opposing_keys)) or not set(opposing_keys) <= event_keys:
            raise ReplayEvaluationContextError(
                "Opposing signal theo bar bị trùng hoặc không thuộc event."
            )
        if any(not value.is_finite() or value <= ZERO for _, _, value in context.atr_by_bar):
            raise ReplayEvaluationContextError("ATR theo bar phải hữu hạn và dương.")
        if any(
            signal is not None and not isinstance(signal, bool)
            for _, _, signal in context.opposing_signal_by_bar
        ):
            raise ReplayEvaluationContextError("Opposing signal theo bar phải bool hoặc None.")
        exit_keys = tuple(
            (item.symbol, item.bar_key, item.recipe_id) for item in context.exit_evidence_by_bar
        )
        if (
            len(exit_keys) != len(set(exit_keys))
            or not {(symbol, bar_key) for symbol, bar_key, _ in exit_keys} <= event_keys
        ):
            raise ReplayEvaluationContextError(
                "Bằng chứng thoát theo bar bị trùng hoặc không thuộc event."
            )
        for item in context.exit_evidence_by_bar:
            values = (item.channel_low, item.channel_high, item.feature_value)
            if any(value is not None and not value.is_finite() for value in values):
                raise ReplayEvaluationContextError("Bằng chứng thoát theo bar phải hữu hạn.")
            if (
                item.channel_low is not None
                and item.channel_high is not None
                and item.channel_low > item.channel_high
            ):
                raise ReplayEvaluationContextError("Kênh thoát có đáy cao hơn đỉnh.")

    def _apply_funding_before(
        self,
        event: PaperBar,
        settlements: tuple[FundingSettlement, ...],
        *,
        funding_cost_multiplier: Decimal = Decimal("1"),
    ) -> None:
        """Ghi kỳ funding có mốc <= ``event.opened_at`` cho vị thế đã mở trước mốc (FX-3 lát 3b).

        Cùng quy tắc với runtime PAPER: khối lượng là khối lượng còn mở tại mốc (mọi nến trước
        mốc đã được áp), vị thế phải có fill vào trước mốc, số tiền làm tròn như ledger và
        idempotent theo ``settlement.event_id``.
        """
        if not settlements:
            return
        for intent_id in self._intent_plans:
            position = self._gateway.position(intent_id)
            if (
                position is None
                or position.is_closed
                or position.quantity <= 0
                or position.symbol != event.symbol
            ):
                continue
            fills = self._gateway.order(intent_id).fills
            first_fill = next((fill for fill in fills if fill.quantity > 0), None)
            if first_fill is None:
                continue
            for settlement in settlements:
                if settlement.symbol != event.symbol:
                    continue
                if settlement.funding_time > event.opened_at:
                    break
                if (
                    settlement.funding_time <= first_fill.filled_at
                    or settlement.event_id in position.funding_event_ids
                ):
                    continue
                amount = settled_funding_amount(
                    direction=position.direction,
                    quantity=position.quantity,
                    contract_multiplier=position.contract_multiplier,
                    settlement=settlement,
                )
                if amount > ZERO and funding_cost_multiplier > ONE:
                    amount = (amount * funding_cost_multiplier).quantize(
                        FUNDING_AMOUNT_QUANTUM,
                        rounding=ROUND_HALF_EVEN,
                    )
                position = self._gateway.apply_funding_event(intent_id, settlement.event_id, amount)

    def _advance_execution(
        self, context: ReplayEvaluationContext, snapshot: DecisionSnapshot
    ) -> EvaluationTrade | None:
        """Chạy fill/monitor PAPER trên event mới; chỉ trả trade khi vị thế đã đóng."""
        closed_trades: list[EvaluationTrade] = []
        atr_by_symbol = dict(context.atr_by_symbol)
        atr_by_bar = {(symbol, bar_key): atr for symbol, bar_key, atr in context.atr_by_bar}
        opposing_by_bar = {
            (symbol, bar_key): signal for symbol, bar_key, signal in context.opposing_signal_by_bar
        }
        exit_evidence = {
            (item.symbol, item.bar_key, item.recipe_id): item
            for item in context.exit_evidence_by_bar
        }
        events = sorted(
            context.execution_events,
            key=lambda item: (item.available_at, item.opened_at, item.bar_key),
        )
        for event in events:
            event_key = (event.symbol, event.bar_key)
            if event_key in self._seen_events:
                continue
            self._seen_events.add(event_key)
            # FX-3 lát 3b: như runtime PAPER, ghi funding của mọi mốc <= mở nến trước khi đưa nến
            # (kể cả nến có thể khớp entry: vị thế mở đúng mốc không trả funding kỳ đó).
            self._apply_funding_before(
                event,
                context.funding_settlements,
                funding_cost_multiplier=context.funding_cost_multiplier,
            )
            self._gateway.apply_market_event(event)
            for intent_id in self._intent_plans:
                position = self._gateway.position(intent_id)
                if position is None or position.is_closed or position.quantity <= 0:
                    continue
                if position.symbol != event.symbol:
                    continue
                atr = atr_by_bar.get(event_key, atr_by_symbol.get(event.symbol))
                opposing_signal = opposing_by_bar.get(event_key, context.opposing_signal)
                exit_channel_level, exit_feature_value, strategy_bar_closed = (
                    _exit_evidence_for_position(position, event, exit_evidence)
                )
                fixed_exit = _fixed_exit_preempts_optional_context(
                    position,
                    event,
                    opposing_signal,
                    strategy_bar_closed=strategy_bar_closed,
                )
                if (
                    not fixed_exit
                    and position.recipe.trailing_atr_multiple is not None
                    and atr is None
                ):
                    raise ReplayEvaluationContextError(
                        "Thiếu ATR point-in-time cho trailing stop tại execution bar."
                    )
                if (
                    not fixed_exit
                    and position.recipe.opposite_signal_exit
                    and opposing_signal is None
                ):
                    raise ReplayEvaluationContextError(
                        "Thiếu opposing signal point-in-time cho exit recipe."
                    )
                was_pending_exit = position.pending_exit_reason is not None
                result = self._gateway.monitor_position(
                    position,
                    event,
                    opposing_signal=opposing_signal is True,
                    atr=atr,
                    exit_channel_level=exit_channel_level,
                    exit_feature_value=exit_feature_value,
                    strategy_bar_closed=strategy_bar_closed,
                )
                closed_at = event.opened_at if was_pending_exit else event.closed_at
                if result.position.is_closed and self._account_state is not None:
                    self._account_state.record_close(result.position.position_id, closed_at)
                if (
                    not result.position.is_closed
                    or result.position.position_id in self._emitted_trades
                ):
                    continue
                intent = self._gateway.order(intent_id)
                first_fill = next((fill for fill in intent.fills if fill.quantity > 0), None)
                if first_fill is None:
                    raise ReplayEvaluationContextError("Vị thế đóng nhưng thiếu entry fill.")
                plan = self._intent_plans[intent_id]
                position = result.position
                closed_trades.append(
                    EvaluationTrade(
                        trade_id=position.position_id,
                        opened_at=first_fill.filled_at,
                        closed_at=closed_at,
                        gross_pnl=position.gross_realized_pnl,
                        fees=position.fee_cost,
                        funding=position.funding_cost,
                        slippage=position.slippage_cost,
                        exposure=plan.notional,
                        risk_amount=_trade_risk_amount(plan, intent),
                    )
                )
                provenance = self._intent_entry_provenance.get(intent_id)
                if provenance is not None:
                    closed_trades[-1] = replace(
                        closed_trades[-1],
                        entry_decision_snapshot_id=provenance.snapshot_id,
                        entry_decision_at=provenance.decision_at,
                        entry_feature_schema_hash=provenance.schema_hash,
                        entry_features=provenance.features,
                        entry_features_hash=provenance.features_hash,
                        entry_symbol=provenance.symbol,
                        entry_opportunity_event_id=provenance.opportunity_event_id,
                        entry_candidate_id=provenance.candidate_id,
                        entry_vector_hash=provenance.vector_hash,
                    )
                self._emitted_trades.add(position.position_id)
        if len(closed_trades) > 1:
            raise ReplayEvaluationContextError(
                "Một observation đóng nhiều vị thế; EvaluationTrade hiện chỉ biểu diễn một trade."
            )
        return closed_trades[0] if closed_trades else None


def _exit_evidence_for_position(
    position: PaperPosition,
    event: PaperBar,
    evidence_by_key: Mapping[tuple[str, str, str], ReplayExitEvidence],
) -> tuple[Decimal | None, Decimal | None, bool]:
    """Chọn bằng chứng thoát cho vị thế; recipe không khai báo thì giữ hành vi v1.

    Recipe v2 bắt buộc có bằng chứng tại mọi execution bar: thiếu thì dừng replay thay vì âm
    thầm bỏ qua điều kiện thoát (đó chính là lỗi của v1).
    """
    spec = exit_evidence_spec(position.recipe.recipe_id)
    if spec is None:
        return None, None, True
    evidence = evidence_by_key.get((event.symbol, event.bar_key, position.recipe.recipe_id))
    if evidence is None:
        raise ReplayEvaluationContextError(
            "Thiếu bằng chứng thoát point-in-time cho recipe tại execution bar."
        )
    channel_level: Decimal | None = None
    if spec.channel_period is not None:
        channel_level = (
            evidence.channel_low if position.direction == "long" else evidence.channel_high
        )
        if channel_level is None:
            raise ReplayEvaluationContextError(
                "Thiếu đủ nến chiến lược đã đóng để tính kênh thoát tại execution bar."
            )
    feature_value: Decimal | None = None
    if spec.feature_name is not None and evidence.strategy_bar_closed:
        feature_value = evidence.feature_value
        if feature_value is None:
            raise ReplayEvaluationContextError(
                "Thiếu feature thoát lệnh tại thời điểm nến chiến lược đóng."
            )
    return channel_level, feature_value, evidence.strategy_bar_closed


def _fixed_exit_preempts_optional_context(
    position: PaperPosition,
    event: PaperBar,
    opposing_signal: bool | None,
    *,
    strategy_bar_closed: bool = True,
) -> bool:
    """Nhận biết stop/target/time/pending exit vốn không cần ATR hay tín hiệu đối nghịch."""
    if position.pending_exit_reason is not None:
        return True
    if position.direction == "long":
        stop_hit = event.low <= position.stop_price
        target_hit = position.target_price is not None and event.high >= position.target_price
    else:
        stop_hit = event.high >= position.stop_price
        target_hit = position.target_price is not None and event.low <= position.target_price
    time_stop_due = strategy_bar_closed and position.bars_held + 1 >= position.recipe.max_hold_bars
    opposing_exit = position.recipe.opposite_signal_exit and opposing_signal is True
    return stop_hit or target_hit or time_stop_due or opposing_exit


RuntimeEvaluatorFactory = Callable[[SensitivityScenario, ReplayManifest], RuntimeReplayEvaluator]


@dataclass(slots=True)
class _CapturingRuntimeEvaluator:
    """Giữ outcome trong lúc giữ nguyên marker close-emitting cho runner."""

    evaluator: RuntimeReplayEvaluator
    captured: list[EvaluationTrade]
    emits_trade_on_close: ClassVar[bool] = True

    def record_input_excluded(self, observation: ReplayObservation, reason_code: str) -> None:
        """Giữ hook khi runner được bọc để thu trade outcomes."""
        self.evaluator.record_input_excluded(observation, reason_code)

    def __call__(self, snapshot: DecisionSnapshot) -> EvaluationTrade | None:
        trade = self.evaluator(snapshot)
        if trade is not None:
            self.captured.append(trade)
        return trade


@dataclass(frozen=True, slots=True)
class RuntimePaperReplayComparison:
    """Kết quả BASE và các scenario, mỗi scenario có outcome riêng để persist."""

    runs: tuple[RuntimePaperReplayRun, ...]

    def __post_init__(self) -> None:
        base_count = sum(run.sensitivity_run.scenario.kind == "BASE" for run in self.runs)
        if not self.runs or base_count != 1:
            raise ValueError("Replay comparison cần đúng một run BASE.")
        modes = {run.sensitivity_run.manifest.equity_valuation_mode for run in self.runs} | {
            run.sensitivity_run.result.equity_valuation_mode for run in self.runs
        }
        if len(modes) != 1:
            raise ValueError(
                "Không được trộn hai chế độ định giá vốn (realized_only/mark_to_market) "
                "trong cùng một báo cáo replay."
            )

    @property
    def is_complete(self) -> bool:
        return all(isinstance(run.sensitivity_run.result, EvaluationReport) for run in self.runs)


def run_runtime_paper_replay(
    observations: tuple[ReplayObservation, ...],
    *,
    manifest: ReplayManifest,
    runtime_evaluator_factory: RuntimeEvaluatorFactory,
    scenarios: tuple[SensitivityScenario, ...] | None = None,
    runner: BacktestRunner | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> RuntimePaperReplayComparison:
    """Chạy scenario bằng evaluator PAPER cụ thể và giữ outcome theo từng trial."""
    active_scenarios = (
        scenarios if scenarios is not None else (SensitivityScenario("base", "BASE"),)
    )
    captured_by_manifest: dict[str, list[EvaluationTrade]] = {}
    evaluators: list[RuntimeReplayEvaluator] = []
    evaluator_by_manifest: dict[str, RuntimeReplayEvaluator] = {}

    def evaluator_factory(
        scenario: SensitivityScenario, scenario_manifest: ReplayManifest
    ) -> ReplayEvaluator:
        _validate_runtime_scenario(scenario, scenario_manifest)
        evaluator = runtime_evaluator_factory(scenario, scenario_manifest)
        if not isinstance(evaluator, RuntimeReplayEvaluator):
            raise ReplayEvaluationContextError(
                "Scenario factory phải trả RuntimeReplayEvaluator cụ thể."
            )
        if evaluator.manifest_hash != scenario_manifest.content_hash:
            raise ReplayEvaluationContextError(
                "Runtime evaluator không ghim manifest do sensitivity runner cấp."
            )
        if evaluator.scenario != scenario or evaluator.strategy_parameters != _runtime_parameters(
            scenario
        ):
            raise ReplayEvaluationContextError(
                "Evaluator runtime không áp dụng đúng cấu hình scenario đã khai báo."
            )
        if any(
            evaluator.gateway is prior.gateway
            or evaluator.context_provider is prior.context_provider
            for prior in evaluators
        ):
            raise ReplayEvaluationContextError(
                "Mỗi trial phải tạo gateway và context provider mới."
            )
        evaluators.append(evaluator)
        evaluator_by_manifest[scenario_manifest.content_hash] = evaluator
        captured: list[EvaluationTrade] = []
        captured_by_manifest[scenario_manifest.content_hash] = captured

        return _CapturingRuntimeEvaluator(evaluator, captured)

    comparison = run_sensitivity(
        observations,
        manifest=manifest,
        scenarios=active_scenarios,
        evaluator_factory=evaluator_factory,
        runner=runner,
        progress_callback=progress_callback,
        cancel_requested=cancel_requested,
    )
    results: list[RuntimePaperReplayRun] = []
    for sensitivity_run in comparison.runs:
        if isinstance(sensitivity_run.result, ReplayRejected):
            results.append(
                RuntimePaperReplayRun(
                    sensitivity_run=sensitivity_run,
                    trade_outcomes=(),
                    partial_trade_count=len(
                        captured_by_manifest.get(sensitivity_run.manifest.content_hash, ())
                    ),
                )
            )
            continue
        captured = captured_by_manifest[sensitivity_run.manifest.content_hash]
        if len(captured) != sensitivity_run.result.trade_count:
            raise ReplayEvaluationContextError(
                "Trade outcomes thu được không khớp số trade trong evaluation report."
            )
        results.append(
            RuntimePaperReplayRun(
                sensitivity_run=sensitivity_run,
                trade_outcomes=tuple(captured),
                opportunities=evaluator_by_manifest[
                    sensitivity_run.manifest.content_hash
                ].opportunities,
            )
        )
    return RuntimePaperReplayComparison(tuple(results))


def _runtime_parameters(scenario: SensitivityScenario) -> tuple[tuple[str, int], ...]:
    if scenario.kind != "PARAMETER":
        if scenario.parameter_overrides:
            raise ReplayEvaluationContextError("Scenario không nhận strategy parameters.")
        return ()
    parsed: list[tuple[str, int]] = []
    for key, value in scenario.parameter_overrides:
        try:
            number = Decimal(value)
        except Exception as error:
            raise ReplayEvaluationContextError(
                "Strategy parameter phải là Decimal số nguyên."
            ) from error
        if not number.is_finite() or number != number.to_integral_value():
            raise ReplayEvaluationContextError("Strategy parameter phải là Decimal số nguyên.")
        parsed.append((key, int(number)))
    try:
        from trading_bot.domain.strategy.contracts import StrategySelection

        StrategySelection("runtime-parameter-check", ("h03-v1",), True, tuple(parsed))
    except ValueError as error:
        raise ReplayEvaluationContextError(str(error)) from error
    return tuple(sorted(parsed))


def _validate_runtime_scenario(scenario: SensitivityScenario, manifest: ReplayManifest) -> None:
    """Giới hạn replay vào các override đã có đường đi thực trong PAPER runtime."""
    if scenario.kind == "COST":
        overrides = dict(scenario.cost_overrides)
        assumptions = dict(manifest.cost_assumptions)
        fee_keys = {"entry_fee_rate", "exit_fee_rate"}
        slippage_keys = {"entry_slippage_rate", "exit_slippage_rate"}
        spread_keys = slippage_keys | {"spread_rate"}
        stress_keys = set(overrides)
        funding_multiplier = None
        if "funding_cost_multiplier" in overrides:
            funding_multiplier = Decimal(overrides["funding_cost_multiplier"])
            if (
                not funding_multiplier.is_finite()
                or not Decimal("1") < funding_multiplier <= Decimal("100")
                or assumptions.get("funding_cost_multiplier")
                != overrides["funding_cost_multiplier"]
            ):
                raise ReplayEvaluationContextError(
                    "Funding multiplier stress phải được ghim hữu hạn trong manifest."
                )
            stress_keys.remove("funding_cost_multiplier")
        if not stress_keys and funding_multiplier is not None:
            pass
        elif stress_keys == fee_keys and funding_multiplier is None:
            if not fee_keys.issubset(assumptions):
                raise ReplayEvaluationContextError(
                    "Manifest thiếu entry/exit fee để chạy PAPER fee stress."
                )
            if Decimal(overrides["entry_fee_rate"]) != Decimal(overrides["exit_fee_rate"]):
                raise ReplayEvaluationContextError(
                    "PAPER fill policy chỉ có một fee_rate; stress entry/exit phải bằng nhau."
                )
            if Decimal(overrides["entry_fee_rate"]) != Decimal(assumptions["entry_fee_rate"]):
                raise ReplayEvaluationContextError(
                    "Cost override chưa được ghi vào replay manifest."
                )
        elif stress_keys == slippage_keys and funding_multiplier is None:
            required = slippage_keys | {"spread_rate", "adverse_funding_per_unit"}
            if not required.issubset(assumptions):
                raise ReplayEvaluationContextError(
                    "Manifest thiếu lineage slippage, spread hoặc funding cho PAPER stress."
                )
            if Decimal(overrides["entry_slippage_rate"]) != Decimal(
                overrides["exit_slippage_rate"]
            ):
                raise ReplayEvaluationContextError(
                    "PAPER slippage stress yêu cầu entry/exit rate đối xứng."
                )
            if Decimal(overrides["entry_slippage_rate"]) >= Decimal("1"):
                raise ReplayEvaluationContextError(
                    "PAPER slippage rate phải nhỏ hơn 1 và được từ chối trước khi tạo evaluator."
                )
            if (
                Decimal(assumptions["entry_slippage_rate"])
                != Decimal(assumptions["exit_slippage_rate"])
                or Decimal(assumptions["spread_rate"]) != Decimal("0")
                or Decimal(assumptions["adverse_funding_per_unit"]) != Decimal("0")
            ):
                raise ReplayEvaluationContextError(
                    "Slippage stress chỉ hỗ trợ spread và funding baseline bằng 0."
                )
        elif stress_keys == spread_keys:
            required = spread_keys | {"adverse_funding_per_unit"}
            if not required.issubset(assumptions):
                raise ReplayEvaluationContextError(
                    "Manifest thiếu lineage slippage, spread hoặc funding cho PAPER stress."
                )
            entry_slippage = Decimal(overrides["entry_slippage_rate"])
            exit_slippage = Decimal(overrides["exit_slippage_rate"])
            spread_rate = Decimal(overrides["spread_rate"])
            if (
                entry_slippage != exit_slippage
                or entry_slippage >= Decimal("1")
                or spread_rate < Decimal(assumptions["spread_rate"])
                or spread_rate > entry_slippage
                or Decimal(assumptions["entry_slippage_rate"])
                != Decimal(assumptions["exit_slippage_rate"])
            ):
                raise ReplayEvaluationContextError(
                    "Spread stress cần entry/exit đối xứng và tổng slippage không nhỏ hơn spread."
                )
        else:
            raise ReplayEvaluationContextError(
                "PAPER replay chỉ hỗ trợ cặp fee hoặc cặp entry/exit slippage."
            )
    if scenario.kind == "PARAMETER" and manifest.strategy_release_id != "h03-v1":
        raise ReplayEvaluationContextError("Runtime parameter replay hiện chỉ hỗ trợ H03-v1.")


def _decimal_parameter(value: str) -> str:
    return format(Decimal(value).normalize(), "f")


def _hash_payload(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _trade_risk_amount(plan: Any, intent: Any) -> Decimal | None:
    """1R của lệnh = lỗ dự tính khi chạm stop × tỷ lệ khối lượng đã khớp (AI-5)."""
    requested = getattr(plan, "quantity", None)
    filled = getattr(intent, "filled_quantity", None)
    loss = getattr(plan, "estimated_loss", None)
    if not requested or filled is None or loss is None or requested <= 0:
        return None
    amount = Decimal(loss) * min(Decimal("1"), Decimal(filled) / Decimal(requested))
    return amount if amount.is_finite() and amount > 0 else None
