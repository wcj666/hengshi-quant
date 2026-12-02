"""Full-market breadth (StockBee-style) and sector Relative Strength (RS) ranking.

Pure calculation & local atomic persistence; no network calls or order execution.
Feeds real breadth_pct into portfolio_risk_overlay.market_regime() so V2 can
detect narrow index-only rebounds (weight-driven fake rallies) and scale down.
"""
from __future__ import annotations

from datetime import datetime
import json
import math
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

CST = ZoneInfo('Asia/Shanghai')
BREADTH_FILE = 'market_breadth.json'
SECTOR_RS_HISTORY_FILE = 'sector_rs_history.json'


def _finite(value):
    if isinstance(value, bool):
        return None
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _limit_threshold(code):
    c = str(code).zfill(6)
    if c.startswith(('30', '68')):
        return 19.8
    if c.startswith(('4', '8', '9')):
        return 29.5
    return 9.8


def compute_market_breadth(universe_df, *, asof=None, mode='live',
                           benchmark_pct=None, verified_df=None, source=''):
    """Compute A-share market breadth from full-universe snapshot & verified daily bars.

    Excludes ST / delisting warnings and suspended/zero-turnover rows.
    """
    base = {
        'valid': False,
        'mode': mode,
        'asof': asof,
        'source': source,
        'updated_at': datetime.now(CST).isoformat(timespec='seconds'),
        'total_count': 0,
        'advancing_count': 0,
        'declining_count': 0,
        'flat_count': 0,
        'advancing_pct': None,
        'limit_up_count': 0,
        'limit_down_count': 0,
        'limit_up_down_ratio': None,
        'strong_up_count': 0,
        'strong_down_count': 0,
        'stockbee_ratio': None,
        'above_ma20_count': None,
        'above_ma20_total': None,
        'above_ma20_pct': None,
        'benchmark_pct': round(_finite(benchmark_pct), 2) if _finite(benchmark_pct) is not None else None,
        'breadth_pct': None,
        'breadth_tier': 'unknown',
        'label': '市场宽度数据不足',
    }
    if universe_df is None or not isinstance(universe_df, pd.DataFrame) or universe_df.empty:
        return base

    df = universe_df.copy()
    if 'name' in df:
        names = df['name'].astype(str).str.upper()
        df = df[~names.str.contains('ST|退', regex=True)]
    if 'price' in df:
        df['price'] = pd.to_numeric(df['price'], errors='coerce')
        df = df[df['price'] > 0]
    if 'amount' in df:
        df['amount'] = pd.to_numeric(df['amount'], errors='coerce')
        df = df[df['amount'] > 0]
    if 'pct' not in df:
        return base
    df['pct'] = pd.to_numeric(df['pct'], errors='coerce')
    df = df[df['pct'].notna() & np.isfinite(df['pct'])]
    total = int(len(df))
    if total < 20:
        return base

    pcts = df['pct']
    adv = int((pcts > 0).sum())
    dec = int((pcts < 0).sum())
    flat = total - adv - dec
    adv_pct = round(adv / total * 100.0, 2)

    strong_up = int((pcts >= 3.0).sum())
    strong_down = int((pcts <= -3.0).sum())
    stockbee = round(strong_up / max(1, strong_down), 2) if (strong_up or strong_down) else None

    if 'code' in df:
        thresholds = df['code'].map(_limit_threshold)
    else:
        thresholds = pd.Series(9.8, index=df.index)
    limit_up = int((pcts >= thresholds).sum())
    limit_down = int((pcts <= -thresholds).sum())
    lu_ratio = round(limit_up / max(1, limit_down), 2) if (limit_up or limit_down) else None

    above_ma20_cnt = above_ma20_tot = above_ma20_pct = None
    if isinstance(verified_df, pd.DataFrame) and not verified_df.empty:
        if {'收盘', 'MA20'}.issubset(verified_df.columns):
            closes = pd.to_numeric(verified_df['收盘'], errors='coerce')
            ma20s = pd.to_numeric(verified_df['MA20'], errors='coerce')
            ok = closes.notna() & ma20s.notna() & (ma20s > 0)
            tot_v = int(ok.sum())
            if tot_v >= 10:
                cnt_v = int((closes[ok] > ma20s[ok]).sum())
                above_ma20_cnt = cnt_v
                above_ma20_tot = tot_v
                above_ma20_pct = round(cnt_v / tot_v * 100.0, 2)

    if above_ma20_pct is not None and (above_ma20_tot or 0) >= 20:
        breadth_pct = round(0.6 * adv_pct + 0.4 * above_ma20_pct, 2)
    else:
        breadth_pct = adv_pct

    if breadth_pct >= 60.0:
        tier, label = 'strong', f'广度强劲（综合宽度 {breadth_pct:.1f}%，上涨 {adv}/{total}，市场普涨健康）'
    elif breadth_pct >= 45.0:
        tier, label = 'healthy', f'广度中性健康（综合宽度 {breadth_pct:.1f}%，上涨 {adv}/{total}）'
    elif breadth_pct >= 30.0:
        tier, label = 'weak', f'广度偏弱（综合宽度 {breadth_pct:.1f}% < 45%，权重分化易现假反弹，V2 自动收紧仓位）'
    else:
        tier, label = 'panic', f'广度冰点/普跌（综合宽度 {breadth_pct:.1f}%，仅 {adv}/{total} 上涨，严格防守）'

    base.update(
        valid=True,
        total_count=total,
        advancing_count=adv,
        declining_count=dec,
        flat_count=flat,
        advancing_pct=adv_pct,
        limit_up_count=limit_up,
        limit_down_count=limit_down,
        limit_up_down_ratio=lu_ratio,
        strong_up_count=strong_up,
        strong_down_count=strong_down,
        stockbee_ratio=stockbee,
        above_ma20_count=above_ma20_cnt,
        above_ma20_total=above_ma20_tot,
        above_ma20_pct=above_ma20_pct,
        breadth_pct=breadth_pct,
        breadth_tier=tier,
        label=label,
    )
    return base


