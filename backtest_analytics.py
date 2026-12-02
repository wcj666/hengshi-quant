"""QuantStats / Walk-Forward inspired performance & risk attribution analytics.

Pure Python/math implementation with zero external plotting dependencies:
- Underwater drawdown curve & top drawdown episodes with recovery durations
- Sortino ratio, historical 95% VaR / CVaR, tail ratio, daily win rate & Half-Kelly reference
- Year x Month compounded return matrix (monthly heatmap)
- Rolling Walk-Forward window stability diagnostics (positive-window consistency)
"""
from __future__ import annotations

from collections import OrderedDict
from math import fsum, isfinite, sqrt


def _valid_points(equity_curve):
    pts = []
    for row in equity_curve or []:
        if not isinstance(row, dict):
            continue
        day = row.get("date")
        eq = row.get("equity")
        if (not isinstance(day, str) or len(day) < 10 or row.get("missing_marks")
                or isinstance(eq, bool) or not isinstance(eq, (int, float))
                or not isfinite(eq) or eq < 0):
            return None
        pts.append((day[:10], float(eq)))
    return pts


def _daily_returns(initial_cash, points):
    rets = []
    prev = float(initial_cash)
    for _, eq in points:
        if prev <= 0:
            return None
        rets.append((eq - prev) / prev)
        prev = eq
    return rets


def _percentile(sorted_vals, q):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def underwater_series(initial_cash, equity_curve):
    """Build daily cumulative return & underwater drawdown (%) series."""
    points = _valid_points(equity_curve)
    if not points or initial_cash <= 0:
        return []
    peak = float(initial_cash)
    out = []
    for day, eq in points:
        peak = max(peak, eq)
        dd_pct = 0.0 if peak <= 0 else -((peak - eq) / peak * 100.0)
        ret_pct = (eq / initial_cash - 1.0) * 100.0
        out.append({
            "date": day,
            "equity": round(eq, 2),
            "return_pct": round(ret_pct, 4),
            "drawdown_pct": round(dd_pct, 4),
        })
    return out


def top_drawdown_episodes(initial_cash, equity_curve, limit=5):
    """Extract the deepest drawdown episodes with peak, trough, recovery & durations."""
    points = _valid_points(equity_curve)
    if not points or initial_cash <= 0:
        return []
    peak = float(initial_cash)
    peak_date = points[0][0]
    peak_idx = -1
    episodes = []
    current = None

    for idx, (day, eq) in enumerate(points):
        if eq >= peak:
            if current is not None:
                current["recovery_date"] = day
                current["recovery_days"] = idx - current["trough_idx"]
                current["total_days"] = idx - current["peak_idx"]
                current["recovered"] = True
                episodes.append(current)
                current = None
            peak = eq
            peak_date = day
            peak_idx = idx
        else:
            dd_pct = (peak - eq) / peak * 100.0 if peak > 0 else 0.0
            if current is None:
                current = {
                    "peak_date": peak_date,
                    "peak_idx": max(0, peak_idx),
                    "trough_date": day,
                    "trough_idx": idx,
                    "recovery_date": None,
                    "max_drawdown_pct": dd_pct,
                    "drawdown_days": max(1, idx - max(0, peak_idx)),
                    "recovery_days": None,
                    "total_days": None,
                    "recovered": False,
                }
            elif dd_pct > current["max_drawdown_pct"]:
                current["max_drawdown_pct"] = dd_pct
                current["trough_date"] = day
                current["trough_idx"] = idx
                current["drawdown_days"] = max(1, idx - current["peak_idx"])

    if current is not None:
        current["total_days"] = len(points) - 1 - current["peak_idx"]
        episodes.append(current)

    episodes.sort(key=lambda e: e["max_drawdown_pct"], reverse=True)
    cleaned = []
    for ep in episodes[:max(1, int(limit))]:
        cleaned.append({
            "peak_date": ep["peak_date"],
            "trough_date": ep["trough_date"],
            "recovery_date": ep["recovery_date"],
            "max_drawdown_pct": round(ep["max_drawdown_pct"], 4),
            "drawdown_days": ep["drawdown_days"],
            "recovery_days": ep["recovery_days"],
            "total_days": ep["total_days"],
            "recovered": ep["recovered"],
        })
    return cleaned


