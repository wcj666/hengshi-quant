"""Real-time A-share market sentiment temperature (0-100) and 4-index trend moat.

Uses push2-free public sources (Tencent quotes/klines, Legu market activity,
and Eastmoney datacenter limit-up/broken-board/limit-down pools) with atomic
caching and fail-closed degradation. Pure decision-support metrics; never orders.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time
import json
import math
import os
from pathlib import Path
import secrets
import threading
from zoneinfo import ZoneInfo
import requests

CST = ZoneInfo('Asia/Shanghai')
PULSE_FILE = 'market_pulse.json'
INDEX_BARS_CACHE_FILE = 'index_daily_cache.json'
_PULSE_LOCK = threading.Lock()

# Empirical A-share cumulative intraday volume curve (elapsed trading minutes -> share of full-day volume).
_INTRADAY_VOL_CURVE = (
    (0, 0.05), (5, 0.12), (15, 0.22), (30, 0.32),
    (60, 0.45), (120, 0.60), (180, 0.78), (210, 0.88), (240, 1.00),
)


def _intraday_volume_fraction(clock: datetime) -> float | None:
    """Return expected fraction of full-day volume elapsed at `clock`, or None outside live trading."""
    c = clock.astimezone(CST)
    if c.weekday() >= 5:
        return None
    t = c.time()
    if time(9, 30) <= t < time(11, 30):
        elapsed = (t.hour - 9) * 60 + (t.minute - 30) + t.second / 60.0
    elif time(11, 30) <= t < time(13, 0):
        elapsed = 120.0
    elif time(13, 0) <= t < time(15, 0):
        elapsed = 120.0 + (t.hour - 13) * 60 + t.minute + t.second / 60.0
    else:
        return None
    elapsed = _clamp(elapsed, 0.0, 240.0)
    for (m0, f0), (m1, f1) in zip(_INTRADAY_VOL_CURVE, _INTRADAY_VOL_CURVE[1:]):
        if elapsed <= m1:
            ratio = (elapsed - m0) / (m1 - m0) if m1 > m0 else 1.0
            return round(max(0.08, f0 + ratio * (f1 - f0)), 4)
    return 1.0

MAJOR_INDICES = (
    ('sh000001', '000001', '上证指数'),
    ('sz399001', '399001', '深证成指'),
    ('sz399006', '399006', '创业板指'),
    ('sh000300', '000300', '沪深300'),
)

_HEADERS = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}


def verified_pulse_score(pulse, now):
    """Accept only a finite score from this session's recent market snapshot."""
    from quote_health import parse_provider_time

    if not isinstance(pulse, dict) or pulse.get('valid') is not True:
        return None
    stamp = parse_provider_time(pulse.get('updated_at'))
    day = now.astimezone(CST).date()
    if (stamp is None or stamp.astimezone(CST).date() != day
            or not 0 <= (now - stamp).total_seconds() <= 180
            or pulse.get('pool_day') not in (None, day.isoformat())):
        return None
    score = _finite(pulse.get('score'))
    return score if score is not None and 0 <= score <= 100 else None


