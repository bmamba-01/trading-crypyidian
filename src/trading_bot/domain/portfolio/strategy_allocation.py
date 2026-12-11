"""Phân bổ rủi ro cổ điển giữa các chiến lược theo Risk Parity và trần CVaR (PF-1 / CRY-42).

Module này cung cấp bộ phân bổ danh mục chiến lược (ví dụ H01/H03/H06) dùng tối ưu cổ điển:
1. Ước lượng ma trận hiệp phương sai mẫu từ phân phối lợi suất OOS/PAPER (BT-1).
2. Cân bằng đóng góp rủi ro (Equal Risk Contribution / Risk Parity) trong giới hạn hộp
   ``[min_weight, max_weight]``.
3. Áp trần trọng số theo nhóm tương quan symbol của RISK-1 (``CorrelationGroupPolicy``).
4. Kiểm soát tổn thất đuôi lịch sử (Historical CVaR) dưới trần ``max_portfolio_cvar`` bằng cách
   dịch chuyển lồi về cấu hình rủi ro đuôi thấp hơn hoặc giữ dự trữ tiền mặt fail-closed.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from trading_bot.domain.risk.correlation_groups import (
    CorrelationGroupPolicy,
    resolve_correlation_group,
)

ZERO = Decimal("0")
ONE = Decimal("1")
QUANT_6 = Decimal("0.000001")
METHOD_CLASSICAL_RISK_PARITY = "CLASSICAL_RISK_PARITY_CVAR_CAPPED"


class _FoldOutcomeLike(Protocol):
    """Giao diện tối thiểu cho một fold OOS từ BT-1."""

    @property
    def net_pnl(self) -> Decimal: ...


class _WalkForwardReportLike(Protocol):
    """Giao diện tối thiểu cho báo cáo walk-forward BT-1 để giữ tầng domain độc lập."""

    @property
    def trial_count(self) -> int: ...

    @property
    def sample_status(self) -> str: ...

    @property
    def folds(self) -> Sequence[_FoldOutcomeLike]: ...


def _q6(value: float | Decimal) -> Decimal:
    return Decimal(str(value)).quantize(QUANT_6, rounding=ROUND_HALF_UP)


def _validate_finite_decimal(value: Decimal, field_name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{field_name} phải là Decimal hữu hạn.")


@dataclass(frozen=True, slots=True)
class StrategyReturnSeries:
    """Chuỗi lợi suất theo kỳ của một chiến lược kèm danh sách symbol giao dịch."""

    strategy_id: str
    returns: tuple[Decimal, ...]
    symbols: tuple[str, ...] = ()
    trial_count: int = 1
    sample_status: str = "OK"

    def __post_init__(self) -> None:
        cleaned_id = self.strategy_id.strip().upper()
        if not cleaned_id:
            raise ValueError("strategy_id không được để trống.")
        object.__setattr__(self, "strategy_id", cleaned_id)

        if len(self.returns) < 2:
            raise ValueError(f"Chiến lược {cleaned_id} cần tối thiểu 2 kỳ lợi suất.")
        for idx, ret in enumerate(self.returns):
            _validate_finite_decimal(ret, f"{cleaned_id}.returns[{idx}]")

        normalized_symbols = tuple(
            dict.fromkeys(s.strip().upper() for s in self.symbols if s.strip())
        )
        object.__setattr__(self, "symbols", normalized_symbols)

        if self.trial_count < 1:
            raise ValueError("trial_count phải >= 1.")


@dataclass(frozen=True, slots=True)
class AllocationConstraints:
    """Ràng buộc phân bổ rủi ro cổ điển cho danh mục chiến lược."""

    min_weight: Decimal = Decimal("0.05")
    max_weight: Decimal = Decimal("0.70")
    cvar_alpha: Decimal = Decimal("0.95")
    max_portfolio_cvar: Decimal | None = None
    group_weight_caps: Mapping[str, Decimal] | None = None
    correlation_policy: CorrelationGroupPolicy | None = None
    max_iterations: int = 250
    tolerance: Decimal = Decimal("0.0000001")

    def __post_init__(self) -> None:
        _validate_finite_decimal(self.min_weight, "min_weight")
        _validate_finite_decimal(self.max_weight, "max_weight")
        _validate_finite_decimal(self.cvar_alpha, "cvar_alpha")
        _validate_finite_decimal(self.tolerance, "tolerance")

        if self.min_weight < ZERO or self.min_weight > ONE:
            raise ValueError("min_weight phải nằm trong [0, 1].")
        if self.max_weight <= ZERO or self.max_weight > ONE:
            raise ValueError("max_weight phải nằm trong (0, 1].")
        if self.min_weight > self.max_weight:
            raise ValueError("min_weight không được lớn hơn max_weight.")
        if not ZERO < self.cvar_alpha < ONE:
            raise ValueError("cvar_alpha phải nằm trong khoảng mở (0, 1).")
        if self.max_portfolio_cvar is not None:
            _validate_finite_decimal(self.max_portfolio_cvar, "max_portfolio_cvar")
            if self.max_portfolio_cvar <= ZERO:
                raise ValueError("max_portfolio_cvar phải lớn hơn 0.")
        if self.group_weight_caps is not None:
            for gid, cap in self.group_weight_caps.items():
                _validate_finite_decimal(cap, f"group_weight_caps[{gid}]")
                if not ZERO < cap <= ONE:
                    raise ValueError(f"Trần nhóm {gid} phải nằm trong (0, 1].")
        if self.max_iterations < 10:
            raise ValueError("max_iterations phải >= 10.")
        if self.tolerance <= ZERO:
            raise ValueError("tolerance phải dương.")


@dataclass(frozen=True, slots=True)
class PortfolioAllocationResult:
    """Kết quả phân bổ rủi ro giữa các chiến lược (không sinh lệnh giao dịch)."""

    method: str
    weights: dict[str, Decimal]
    effective_weights: dict[str, Decimal]
    capital_utilization_factor: Decimal
    cash_reserve_fraction: Decimal
    risk_contributions: dict[str, Decimal]
    portfolio_volatility: Decimal
    portfolio_cvar: Decimal
    effective_cvar: Decimal
    cvar_cap_triggered: bool
    group_exposures: dict[str, Decimal]
    converged: bool
    reason_codes: tuple[str, ...]


def build_return_series_from_walkforward(
    strategy_id: str,
    report: _WalkForwardReportLike,
    *,
    base_capital: Decimal,
    symbols: Iterable[str] = (),
) -> StrategyReturnSeries:
    """Chuyển báo cáo walk-forward BT-1 thành chuỗi lợi suất cho PF-1."""
    _validate_finite_decimal(base_capital, "base_capital")
    if base_capital <= ZERO:
        raise ValueError("base_capital phải dương.")
    if not report.folds:
        raise ValueError("Báo cáo BT-1 chưa có fold OOS nào.")
    returns = tuple(fold.net_pnl / base_capital for fold in report.folds)
    return StrategyReturnSeries(
        strategy_id=strategy_id,
        returns=returns,
        symbols=tuple(symbols),
        trial_count=report.trial_count,
        sample_status=report.sample_status,
    )


def _sample_covariance_matrix(float_returns: Sequence[list[float]]) -> list[list[float]]:
    """Ước lượng ma trận hiệp phương sai mẫu kèm regularization nhỏ trên đường chéo."""
    n_strat = len(float_returns)
    n_obs = len(float_returns[0])
    means = [sum(series) / n_obs for series in float_returns]
    denom = max(1, n_obs - 1)
    cov = [[0.0] * n_strat for _ in range(n_strat)]
    for i in range(n_strat):
        for j in range(i, n_strat):
            acc = sum(
                (float_returns[i][t] - means[i]) * (float_returns[j][t] - means[j])
                for t in range(n_obs)
            )
            val = acc / denom
            if i == j:
                val = max(val, 1e-12)
            cov[i][j] = val
            cov[j][i] = val
    return cov


def _mat_vec(matrix: Sequence[Sequence[float]], vec: Sequence[float]) -> list[float]:
    return [sum(row[j] * vec[j] for j in range(len(vec))) for row in matrix]


def _portfolio_variance(cov: Sequence[Sequence[float]], weights: Sequence[float]) -> float:
    sigma_w = _mat_vec(cov, weights)
    return max(1e-16, sum(weights[i] * sigma_w[i] for i in range(len(weights))))


def _project_capped_simplex(
    weights: Sequence[float],
    lowers: Sequence[float],
    uppers: Sequence[float],
    target_sum: float = 1.0,
) -> list[float]:
    """Chiếu vector trọng số lên giao của simplex tổng = target_sum và hộp [lowers, uppers]."""
    n = len(weights)
    if sum(lowers) > target_sum + 1e-9 or sum(uppers) < target_sum - 1e-9:
        raise ValueError("Ràng buộc hộp không khả thi để đạt tổng trọng số bằng 1.")

    lo_lam = min(weights[i] - uppers[i] for i in range(n)) - 1.0
    hi_lam = max(weights[i] - lowers[i] for i in range(n)) + 1.0

    for _ in range(80):
        mid = 0.5 * (lo_lam + hi_lam)
        projected = [min(uppers[i], max(lowers[i], weights[i] - mid)) for i in range(n)]
        total = sum(projected)
        if abs(total - target_sum) <= 1e-11:
            return projected
        if total > target_sum:
            lo_lam = mid
        else:
            hi_lam = mid

    mid = 0.5 * (lo_lam + hi_lam)
    return [min(uppers[i], max(lowers[i], weights[i] - mid)) for i in range(n)]


def _solve_risk_parity(
    cov: Sequence[Sequence[float]],
    lowers: Sequence[float],
    uppers: Sequence[float],
    *,
    max_iterations: int,
    tolerance: float,
) -> tuple[list[float], bool]:
    """Giải bài toán Equal Risk Contribution cổ điển bằng lặp nhân có damping."""
    n = len(cov)
    inv_vols = [1.0 / math.sqrt(cov[i][i]) for i in range(n)]
    inv_sum = sum(inv_vols)
    w = _project_capped_simplex([v / inv_sum for v in inv_vols], lowers, uppers)

    converged = False
    target_share = 1.0 / n

    for _ in range(max_iterations):
        sigma_w = _mat_vec(cov, w)
        port_var = max(1e-16, sum(w[i] * sigma_w[i] for i in range(n)))
        rc = [w[i] * sigma_w[i] for i in range(n)]
        shares = [r / port_var for r in rc]

        active_mismatch = [
            abs(shares[i] - target_share)
            for i in range(n)
            if not (
                (w[i] <= lowers[i] + 1e-9 and shares[i] > target_share)
                or (w[i] >= uppers[i] - 1e-9 and shares[i] < target_share)
            )
        ]
        if max(active_mismatch, default=0.0) <= tolerance:
            converged = True
            break

        next_raw = []
        for i in range(n):
            ratio = (port_var * target_share) / max(rc[i], 1e-16)
            step = w[i] * (ratio**0.5)
            next_raw.append(0.5 * w[i] + 0.5 * step)

        next_sum = sum(next_raw)
        normalized = [v / next_sum for v in next_raw] if next_sum > 0 else [1.0 / n] * n
        w_next = _project_capped_simplex(normalized, lowers, uppers)
        if max(abs(w_next[i] - w[i]) for i in range(n)) <= tolerance * 0.1:
            w = w_next
            converged = True
            break
        w = w_next

    return w, converged


def _strategy_group_shares(
    series_list: Sequence[StrategyReturnSeries],
    policy: CorrelationGroupPolicy | None,
) -> list[dict[str, float]]:
    """Ánh xạ mỗi chiến lược sang tỷ trọng nhóm tương quan RISK-1 theo danh sách symbol."""
    result: list[dict[str, float]] = []
    for item in series_list:
        if not item.symbols:
            result.append({})
            continue
        counts: dict[str, int] = {}
        for sym in item.symbols:
            gid = (
                resolve_correlation_group(sym, policy)
                if policy is not None
                else resolve_correlation_group(sym)
            )
            if gid is not None:
                counts[gid] = counts.get(gid, 0) + 1
        total = len(item.symbols)
        result.append({gid: count / total for gid, count in counts.items()})
    return result


def _compute_group_exposures(
    weights: Sequence[float],
    group_shares: Sequence[dict[str, float]],
) -> dict[str, float]:
    exposures: dict[str, float] = {}
    for w, shares in zip(weights, group_shares, strict=True):
        for gid, share in shares.items():
            exposures[gid] = exposures.get(gid, 0.0) + w * share
    return exposures


def _apply_group_weight_caps(
    weights: Sequence[float],
    lowers: Sequence[float],
    uppers: Sequence[float],
    group_shares: Sequence[dict[str, float]],
    group_caps: Mapping[str, Decimal] | None,
) -> tuple[list[float], bool]:
    """Giảm trọng số các chiến lược vượt trần nhóm RISK-1 và tái phân bổ vào phần còn lại."""
    if not group_caps:
        return list(weights), False

    w = list(weights)
    caps = {k: float(v) for k, v in group_caps.items()}
    adjusted = False

    for _ in range(30):
        exposures = _compute_group_exposures(w, group_shares)
        violated = [
            (gid, exposures[gid] - cap)
            for gid, cap in caps.items()
            if exposures.get(gid, 0.0) > cap + 1e-9
        ]
        if not violated:
            break

        adjusted = True
        for gid, _excess in violated:
            cap = caps[gid]
            in_group = [i for i, shares in enumerate(group_shares) if shares.get(gid, 0.0) > 0]
            min_possible = sum(lowers[i] * group_shares[i][gid] for i in in_group)
            if min_possible > cap + 1e-9:
                raise ValueError(
                    f"Trần nhóm {gid}={cap:.4f} xung đột với min_weight ({min_possible:.4f})."
                )
            current = sum(w[i] * group_shares[i][gid] for i in in_group)
            if current <= 1e-12:
                continue
            scale = cap / current
            freed = 0.0
            for i in in_group:
                new_w = max(lowers[i], w[i] * scale)
                freed += w[i] - new_w
                w[i] = new_w

            outside = [i for i in range(len(w)) if i not in in_group]
            if freed > 0 and outside:
                room = sum(max(0.0, uppers[i] - w[i]) for i in outside)
                if room <= 1e-12:
                    raise ValueError(f"Không đủ dư địa ngoài nhóm {gid} để tái phân bổ trọng số.")
                for i in outside:
                    avail = max(0.0, uppers[i] - w[i])
                    w[i] += freed * (avail / room)

        w = _project_capped_simplex(w, lowers, uppers)

    return w, adjusted


def _historical_cvar(
    float_returns: Sequence[list[float]],
    weights: Sequence[float],
    alpha: float,
) -> float:
    """Tính Historical CVaR_alpha (tổn thất kỳ vọng dương ở phần đuôi (1 - alpha) tệ nhất)."""
    n_obs = len(float_returns[0])
    port_returns = [
        sum(weights[i] * float_returns[i][t] for i in range(len(weights))) for t in range(n_obs)
    ]
    port_returns.sort()
    tail_count = max(1, math.ceil((1.0 - alpha) * n_obs))
    tail_mean = sum(port_returns[:tail_count]) / tail_count
    return max(0.0, -tail_mean)


def _respects_group_caps(
    weights: Sequence[float],
    group_shares: Sequence[dict[str, float]],
    group_caps: Mapping[str, Decimal] | None,
) -> bool:
    if not group_caps:
        return True
    exposures = _compute_group_exposures(weights, group_shares)
    return all(exposures.get(gid, 0.0) <= float(cap) + 1e-7 for gid, cap in group_caps.items())


def _tilt_weights_for_cvar(
    weights: Sequence[float],
    float_returns: Sequence[list[float]],
    lowers: Sequence[float],
    uppers: Sequence[float],
    group_shares: Sequence[dict[str, float]],
    group_caps: Mapping[str, Decimal] | None,
    alpha: float,
    max_cvar: float,
) -> tuple[list[float], bool]:
    """Dịch chuyển lồi sang cấu hình CVaR thấp hơn nếu vẫn thỏa mãn hộp và trần nhóm."""
    current_cvar = _historical_cvar(float_returns, weights, alpha)
    if current_cvar <= max_cvar + 1e-9:
        return list(weights), False

    n = len(weights)
    strat_cvars = [
        _historical_cvar(float_returns, [1.0 if j == i else 0.0 for j in range(n)], alpha)
        for i in range(n)
    ]
    inv_cvars = [1.0 / max(c, 1e-6) for c in strat_cvars]
    inv_sum = sum(inv_cvars)
    defensive = _project_capped_simplex([v / inv_sum for v in inv_cvars], lowers, uppers)
    defensive, _ = _apply_group_weight_caps(defensive, lowers, uppers, group_shares, group_caps)

    best_w = list(weights)
    best_cvar = current_cvar
    for step in range(1, 21):
        lam = step / 20.0
        candidate = [(1.0 - lam) * weights[i] + lam * defensive[i] for i in range(n)]
        candidate = _project_capped_simplex(candidate, lowers, uppers)
        if not _respects_group_caps(candidate, group_shares, group_caps):
            continue
        cand_cvar = _historical_cvar(float_returns, candidate, alpha)
        if cand_cvar < best_cvar:
            best_w = candidate
            best_cvar = cand_cvar
        if cand_cvar <= max_cvar + 1e-9:
            return candidate, True

    return best_w, best_cvar < current_cvar - 1e-9


def allocate_strategy_risk_parity(
    series: Sequence[StrategyReturnSeries],
    *,
    constraints: AllocationConstraints | None = None,
) -> PortfolioAllocationResult:
    """Phân bổ trọng số danh mục chiến lược theo Risk Parity cổ điển và trần CVaR."""
    if len(series) < 2:
        raise ValueError("Cần tối thiểu 2 chiến lược để phân bổ danh mục.")

    seen_ids: set[str] = set()
    lengths: set[int] = set()
    for item in series:
        if item.strategy_id in seen_ids:
            raise ValueError(f"Trùng strategy_id: {item.strategy_id}")
        seen_ids.add(item.strategy_id)
        lengths.add(len(item.returns))
    if len(lengths) != 1:
        raise ValueError("Chuỗi lợi suất của các chiến lược phải có cùng độ dài.")

    cfg = constraints or AllocationConstraints()
    n = len(series)
    lowers = [float(cfg.min_weight)] * n
    uppers = [float(cfg.max_weight)] * n
    if sum(lowers) > 1.0 + 1e-9:
        raise ValueError("Tổng trọng số tối thiểu (min_weight * số chiến lược) vượt quá 1.")
    if sum(uppers) < 1.0 - 1e-9:
        raise ValueError("Tổng trọng số tối đa (max_weight * số chiến lược) nhỏ hơn 1.")

    float_returns = [[float(r) for r in item.returns] for item in series]
    cov = _sample_covariance_matrix(float_returns)

    w, converged = _solve_risk_parity(
        cov,
        lowers,
        uppers,
        max_iterations=cfg.max_iterations,
        tolerance=float(cfg.tolerance),
    )

    reason_codes: list[str] = []
    group_shares = _strategy_group_shares(series, cfg.correlation_policy)
    w, group_adjusted = _apply_group_weight_caps(
        w, lowers, uppers, group_shares, cfg.group_weight_caps
    )
    if group_adjusted:
        reason_codes.append("RISK1_CORRELATION_GROUP_CAP_APPLIED")

    alpha_f = float(cfg.cvar_alpha)
    cvar_cap_triggered = False
    utilization = 1.0

    if cfg.max_portfolio_cvar is not None:
        max_cvar_f = float(cfg.max_portfolio_cvar)
        port_cvar_before = _historical_cvar(float_returns, w, alpha_f)
        if port_cvar_before > max_cvar_f + 1e-9:
            cvar_cap_triggered = True
            w, tilted = _tilt_weights_for_cvar(
                w,
                float_returns,
                lowers,
                uppers,
                group_shares,
                cfg.group_weight_caps,
                alpha_f,
                max_cvar_f,
            )
            if tilted:
                reason_codes.append("CVAR_CAP_WEIGHT_TILT_APPLIED")
            port_cvar_after_tilt = _historical_cvar(float_returns, w, alpha_f)
            if port_cvar_after_tilt > max_cvar_f + 1e-9:
                utilization = max(0.0, min(1.0, max_cvar_f / port_cvar_after_tilt))
                reason_codes.append("CVAR_CAP_CASH_RESERVE_APPLIED")

    port_var = _portfolio_variance(cov, w)
    sigma_w = _mat_vec(cov, w)
    raw_rc = [w[i] * sigma_w[i] for i in range(n)]
    rc_total = max(1e-16, sum(raw_rc))
    risk_contrib = {series[i].strategy_id: _q6(raw_rc[i] / rc_total) for i in range(n)}

    port_cvar = _historical_cvar(float_returns, w, alpha_f)
    effective_w = [wi * utilization for wi in w]
    effective_cvar = port_cvar * utilization
    group_exposures_f = _compute_group_exposures(effective_w, group_shares)

    if not reason_codes:
        reason_codes.append("CLASSICAL_RISK_PARITY_BALANCED")

    utilization_d = _q6(utilization)
    return PortfolioAllocationResult(
        method=METHOD_CLASSICAL_RISK_PARITY,
        weights={series[i].strategy_id: _q6(w[i]) for i in range(n)},
        effective_weights={series[i].strategy_id: _q6(effective_w[i]) for i in range(n)},
        capital_utilization_factor=utilization_d,
        cash_reserve_fraction=_q6(ONE - utilization_d),
        risk_contributions=risk_contrib,
        portfolio_volatility=_q6(math.sqrt(port_var)),
        portfolio_cvar=_q6(port_cvar),
        effective_cvar=_q6(effective_cvar),
        cvar_cap_triggered=cvar_cap_triggered,
        group_exposures={gid: _q6(val) for gid, val in sorted(group_exposures_f.items())},
        converged=converged,
        reason_codes=tuple(reason_codes),
    )
