"""Dual-horizon stock diagnosis (Short-term 3-20D + Medium-term 3-12M),
fundamental 6-metric snapshot, and daily/weekly OHLCV candlestick builders.

Transparent, rule-based research scorecard. Never produces order instructions or
guaranteed return forecasts.
"""
from __future__ import annotations

from datetime import datetime
import json
import math
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo
import pandas as pd
import requests

CST = ZoneInfo('Asia/Shanghai')
_HEADERS = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}


def _finite(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        s = str(value).strip().replace(',', '')
        if not s or s in ('--', 'False', 'None', 'nan', 'NaN'):
            return None
        if s.endswith('%'):
            s = s[:-1]
        x = float(s)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _clamp(val, lo, hi):
    return max(lo, min(hi, val))


def build_ohlcv_series(hist: pd.DataFrame, *, daily_limit: int = 90, weekly_limit: int = 52):
    """Build daily OHLCV + MA5/10/20 and weekly OHLCV + MA5/20 from completed daily history."""
    if hist is None or not isinstance(hist, pd.DataFrame) or hist.empty:
        return [], []
    df = hist.copy()
    df['date'] = pd.to_datetime(df['date'])
    df = df.sort_values('date').reset_index(drop=True)
    for col in ('open', 'high', 'low', 'close', 'volume'):
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df = df.dropna(subset=['open', 'high', 'low', 'close'])
    if df.empty:
        return [], []

    df['ma5'] = df['close'].rolling(5).mean()
    df['ma10'] = df['close'].rolling(10).mean()
    df['ma20'] = df['close'].rolling(20).mean()

    daily = []
    for row in df.tail(daily_limit).itertuples():
        daily.append({
            'date': str(row.date.date()),
            'open': round(float(row.open), 3),
            'high': round(float(row.high), 3),
            'low': round(float(row.low), 3),
            'close': round(float(row.close), 3),
            'volume': round(float(row.volume), 2) if pd.notna(row.volume) else 0.0,
            'ma5': round(float(row.ma5), 3) if pd.notna(row.ma5) else None,
            'ma10': round(float(row.ma10), 3) if pd.notna(row.ma10) else None,
            'ma20': round(float(row.ma20), 3) if pd.notna(row.ma20) else None,
        })

    # Aggregate into true trading weeks (Monday-Sunday buckets, labelled by week's last trading date)
    iso = df['date'].dt.isocalendar()
    df['_wk'] = iso.year.astype(str) + '-W' + iso.week.astype(str).str.zfill(2)
    wk = df.groupby('_wk', sort=False).agg(
        date=('date', 'last'),
        open=('open', 'first'),
        high=('high', 'max'),
        low=('low', 'min'),
        close=('close', 'last'),
        volume=('volume', 'sum'),
    ).reset_index(drop=True)
    wk['ma5'] = wk['close'].rolling(5).mean()
    wk['ma20'] = wk['close'].rolling(20).mean()

    weekly = []
    for row in wk.tail(weekly_limit).itertuples():
        weekly.append({
            'date': str(row.date.date()),
            'open': round(float(row.open), 3),
            'high': round(float(row.high), 3),
            'low': round(float(row.low), 3),
            'close': round(float(row.close), 3),
            'volume': round(float(row.volume), 2) if pd.notna(row.volume) else 0.0,
            'ma5': round(float(row.ma5), 3) if pd.notna(row.ma5) else None,
            'ma20': round(float(row.ma20), 3) if pd.notna(row.ma20) else None,
        })
    return daily, weekly


def _tencent_symbol(code: str) -> str:
    c = str(code).zfill(6)
    return ('sh' if c.startswith(('5', '6', '9')) else 'sz') + c


def fetch_stock_fundamentals(code: str, output: Path | None = None, *, asset_type: str = 'stock',
                             mode: str = 'live', ttl_seconds: int = 7 * 86400):
    """Fetch valuation (PE/PB/Market Cap via Tencent) + financial quality (THS abstract), cached locally.

    Full financial abstracts are cached for 7 days; valuation-only fallback (when THS times out)
    is cached for 6 hours so repeated lookups stay fast without hammering the upstream endpoint.
    """
    code = str(code).zfill(6)
    if mode != 'live' or asset_type != 'stock':
        return {'available': False, 'reason': '仅支持实盘模式下的沪深 A 股基本面体检'}

    cache_path = Path(output) / 'fundamentals_cache' / f'{code}.json' if output is not None else None
    now = datetime.now(CST)
    if cache_path is not None:
        try:
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            ts = datetime.fromisoformat(cached.get('fetched_at', '')).astimezone(CST)
            eff_ttl = ttl_seconds if cached.get('has_financials', True) else min(ttl_seconds, 21600)
            if cached.get('available') and 0 <= (now - ts).total_seconds() < eff_ttl:
                return cached
        except (OSError, ValueError):
            pass

    result = {
        'available': False,
        'code': code,
        'fetched_at': now.isoformat(timespec='seconds'),
        'report_period': None,
        'pe_ttm': None,
        'pb': None,
        'market_cap_yi': None,
        'float_cap_yi': None,
        'roe': None,
        'gross_margin': None,
        'profit_yoy': None,
        'prev_profit_yoy': None,
        'revenue_yoy': None,
        'cashflow_to_profit': None,
        'debt_ratio': None,
        'net_profit_text': None,
        'revenue_text': None,
        'source': '腾讯实时估值 + 同花顺最新财报摘要',
    }

    # 1. Valuation from Tencent qt.gtimg.cn (fast & reliable)
    try:
        sym = _tencent_symbol(code)
        resp = requests.get('https://qt.gtimg.cn/', params={'q': sym}, headers=_HEADERS, timeout=5)
        resp.encoding = 'gbk'
        line = resp.text.strip().splitlines()[0] if resp.text.strip() else ''
        if '=' in line:
            parts = line.split('=', 1)[1].strip().strip(';').strip('"').split('~')
            if len(parts) > 47:
                result['pe_ttm'] = round(_finite(parts[39]), 2) if _finite(parts[39]) is not None else None
                result['float_cap_yi'] = round(_finite(parts[44]), 2) if _finite(parts[44]) is not None else None
                result['market_cap_yi'] = round(_finite(parts[45]), 2) if _finite(parts[45]) is not None else None
                result['pb'] = round(_finite(parts[46]), 2) if _finite(parts[46]) is not None else None
    except Exception:
        pass

    # 2. Financial report metrics from THS abstract via AKShare
    try:
        import akshare as ak
        df = ak.stock_financial_abstract_ths(symbol=code, indicator='按报告期')
        if df is not None and not df.empty:
            df = df.sort_values('报告期')
            latest = df.iloc[-1]
            prev = df.iloc[-2] if len(df) >= 2 else None
            result['report_period'] = str(latest.get('报告期') or '')
            result['roe'] = _finite(latest.get('净资产收益率')) or _finite(latest.get('净资产收益率-摊薄'))
            result['gross_margin'] = _finite(latest.get('销售毛利率'))
            result['profit_yoy'] = _finite(latest.get('净利润同比增长率'))
            result['prev_profit_yoy'] = _finite(prev.get('净利润同比增长率')) if prev is not None else None
            result['revenue_yoy'] = _finite(latest.get('营业总收入同比增长率'))
            result['debt_ratio'] = _finite(latest.get('资产负债率'))
            result['net_profit_text'] = str(latest.get('净利润') or '').strip() or None
            result['revenue_text'] = str(latest.get('营业总收入') or '').strip() or None
            ocf_ps = _finite(latest.get('每股经营现金流'))
            eps = _finite(latest.get('基本每股收益'))
            if ocf_ps is not None and eps is not None and eps > 0:
                result['cashflow_to_profit'] = round(ocf_ps / eps, 2)
    except Exception:
        pass

    has_financials = any(
        result[k] is not None
        for k in ('roe', 'gross_margin', 'profit_yoy', 'revenue_yoy', 'debt_ratio')
    )
    has_any = has_financials or result.get('pe_ttm') is not None
    result['has_financials'] = has_financials
    result['available'] = has_any
    if not has_any:
        result['reason'] = '暂未获取到最新财务摘要数据'
    else:
        if not has_financials:
            result['reason'] = '财务报表接口暂时不可用，已缓存腾讯实时估值参考'
        if cache_path is not None:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_name(cache_path.name + '.' + secrets.token_hex(4) + '.tmp')
                tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                os.replace(tmp, cache_path)
            except OSError:
                pass
    return result


def _grade(score: int):
    if score >= 80:
        return 'A', '多维共振偏强 · 可纳入重点观察'
    if score >= 65:
        return 'B', '结构尚可 · 放入自选等待回踩确认'
    if score >= 50:
        return 'C', '条件一般 · 观望为主，不急于介入'
    return 'D', '偏弱或承压 · 优先回避或严控风险'


def build_stock_diagnosis(daily: list[dict], weekly: list[dict], technical: dict | None,
                          chan: dict | None, fundamentals: dict | None):
    """Build transparent dual-horizon diagnosis (Short-term 3-20D + Medium-term 3-12M)."""
    tech = technical if isinstance(technical, dict) else {}
    ch = chan if isinstance(chan, dict) else {}
    fund = fundamentals if isinstance(fundamentals, dict) else {'available': False}

    # --- Short-term (3-20 trading days, /100) ---
    short_parts = []
    ma_pts = 15.0
    mom_pts = 15.0
    ind_pts = 10.0
    struct_pts = 10.0

    if daily:
        last = daily[-1]
        c = last['close']
        ma5, ma10, ma20 = last.get('ma5'), last.get('ma10'), last.get('ma20')
        # 1. Moving average alignment (/30)
        pts = 0.0
        if ma5 and c > ma5:
            pts += 8.0
        if ma10 and c > ma10:
            pts += 8.0
        if ma20 and c > ma20:
            pts += 8.0
        if ma5 and ma10 and ma20 and ma5 > ma10 > ma20:
            pts += 6.0
        ma_pts = round(pts, 1)
        ma_desc = '多头排列' if (ma5 and ma10 and ma20 and ma5 > ma10 > ma20) else ('站上MA20' if (ma20 and c > ma20) else '均线承压')
        short_parts.append({'label': '日线均线站位', 'score': ma_pts, 'max': 30, 'detail': ma_desc})

        # 2. Momentum & Volume (/30)
        ret5 = (c / daily[-6]['close'] - 1.0) * 100.0 if len(daily) >= 6 and daily[-6]['close'] > 0 else 0.0
        ret20 = (c / daily[-21]['close'] - 1.0) * 100.0 if len(daily) >= 21 and daily[-21]['close'] > 0 else 0.0
        vol5 = sum(b['volume'] for b in daily[-6:-1]) / 5.0 if len(daily) >= 6 else 0.0
        vr = (last['volume'] / vol5) if vol5 > 0 else 1.0
        m_score = _clamp(15.0 + ret20 * 0.6, 2.0, 22.0)
        if ret5 > 18.0:
            m_score -= 4.0  # penalize vertical chase before rewarding short-term surge
        elif ret5 > 0 and vr >= 1.05:
            m_score += 6.0
        elif ret5 < -5.0 and vr >= 1.3:
            m_score -= 6.0
        mom_pts = round(_clamp(m_score, 0.0, 30.0), 1)
        short_parts.append({'label': '20日动量与量价', 'score': mom_pts, 'max': 30,
                            'detail': f'5日 {ret5:+.1f}% · 20日 {ret20:+.1f}% · 量比 {vr:.2f}'})

    # 3. MACD & RSI (/20)
    macd_status = (tech.get('macd') or {}).get('status', '')
    rsi14 = _finite(tech.get('rsi14'))
    if rsi14 is None:
        rsi14 = _finite((tech.get('rsi') or {}).get('rsi14'))
    ind_pts = 10.0
    if '多头' in macd_status or '金叉' in macd_status:
        ind_pts += 6.0
    elif '空头' in macd_status or '死叉' in macd_status:
        ind_pts -= 5.0
    if rsi14 is not None:
        if 45 <= rsi14 <= 70:
            ind_pts += 4.0
        elif rsi14 > 80:
            ind_pts -= 4.0
        elif rsi14 < 30:
            ind_pts -= 2.0
    ind_pts = round(_clamp(ind_pts, 0.0, 20.0), 1)
    short_parts.append({'label': 'MACD与RSI动能', 'score': ind_pts, 'max': 20,
                        'detail': f'{macd_status or "中性"}' + (f' · RSI {rsi14:.1f}' if rsi14 is not None else '')})

    # 4. Chan structure (/20)
    interp = ch.get('interpretation') or {}
    ch_act = interp.get('action', '')
    struct_pts = 16.0 if '买入' in ch_act else 5.0 if ('卖出' in ch_act or '减仓' in ch_act) else 10.0
    short_parts.append({'label': '缠论结构位置', 'score': struct_pts, 'max': 20,
                        'detail': interp.get('phase') or '震荡观察'})

    short_total = int(round(_clamp(ma_pts + mom_pts + ind_pts + struct_pts, 0.0, 100.0)))
    short_grade, short_verdict = _grade(short_total)

    # --- Medium-term (3-12 months, /100: Fundamental /50 + Valuation /20 + Weekly Trend /30) ---
    # Weekly trend (/30)
    wk_pts = 15.0
    wk_detail = '周线样本不足'
    if weekly:
        wlast = weekly[-1]
        wc, w5, w20 = wlast['close'], wlast.get('ma5'), wlast.get('ma20')
        w_score = 0.0
        if w5 and wc > w5:
            w_score += 10.0
        if w20 and wc > w20:
            w_score += 12.0
        if w5 and w20 and w5 >= w20:
            w_score += 8.0
        wk_pts = round(_clamp(w_score, 0.0, 30.0), 1)
        if w5 and w20 and wc > w5 and w5 >= w20:
            wk_detail = '周线多头上升通道'
        elif w20 and wc > w20:
            wk_detail = '站上周MA20，震荡偏强'
        elif w5 and wc > w5:
            wk_detail = '周线弱反抽，仍在周MA20下方'
        else:
            wk_detail = '周线空头承压'

    fund_pts = None
    val_pts = None
    med_parts = []
    has_fin = (
        fund.get('has_financials')
        if 'has_financials' in fund
        else any(_finite(fund.get(k)) is not None for k in ('roe', 'gross_margin', 'profit_yoy', 'revenue_yoy', 'debt_ratio'))
    )
    if fund.get('available') and has_fin:
        f_score = 0.0
        roe = _finite(fund.get('roe'))
        gm = _finite(fund.get('gross_margin'))
        pyoy = _finite(fund.get('profit_yoy'))
        ryoy = _finite(fund.get('revenue_yoy'))
        cf = _finite(fund.get('cashflow_to_profit'))
        debt = _finite(fund.get('debt_ratio'))

        if roe is not None:
            f_score += _clamp(roe / 20.0 * 12.0, 0.0, 12.0)
        if gm is not None:
            f_score += _clamp(gm / 50.0 * 8.0, 0.0, 8.0)
        if pyoy is not None:
            f_score += _clamp((pyoy + 10.0) / 35.0 * 10.0, 0.0, 10.0)
        if ryoy is not None:
            f_score += _clamp((ryoy + 5.0) / 25.0 * 7.0, 0.0, 7.0)
        if cf is not None:
            f_score += _clamp(cf / 1.0 * 7.0, 0.0, 7.0)
        if debt is not None:
            f_score += _clamp((75.0 - debt) / 50.0 * 6.0, 0.0, 6.0)
        fund_pts = round(_clamp(f_score, 0.0, 50.0), 1)

        pe = _finite(fund.get('pe_ttm'))
        pb = _finite(fund.get('pb'))
        v_score = 10.0
        if pe is not None:
            if 0 < pe <= 18:
                v_score = 18.0
            elif 18 < pe <= 30:
                v_score = 14.0
            elif 30 < pe <= 50:
                v_score = 10.0
            elif pe > 50:
                v_score = 5.0
            else:
                v_score = 3.0  # negative earnings
        if pb is not None and pb > 8:
            v_score = max(2.0, v_score - 3.0)
        val_pts = round(_clamp(v_score, 0.0, 20.0), 1)

        med_total = int(round(_clamp(fund_pts + val_pts + wk_pts, 0.0, 100.0)))
        med_grade, med_verdict = _grade(med_total)
        med_parts = [
            {'label': '基本面质量', 'score': fund_pts, 'max': 50,
             'detail': f'报告期 {fund.get("report_period") or "最新"}'},
            {'label': '估值安全垫', 'score': val_pts, 'max': 20,
             'detail': f'PE {pe:g}' if pe is not None else 'PE待核验'},
            {'label': '周线大趋势', 'score': wk_pts, 'max': 30, 'detail': wk_detail},
        ]
    else:
        # ETF / convertible / missing financial report: scale weekly trend transparently
        med_total = int(round(_clamp(wk_pts / 30.0 * 100.0, 0.0, 100.0)))
        med_grade, med_verdict = _grade(med_total)
        med_verdict = f'{wk_detail}（无股票财报，仅按周线趋势评估）'
        med_parts = [{'label': '周线大趋势', 'score': wk_pts, 'max': 30, 'detail': wk_detail}]

    return {
        'short_term': {
            'horizon': '短线 · 3~20交易日',
            'score': short_total,
            'grade': short_grade,
            'verdict': short_verdict,
            'parts': short_parts,
        },
        'medium_term': {
            'horizon': '中线 · 3~12个月',
            'score': med_total,
            'grade': med_grade,
            'verdict': med_verdict,
            'fundamental_score': fund_pts,
            'valuation_score': val_pts,
            'weekly_score': wk_pts,
            'parts': med_parts,
        },
        'fundamentals': fund,
        'disclaimer': '双周期评分基于历史日/周K线与公开财报客观量化，仅作研究排序参考，不构成买卖或重仓建议。',
    }