def _finite(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        x = float(str(value).replace('%', '').replace(',', '').strip())
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _clamp(value, low, high):
    return max(low, min(high, value))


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


def _in_trading_session(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 25 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 10)


def fetch_tencent_index_quotes(timeout=6):
    """Fetch live index prices and Shanghai+Shenzhen turnover via qt.gtimg.cn."""
    syms = ','.join(s for s, _, _ in MAJOR_INDICES)
    resp = requests.get('https://qt.gtimg.cn/', params={'q': syms}, headers=_HEADERS, timeout=timeout)
    resp.encoding = 'gbk'
    out = {}
    for line in resp.text.splitlines():
        if '=' not in line:
            continue
        key, val = line.split('=', 1)
        sym = key.replace('v_', '').strip()
        parts = val.strip().strip(';').strip('"').split('~')
        if len(parts) < 40:
            continue
        px = _finite(parts[3])
        prev = _finite(parts[4])
        pct = _finite(parts[32])
        amt_wan = _finite(parts[37])
        vol = _finite(parts[6])
        if px is None or px <= 0:
            continue
        out[sym] = {
            'symbol': sym,
            'name': parts[1] or sym,
            'price': round(px, 2),
            'prev_close': round(prev, 2) if prev else None,
            'pct': round(pct, 2) if pct is not None else None,
            'amount_yi': round(amt_wan / 10000.0, 2) if amt_wan is not None else None,
            'volume': vol,
            'source_time': parts[30] if len(parts) > 30 else None,
        }
    return out


def fetch_tencent_index_daily(symbol: str, count: int = 70, timeout=5):
    """Fetch recent daily OHLCV bars for an index via Tencent proxy API (with 1 retry)."""
    url = f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={symbol},day,,,{count},qfq'
    last_exc = None
    for _ in range(2):
        try:
            resp = requests.get(url, headers=_HEADERS, timeout=timeout)
            data = resp.json()
            node = (data.get('data') or {}).get(symbol) or {}
            raw = node.get('day') or node.get('qfqday') or []
            bars = []
            for row in raw:
                if not isinstance(row, list) or len(row) < 6:
                    continue
                close = _finite(row[2])
                vol = _finite(row[5])
                if close is None or close <= 0:
                    continue
                bars.append({
                    'date': str(row[0])[:10],
                    'open': _finite(row[1]) or close,
                    'close': close,
                    'high': _finite(row[3]) or close,
                    'low': _finite(row[4]) or close,
                    'volume': vol or 0.0,
                })
            if bars:
                return bars
        except Exception as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    return []


def evaluate_index_moat(
    symbol: str,
    code: str,
    name: str,
    bars: list[dict],
    live_quote: dict | None = None,
    *,
    today_str: str | None = None,
    intraday_vol_scale: float = 1.0,
):
    """Compute MA20 life line, MA60 bull/bear line, 20D momentum, and volume attitude."""
    if not bars or len(bars) < 21:
        return {
            'symbol': symbol, 'code': code, 'name': name, 'valid': False,
            'status': '数据不足', 'status_level': 'neutral',
        }
    closes = [b['close'] for b in bars]
    vols = [b['volume'] for b in bars]
    last_bar = bars[-1]
    live_px = _finite((live_quote or {}).get('price'))
    live_vol = _finite((live_quote or {}).get('volume'))
    appended_today = bool(today_str and last_bar['date'] < today_str and live_px and live_px > 0)
    if appended_today:
        closes = closes + [live_px]
        vols = vols + [live_vol or 0.0]
        asof_day = today_str
    else:
        asof_day = last_bar['date']

    price = live_px or closes[-1]
    if today_str and last_bar['date'] == today_str and live_px and live_px > 0:
        closes = closes[:-1] + [live_px]
    pct = (live_quote or {}).get('pct')
    if pct is None and len(closes) >= 2 and closes[-2] > 0:
        pct = round((price - closes[-2]) / closes[-2] * 100.0, 2)

    ma20 = sum(closes[-20:]) / 20.0
    ma60 = sum(closes[-60:]) / 60.0 if len(closes) >= 60 else None
    ma20_diff = round((price - ma20) / ma20 * 100.0, 2)
    ma60_diff = round((price - ma60) / ma60 * 100.0, 2) if ma60 else None
    mom20 = round((price / closes[-21] - 1.0) * 100.0, 2) if len(closes) >= 21 and closes[-21] > 0 else None

    prev20_vols = [v for v in vols[-21:-1] if v > 0]
    raw_today_vol = (live_vol if (appended_today or (today_str and last_bar['date'] == today_str)) and live_vol and live_vol > 0
                     else (vols[-1] if vols[-1] > 0 else (live_vol or 0.0)))
    is_projected = bool(intraday_vol_scale > 1.01 and (appended_today or (today_str and last_bar['date'] == today_str)))
    effective_vol = raw_today_vol * intraday_vol_scale if is_projected else raw_today_vol
    vol_ratio = round(effective_vol / (sum(prev20_vols) / len(prev20_vols)), 2) if prev20_vols and effective_vol > 0 else None
    if vol_ratio is None:
        vol_label = '—'
    elif vol_ratio >= 1.15:
        vol_label = '放量'
    elif vol_ratio <= 0.85:
        vol_label = '缩量'
    else:
        vol_label = '平量'

    above_20 = price > ma20
    above_60 = (price > ma60) if ma60 is not None else above_20
    bull_aligned = bool(above_20 and (ma60 is None or ma20 >= ma60))

    if bull_aligned:
        status, status_level = '多头排列', 'bull'
    elif above_20 and not above_60:
        status, status_level = '反弹修复', 'recover'
    elif not above_20 and above_60:
        status, status_level = '跌破生命线', 'warn'
    else:
        status, status_level = '双线破位', 'bear'

    return {
        'symbol': symbol,
        'code': code,
        'name': name,
        'valid': True,
        'asof': asof_day,
        'price': round(price, 2),
        'pct': pct,
        'amount_yi': (live_quote or {}).get('amount_yi'),
        'ma20': round(ma20, 2),
        'ma20_diff_pct': ma20_diff,
        'ma60': round(ma60, 2) if ma60 is not None else None,
        'ma60_diff_pct': ma60_diff,
        'momentum_20d_pct': mom20,
        'vol_ratio': vol_ratio,
        'vol_projected': is_projected,
        'vol_label': vol_label,
        'above_ma20': above_20,
        'above_ma60': above_60,
        'is_bull': bull_aligned,
        'status': status,
        'status_level': status_level,
    }


def _leader_pool(frame, streak_column):
    if frame is None or not {'代码', '名称', '最新价', '涨跌幅'}.issubset(frame.columns):
        return None
    rows = []
    for item in frame.to_dict('records'):
        code = str(item['代码']).strip()
        name = str(item['名称'] or '').strip()
        if len(code) != 6 or not code.isascii() or not code.isdigit() or name.lower() in ('', 'nan', 'none'):
            continue
        streak = _finite(item.get(streak_column))
        sector = str(item.get('所属行业') or '').strip()
        rows.append({
            'code': code, 'name': name, 'sector': sector if sector.lower() not in ('nan', 'none', '--', '—') else '',
            'price': _finite(item['最新价']), 'pct': _finite(item['涨跌幅']), 'amount': _finite(item.get('成交额')),
            'streak': int(streak) if streak is not None and streak >= 1 and streak.is_integer() else None,
        })
    return rows


def fetch_breadth_and_pools(day_compact: str):
    """Fetch Legu market activity + EM datacenter ZT/ZB/DT/Prev-ZT pools in parallel."""
    import akshare as ak

    stats = {
        'advancing': None, 'declining': None, 'flat': None, 'total': None,
        'up_pct': None, 'limit_up': None, 'limit_down': None,
        'broken_boards': None, 'broken_rate_pct': None,
        'prev_zt_count': None, 'prev_zt_avg_pct': None,
        'stats_time': None, 'errors': [], 'leader_pools': {},
    }

    def _call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs), None
        except Exception as exc:
            return None, exc

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_legu = pool.submit(_call, ak.stock_market_activity_legu)
        f_zt = pool.submit(_call, ak.stock_zt_pool_em, date=day_compact)
        f_zb = pool.submit(_call, ak.stock_zt_pool_zbgc_em, date=day_compact)
        f_dt = pool.submit(_call, ak.stock_zt_pool_dtgc_em, date=day_compact)
        f_prev = pool.submit(_call, ak.stock_zt_pool_previous_em, date=day_compact)

        legu, err_legu = f_legu.result()
        df_zt, err_zt = f_zt.result()
        df_zb, err_zb = f_zb.result()
        df_dt, err_dt = f_dt.result()
        df_prev, err_prev = f_prev.result()

    if err_legu is not None:
        stats['errors'].append(f'乐咕活跃度：{type(err_legu).__name__}')
    elif legu is not None and not legu.empty:
        try:
            kv = {str(r['item']).strip(): r['value'] for _, r in legu.iterrows()}
            stats_day = str(kv.get('统计日期') or '')[:10].replace('-', '')
            if stats_day != day_compact:
                kv = {}
                stats['errors'].append('乐咕活跃度：交易日不一致')
            adv = _finite(kv.get('上涨'))
            dec = _finite(kv.get('下跌'))
            flat = _finite(kv.get('平盘')) or 0.0
            if adv is not None and dec is not None and (adv + dec) > 0:
                stats['advancing'] = int(adv)
                stats['declining'] = int(dec)
                stats['flat'] = int(flat)
                stats['total'] = int(adv + dec + flat)
                stats['up_pct'] = round(adv / (adv + dec + flat) * 100.0, 1)
            lu = _finite(kv.get('真实涨停')) or _finite(kv.get('涨停'))
            ld = _finite(kv.get('真实跌停')) or _finite(kv.get('跌停'))
            if lu is not None:
                stats['limit_up'] = int(lu)
            if ld is not None:
                stats['limit_down'] = int(ld)
            if kv.get('统计日期'):
                stats['stats_time'] = str(kv['统计日期'])
        except Exception as exc:
            stats['errors'].append(f'乐咕活跃度：{type(exc).__name__}')

    if err_zt is not None:
        stats['errors'].append(f'涨停池：{type(err_zt).__name__}')
    else:
        try:
            sealed = _leader_pool(df_zt, '连板数')
            if sealed is not None:
                stats['limit_up'] = len(sealed)
            stats['leader_pools']['sealed'] = sealed
        except Exception as exc:
            stats['errors'].append(f'涨停池：{type(exc).__name__}')

    if err_zb is not None:
        stats['errors'].append(f'炸板池：{type(err_zb).__name__}')
    else:
        try:
            broken = _leader_pool(df_zb, '')
            if broken is not None:
                stats['broken_boards'] = len(broken)
            stats['leader_pools']['broken'] = broken
        except Exception as exc:
            stats['errors'].append(f'炸板池：{type(exc).__name__}')

    if err_dt is not None:
        stats['errors'].append(f'跌停池：{type(err_dt).__name__}')
    else:
        try:
            if df_dt is not None and '代码' in df_dt.columns:
                stats['limit_down'] = len(df_dt)
        except Exception as exc:
            stats['errors'].append(f'跌停池：{type(exc).__name__}')

    if err_prev is not None:
        stats['errors'].append(f'昨日涨停表现：{type(err_prev).__name__}')
    else:
        try:
            stats['leader_pools']['previous'] = _leader_pool(df_prev, '昨日连板数')
            if df_prev is not None and not df_prev.empty and '涨跌幅' in df_prev.columns:
                vals = [_finite(v) for v in df_prev['涨跌幅'].tolist()]
                vals = [v for v in vals if v is not None]
                if vals:
                    stats['prev_zt_count'] = len(vals)
                    stats['prev_zt_avg_pct'] = round(sum(vals) / len(vals), 2)
        except Exception as exc:
            stats['errors'].append(f'昨日涨停表现：{type(exc).__name__}')

    lu = stats['limit_up']
    zb = stats['broken_boards']
    if lu is not None and zb is not None and (lu + zb) > 0:
        stats['broken_rate_pct'] = round(zb / (lu + zb) * 100.0, 1)
    return stats


