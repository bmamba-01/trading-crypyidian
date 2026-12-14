"""Tính MFE/MAE theo trade, đường vốn mark-to-market và benchmark đối chiếu cho WP-07D (CRY-372).

Mọi chỉ số đều tất định, tính thuần từ ledger đã đóng/đang mở và nến đã đóng (`is_closed = True`)
với ràng buộc không nhìn trước tương lai (`available_at <= mốc đánh giá`). Khi thiếu nến hoặc vốn
khởi điểm, trả trạng thái `INSUFFICIENT_DATA` (fail-closed, không bịa số 0).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Any

from trading_bot.domain.portfolio.analytics import (
    MTMEquityBar,
    calmar_ratio,
    daily_returns,
    max_drawdown_pct,
    mtm_equity_curve,
    sharpe_ratio,
    sortino_ratio,
)

EXCURSION_MTM_VERSION = "wp07d-mfe-mae-mtm-v1"
_Q4 = Decimal("0.0001")
_HUNDRED = Decimal("100")
_MAX_SERIES_POINTS = 60


@dataclass(frozen=True, slots=True)
class ClosedBarPoint:
    """Một nến đã đóng tối giản dùng tính excursion, MTM và benchmark."""

    symbol: str
    timeframe: str
    open_time: datetime
    close_time: datetime
    available_at: datetime
    high: Decimal
    low: Decimal
    close: Decimal


def _to_utc(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _fmt4(value: Decimal | None) -> str | None:
    if value is None:
        return None
    quantized = value.quantize(_Q4, rounding=ROUND_HALF_UP)
    if quantized == 0:
        quantized = Decimal("0.0000")
    return format(quantized, "f")


def _entry_summary(trade: Mapping[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    """Trả về ``(entry_price, quantity)`` từ các fill ENTRY hoặc fallback trực tiếp trên trade."""
    fills = trade.get("fills")
    if isinstance(fills, Sequence) and not isinstance(fills, str | bytes):
        qty_total = Decimal("0")
        notional_total = Decimal("0")
        for fill in fills:
            if not isinstance(fill, Mapping):
                continue
            if str(fill.get("role", "")).upper() != "ENTRY":
                continue
            qty = _dec(fill.get("quantity"))
            price = _dec(fill.get("price"))
            if qty is None or price is None or qty <= 0 or price <= 0:
                continue
            qty_total += qty
            notional_total += qty * price
        if qty_total > 0:
            return notional_total / qty_total, qty_total
    entry_price = _dec(trade.get("entry_price"))
    quantity = _dec(trade.get("quantity"))
    if entry_price is not None and entry_price > 0 and quantity is not None and quantity > 0:
        return entry_price, quantity
    return None, None


def compute_trade_excursion(
    trade: Mapping[str, Any],
    bars: Sequence[ClosedBarPoint],
) -> dict[str, Any]:
    """Tính MFE% và MAE% của một trade từ nến đã đóng trong ``[opened_at, closed_at]``.

    Chỉ sử dụng nến có ``close_time >= opened_at``, ``open_time <= closed_at`` và
    ``available_at <= closed_at`` để không có lookahead sau thời điểm đóng lệnh.
    """
    trade_id = str(trade.get("trade_id", ""))
    symbol = str(trade.get("symbol", "")).upper()
    opened_at = _to_utc(trade.get("opened_at"))
    closed_at = _to_utc(trade.get("closed_at"))
    entry_price, _quantity = _entry_summary(trade)
    side = str(trade.get("side", "")).upper()

    if (
        not symbol
        or opened_at is None
        or closed_at is None
        or closed_at < opened_at
        or entry_price is None
        or entry_price <= 0
        or side not in {"LONG", "SHORT", "BUY", "SELL"}
    ):
        return {
            "trade_id": trade_id,
            "status": "INSUFFICIENT_DATA",
            "mfe_pct": None,
            "mae_pct": None,
            "mfe_price": None,
            "mae_price": None,
            "bar_count": 0,
            "label": "Chưa đủ dữ liệu",
        }

    in_window = [
        bar
        for bar in bars
        if bar.symbol.upper() == symbol
        and bar.close_time >= opened_at
        and bar.open_time <= closed_at
        and bar.available_at <= closed_at
    ]
    if not in_window:
        return {
            "trade_id": trade_id,
            "status": "INSUFFICIENT_DATA",
            "mfe_pct": None,
            "mae_pct": None,
            "mfe_price": None,
            "mae_price": None,
            "bar_count": 0,
            "label": "Chưa đủ dữ liệu",
        }

    highest = max(bar.high for bar in in_window)
    lowest = min(bar.low for bar in in_window)
    is_long = side in {"LONG", "BUY"}
    if is_long:
        favorable = max(Decimal("0"), (highest - entry_price) / entry_price * _HUNDRED)
        adverse = max(Decimal("0"), (entry_price - lowest) / entry_price * _HUNDRED)
        mfe_price = highest
        mae_price = lowest
    else:
        favorable = max(Decimal("0"), (entry_price - lowest) / entry_price * _HUNDRED)
        adverse = max(Decimal("0"), (highest - entry_price) / entry_price * _HUNDRED)
        mfe_price = lowest
        mae_price = highest

    return {
        "trade_id": trade_id,
        "status": "OK",
        "mfe_pct": _fmt4(favorable),
        "mae_pct": _fmt4(adverse),
        "mfe_price": format(mfe_price, "f"),
        "mae_price": format(mae_price, "f"),
        "bar_count": len(in_window),
        "label": None,
    }


def _summarize_excursions(
    excursions: Sequence[Mapping[str, Any]], total_trades: int
) -> dict[str, Any]:
    mfe_vals: list[Decimal] = []
    mae_vals: list[Decimal] = []
    for item in excursions:
        if item.get("status") != "OK":
            continue
        mfe_v = _dec(item.get("mfe_pct"))
        mae_v = _dec(item.get("mae_pct"))
        if mfe_v is not None and mae_v is not None:
            mfe_vals.append(mfe_v)
            mae_vals.append(mae_v)
    covered = len(mfe_vals)
    if covered == 0:
        return {
            "status": "INSUFFICIENT_DATA",
            "covered_trades": 0,
            "total_trades": total_trades,
            "mfe_pct_mean": None,
            "mfe_pct_median": None,
            "mfe_pct_max": None,
            "mae_pct_mean": None,
            "mae_pct_median": None,
            "mae_pct_max": None,
            "note": "Chưa đủ dữ liệu nến đóng khớp thời gian giữ lệnh để tính MFE/MAE.",
        }
    return {
        "status": "OK",
        "covered_trades": covered,
        "total_trades": total_trades,
        "mfe_pct_mean": _fmt4(sum(mfe_vals, Decimal("0")) / Decimal(covered)),
        "mfe_pct_median": _fmt4(Decimal(median(mfe_vals))),
        "mfe_pct_max": _fmt4(max(mfe_vals)),
        "mae_pct_mean": _fmt4(sum(mae_vals, Decimal("0")) / Decimal(covered)),
        "mae_pct_median": _fmt4(Decimal(median(mae_vals))),
        "mae_pct_max": _fmt4(max(mae_vals)),
        "note": None,
    }


def _downsample_indices(length: int, limit: int) -> list[int]:
    if length <= limit:
        return list(range(length))
    step = (length - 1) / (limit - 1)
    return sorted({0, length - 1, *(round(i * step) for i in range(limit))})


def compute_mtm_equity(
    *,
    initial_capital: Decimal | None,
    trades: Sequence[Mapping[str, Any]],
    bars: Sequence[ClosedBarPoint],
    tz_name: str = "Asia/Ho_Chi_Minh",
) -> dict[str, Any]:
    """Dựng đường vốn mark-to-market theo nến và bộ chỉ số MT-1 (Sharpe/Sortino/Calmar/DD)."""
    if initial_capital is None or initial_capital <= 0 or not bars:
        return {
            "status": "INSUFFICIENT_DATA",
            "initial_capital": _fmt4(initial_capital) if initial_capital is not None else None,
            "ending_equity": None,
            "return_pct": None,
            "max_drawdown_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "calmar_ratio": None,
            "bar_count": 0,
            "series": [],
            "note": "Chưa đủ dữ liệu vốn khởi điểm hoặc nến đóng để dựng đường vốn MTM.",
        }

    # Chuẩn bị metadata gọn cho từng trade để tránh parse lặp lại trên từng mốc nến.
    parsed_trades: list[
        tuple[str, str, datetime, datetime | None, Decimal | None, Decimal | None, Decimal]
    ] = []
    for trade in trades:
        symbol = str(trade.get("symbol", "")).upper()
        side = str(trade.get("side", "")).upper()
        opened_at = _to_utc(trade.get("opened_at"))
        closed_at = _to_utc(trade.get("closed_at"))
        entry_price, quantity = _entry_summary(trade)
        net_pnl = _dec(trade.get("net_pnl")) or Decimal("0")
        if opened_at is None or not symbol:
            continue
        parsed_trades.append((symbol, side, opened_at, closed_at, entry_price, quantity, net_pnl))

    # Nhóm giá đóng nến theo mốc thời gian tăng dần; luôn dùng nến có available_at <= mốc thời gian.
    bars_by_time: dict[datetime, dict[str, Decimal]] = {}
    for bar in sorted(bars, key=lambda item: (item.close_time, item.symbol)):
        slot = bars_by_time.setdefault(bar.close_time, {})
        slot[bar.symbol.upper()] = bar.close

    latest_close_by_symbol: dict[str, Decimal] = {}
    mtm_inputs: list[MTMEquityBar] = []
    for ts in sorted(bars_by_time):
        latest_close_by_symbol.update(bars_by_time[ts])
        realized = Decimal("0")
        unrealized = Decimal("0")
        for symbol, side, opened_at, closed_at, entry_price, quantity, net_pnl in parsed_trades:
            if closed_at is not None and closed_at <= ts:
                realized += net_pnl
            elif opened_at <= ts and (closed_at is None or ts < closed_at):
                mark = latest_close_by_symbol.get(symbol)
                if (
                    mark is not None
                    and entry_price is not None
                    and quantity is not None
                    and quantity > 0
                ):
                    diff = (mark - entry_price) if side in {"LONG", "BUY"} else (entry_price - mark)
                    unrealized += diff * quantity
        mtm_inputs.append(
            MTMEquityBar(
                time=ts,
                realized_pnl_cumulative=realized,
                unrealized_pnl=unrealized,
            )
        )

    points = mtm_equity_curve(initial_capital, mtm_inputs)
    if not points:
        return {
            "status": "INSUFFICIENT_DATA",
            "initial_capital": _fmt4(initial_capital),
            "ending_equity": None,
            "return_pct": None,
            "max_drawdown_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "calmar_ratio": None,
            "bar_count": 0,
            "series": [],
            "note": "Chưa đủ dữ liệu nến đóng để dựng đường vốn MTM.",
        }

    ending = points[-1].equity
    ret_pct = (ending - initial_capital) / initial_capital * _HUNDRED
    mdd_pct = max_drawdown_pct(points)
    d_returns = daily_returns(points, tz_name=tz_name)
    sharpe = sharpe_ratio(d_returns)
    sortino = sortino_ratio(d_returns)
    calmar = calmar_ratio(d_returns, max_dd_pct=mdd_pct)

    indices = _downsample_indices(len(points), _MAX_SERIES_POINTS)
    series = [
        {
            "time": points[i].time.isoformat(),
            "equity": _fmt4(points[i].equity),
            "peak_equity": _fmt4(points[i].peak_equity),
            "drawdown_pct": _fmt4(points[i].drawdown_pct),
        }
        for i in indices
    ]

    return {
        "status": "OK",
        "initial_capital": _fmt4(initial_capital),
        "ending_equity": _fmt4(ending),
        "return_pct": _fmt4(ret_pct),
        "max_drawdown_pct": _fmt4(mdd_pct),
        "sharpe_ratio": _fmt4(sharpe),
        "sortino_ratio": _fmt4(sortino),
        "calmar_ratio": _fmt4(calmar),
        "bar_count": len(points),
        "series": series,
        "note": None,
    }


def compute_benchmark(
    *,
    bars: Sequence[ClosedBarPoint],
    symbol: str = "BTCUSDT",
    strategy_return_pct: Decimal | None = None,
) -> dict[str, Any]:
    """Tính mốc đối chiếu Buy & Hold từ nến đóng cùng cửa sổ thời gian (mặc định BTCUSDT)."""
    target_symbol = symbol.upper()
    filtered = sorted(
        (bar for bar in bars if bar.symbol.upper() == target_symbol),
        key=lambda item: item.close_time,
    )
    if len(filtered) < 2 or filtered[0].close <= 0:
        return {
            "status": "INSUFFICIENT_DATA",
            "symbol": target_symbol,
            "timeframe": filtered[0].timeframe if filtered else None,
            "start_price": format(filtered[0].close, "f") if filtered else None,
            "end_price": format(filtered[-1].close, "f") if filtered else None,
            "return_pct": None,
            "max_drawdown_pct": None,
            "excess_return_pct": None,
            "bar_count": len(filtered),
            "note": f"Chưa đủ dữ liệu nến đóng của {target_symbol} (cần tối thiểu 2 nến).",
        }

    start_price = filtered[0].close
    end_price = filtered[-1].close
    bench_return_pct = (end_price - start_price) / start_price * _HUNDRED

    peak = start_price
    max_dd = Decimal("0")
    for bar in filtered:
        if bar.close > peak:
            peak = bar.close
        if peak > 0:
            dd = (peak - bar.close) / peak * _HUNDRED
            if dd > max_dd:
                max_dd = dd

    excess = strategy_return_pct - bench_return_pct if strategy_return_pct is not None else None
    return {
        "status": "OK",
        "symbol": target_symbol,
        "timeframe": filtered[0].timeframe,
        "start_price": format(start_price, "f"),
        "end_price": format(end_price, "f"),
        "return_pct": _fmt4(bench_return_pct),
        "max_drawdown_pct": _fmt4(max_dd),
        "excess_return_pct": _fmt4(excess),
        "bar_count": len(filtered),
        "note": None,
    }


def build_report_mfe_mae_mtm_benchmark(
    *,
    trades: Sequence[Mapping[str, Any]],
    bars: Sequence[ClosedBarPoint],
    initial_capital: Decimal | None,
    benchmark_symbol: str = "BTCUSDT",
    tz_name: str = "Asia/Ho_Chi_Minh",
) -> dict[str, Any]:
    """Tổng hợp đầy đủ khối MFE/MAE, MTM equity và Benchmark cho một báo cáo WP-07D."""
    trade_excursions: dict[str, dict[str, Any]] = {}
    for trade in trades:
        tid = str(trade.get("trade_id", ""))
        excursion = compute_trade_excursion(trade, bars)
        if tid:
            trade_excursions[tid] = excursion

    excursion_summary = _summarize_excursions(list(trade_excursions.values()), len(trades))
    mtm = compute_mtm_equity(
        initial_capital=initial_capital,
        trades=trades,
        bars=bars,
        tz_name=tz_name,
    )
    strat_ret = _dec(mtm.get("return_pct"))
    benchmark = compute_benchmark(
        bars=bars,
        symbol=benchmark_symbol,
        strategy_return_pct=strat_ret,
    )
    return {
        "version": EXCURSION_MTM_VERSION,
        "trade_excursions": trade_excursions,
        "excursion_summary": excursion_summary,
        "mtm_equity": mtm,
        "benchmark": benchmark,
    }