def monthly_returns_matrix(initial_cash, equity_curve):
    """Group completed daily valuations into Year x Month compounded return rows."""
    points = _valid_points(equity_curve)
    if not points or initial_cash <= 0:
        return []
    by_month = OrderedDict()
    prev = float(initial_cash)
    for day, eq in points:
        ym = day[:7]
        if ym not in by_month:
            by_month[ym] = {"start": prev, "end": eq}
        else:
            by_month[ym]["end"] = eq
        prev = eq

    years = OrderedDict()
    for ym, bounds in by_month.items():
        yr, mo = ym.split("-")
        start_eq = bounds["start"]
        end_eq = bounds["end"]
        ret = ((end_eq / start_eq) - 1.0) * 100.0 if start_eq > 0 else 0.0
        row = years.setdefault(yr, {"year": yr, "months": {}, "_start": start_eq, "_end": end_eq})
        row["months"][mo] = round(ret, 2)
        row["_end"] = end_eq

    out = []
    for row in years.values():
        ytd = ((row["_end"] / row["_start"]) - 1.0) * 100.0 if row["_start"] > 0 else 0.0
        out.append({"year": row["year"], "months": row["months"], "ytd_pct": round(ytd, 2)})
    return out


def risk_attribution(initial_cash, equity_curve, closed_trades=None):
    """Compute QuantStats-style risk/return ratios & tail risk diagnostics."""
    points = _valid_points(equity_curve)
    closed_trades = closed_trades or []
    profits = [t["net_pnl"] for t in closed_trades if isinstance(t, dict) and isinstance(t.get("net_pnl"), (int, float))]
    max_wins = cur_wins = 0
    for pnl in profits:
        cur_wins = cur_wins + 1 if pnl > 0 else 0
        max_wins = max(max_wins, cur_wins)

    wins = [p for p in profits if p > 0]
    losses = [p for p in profits if p < 0]
    half_kelly = None
    if len(profits) >= 10 and wins and losses:
        p_win = len(wins) / len(profits)
        avg_win = fsum(wins) / len(wins)
        avg_loss = -fsum(losses) / len(losses)
        if avg_loss > 0:
            b = avg_win / avg_loss
            kelly = p_win - (1.0 - p_win) / b
            half_kelly = round(max(0.0, min(25.0, kelly * 50.0)), 2)

    base = {
        "sortino_ratio": None,
        "var_95_pct": None,
        "cvar_95_pct": None,
        "tail_ratio": None,
        "daily_vol_annualized_pct": None,
        "best_day_pct": None,
        "worst_day_pct": None,
        "positive_days_pct": None,
        "max_consecutive_wins": max_wins,
        "half_kelly_pct": half_kelly,
    }
    if not points or initial_cash <= 0:
        return base
    rets = _daily_returns(initial_cash, points)
    if not rets:
        return base

    base["best_day_pct"] = round(max(rets) * 100.0, 4)
    base["worst_day_pct"] = round(min(rets) * 100.0, 4)
    active = [r for r in rets if r != 0]
    base["positive_days_pct"] = round(sum(1 for r in active if r > 0) / len(active) * 100.0, 2) if active else None

    if len(rets) >= 20:
        mean = fsum(rets) / len(rets)
        var = fsum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        if var > 0 and isfinite(var):
            base["daily_vol_annualized_pct"] = round(sqrt(var) * sqrt(252.0) * 100.0, 2)
        downside_sq = [min(0.0, r) ** 2 for r in rets]
        downside_dev = sqrt(fsum(downside_sq) / len(rets))
        if downside_dev > 0 and isfinite(downside_dev):
            sortino = (mean / downside_dev) * sqrt(252.0)
            if isfinite(sortino):
                base["sortino_ratio"] = round(sortino, 4)

        ordered = sorted(rets)
        p05 = _percentile(ordered, 0.05)
        p95 = _percentile(ordered, 0.95)
        if p05 is not None:
            base["var_95_pct"] = round(p05 * 100.0, 4)
            tail_losses = [r for r in ordered if r <= p05]
            if tail_losses:
                base["cvar_95_pct"] = round((fsum(tail_losses) / len(tail_losses)) * 100.0, 4)
            if p95 is not None and p05 < 0:
                ratio = p95 / abs(p05)
                if isfinite(ratio):
                    base["tail_ratio"] = round(ratio, 4)
    return base