def compute_sentiment_score(stats: dict, indices: list[dict], turnover_yi: float | None, *,
                            max_exposure_pct: float = 80.0, projected_turnover_yi: float | None = None):
    """Pure deterministic 5-dimension sentiment temperature (0-100) and reference exposure."""
    # 1. 赚钱效应 (/30): advancing ratio
    up_pct = _finite(stats.get('up_pct'))
    if up_pct is not None:
        profit_score = round(_clamp(up_pct / 80.0 * 30.0, 0.0, 30.0), 1)
    else:
        profit_score = 15.0

    # 2. 涨停博弈 (/20): limit-up vs limit-down & broken-board rate
    lu = stats.get('limit_up')
    ld = stats.get('limit_down')
    br = _finite(stats.get('broken_rate_pct'))
    if lu is not None and ld is not None:
        lu_strength = _clamp(lu / 80.0, 0.0, 1.0) * 10.0
        balance = _clamp(lu / max(1.0, lu + ld), 0.0, 1.0) * 10.0
        penalty = _clamp((br - 25.0) / 50.0, 0.0, 1.0) * 4.0 if br is not None and br > 25.0 else 0.0
        limit_score = round(_clamp(lu_strength + balance - penalty, 0.0, 20.0), 1)
    else:
        limit_score = 10.0

    # 3. 追高意愿 (/20): prev-day limit-up premium & sealing success rate
    prev_avg = _finite(stats.get('prev_zt_avg_pct'))
    seal_rate = (100.0 - br) if br is not None else None
    chase_parts = []
    if prev_avg is not None:
        # -3% -> 0, 0% -> 8, +2% -> 14, +4% -> 20
        chase_parts.append(_clamp((prev_avg + 3.0) / 7.0 * 20.0, 0.0, 20.0))
    if seal_rate is not None:
        # 40% seal -> 4, 70% seal -> 14, 85%+ -> 20
        chase_parts.append(_clamp((seal_rate - 30.0) / 55.0 * 20.0, 0.0, 20.0))
    chase_score = round(sum(chase_parts) / len(chase_parts), 1) if chase_parts else 10.0

    # 4. 指数位置 (/15): 4-index MA20/MA60 trend moat
    valid_idx = [row for row in indices if row.get('valid')]
    if valid_idx:
        idx_pts = 0.0
        for row in valid_idx:
            if row.get('is_bull'):
                idx_pts += 3.75
            elif row.get('above_ma20'):
                idx_pts += 2.5
            elif row.get('above_ma60'):
                idx_pts += 1.25
            else:
                idx_pts += 0.4
        index_score = round(_clamp(idx_pts / len(valid_idx) * 4.0, 0.0, 15.0), 1)
    else:
        index_score = 7.5

    # 5. 量能 (/15): volume ratio + total (or intraday-projected) turnover
    vol_ratios = [row['vol_ratio'] for row in valid_idx if _finite(row.get('vol_ratio')) is not None]
    avg_vr = sum(vol_ratios) / len(vol_ratios) if vol_ratios else None
    effective_turnover = projected_turnover_yi if (projected_turnover_yi and projected_turnover_yi > 0) else turnover_yi
    vol_parts = []
    if avg_vr is not None:
        # 0.6 -> 3, 1.0 -> 10, 1.3+ -> 15
        vol_parts.append(_clamp((avg_vr - 0.4) / 0.9 * 15.0, 0.0, 15.0))
    if effective_turnover is not None and effective_turnover > 0:
        # 8000亿 -> 5, 15000亿 -> 11, 22000亿+ -> 15
        vol_parts.append(_clamp((effective_turnover - 4000.0) / 18000.0 * 15.0, 0.0, 15.0))
    volume_score = round(sum(vol_parts) / len(vol_parts), 1) if vol_parts else 7.5

    total = int(round(_clamp(profit_score + limit_score + chase_score + index_score + volume_score, 0.0, 100.0)))
    bull_count = sum(1 for row in valid_idx if row.get('is_bull'))
    above20_count = sum(1 for row in valid_idx if row.get('above_ma20'))

    # Trend position ceiling from 4-index moat (do not falsely clamp to 30% when index bars failed to load)
    if valid_idx:
        trend_cap = int(round(min(max_exposure_pct, {0: 30, 1: 45, 2: 60, 3: 70, 4: 80}.get(above20_count, 30))))
        if bull_count == 0 and above20_count == 0:
            trend_cap = min(trend_cap, 30)
    else:
        trend_cap = int(round(min(max_exposure_pct, 60)))

    # Overall regime & conservative suggested cap (bounded by user's V2 max_exposure_pct)
    if total >= 75:
        tier, headline = 'hot', '高潮偏热 · 赚钱效应强但防一致转分歧，持强不盲追'
        raw_cap = 75
    elif total >= 60:
        tier, headline = 'warm', '活跃偏强 · 主线清晰，可精选回踩转强标的'
        raw_cap = 65
    elif total >= 45:
        tier, headline = 'neutral', '中性震荡 · 控仓做结构轮动，低吸为主不追高'
        raw_cap = 45
    elif total >= 30:
        tier, headline = 'cold', '低迷 · 赚钱效应差，轻仓或空仓，等右侧信号'
        raw_cap = 30
    else:
        tier, headline = 'freeze', '冰点 · 普跌杀伤力大，严格防守不抄底摊平'
        raw_cap = 20

    suggested_cap = int(round(min(max_exposure_pct, trend_cap, raw_cap)))
    idx_detail = (
        f'多头 {bull_count}/{len(valid_idx)} · 站上MA20 {above20_count}/{len(valid_idx)}'
        if valid_idx else '指数日线待核验'
    )
    turn_detail = ''
    if turnover_yi:
        turn_detail = f' · 两市 {turnover_yi / 10000:.2f}万亿'
        if projected_turnover_yi and projected_turnover_yi > turnover_yi * 1.05:
            turn_detail += f'（预估 {projected_turnover_yi / 10000:.2f}万亿）'
    return {
        'score': total,
        'tier': tier,
        'headline': headline,
        'suggested_position_pct': suggested_cap,
        'trend_position_pct': trend_cap,
        'sentiment_position_pct': total,
        'bull_count': bull_count,
        'total_indices': len(valid_idx) or len(MAJOR_INDICES),
        'breakdown': [
            {'key': 'profit_effect', 'label': '赚钱效应', 'score': profit_score, 'max': 30,
             'detail': f'上涨占比 {up_pct:.1f}%' if up_pct is not None else '待核验'},
            {'key': 'limit_game', 'label': '涨停博弈', 'score': limit_score, 'max': 20,
             'detail': f'涨停 {lu} / 跌停 {ld}' if lu is not None and ld is not None else '待核验'},
            {'key': 'chase_willingness', 'label': '追高意愿', 'score': chase_score, 'max': 20,
             'detail': (f'昨涨停今均 {prev_avg:+.2f}%' if prev_avg is not None else '待核验')
             + (f' · 炸板率 {br:.0f}%' if br is not None else '')},
            {'key': 'index_position', 'label': '指数位置', 'score': index_score, 'max': 15,
             'detail': idx_detail},
            {'key': 'volume_energy', 'label': '量能', 'score': volume_score, 'max': 15,
             'detail': (f'量比 {avg_vr:.2f}' if avg_vr is not None else '待核验') + turn_detail},
        ],
    }