def _atomic_write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def save_breadth(output, payload):
    path = Path(output) / BREADTH_FILE
    _atomic_write_json(path, payload)
    return path


def load_breadth(output):
    data = _read_json(Path(output) / BREADTH_FILE, None)
    return data if isinstance(data, dict) else None


def breadth_for_regime(output, benchmark_asof):
    """Return verified live breadth_pct only when its date matches benchmark_asof."""
    data = load_breadth(output)
    if not data or not data.get('valid') or data.get('mode') != 'live':
        return None, data
    if benchmark_asof and data.get('asof') != str(benchmark_asof):
        return None, {**data, 'stale_for_benchmark': True}
    val = _finite(data.get('breadth_pct'))
    return val, {**data, 'stale_for_benchmark': False}


def enrich_sector_rs(sectors_df, *, benchmark_pct=None, output=None, asof=None, mode='live'):
    """Add Relative Strength vs CSI300 (daily RS & rolling 5D cumulative RS) to sector rankings."""
    if sectors_df is None or not isinstance(sectors_df, pd.DataFrame) or sectors_df.empty:
        return sectors_df
    out = sectors_df.copy()
    bench = _finite(benchmark_pct)
    pct_series = pd.to_numeric(out.get('pct'), errors='coerce')
    if bench is not None:
        out['相对沪深300(RS%)'] = (pct_series - bench).round(2)
    else:
        out['相对沪深300(RS%)'] = np.nan

    history = []
    hist_path = Path(output) / SECTOR_RS_HISTORY_FILE if output is not None else None
    if hist_path is not None:
        loaded = _read_json(hist_path, [])
        if isinstance(loaded, list):
            history = [row for row in loaded if isinstance(row, dict) and isinstance(row.get('asof'), str)]

    if mode == 'live' and asof and bench is not None and 'name' in out:
        today_rs = {}
        for _, row in out.iterrows():
            rs_val = _finite(row.get('相对沪深300(RS%)'))
            if rs_val is not None:
                today_rs[str(row['name'])] = rs_val
        if today_rs:
            history = [row for row in history if row.get('asof') != str(asof)]
            history.append({'asof': str(asof), 'benchmark_pct': round(bench, 2), 'rs': today_rs})
            history = sorted(history, key=lambda r: r['asof'])[-20:]
            if hist_path is not None:
                _atomic_write_json(hist_path, history)

    recent5 = history[-5:]
    rs5_map = {}
    if recent5 and 'name' in out:
        for name in out['name'].astype(str):
            vals = [_finite((day.get('rs') or {}).get(name)) for day in recent5]
            vals = [v for v in vals if v is not None]
            if vals:
                rs5_map[name] = round(sum(vals), 2)
    out['近5日RS%'] = out['name'].astype(str).map(rs5_map) if 'name' in out else np.nan

    # Composite RS ranking score blending daily RS, breadth inside sector, and 5D persistence.
    daily_rs = pd.to_numeric(out['相对沪深300(RS%)'], errors='coerce')
    rs5 = pd.to_numeric(out['近5日RS%'], errors='coerce')
    up_pct = pd.to_numeric(out.get('上涨占比%'), errors='coerce').fillna(50.0)
    if daily_rs.notna().any():
        out['板块RS排名分'] = (
            daily_rs.fillna(0).clip(-10, 10) * 6.0
            + rs5.fillna(daily_rs.fillna(0)).clip(-20, 20) * 1.5
            + (up_pct - 50.0) * 0.45
        ).round(2)
        out = out.sort_values('板块RS排名分', ascending=False)
    return out