def walk_forward_stability(initial_cash, equity_curve, *, window=20, step=10):
    """Rolling out-of-sample window check inspired by vectorbt Walk-Forward analysis."""
    points = _valid_points(equity_curve)
    if not points or initial_cash <= 0 or len(points) < window:
        return {
            "window_sessions": window,
            "step_sessions": step,
            "window_count": 0,
            "positive_window_pct": None,
            "median_window_return_pct": None,
            "worst_window_return_pct": None,
            "worst_window_drawdown_pct": None,
            "stability_grade": "样本不足",
            "windows": [],
        }

    windows = []
    n = len(points)
    step = max(1, int(step))
    for start_idx in range(0, n - window + 1, step):
        seg = points[start_idx:start_idx + window]
        base_eq = float(initial_cash) if start_idx == 0 else points[start_idx - 1][1]
        if base_eq <= 0:
            continue
        end_eq = seg[-1][1]
        ret_pct = (end_eq / base_eq - 1.0) * 100.0
        peak = base_eq
        max_dd = 0.0
        seg_rets = []
        prev = base_eq
        for _, eq in seg:
            peak = max(peak, eq)
            if peak > 0:
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            if prev > 0:
                seg_rets.append((eq - prev) / prev)
            prev = eq
        sharpe = None
        if len(seg_rets) >= 5:
            m = fsum(seg_rets) / len(seg_rets)
            v = fsum((r - m) ** 2 for r in seg_rets) / (len(seg_rets) - 1)
            if v > 0 and isfinite(v):
                sharpe = round((m / sqrt(v)) * sqrt(252.0), 2)
        windows.append({
            "start": seg[0][0],
            "end": seg[-1][0],
            "return_pct": round(ret_pct, 2),
            "max_drawdown_pct": round(max_dd, 2),
            "sharpe": sharpe,
        })

    if not windows:
        return {
            "window_sessions": window, "step_sessions": step, "window_count": 0,
            "positive_window_pct": None, "median_window_return_pct": None,
            "worst_window_return_pct": None, "worst_window_drawdown_pct": None,
            "stability_grade": "样本不足", "windows": [],
        }
    rets = sorted(w["return_pct"] for w in windows)
    pos_pct = round(sum(1 for w in windows if w["return_pct"] > 0) / len(windows) * 100.0, 1)
    median_ret = round(_percentile(rets, 0.5), 2)
    worst_ret = round(min(rets), 2)
    worst_dd = round(max(w["max_drawdown_pct"] for w in windows), 2)

    if len(windows) < 3:
        grade = "样本偏少"
    elif pos_pct >= 65.0 and worst_dd <= 6.0 and median_ret > 0:
        grade = "A · 稳健"
    elif pos_pct >= 50.0 and worst_dd <= 10.0 and median_ret >= 0:
        grade = "B · 合格"
    else:
        grade = "C · 波动偏大/待优化"

    return {
        "window_sessions": window,
        "step_sessions": step,
        "window_count": len(windows),
        "positive_window_pct": pos_pct,
        "median_window_return_pct": median_ret,
        "worst_window_return_pct": worst_ret,
        "worst_window_drawdown_pct": worst_dd,
        "stability_grade": grade,
        "windows": windows[-24:],
    }


def build_analytics(initial_cash, equity_curve, closed_trades=None):
    """Build complete risk attribution, underwater curve, monthly heatmap & WFO diagnostics."""
    return {
        "risk": risk_attribution(initial_cash, equity_curve, closed_trades),
        "underwater": underwater_series(initial_cash, equity_curve),
        "drawdown_episodes": top_drawdown_episodes(initial_cash, equity_curve, limit=5),
        "monthly_returns": monthly_returns_matrix(initial_cash, equity_curve),
        "walk_forward": walk_forward_stability(initial_cash, equity_curve),
    }