def resolve_tiered_market_gate(pulse: dict | None, *, v1_gate: str | None = None) -> dict:
    """Resolve the 3-tier gradient market gate:
      1. pass     (顺风全开): CSI300 rising MA20 OR (>=2 bull indices + score>=55 + no panic)
      2. cautious (震荡轻仓低吸 ≤35%): >=1 index above MA20 + score>=45 + limit_down<25 + broken_rate<=32%
      3. blocked  (熊市/高风险硬锁 0新增): score<45 OR 0 indices above MA20 OR limit_down>=25 OR broken_rate>32%
      4. unknown  (数据待核验): missing verified pulse & v1_gate
    """
    p = pulse if isinstance(pulse, dict) else {}
    score = _finite(p.get('score'))
    ld = _finite(p.get('limit_down'))
    br = _finite(p.get('broken_rate_pct'))
    indices = [r for r in (p.get('indices') or []) if isinstance(r, dict) and r.get('valid')]
    bull_count = sum(1 for r in indices if r.get('is_bull'))
    above20_count = sum(1 for r in indices if r.get('above_ma20'))
    has_idx = len(indices) >= 2

    # Hard panic / risk red lines checked first
    red_flags = []
    if score is not None and score < 45.0:
        red_flags.append(f'大盘情绪 {score:.0f}分 < 45分')
    if has_idx and above20_count == 0:
        red_flags.append('四大指数全部破 MA20')
    if ld is not None and ld >= 25:
        red_flags.append(f'跌停 {int(ld)} 只 ≥ 25 只')
    if br is not None and br > 32.0:
        red_flags.append(f'炸板率 {br:.1f}% > 32%')

    # Tier 1: pass (顺风全开) — requires verified sentiment score (fail-closed if pulse is stale/missing)
    if v1_gate == 'pass' and score is not None and not red_flags:
        return {
            'tier': 'pass', 'label': '顺风全开', 'tone': 'good',
            'exposure_cap_pct': None, 'risk_multiplier': 1.0,
            'allowed_strategies': ['short', 'mid', 'portfolio', 'leader', 'bottom_fractal', 'uptrend_pullback'],
            'reason': f'沪深300站稳上升 MA20、情绪 {score:.0f}分且无情绪红线，全策略按满额风控开放。',
        }
    if has_idx and bull_count >= 2 and score is not None and score >= 55.0 and not red_flags:
        return {
            'tier': 'pass', 'label': '顺风全开', 'tone': 'good',
            'exposure_cap_pct': None, 'risk_multiplier': 1.0,
            'allowed_strategies': ['short', 'mid', 'portfolio', 'leader', 'bottom_fractal', 'uptrend_pullback'],
            'reason': f'{bull_count}/{len(indices)} 大指数多头排列且情绪 {score:.0f}分，全策略开放。',
        }

    # Tier 3: blocked (熊市/高风险硬锁)
    if red_flags:
        return {
            'tier': 'blocked', 'label': '熊市/高风险硬锁（0新增）', 'tone': 'risk',
            'exposure_cap_pct': 0.0, 'risk_multiplier': 0.0,
            'allowed_strategies': [],
            'reason': '触发风控红线（' + '、'.join(red_flags) + '），暂停一切新开仓，仅执行持仓止损止盈。',
        }

    # Tier 2: cautious (震荡轻仓低吸 ≤35%)
    if has_idx and above20_count >= 1 and score is not None and score >= 45.0 and ld is not None and br is not None:
        return {
            'tier': 'cautious', 'label': '震荡轻仓低吸（≤35%）', 'tone': 'watch',
            'exposure_cap_pct': 35.0, 'risk_multiplier': 0.5,
            'allowed_strategies': ['bottom_fractal', 'uptrend_pullback', 'mid'],
            'reason': (f'{above20_count}/{len(indices)} 大指数站上 MA20、情绪 {score:.0f}分、跌停 {int(ld)} 只、炸板率 {br:.1f}%；'
                       '允许轻仓试错底分型/回调再涨（总仓 ≤35% · 单笔风险 0.5×），禁用打板/追高。'),
        }

    if v1_gate == 'blocked':
        return {
            'tier': 'blocked', 'label': '熊市/高风险硬锁（0新增）', 'tone': 'risk',
            'exposure_cap_pct': 0.0, 'risk_multiplier': 0.0,
            'allowed_strategies': [],
            'reason': '沪深300未站稳上升 MA20 且盘中情绪待核验，暂停新增。',
        }
    return {
        'tier': 'unknown', 'label': '闸门待核验', 'tone': 'muted',
        'exposure_cap_pct': 0.0, 'risk_multiplier': 0.0,
        'allowed_strategies': [],
        'reason': '缺少有效的盘中大盘情绪或指数统计，暂停新增，等待核验。',
    }


def build_market_pulse(output, cfg=None, *, now=None, force=False):
    """Fetch or return cached market pulse (sentiment temperature + 4-index trend moat)."""
    clock = (now or datetime.now(CST)).astimezone(CST)
    cache_path = Path(output) / PULSE_FILE
    ttl = 180 if _in_trading_session(clock) else 900
    if not force:
        cached = _read_json(cache_path, None)
        if isinstance(cached, dict) and cached.get('valid') and cached.get('updated_at'):
            try:
                ts = datetime.fromisoformat(cached['updated_at']).astimezone(CST)
                if 0 <= (clock - ts).total_seconds() < ttl:
                    return {**cached, 'tiered_gate': resolve_tiered_market_gate(cached), 'cached': True}
            except ValueError:
                pass

    with _PULSE_LOCK:
        if not force:
            cached = _read_json(cache_path, None)
            if isinstance(cached, dict) and cached.get('valid') and cached.get('updated_at'):
                try:
                    ts = datetime.fromisoformat(cached['updated_at']).astimezone(CST)
                    if 0 <= (clock - ts).total_seconds() < ttl:
                        return {**cached, 'tiered_gate': resolve_tiered_market_gate(cached), 'cached': True}
                except ValueError:
                    pass

        errors = []
        live_quotes = {}
        try:
            live_quotes = fetch_tencent_index_quotes()
        except Exception as exc:
            errors.append(f'指数实时行情：{type(exc).__name__}')

        today_iso = clock.date().isoformat()
        vol_frac = _intraday_volume_fraction(clock)
        intraday_vol_scale = (1.0 / vol_frac) if (vol_frac and vol_frac < 0.99) else 1.0

        bars_cache_path = Path(output) / INDEX_BARS_CACHE_FILE
        saved_bars_map = _read_json(bars_cache_path, {})
        if not isinstance(saved_bars_map, dict):
            saved_bars_map = {}

        def _fetch_one(item):
            sym, code, name = item
            try:
                return sym, fetch_tencent_index_daily(sym, count=70), None
            except Exception as exc:
                return sym, None, exc

        fetched_bars = {}
        with ThreadPoolExecutor(max_workers=len(MAJOR_INDICES)) as pool:
            for sym, bars, exc in pool.map(_fetch_one, MAJOR_INDICES):
                fetched_bars[sym] = (bars, exc)

        indices = []
        latest_day = None
        bars_cache_dirty = False
        for sym, code, name in MAJOR_INDICES:
            bars, exc = fetched_bars[sym]
            if bars:
                saved_bars_map[sym] = bars[-70:]
                bars_cache_dirty = True
            else:
                if exc is not None:
                    errors.append(f'{name}日线：{type(exc).__name__}')
                fallback = saved_bars_map.get(sym)
                bars = fallback if isinstance(fallback, list) and len(fallback) >= 21 else None
            if bars:
                if latest_day is None or bars[-1]['date'] > latest_day:
                    latest_day = bars[-1]['date']
                indices.append(evaluate_index_moat(
                    sym, code, name, bars, live_quotes.get(sym),
                    today_str=today_iso if vol_frac is not None else None,
                    intraday_vol_scale=intraday_vol_scale,
                ))
            else:
                indices.append({'symbol': sym, 'code': code, 'name': name, 'valid': False, 'status': '暂不可用', 'status_level': 'neutral'})
        if bars_cache_dirty:
            try:
                _atomic_write_json(bars_cache_path, saved_bars_map)
            except OSError:
                pass

        day_str = latest_day or today_iso
        pool_day = today_iso if _in_trading_session(clock) else day_str
        day_compact = pool_day.replace('-', '')
        stats = fetch_breadth_and_pools(day_compact)
        errors.extend(stats.get('errors') or [])

        sh_amt = (live_quotes.get('sh000001') or {}).get('amount_yi')
        sz_amt = (live_quotes.get('sz399001') or {}).get('amount_yi')
        turnover_yi = round(sh_amt + sz_amt, 2) if (sh_amt is not None and sz_amt is not None) else None
        projected_turnover_yi = (
            round(turnover_yi * intraday_vol_scale, 2)
            if (turnover_yi is not None and intraday_vol_scale > 1.01) else None
        )

        max_exp = 80.0
        if isinstance(cfg, dict):
            v1_exp = _finite((cfg.get('strategy_v1') or {}).get('max_exposure_pct'))
            if v1_exp is not None and 1 <= v1_exp <= 100:
                max_exp = v1_exp

        score_info = compute_sentiment_score(
            stats, indices, turnover_yi, max_exposure_pct=max_exp,
            projected_turnover_yi=projected_turnover_yi,
        )
        valid = any(row.get('valid') for row in indices) or stats.get('up_pct') is not None
        finished_clock = now.astimezone(CST) if now is not None else datetime.now(CST)
        payload = {
            'valid': valid,
            'asof': day_str,
            'updated_at': finished_clock.isoformat(timespec='seconds'),
            'cached': False,
            'source': '腾讯指数日K/盘口 + 乐咕活跃度 + 涨跌停/炸板统计',
            'turnover_yi': turnover_yi,
            'turnover_wan_yi': round(turnover_yi / 10000.0, 2) if turnover_yi is not None else None,
            'projected_turnover_wan_yi': round(projected_turnover_yi / 10000.0, 2) if projected_turnover_yi is not None else None,
            'advancing': stats.get('advancing'),
            'declining': stats.get('declining'),
            'flat': stats.get('flat'),
            'up_pct': stats.get('up_pct'),
            'limit_up': stats.get('limit_up'),
            'limit_down': stats.get('limit_down'),
            'broken_boards': stats.get('broken_boards'),
            'broken_rate_pct': stats.get('broken_rate_pct'),
            'prev_zt_count': stats.get('prev_zt_count'),
            'prev_zt_avg_pct': stats.get('prev_zt_avg_pct'),
            'stats_time': stats.get('stats_time'),
            'pool_day': pool_day,
            'leader_pools': stats.get('leader_pools', {}),
            'indices': indices,
            'errors': errors,
            'note': '情绪温度与建议仓位上限均为公开统计的透明规则参考，不替代账户风控预算或自动下单。',
            **score_info,
        }
        payload['tiered_gate'] = resolve_tiered_market_gate(payload)
        if valid:
            _atomic_write_json(cache_path, payload)
        return payload
