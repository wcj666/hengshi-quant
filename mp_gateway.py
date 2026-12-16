"""衡势小程序只读网关。

小程序不直接访问本地面板 (127.0.0.1:8765)。本网关单独监听 8766 端口，
提供公开网页及只读行情接口，以及需要访问令牌的小程序接口。
内网穿透只指向本网关，本地面板的写接口不会暴露出去。

只依赖 Python 标准库，可以直接用系统 python3 运行：

    python3 mp_gateway.py --add-token 我的手机      # 生成访问令牌（只显示一次）
    python3 mp_gateway.py                           # 启动，默认 127.0.0.1:8766
    python3 mp_gateway.py --host 0.0.0.0            # 让同一 Wi-Fi 下的手机直连
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import json
import math
import re
import secrets
import ssl
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
TOKEN_FILE = ROOT / 'mp_gateway.local.json'
THS_KEY_FILE = Path.home() / '.config' / 'hengshi' / 'tonghuashun.key'
THS_SNAPSHOT_URL = 'https://fuyao.aicubes.cn/api/a-share/prices/snapshot'
THS_BOARDS_URL = 'https://fuyao.aicubes.cn/api/a-share-index/constituents/ths-index-list-by-stock'
THS_NOISE_CONCEPTS = frozenset((
    '融资融券', '转融券标的', '沪股通', '深股通', '富时罗素概念', '富时罗素概念股',
    '标普道琼斯A股', 'MSCI概念', '证金持股', '同花顺漂亮100', '同花顺中特估100',
    '中证500成份股', '沪深300样本股', '央视财经50', '机构重仓', '央企国企改革',
))
DEFAULT_UPSTREAM = 'http://127.0.0.1:8765'
CST = ZoneInfo('Asia/Shanghai')
VERSION = '0.2.0'
CODE_RE = re.compile(r'^\d{6}$')
MONTH_RE = re.compile(r'^\d{4}-\d{2}$')
RATE_LIMIT_PER_MIN = 240
WEB_ASSETS = {
    '/kanpan': ('kanpan.html', 'text/html; charset=utf-8'),
    '/kanpan/': ('kanpan.html', 'text/html; charset=utf-8'),
    '/kanpan/style.css': ('kanpan.css', 'text/css; charset=utf-8'),
    '/kanpan/app.js': ('kanpan.js', 'text/javascript; charset=utf-8'),
    '/jinjie': ('jinjie/index.html', 'text/html; charset=utf-8'),
    '/jinjie/': ('jinjie/index.html', 'text/html; charset=utf-8'),
    '/jinjie/style.css': ('jinjie/style.css', 'text/css; charset=utf-8'),
    '/jinjie/app.js': ('jinjie/app.js', 'text/javascript; charset=utf-8'),
    '/jinjie/plans.js': ('jinjie/plans.js', 'text/javascript; charset=utf-8'),
}
WEB_ASSET_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
WEB_STRATEGY_METRICS = {
    'short': {'近期有效报价', '符合盘口条件'},
    'mid': {'趋势研究样本', '通过盘中复筛'},
    'portfolio': {'冲板候选', '涨停 / 跌停', '炸板率', '大盘情绪', '已核验行业', '沪深300市场条件'},
    'leader': {'涨停 / 跌停', '炸板率', '最高连板', '大盘情绪'},
    'bottom_fractal': {'日线扫描样本', '底分型候选', '大盘情绪'},
    'uptrend_pullback': {'日线扫描样本', '回调再涨候选', '大盘情绪'},
}

def _ssl_context():
    # macOS 官方 Python 安装包有时未配置默认 CA 证书，优先复用 certifi 或系统 CA。
    cafile = None
    try:
        import certifi
        cafile = certifi.where()
    except ImportError:
        paths = ssl.get_default_verify_paths()
        if not (paths.cafile and Path(paths.cafile).is_file()):
            for candidate in ('/etc/ssl/cert.pem', '/etc/ssl/certs/ca-certificates.crt',
                              '/opt/homebrew/etc/openssl@3/cert.pem'):
                if Path(candidate).is_file():
                    cafile = candidate
                    break
    return ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()


# 本地请求与同花顺直连不走系统代理，避免代理软件拦截 127.0.0.1 或 CONNECT 失败。
_SSL_CTX = _ssl_context()
_LOCAL_OPENER = build_opener(ProxyHandler({}))
_WEB_OPENER = build_opener(HTTPSHandler(context=_SSL_CTX))
_THS_OPENER = build_opener(ProxyHandler({}), HTTPSHandler(context=_SSL_CTX))


def ths_code(code):
    """把 6 位 A 股代码转成同花顺格式（如 002690.SZ）；ETF/指数返回 None。"""
    c = str(code or '').strip()
    if re.fullmatch(r'(?:60[0135]|68[89])\d{3}', c):
        return c + '.SH'
    if re.fullmatch(r'(?:00[0-3]|30[01])\d{3}', c):
        return c + '.SZ'
    if re.fullmatch(r'(?:43|83|87|88|92)\d{4}', c):
        return c + '.BJ'
    return None


def load_ths_key(path: Path = THS_KEY_FILE):
    try:
        key = path.read_text(encoding='ascii').strip()
    except OSError:
        return None
    return key if re.fullmatch(r'[!-~]{8,1024}', key) else None


def parse_ths_snapshots(payload):
    if not isinstance(payload, dict) or str(payload.get('code')) != '0':
        return {}
    rows = (payload.get('data') or {}).get('item')
    if not isinstance(rows, list):
        return {}
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get('ticker') or row.get('thscode') or '')[:6]
        price = num(row.get('last_price'), 3)
        if not CODE_RE.fullmatch(code) or price is None or price <= 0:
            continue
        prev = num(row.get('prev_price'), 3)
        pct = num(row.get('price_change_ratio_pct'), 2)
        if pct is None:
            pct = pct_change(price, prev)
        turnover = num(row.get('turnover'))
        out[code] = {
            'price': price,
            'prev_close': prev,
            'open': num(row.get('open_price'), 3),
            'high': num(row.get('high_price'), 3),
            'low': num(row.get('low_price'), 3),
            'pct': pct,
            'volume': num(row.get('volume'), 0),
            'turnover_yi': round(turnover / 1e8, 2) if turnover is not None else None,
            'source': '同花顺实时',
        }
    return out


def parse_ths_boards(payload):
    if not isinstance(payload, dict) or str(payload.get('code')) != '0':
        return {}
    rows = (payload.get('data') or {}).get('item')
    if not isinstance(rows, list):
        return {}
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get('thscode') or '')[:6]
        if not CODE_RE.fullmatch(code):
            continue
        industry, region, concepts, seen = None, None, [], set()
        for item in row.get('index_list') or ():
            if not isinstance(item, dict):
                continue
            name = str(item.get('name') or '').strip()
            kind = str(item.get('type') or '').strip()
            if not name:
                continue
            if kind == 'industry' and industry is None:
                industry = name
            elif kind == 'region' and region is None:
                region = name
            elif kind == 'cn_concept' and name not in THS_NOISE_CONCEPTS and name not in seen:
                seen.add(name)
                concepts.append(name)
        out[code] = {'industry': industry, 'region': region, 'concepts': concepts[:6]}
    return out


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------

def num(value, digits=None):
    """把字符串或数字转成有限浮点数；无效值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return round(n, digits) if digits is not None else n


def pct_change(price, base, digits=2):
    p, b = num(price), num(base)
    if p is None or b is None or b <= 0:
        return None
    return round((p / b - 1) * 100, digits)


def pick(src, keys):
    src = src if isinstance(src, dict) else {}
    return {k: src.get(k) for k in keys}


def text_list(items, limit=12):
    """把字符串或 {name, detail} 列表统一成字符串列表。"""
    out = []
    for item in (items or [])[:limit]:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            name = item.get('name') or item.get('label') or ''
            detail = item.get('detail') or item.get('reason') or ''
            out.append(f'{name}：{detail}' if name and detail else (name or detail))
    return [x for x in out if x]


def now_iso():
    return datetime.now(CST).isoformat(timespec='seconds')


def in_trading_session(clock=None):
    clock = (clock or datetime.now(CST)).astimezone(CST)
    if clock.weekday() >= 5:
        return False
    hm = clock.hour * 60 + clock.minute
    return 9 * 60 + 15 <= hm <= 11 * 60 + 31 or 12 * 60 + 59 <= hm <= 15 * 60 + 1


# --------------------------------------------------------------------------
# 数据裁剪（纯函数，便于测试）
# --------------------------------------------------------------------------

def _flow_rows(rows, limit=10):
    out = []
    for r in (rows or [])[:limit]:
        out.append({
            'name': r.get('name'),
            'change_pct': num(r.get('change_pct'), 2),
            'net_yi': num(r.get('net_yi'), 2),
            'delta_net_yi': num(r.get('delta_net_yi'), 2),
            'leader_name': r.get('leader_name'),
            'leader_pct': num(r.get('leader_pct'), 2),
            'divergence': r.get('divergence') or '',
            'divergence_label': r.get('divergence_label') or '',
        })
    return out


def _event_row(ev):
    return {
        'id': ev.get('id'),
        'title': ev.get('title'),
        'date': ev.get('date'),
        'time': ev.get('time'),
        'weekday': ev.get('weekday'),
        'countdown': ev.get('countdown'),
        'passed': bool(ev.get('passed')),
        'risk': ev.get('risk'),
        'risk_label': ev.get('risk_label'),
        'category': ev.get('category'),
        'impact': ev.get('impact'),
        'prev_value': ev.get('prev_value') or ev.get('previous'),
        'forecast': ev.get('forecast') or ev.get('expected'),
        'post_market': ev.get('post_market') if isinstance(ev.get('post_market'), dict) else None,
        'post_market_status': ev.get('post_market_status'),
    }


def shape_events(cal):
    cal = cal if isinstance(cal, dict) else {}
    events = [_event_row(e) for e in cal.get('events') or [] if isinstance(e, dict)]
    return {
        'month': cal.get('month'),
        'prev_month': cal.get('prev_month'),
        'next_month': cal.get('next_month'),
        'total_count': cal.get('total_count', len(events)),
        'high_risk_count': cal.get('high_risk_count'),
        'upcoming_count': cal.get('upcoming_count'),
        'passed_count': cal.get('passed_count'),
        'events': events,
        'note': cal.get('note'),
        'asof': cal.get('asof'),
    }


def _rs_rank_rows(rows, limit=10):
    out = []
    for r in (rows or [])[:limit]:
        if not isinstance(r, dict):
            continue
        name = r.get('name') or r.get('行业')
        if not name:
            continue
        out.append({
            'name': str(name).strip(),
            'pct': num(r.get('pct'), 2),
            'rs5': num(r.get('近5日RS%') if r.get('近5日RS%') is not None else r.get('rs5'), 2),
            'rs1': num(r.get('相对沪深300(RS%)'), 2),
            'up_pct': num(r.get('上涨占比%'), 1),
            'score': num(r.get('板块RS排名分') if r.get('板块RS排名分') is not None else r.get('板块强度分'), 1),
            'leader_name': r.get('leader'),
            'leader_pct': num(r.get('leader_pct'), 2),
        })
    return out


def shape_market(pulse, breadth=None, flow=None, calendar=None, sectors_rs=None, vix=None):
    pulse = pulse if isinstance(pulse, dict) else {}
    breadth = breadth if isinstance(breadth, dict) else {}
    flow = flow if isinstance(flow, dict) else {}
    calendar = calendar if isinstance(calendar, dict) else {}
    vix = vix if isinstance(vix, dict) else {}
    vix_reg = vix.get('regime') if isinstance(vix.get('regime'), dict) else {}
    indices = []
    for idx in pulse.get('indices') or []:
        if not isinstance(idx, dict):
            continue
        indices.append({
            **pick(idx, ('code', 'name', 'status', 'status_level', 'vol_label', 'is_bull',
                         'above_ma20', 'above_ma60')),
            'price': num(idx.get('price'), 2),
            'pct': num(idx.get('pct'), 2),
            'ma20': num(idx.get('ma20'), 2),
            'ma20_diff_pct': num(idx.get('ma20_diff_pct'), 2),
            'ma60': num(idx.get('ma60'), 2),
            'ma60_diff_pct': num(idx.get('ma60_diff_pct'), 2),
            'momentum_20d_pct': num(idx.get('momentum_20d_pct'), 2),
            'vol_ratio': num(idx.get('vol_ratio'), 2),
            'amount_yi': num(idx.get('amount_yi'), 0),
        })
    breakdown = [{**pick(b, ('key', 'label', 'detail')), 'score': num(b.get('score'), 1),
                  'max': num(b.get('max'))} for b in pulse.get('breakdown') or [] if isinstance(b, dict)]
    events = [_event_row(e) for e in calendar.get('events') or [] if isinstance(e, dict)]
    upcoming = [e for e in events if not e['passed']]
    return {
        'valid': bool(pulse.get('valid')),
        'asof': pulse.get('asof'),
        'updated_at': pulse.get('updated_at'),
        'stats_time': pulse.get('stats_time'),
        'sentiment': {
            'score': num(pulse.get('score'), 0),
            'tier': pulse.get('tier'),
            'headline': pulse.get('headline'),
            'suggested_position_pct': num(pulse.get('suggested_position_pct'), 0),
            'trend_position_pct': num(pulse.get('trend_position_pct'), 0),
            'sentiment_position_pct': num(pulse.get('sentiment_position_pct'), 0),
            'breakdown': breakdown,
        },
        'stats': {
            'turnover_wan_yi': num(pulse.get('turnover_wan_yi'), 2),
            'projected_turnover_wan_yi': num(pulse.get('projected_turnover_wan_yi'), 2),
            'advancing': pulse.get('advancing'),
            'declining': pulse.get('declining'),
            'flat': pulse.get('flat'),
            'up_pct': num(pulse.get('up_pct'), 1),
            'limit_up': pulse.get('limit_up'),
            'limit_down': pulse.get('limit_down'),
            'broken_boards': pulse.get('broken_boards'),
            'broken_rate_pct': num(pulse.get('broken_rate_pct'), 1),
            'prev_zt_avg_pct': num(pulse.get('prev_zt_avg_pct'), 2),
        },
        'indices': indices,
        'bull_count': pulse.get('bull_count'),
        'total_indices': pulse.get('total_indices', len(indices)),
        'breadth': {
            'valid': bool(breadth.get('valid')),
            'label': breadth.get('label'),
            'tier': breadth.get('breadth_tier'),
            'breadth_pct': num(breadth.get('breadth_pct'), 1),
            'strong_up_count': breadth.get('strong_up_count'),
            'strong_down_count': breadth.get('strong_down_count'),
        },
        'sectors': {
            'valid': flow.get('status') == 'ready',
            'asof': flow.get('asof'),
            'ths_api_connected': bool(flow.get('ths_api_connected')),
            'industries_inflow': _flow_rows(flow.get('industries_inflow')),
            'industries_outflow': _flow_rows(flow.get('industries_outflow')),
            'concepts_inflow': _flow_rows(flow.get('concepts_inflow')),
            'concepts_outflow': _flow_rows(flow.get('concepts_outflow')),
            'divergence': _flow_rows((flow.get('industries_divergence') or []) + (flow.get('concepts_divergence') or []), 10),
            'rs_rank': _rs_rank_rows(sectors_rs, 10),
            'source': flow.get('source'),
        },
        'events': {
            'month': calendar.get('month'),
            'total_count': calendar.get('total_count'),
            'high_risk_count': calendar.get('high_risk_count'),
            'upcoming_count': calendar.get('upcoming_count'),
            'next': upcoming[0] if upcoming else None,
            'near_high_risk': [_event_row(e) for e in calendar.get('near_high_risk') or []
                               if isinstance(e, dict)][:3],
        },
        'vix': {
            'valid': bool(vix.get('usable')),
            'price': num(vix.get('price'), 2),
            'prev_close': num(vix.get('prev_close'), 2),
            'change': num(vix.get('change'), 2),
            'pct': num(vix.get('pct'), 2),
            'day_high': num(vix.get('day_high'), 2),
            'day_low': num(vix.get('day_low'), 2),
            'high_30d': num(vix.get('high_30d'), 2),
            'low_30d': num(vix.get('low_30d'), 2),
            'days_over_28': vix.get('days_over_28'),
            'days_over_30': vix.get('days_over_30'),
            'days_over_35': vix.get('days_over_35'),
            'regime_label': vix_reg.get('label'),
            'regime_level': vix_reg.get('level'),
            'regime_hint': vix_reg.get('hint'),
            'source': vix.get('source'),
            'source_time': vix.get('source_time'),
            'fetched_at': vix.get('fetched_at'),
        },
        'market_gate': (pick(pulse.get('tiered_gate') or {}, ('tier', 'label', 'tone', 'exposure_cap_pct',
                                                              'risk_multiplier', 'reason', 'allowed_strategies'))
                        if isinstance(pulse.get('tiered_gate'), dict) else None),
        'errors': text_list(pulse.get('errors'), 5),
        'note': pulse.get('note'),
    }


def _pick_row(r):
    return {
        'rank': r.get('rank'),
        'code': r.get('code'),
        'name': r.get('name'),
        'close': num(r.get('close'), 3),
        'pct': num(r.get('pct'), 2),
        'score': num(r.get('total_score'), 1),
        'volume_ratio': num(r.get('volume_ratio'), 2),
        'amount20_yi': num((num(r.get('amount20')) or 0) / 1e8, 2) if num(r.get('amount20')) else None,
        'kind': r.get('kind'),
        'kind_label': r.get('kind_label'),
        'can_buy_now': bool(r.get('can_buy_now')),
        'reasons': text_list(r.get('reasons'), 6),
    }


def _v1_row(r):
    code = r.get('code') or r.get('股票代码')
    reasons = r.get('reasons')
    if not reasons and r.get('entry_reason'):
        reasons = [r.get('entry_reason')]
    return {
        'code': code,
        'name': r.get('name') or r.get('股票名称'),
        'close': num(r.get('close') if r.get('close') is not None else r.get('收盘'), 3),
        'pct': num(r.get('pct') if r.get('pct') is not None else r.get('涨跌幅%'), 2),
        'trigger': num(r.get('trigger') or r.get('trigger_price') or r.get('触发下沿'), 3),
        'entry_cap': num(r.get('entry_cap') or r.get('entry_price') or r.get('建仓上限'), 3),
        'stop': num(r.get('stop') or r.get('stop_loss') or r.get('止损参考'), 3),
        'target1': num(r.get('target1') or r.get('take_profit_1') or r.get('第一止盈'), 3),
        'label': r.get('label') or r.get('entry_status') or r.get('status_label') or r.get('kind_label'),
        'reasons': text_list(reasons, 6),
    }


def shape_picks(after, v1=None, ths_quotes=None, ths_boards=None):
    after = after if isinstance(after, dict) else {}
    v1 = v1 if isinstance(v1, dict) else {}
    tq = ths_quotes if isinstance(ths_quotes, dict) else {}
    tb = ths_boards if isinstance(ths_boards, dict) else {}

    def _enrich(row):
        code = row.get('code')
        if code in tq:
            row['live_price'] = tq[code].get('price')
            row['live_pct'] = tq[code].get('pct')
        if code in tb and tb[code].get('industry'):
            row['industry'] = tb[code]['industry']
        return row

    return {
        'after_close': {
            **pick(after, ('status', 'message', 'market_gate', 'market_reason', 'asof',
                           'next_session', 'universe_count', 'scanned_count', 'account_message',
                           'generated_at', 'coverage_complete')),
            'rows': [_enrich(_pick_row(r)) for r in after.get('rows') or [] if isinstance(r, dict)],
        },
        'v1': {
            **pick(v1, ('status', 'message', 'asof', 'eligible_count', 'executable_count',
                        'universe_count', 'scanned_count', 'coverage_complete')),
            'rows': [_enrich(_v1_row(r)) for r in v1.get('rows') or [] if isinstance(r, dict)],
        },
    }


def _recommendation_text(value, limit=240):
    return value.strip()[:limit] if isinstance(value, str) else None


def _recommendation_list(items, limit):
    return items[:limit] if isinstance(items, list) else []


def _recommendation_lines(items, limit):
    return [line for item in _recommendation_list(items, limit) if (line := _recommendation_text(item))]


def _recommendation_candidate(row):
    if not isinstance(row, dict) or not CODE_RE.fullmatch(str(row.get('code', ''))):
        return None
    price_kind = row.get('price_kind')
    return {
        'code': str(row['code']),
        **{key: _recommendation_text(row.get(key)) for key in ('name', 'sector', 'reason', 'source_timestamp')},
        **{key: num(row.get(key)) for key in ('price', 'pct', 'score', 'ask_price', 'upper_limit', 'amount',
                                              'one_lot_cost', 'stop_loss', 'stop_dist_pct', 'sector_net_yi',
                                              'pe_ttm', 'float_cap_yi', 'sector_sealed_count')},
        'price_kind': price_kind if price_kind in ('live', 'close', 'review') else None,
        'tradeable': row.get('tradeable') is True,
        'review_only': row.get('review_only') is True or price_kind == 'review',
        'is_mainline': row.get('is_mainline') is True,
        'details': _recommendation_lines(row.get('details'), 4),
    }


def _recommendation_metric(row):
    if not isinstance(row, dict) or not (label := _recommendation_text(row.get('label'), 80)):
        return None
    value = row.get('value')
    return {
        'label': label,
        'value': _recommendation_text(value, 80) if isinstance(value, str) else num(value),
        'note': _recommendation_text(row.get('note')),
    }


def shape_recommendations(source):
    """Project market research only. Exclusions and arbitrary upstream data stay local."""
    source = source if isinstance(source, dict) else {}
    raw = source.get('strategies')
    raw = raw if isinstance(raw, dict) else {}
    strategies = {}
    for key in ('short', 'mid', 'portfolio', 'leader', 'bottom_fractal', 'uptrend_pullback'):
        section = raw.get(key)
        section = section if isinstance(section, dict) else {}
        status = section.get('status')
        tone = section.get('tone')
        strategies[key] = {
            **{field: _recommendation_text(section.get(field)) for field in
               ('label', 'principle', 'headline', 'action', 'source', 'asof')},
            'status': status if status in ('ready', 'watch', 'review', 'closed', 'unavailable') else 'unavailable',
            'tone': tone if tone in ('good', 'watch', 'risk', 'muted') else 'muted',
            'metrics': [metric for row in _recommendation_list(section.get('metrics'), 8)
                        if (metric := _recommendation_metric(row))],
            'criteria': _recommendation_lines(section.get('criteria'), 8),
            'candidates': [candidate for row in _recommendation_list(section.get('candidates'), 20)
                           if (candidate := _recommendation_candidate(row))],
        }
    delay = num(source.get('poll_seconds')) or 30
    mg = source.get('market_gate') if isinstance(source.get('market_gate'), dict) else None
    return {'generated_at': _recommendation_text(source.get('generated_at')),
            'poll_seconds': int(max(10, min(delay, 120))),
            'market_gate': (pick(mg, ('tier', 'label', 'tone', 'exposure_cap_pct', 'risk_multiplier',
                                      'reason', 'allowed_strategies')) if mg else None),
            'strategies': strategies}


def shape_web_market(market):
    """Expose the public dashboard fields without account-derived risk budgets."""
    sectors = market['sectors']
    return {
        **pick(market, ('valid', 'asof', 'updated_at')),
        'sentiment': pick(market['sentiment'], ('score', 'headline')),
        'stats': pick(market['stats'], ('turnover_wan_yi', 'advancing', 'declining', 'limit_up', 'limit_down')),
        'indices': [pick(row, ('code', 'name', 'price', 'pct', 'status')) for row in market['indices']],
        'breadth': pick(market['breadth'], ('valid', 'label')),
        'sectors': {
            **pick(sectors, ('valid', 'asof', 'source')),
            **{key: [pick(row, ('name', 'change_pct', 'net_yi')) for row in sectors[key]]
               for key in ('industries_inflow', 'concepts_inflow')},
        },
    }


def shape_web_recommendations(recommendations):
    strategies = {}
    for key, section in recommendations['strategies'].items():
        strategies[key] = {
            **pick(section, ('label', 'principle', 'headline', 'action', 'source', 'asof', 'status', 'criteria')),
            'metrics': [pick(metric, ('label', 'value')) for metric in section['metrics']
                        if metric['label'] in WEB_STRATEGY_METRICS[key]],
            'candidates': [pick(row, ('code', 'name', 'sector', 'price', 'pct', 'reason', 'details',
                                      'source_timestamp', 'ask_price', 'tradeable', 'price_kind',
                                      'review_only', 'one_lot_cost', 'stop_loss', 'stop_dist_pct',
                                      'is_mainline')) for row in section['candidates']],
        }
    return {'generated_at': recommendations['generated_at'], 'strategies': strategies}


def _bars(rows, limit):
    out = []
    for r in (rows or [])[-limit:]:
        if not isinstance(r, dict):
            continue
        bar = {'d': str(r.get('date', ''))[:10]}
        for src, dst in (('open', 'o'), ('high', 'h'), ('low', 'l'), ('close', 'c'),
                         ('volume', 'v'), ('ma5', 'ma5'), ('ma10', 'ma10'), ('ma20', 'ma20')):
            bar[dst] = num(r.get(src), 3)
        if None in (bar['o'], bar['h'], bar['l'], bar['c']):
            continue
        out.append(bar)
    return out


def _score_card(term):
    term = term if isinstance(term, dict) else {}
    return {
        'horizon': term.get('horizon'),
        'score': num(term.get('score'), 0),
        'grade': term.get('grade'),
        'verdict': term.get('verdict'),
        'parts': [{**pick(p, ('label', 'detail')), 'score': num(p.get('score'), 1),
                   'max': num(p.get('max'))} for p in term.get('parts') or [] if isinstance(p, dict)],
    }


def shape_stock(a, ths_quote=None, ths_board=None):
    a = a if isinstance(a, dict) else {}
    daily = _bars(a.get('ohlcv_daily'), 120)
    weekly = _bars(a.get('ohlcv_weekly'), 60)
    last = daily[-1] if daily else {}
    prev = daily[-2] if len(daily) > 1 else {}
    score = a.get('score') if isinstance(a.get('score'), dict) else {}
    diag = a.get('diagnosis') if isinstance(a.get('diagnosis'), dict) else {}
    fund = diag.get('fundamentals') if isinstance(diag.get('fundamentals'), dict) else {}
    chan = a.get('chan') if isinstance(a.get('chan'), dict) else {}
    interp = chan.get('interpretation') if isinstance(chan.get('interpretation'), dict) else {}
    tech = a.get('technical') if isinstance(a.get('technical'), dict) else {}
    integ = a.get('integrated') if isinstance(a.get('integrated'), dict) else {}
    swing = a.get('swing') if isinstance(a.get('swing'), dict) else {}
    review = a.get('signal_review') if isinstance(a.get('signal_review'), dict) else {}
    levels = swing.get('levels') if isinstance(swing.get('levels'), dict) else {}
    pct = num(score.get('涨跌幅%'), 2)
    if pct is None:
        pct = pct_change(last.get('c'), prev.get('c'))
    quote_obj = {
        'price': last.get('c'),
        'pct': pct,
        'open': last.get('o'),
        'high': last.get('h'),
        'low': last.get('l'),
        'volume': last.get('v'),
        'turnover_yi': None,
        'volume_ratio': num(score.get('量比5日'), 2),
        'source': None,
    }
    if isinstance(ths_quote, dict) and num(ths_quote.get('price')):
        quote_obj.update({
            'price': num(ths_quote.get('price'), 3),
            'pct': num(ths_quote.get('pct'), 2) if ths_quote.get('pct') is not None else quote_obj['pct'],
            'open': num(ths_quote.get('open'), 3) or quote_obj['open'],
            'high': num(ths_quote.get('high'), 3) or quote_obj['high'],
            'low': num(ths_quote.get('low'), 3) or quote_obj['low'],
            'volume': num(ths_quote.get('volume'), 0) or quote_obj['volume'],
            'turnover_yi': num(ths_quote.get('turnover_yi'), 2),
            'source': ths_quote.get('source') or '同花顺实时',
        })
    board = ths_board if isinstance(ths_board, dict) else {}
    return {
        'code': a.get('code'),
        'name': a.get('name'),
        'asset_type': a.get('asset_type'),
        'asof': last.get('d'),
        'boards': {
            'industry': board.get('industry'),
            'region': board.get('region'),
            'concepts': list(board.get('concepts') or [])[:6],
        },
        'quote': quote_obj,
        'fundamentals': {
            **pick(fund, ('available', 'report_period', 'net_profit_text', 'revenue_text',
                          'source', 'reason')),
            **{k: num(fund.get(k), 2) for k in ('pe_ttm', 'pb', 'roe', 'gross_margin', 'profit_yoy',
                                                 'prev_profit_yoy', 'revenue_yoy',
                                                 'cashflow_to_profit', 'debt_ratio',
                                                 'market_cap_yi', 'float_cap_yi')},
        },
        'short_term': _score_card(diag.get('short_term')),
        'medium_term': _score_card(diag.get('medium_term')),
        'plan': {
            'label': swing.get('label'),
            'tone': swing.get('tone'),
            'action': swing.get('action'),
            'summary': swing.get('summary'),
            'horizon': swing.get('horizon'),
            'trigger': num(levels.get('trigger'), 3),
            'entry_cap': num(levels.get('entry_cap'), 3),
            'stop': num(levels.get('stop'), 3),
            'target1': num(levels.get('target1'), 3),
            'target2': num(levels.get('target2'), 3),
            'reward_risk': num(swing.get('reward_risk'), 2),
            'one_lot_cost': num((quote_obj.get('price') or 0) * 100.0, 0) if quote_obj.get('price') else None,
            'locked_levels': ({
                'reference': num((a.get('levels') or {}).get('reference'), 3),
                'stop_loss': num((a.get('levels') or {}).get('stop_loss'), 3),
                'take_profit_1': num((a.get('levels') or {}).get('take_profit_1'), 3),
                'take_profit_2': num((a.get('levels') or {}).get('take_profit_2'), 3),
                'stop_source': (a.get('levels') or {}).get('stop_source'),
                'manual': bool((a.get('levels') or {}).get('manual')),
                'fixed': bool((a.get('levels') or {}).get('fixed')),
            } if isinstance(a.get('levels'), dict) and (a.get('levels') or {}).get('stop_loss') is not None else None),
            'blockers': text_list(swing.get('blockers'), 8),
            'checks': [{'name': c.get('name'), 'passed': bool(c.get('passed')), 'detail': c.get('detail')}
                       for c in swing.get('checks') or [] if isinstance(c, dict)][:12],
            'note': swing.get('note'),
        },
        'technical': {
            **pick(tech, ('bias', 'trend', 'rsi_status')),
            'rsi14': num(tech.get('rsi14'), 1),
            'atr_pct': num(tech.get('atr_pct'), 2),
            'macd': ({
                'status': (tech.get('macd') or {}).get('status'),
                'dif': num((tech.get('macd') or {}).get('dif'), 3),
                'dea': num((tech.get('macd') or {}).get('dea'), 3),
                'bar': num((tech.get('macd') or {}).get('bar'), 3),
                'golden_cross': bool((tech.get('macd') or {}).get('golden_cross')),
            } if isinstance(tech.get('macd'), dict) else None),
            'reasons': text_list(tech.get('reasons'), 6),
        },
        'chan': {
            'phase': interp.get('phase') or chan.get('condition'),
            'action': interp.get('action'),
            'summary': interp.get('summary'),
            'trigger': interp.get('trigger'),
            'invalidation': interp.get('invalidation'),
            'support': num(chan.get('support'), 3),
            'resistance': num(chan.get('resistance'), 3),
            'zone': chan.get('zone'),
            'latest_stroke': (pick(chan.get('latest_stroke') or {}, ('direction', 'start_date', 'end_date', 'start_price', 'end_price'))
                              if isinstance(chan.get('latest_stroke'), dict) else None),
            'pivot': ({
                'lower': num((chan.get('pivot') or {}).get('lower'), 3),
                'upper': num((chan.get('pivot') or {}).get('upper'), 3),
                'start_date': (chan.get('pivot') or {}).get('start_date'),
                'end_date': (chan.get('pivot') or {}).get('end_date'),
            } if isinstance(chan.get('pivot'), dict) and (chan.get('pivot') or {}).get('lower') is not None else None),
            'recent_fractals': [{
                'kind': f.get('kind'),
                'date': f.get('date'),
                'confirmed_on': f.get('confirmed_on'),
                'price': num(f.get('price'), 3),
                'bars_ago': f.get('bars_ago'),
            } for f in (chan.get('recent_fractals') or [])[-3:] if isinstance(f, dict)],
            'recent_points': [{
                'kind': pt.get('kind'),
                'date': pt.get('date'),
                'price': num(pt.get('price'), 3),
                'note': pt.get('note'),
            } for pt in (chan.get('recent_points') or [])[-4:] if isinstance(pt, dict)],
            'reasons': text_list(interp.get('reasons'), 6),
        },
        'integrated': {
            **pick(integ, ('action', 'alignment', 'summary', 'risk_note')),
            'reasons': text_list(integ.get('reasons'), 6),
            'decision': review.get('decision'),
        },
        'daily': daily,
        'weekly': weekly,
        'disclaimer': ' '.join(x for x in (diag.get('disclaimer'), a.get('disclaimer')) if x),
    }


def _today_broker_positions(broker, positions, cash, now):
    try:
        stamp = datetime.fromisoformat(broker.get('asof', ''))
    except (ValueError, TypeError):
        return {}
    if stamp.tzinfo is None or stamp.astimezone(CST).date() != now.date() or stamp > now:
        return {}
    rows = broker.get('positions')
    available = num(broker.get('available_cash'))
    if not isinstance(rows, list) or len(rows) != len(positions) or cash is None or available is None:
        return {}
    if abs(cash - available) > 0.011 or not all(isinstance(row, dict) for row in rows):
        return {}
    by_code = {row.get('code'): row for row in rows}
    for pos in positions:
        row = by_code.get(pos['code'], {})
        price = num(row.get('screenshot_price'))
        if (row.get('quantity') != pos['quantity'] or num(row.get('cost'), 3) != pos['cost']
                or row.get('type') != pos['type'] or price is None or price <= 0 or pos['price'] is None):
            return {}
    return by_code


def shape_portfolio(state, ths_quotes=None, ths_boards=None, *, now=None):
    now = (now or datetime.now(CST)).astimezone(CST)
    state = state if isinstance(state, dict) else {}
    tq = ths_quotes if isinstance(ths_quotes, dict) else {}
    tb = ths_boards if isinstance(ths_boards, dict) else {}
    risk = state.get('risk') if isinstance(state.get('risk'), dict) else {}
    pnl = risk.get('pnl') if isinstance(risk.get('pnl'), dict) else {}
    broker = state.get('broker_snapshot') if isinstance(state.get('broker_snapshot'), dict) else {}
    display = state.get('display_snapshot') if isinstance(state.get('display_snapshot'), dict) else {}
    flow = state.get('sector_fund_flow') if isinstance(state.get('sector_fund_flow'), dict) else {}
    holding_flows = flow.get('holding_flows') if isinstance(flow.get('holding_flows'), dict) else {}
    exits = {q.get('code'): q.get('strategy_exit') for q in display.get('quotes') or []
             if isinstance(q, dict) and isinstance(q.get('strategy_exit'), dict)}
    display_quotes = {q.get('code'): q for q in display.get('quotes') or [] if isinstance(q, dict) and q.get('code')}
    broker_pos_map = {str(r.get('code', '')).zfill(6): r for r in broker.get('positions') or []
                      if isinstance(r, dict) and r.get('code')}
    cash = num(risk.get('cash'))
    frozen_cash = num(risk.get('frozen_cash')) or 0.0
    equity = num(risk.get('equity'))
    positions = []
    used_ths = False
    used_fallback_price = False
    for p in risk.get('positions') or []:
        if not isinstance(p, dict):
            continue
        code = p.get('code')
        lv = p.get('levels') if isinstance(p.get('levels'), dict) else {}
        ex = exits.get(code) or {}
        hf = holding_flows.get(code) or {}
        bd = tb.get(code) or {}
        dq = display_quotes.get(code) or {}
        bp = broker_pos_map.get(str(code or '').zfill(6)) or {}
        q = tq.get(code) if isinstance(tq.get(code), dict) else None
        qty = num(p.get('quantity')) or 0
        cost = num(p.get('cost'), 3)
        price = num(q.get('price'), 3) if q and num(q.get('price')) else num(p.get('price'), 3)
        if price is None:
            fb_px = num(dq.get('price'), 3) or num(bp.get('screenshot_price'), 3)
            if fb_px is not None:
                price = fb_px
                used_fallback_price = True
        prev = (num(q.get('prev_close'), 3) if q and num(q.get('prev_close'))
                else num(p.get('previous_close'), 3) or num(dq.get('previous_close'), 3))
        if q and num(q.get('price')):
            used_ths = True
            value = round(price * qty, 2)
            floating_pnl = round((price - cost) * qty, 2) if cost is not None else num(p.get('floating_pnl'), 2)
            daily_pnl = round((price - prev) * qty, 2) if prev is not None else num(p.get('daily_pnl'), 2)
        else:
            value = num(p.get('value'))
            if value is None and price is not None:
                value = round(price * qty, 2)
            floating_pnl = num(p.get('floating_pnl'), 2)
            if floating_pnl is None and price is not None and cost is not None:
                floating_pnl = round((price - cost) * qty, 2)
            daily_pnl = num(p.get('daily_pnl'), 2)
            if daily_pnl is None and price is not None and prev is not None:
                daily_pnl = round((price - prev) * qty, 2)
        stop_loss = num(lv.get('stop_loss'), 3)
        tp1 = num(lv.get('take_profit_1'), 3)
        tp2 = num(lv.get('take_profit_2'), 3)
        if stop_loss is not None and price is not None:
            stop_breached = bool(price <= stop_loss)
            stop_dist_pct = round((price - stop_loss) / price * 100, 2) if price > 0 else None
        else:
            stop_breached = bool(p.get('stop_breached'))
            stop_dist_pct = None
        tp1_dist_pct = round((tp1 - price) / price * 100, 2) if tp1 is not None and price is not None and price > 0 else None
        near_stop = bool(stop_dist_pct is not None and 0 < stop_dist_pct <= 2.0)
        positions.append({
            'code': code,
            'name': p.get('name'),
            'type': p.get('type'),
            'quantity': p.get('quantity'),
            'cost': cost,
            'price': price,
            'previous_close': prev,
            'value': num(value, 2),
            'weight_pct': None,
            'floating_pnl': floating_pnl,
            'floating_pct': pct_change(price, cost),
            'daily_pnl': daily_pnl,
            'daily_pct': num(q.get('pct'), 2) if q and q.get('pct') is not None else pct_change(price, prev),
            'stop_loss': stop_loss,
            'take_profit_1': tp1,
            'take_profit_2': tp2,
            'stop_distance_pct': stop_dist_pct,
            'tp1_distance_pct': tp1_dist_pct,
            'near_stop': near_stop,
            'stop_breached': stop_breached,
            'exit_action': ex.get('action'),
            'exit_reason': ex.get('reason'),
            'industry': hf.get('industry') or bd.get('industry'),
            'concepts': list(bd.get('concepts') or [])[:3],
            'industry_risk': hf.get('risk_label'),
            'industry_net_yi': num(hf.get('industry_net_yi'), 2),
        })
    all_priced = bool(positions) and all(p['value'] is not None for p in positions)
    if (used_ths or used_fallback_price) and all_priced:
        exposure = round(sum(p['value'] for p in positions), 2)
        if cash is not None:
            equity = round(cash + frozen_cash + exposure, 2)
        total_float = round(sum(p['floating_pnl'] or 0 for p in positions), 2)
        total_cost = sum((p['cost'] or 0) * (p['quantity'] or 0) for p in positions if p['cost'] is not None)
        total_daily = round(sum(p['daily_pnl'] or 0 for p in positions), 2)
        total_prev = sum((p['previous_close'] or 0) * (p['quantity'] or 0) for p in positions if p['previous_close'] is not None)
        float_pct = round(total_float / total_cost * 100, 2) if total_cost > 0 else num(pnl.get('floating_pct'), 2)
        daily_pct = round(total_daily / total_prev * 100, 2) if total_prev > 0 else num(pnl.get('daily_pct'), 2)
        baseline = num(risk.get('baseline'), 2)
        change_vs_base = round(equity - baseline, 2) if equity is not None and baseline is not None else num(risk.get('change'), 2)
    else:
        exposure = num(risk.get('exposure'))
        total_daily = num(pnl.get('daily_pnl'), 2)
        daily_pct = num(pnl.get('daily_pct'), 2)
        total_float = num(pnl.get('floating_pnl'), 2)
        float_pct = num(pnl.get('floating_pct'), 2)
        baseline = num(risk.get('baseline'), 2)
        change_vs_base = num(risk.get('change'), 2)
    broker_stale_days = None
    if isinstance(broker.get('asof'), str):
        try:
            b_dt = datetime.fromisoformat(broker['asof'].replace('Z', '+00:00')).astimezone(CST)
            broker_stale_days = max(0, (now.date() - b_dt.date()).days)
        except ValueError:
            pass
    daily_source = floating_source = 'estimate'
    broker_rows = _today_broker_positions(broker, positions, cash, now)
    if broker_rows:
        deltas = []
        floating_values = []
        for pos in positions:
            row = broker_rows[pos['code']]
            snapshot_price = num(row['screenshot_price'])
            delta = round((pos['price'] - snapshot_price) * pos['quantity'], 2)
            deltas.append(delta)
            source = 'broker_snapshot_marked' if delta else 'broker_snapshot'
            pos['cost'] = num(row['cost'])
            pos['available_quantity'] = row.get('available_quantity')
            broker_daily = num(row.get('broker_daily_pnl'), 2)
            if broker_daily is not None:
                pos['daily_pnl'] = round(broker_daily + delta, 2)
                pos['daily_pnl_source'] = source
                pos['daily_pct'] = pct_change(pos['value'], snapshot_price * pos['quantity'] - broker_daily)
            broker_floating = num(row.get('broker_floating_pnl'), 2)
            if broker_floating is not None:
                pos['floating_pnl'] = round(broker_floating + delta, 2)
                pos['floating_pnl_source'] = source
                pos['floating_pct'] = pct_change(pos['value'], snapshot_price * pos['quantity'] - broker_floating)
                floating_values.append(broker_floating)
        mark_delta = math.fsum(deltas)
        source = 'broker_snapshot_marked' if any(deltas) else 'broker_snapshot'
        reference = num(broker.get('broker_daily_reference_pnl'), 2)
        if reference is not None:
            daily_source = source
            total_daily = round(reference + mark_delta, 2)
            reference_pct = num(broker.get('broker_daily_reference_pct'), 2) if not mark_delta else None
            snapshot_equity = num(broker.get('total_assets'))
            if reference_pct is None and snapshot_equity is not None:
                reference_pct = pct_change(snapshot_equity + mark_delta, snapshot_equity - reference)
            if reference_pct is not None:
                daily_pct = reference_pct
        floating = num(broker.get('positions_floating_pnl'), 2)
        if floating is None and len(floating_values) == len(positions):
            floating = math.fsum(floating_values)
        if floating is not None:
            floating_source = source
            total_float = round(floating + mark_delta, 2)
            snapshot_value = num(broker.get('total_market_value'))
            if snapshot_value is not None:
                float_pct = pct_change(snapshot_value + mark_delta, snapshot_value - floating)
    for pos in positions:
        pos['weight_pct'] = round(pos['value'] / equity * 100, 1) if pos['value'] is not None and equity else None
    positions.sort(key=lambda x: -(x['value'] or 0))
    watchlist = []
    for w in state.get('watchlist') or []:
        if not isinstance(w, dict):
            continue
        wc = w.get('code')
        wq = tq.get(wc) if isinstance(tq.get(wc), dict) else None
        watchlist.append({
            'code': wc,
            'name': w.get('name'),
            'price': num(wq.get('price'), 3) if wq and num(wq.get('price')) else num(w.get('price'), 3),
            'pct': num(wq.get('pct'), 2) if wq and wq.get('pct') is not None else num(w.get('pct'), 2),
        })
    return {
        'fresh': bool(state.get('fresh')) or (used_ths and (all_priced or not positions)),
        'fresh_reason': state.get('fresh_reason'),
        'asof': now.isoformat(timespec='seconds') if used_ths else (display.get('market_time') or display.get('asof')),
        'quote_source': '同花顺实时' if used_ths else None,
        'account': {
            'equity': num(equity, 2),
            'market_value': num(exposure, 2),
            'cash': num(cash, 2),
            'frozen_cash': num(risk.get('frozen_cash'), 2),
            'position_pct': round(exposure / equity * 100, 1) if exposure is not None and equity else None,
            'daily_pnl': total_daily,
            'daily_pct': daily_pct,
            'daily_pnl_source': daily_source,
            'floating_pnl': total_float,
            'floating_pct': float_pct,
            'floating_pnl_source': floating_source,
            'baseline': baseline,
            'change_vs_baseline': change_vs_base,
            'change_vs_baseline_pct': pct_change(equity, baseline),
            'broker_total_pnl': num(broker.get('broker_total_pnl'), 2),
            'broker_asof': broker.get('asof'),
            'broker_stale_days': broker_stale_days,
            'risk_status': risk.get('status'),
            'over_budget': bool(risk.get('over_budget')),
            'loss_budget': num(risk.get('budget'), 2),
        },
        'positions': positions,
        'alerts': [{k: a.get(k) for k in ('code', 'name', 'type', 'detail', 'price', 'level')}
                   for a in state.get('alerts') or [] if isinstance(a, dict)][:20],
        'watchlist': watchlist,
        'pnl_note': pnl.get('note'),
    }


def shape_maxims(src):
    src = src if isinstance(src, dict) else {}
    matches = []
    for m in (src.get('matches') or [])[:30]:
        if not isinstance(m, dict):
            continue
        matches.append({
            'id': m.get('id'),
            'text': m.get('text'),
            'label': m.get('label'),
            'scope': m.get('scope'),
            'subject': m.get('subject'),
            'moment': m.get('moment'),
            'severity': m.get('severity') or 'watch',
            'evidence': m.get('evidence'),
            'action': m.get('action'),
        })
    rules = []
    for r in (src.get('rules') or [])[:60]:
        if not isinstance(r, dict):
            continue
        rules.append({
            'id': r.get('id'),
            'group': r.get('group') or '其他',
            'text': r.get('text'),
            'condition': r.get('condition'),
        })
    indices = []
    for idx in (src.get('indices') or [])[:6]:
        if not isinstance(idx, dict):
            continue
        indices.append({
            'code': idx.get('code'),
            'name': idx.get('name'),
            'open': num(idx.get('open'), 2),
            'previous_close': num(idx.get('previous_close'), 2),
            'gap_pct': num(idx.get('gap_pct'), 2),
        })
    return {
        'date': src.get('date'),
        'phase': src.get('phase'),
        'status': src.get('status'),
        'title': src.get('title'),
        'detail': src.get('detail'),
        'coverage': src.get('coverage'),
        'source': src.get('source'),
        'indices': indices,
        'matches': matches,
        'rules': rules,
    }


def shape_short_term_paper(raw):
    """Sanitize and project short-term auto-paper snapshot (strips NaN/Inf and internal fields)."""
    raw = raw if isinstance(raw, dict) else {}
    gate = raw.get('market_gate') if isinstance(raw.get('market_gate'), dict) else {}
    positions = []
    for p in raw.get('positions') or []:
        if not isinstance(p, dict) or not p.get('code'):
            continue
        px = num(p.get('last_price'), 3)
        stop = num(p.get('stop_loss'), 3)
        stop_dist = round((px - stop) / px * 100.0, 2) if (px and stop and px > 0) else None
        positions.append({
            'code': str(p['code']),
            'name': p.get('name') or str(p['code']),
            'quantity': p.get('quantity'),
            'sellable': p.get('sellable'),
            'avg_cost': num(p.get('avg_cost'), 3),
            'last_price': px,
            'daily_pct': num(p.get('daily_pct'), 2),
            'market_value': num(p.get('market_value'), 2),
            'unrealized_pnl': num(p.get('unrealized_pnl'), 2),
            'unrealized_pct': num(p.get('unrealized_pct'), 2),
            'stop_loss': stop,
            'stop_distance_pct': stop_dist,
            'tp1': num(p.get('tp1'), 3),
            'tp2': num(p.get('tp2'), 3),
            'tp1_done': bool(p.get('tp1_done')),
            'breakeven_raised': bool(p.get('breakeven_raised')),
            'hold_days': p.get('hold_days'),
            'buy_date': p.get('buy_date'),
            'buy_reason': _recommendation_text(p.get('buy_reason'), 120),
        })
    trades = []
    for t in (raw.get('trades') or [])[:25]:
        if not isinstance(t, dict):
            continue
        trades.append({
            'seq': t.get('seq'),
            'at': t.get('at'),
            'code': t.get('code'),
            'name': t.get('name'),
            'side': t.get('side'),
            'quantity': t.get('quantity'),
            'price': num(t.get('price'), 3),
            'realized_pnl': num(t.get('realized_pnl'), 2),
            'realized_pct': num(t.get('realized_pct'), 2),
            'trigger': t.get('trigger'),
            'reason': _recommendation_text(t.get('reason'), 120),
        })
    candidates = []
    for c in (raw.get('candidates') or [])[:10]:
        if not isinstance(c, dict) or not c.get('code'):
            continue
        candidates.append({
            'code': str(c['code']),
            'name': c.get('name') or str(c['code']),
            'price': num(c.get('price'), 3),
            'pct': num(c.get('pct'), 2),
            'score': num(c.get('score'), 1),
            'eligible': bool(c.get('eligible')),
            'source': _recommendation_text(c.get('source'), 40),
            'blockers': text_list(c.get('blockers'), 3),
        })
    return {
        'mode': 'paper_short_term',
        'in_session': bool(raw.get('in_session')),
        'session_message': _recommendation_text(raw.get('session_message'), 120),
        'updated_at': raw.get('updated_at'),
        'last_tick_at': raw.get('last_tick_at'),
        'last_tick_summary': _recommendation_text(raw.get('last_tick_summary'), 160),
        'account': {
            'initial_cash': num(raw.get('initial_cash'), 2),
            'cash': num(raw.get('cash'), 2),
            'market_value': num(raw.get('market_value'), 2),
            'equity': num(raw.get('equity'), 2),
            'net_pnl': num(raw.get('net_pnl'), 2),
            'return_pct': num(raw.get('return_pct'), 2),
            'exposure_pct': num(raw.get('exposure_pct'), 1),
            'max_drawdown_pct': num(raw.get('max_drawdown_pct'), 2),
            'realized_pnl': num(raw.get('realized_pnl'), 2),
            'fees_paid': num(raw.get('fees_paid'), 2),
            'closed_count': raw.get('closed_count') or 0,
            'winning_count': raw.get('winning_count') or 0,
            'win_rate_pct': num(raw.get('win_rate_pct'), 1),
            'trade_count': raw.get('trade_count') or 0,
        },
        'market_gate': {
            'pulse_score': num(gate.get('pulse_score'), 0),
            'allow_new_buys': bool(gate.get('allow_new_buys')),
            'max_exposure_pct': num(gate.get('max_exposure_pct'), 0),
            'label': _recommendation_text(gate.get('label'), 120),
        },
        'positions': positions,
        'candidates': candidates,
        'trades': trades,
    }


def parse_smartbox(text, limit=15):
    """解析腾讯 smartbox 搜索结果，只保留沪深 A 股、ETF 和指数。"""
    m = re.search(r'"(.*)"', text or '', re.S)
    if not m:
        return []
    raw = m.group(1)
    try:
        raw = json.loads(f'"{raw}"')
    except ValueError:
        pass
    out, seen = [], set()
    for item in raw.split('^'):
        parts = item.split('~')
        if len(parts) < 5:
            continue
        market, code, name, pinyin, kind = parts[:5]
        if market not in ('sh', 'sz') or not CODE_RE.fullmatch(code):
            continue
        if not (kind.startswith('GP') or 'ETF' in kind.upper() or kind.startswith('ZS') or kind.startswith('KJ')):
            continue
        if code in seen:
            continue
        seen.add(code)
        out.append({'code': code, 'name': name, 'market': market, 'pinyin': pinyin,
                    'kind': 'index' if kind.startswith('ZS') else ('etf' if 'ETF' in kind.upper() or kind.startswith('KJ') else 'stock')})
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# 令牌管理
# --------------------------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def load_tokens(path: Path = TOKEN_FILE):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [t for t in data.get('tokens', []) if isinstance(t, dict) and t.get('sha256')]


def add_token(name: str, path: Path = TOKEN_FILE) -> str:
    token = 'hs_' + secrets.token_urlsafe(24)
    tokens = [t for t in load_tokens(path) if t.get('name') != name]
    tokens.append({'name': name, 'sha256': _hash_token(token), 'created_at': now_iso()})
    path.write_text(json.dumps({'tokens': tokens}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return token


def match_token(token: str, tokens) -> str | None:
    if not token:
        return None
    digest = _hash_token(token)
    for t in tokens:
        if hmac.compare_digest(digest, t['sha256']):
            return t.get('name') or 'user'
    return None


# --------------------------------------------------------------------------
# 网关服务
# --------------------------------------------------------------------------

class UpstreamError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class Gateway:
    def __init__(self, upstream=DEFAULT_UPSTREAM, token_path: Path = TOKEN_FILE, ths_key_path: Path = THS_KEY_FILE):
        self.upstream = upstream.rstrip('/')
        self.token_path = token_path
        self.ths_key_path = ths_key_path
        self._cache = {}
        self._cache_lock = threading.Lock()
        self._key_locks = {}
        self._rate = {}

    def ths_key(self):
        return load_ths_key(self.ths_key_path) if self.ths_key_path else None

    def _ths_get(self, url, params, timeout=6):
        key = self.ths_key()
        if not key:
            return None
        req = Request(url + '?' + urlencode(params),
                      headers={'X-api-key': key, 'Accept': 'application/json', 'User-Agent': 'hengshi-mp-gateway'})
        try:
            with _THS_OPENER.open(req, timeout=timeout) as res:
                return json.loads(res.read().decode('utf-8'))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            return None

    def ths_snapshots(self, codes, force=False):
        symbols = sorted({s for c in (codes or ()) if (s := ths_code(c))})
        if not symbols or not self.ths_key():
            return {}
        ttl = 10 if in_trading_session() else 120
        now = time.time()
        out = {}
        missing = []
        with self._cache_lock:
            for sym in symbols:
                c = sym[:6]
                hit = self._cache.get(('ths_snap_one', c))
                if hit and not force and now - hit[0] < ttl:
                    out[c] = hit[1]
                else:
                    missing.append(sym)
        for i in range(0, len(missing), 40):
            chunk = missing[i:i + 40]
            parsed = parse_ths_snapshots(self._ths_get(THS_SNAPSHOT_URL, {'thscodes': ','.join(chunk)}))
            if parsed:
                ts = time.time()
                with self._cache_lock:
                    for c, val in parsed.items():
                        self._cache[('ths_snap_one', c)] = (ts, val)
                        out[c] = val
        return out

    def ths_boards(self, codes):
        symbols = sorted({s for c in (codes or ()) if (s := ths_code(c))})
        if not symbols or not self.ths_key():
            return {}
        out = {}
        missing = []
        now = time.time()
        with self._cache_lock:
            for sym in symbols:
                c = sym[:6]
                hit = self._cache.get(('ths_board', c))
                if hit and now - hit[0] < 86400:
                    out[c] = hit[1]
                else:
                    missing.append(sym)
        for i in range(0, len(missing), 20):
            chunk = missing[i:i + 20]
            parsed = parse_ths_boards(self._ths_get(THS_BOARDS_URL, {'thscode': ','.join(chunk)}, timeout=8))
            with self._cache_lock:
                for c, val in parsed.items():
                    self._cache[('ths_board', c)] = (time.time(), val)
                    out[c] = val
        return out

    # ---- 基础设施 ----
    def tokens(self):
        return load_tokens(self.token_path)

    def allow(self, user):
        minute = int(time.time() // 60)
        with self._cache_lock:
            key = (user, minute)
            self._rate = {k: v for k, v in self._rate.items() if k[1] >= minute - 1}
            self._rate[key] = self._rate.get(key, 0) + 1
            return self._rate[key] <= RATE_LIMIT_PER_MIN

    def cached(self, key, ttl, loader, force=False):
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and not force and now - hit[0] < ttl:
                return hit[1]
            lock = self._key_locks.setdefault(key, threading.Lock())
        with lock:  # 同一个键同时只向上游请求一次
            with self._cache_lock:
                hit = self._cache.get(key)
                if hit and not force and time.time() - hit[0] < ttl:
                    return hit[1]
            try:
                value = loader()
            except UpstreamError:
                with self._cache_lock:
                    stale_hit = self._cache.get(key)
                if stale_hit and time.time() - stale_hit[0] < 86400:
                    return stale_hit[1]
                raise
            with self._cache_lock:
                self._cache[key] = (time.time(), value)
                if len(self._cache) > 300:
                    oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[:100]
                    for k, _ in oldest:
                        self._cache.pop(k, None)
                        kl = self._key_locks.get(k)
                        if kl is not None and not kl.locked():
                            self._key_locks.pop(k, None)
            return value

    def fetch(self, path, timeout=60, optional=False):
        url = self.upstream + path
        req = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'hengshi-mp-gateway'})
        try:
            with _LOCAL_OPENER.open(req, timeout=timeout) as res:
                return json.loads(res.read().decode('utf-8'))
        except HTTPError as e:
            try:
                body = json.loads(e.read().decode('utf-8'))
                msg = body.get('error') or str(e)
            except Exception:
                msg = str(e)
            if optional:
                return None
            raise UpstreamError(msg, 400 if 400 <= e.code < 500 else 502)
        except (URLError, TimeoutError, OSError, ValueError) as e:
            if optional:
                return None
            raise UpstreamError(f'衡势本地面板无法访问（{self.upstream}）：{e}。请确认面板已启动。')

    # ---- 业务接口 ----
    def market(self, force=False):
        ttl = 20 if in_trading_session() else 120

        def load():
            from concurrent.futures import ThreadPoolExecutor

            q = '?refresh=1' if force else ''
            flow_path = '/api/sector-fund-flow' if force else '/api/sector-fund-flow?cached=1'
            with ThreadPoolExecutor(max_workers=6) as pool:
                f_pulse = pool.submit(self.fetch, '/api/market-pulse' + q)
                f_breadth = pool.submit(self.fetch, '/api/market-breadth', 60, True)
                f_flow = pool.submit(self.fetch, flow_path, 60, True)
                f_cal = pool.submit(self.fetch, '/api/event-calendar', 60, True)
                f_state = pool.submit(self.fetch, '/api/state', 20, True)
                f_vix = pool.submit(self.fetch, '/api/vix' + q, 15, True)
                pulse = f_pulse.result()
                breadth = f_breadth.result()
                flow = f_flow.result()
                cal = f_cal.result()
                state_raw = f_state.result()
                vix_raw = f_vix.result()
            sectors_rs = (state_raw.get('sectors') if isinstance(state_raw, dict) else None) or []
            return shape_market(pulse, breadth, flow, cal, sectors_rs=sectors_rs, vix=vix_raw)
        return self.cached('market', ttl, load, force)

    def events(self, month=None, force=False):
        if month and not MONTH_RE.fullmatch(month):
            raise UpstreamError('月份格式须为 YYYY-MM', 400)
        path = '/api/event-calendar' + ('?' + urlencode({'month': month}) if month else '')
        return self.cached(('events', month), 600, lambda: shape_events(self.fetch(path)), force)

    def picks(self, force=False):
        def load():
            after = self.fetch('/api/after-close-picks')
            v1 = self.fetch('/api/v1-screen', optional=True)
            codes = [r.get('code') for r in (after.get('rows') or []) if isinstance(r, dict)] + [
                r.get('code') or r.get('股票代码') for r in ((v1 or {}).get('rows') or []) if isinstance(r, dict)
            ]
            return shape_picks(after, v1, self.ths_snapshots(codes, force=force), self.ths_boards(codes))
        return self.cached('picks', 60, load, force)

    def recommendations(self, force=False):
        return self.cached('recommendations', 10,
                           lambda: shape_recommendations(self.fetch('/api/stock-recommendations')), force)

    def stock(self, code, force=False):
        if not CODE_RE.fullmatch(code or ''):
            raise UpstreamError('证券代码必须为6位数字', 400)
        ttl = 90 if in_trading_session() else 600
        def load():
            raw = self.fetch('/api/analyze/' + quote(code), timeout=90)
            snaps = self.ths_snapshots([code], force=force)
            boards = self.ths_boards([code])
            return shape_stock(raw, ths_quote=snaps.get(code), ths_board=boards.get(code))
        return self.cached(('stock', code), ttl, load, force)

    def portfolio(self, force=False):
        ttl = 8 if in_trading_session() else 60
        def load():
            st = self.fetch('/api/state')
            risk_pos = ((st.get('risk') or {}).get('positions') or []) if isinstance(st, dict) else []
            watch = (st.get('watchlist') or []) if isinstance(st, dict) else []
            pos_codes = [p.get('code') for p in risk_pos if isinstance(p, dict)]
            all_codes = pos_codes + [w.get('code') for w in watch if isinstance(w, dict)]
            snaps = self.ths_snapshots(all_codes, force=force)
            # Conditional /api/intraday fallback only when /api/state is stale or leaves positions unpriced.
            needs_intraday = (
                isinstance(st, dict)
                and (not st.get('fresh') or any(
                    isinstance(p, dict) and p.get('price') is None and p.get('code') not in snaps
                    for p in risk_pos
                ))
            )
            if needs_intraday:
                intra = self.fetch('/api/intraday', timeout=10, optional=True)
                if isinstance(intra, dict) and not intra.get('stale'):
                    for q in intra.get('quotes') or []:
                        if not isinstance(q, dict):
                            continue
                        qc = q.get('code')
                        qpx = num(q.get('price'), 3)
                        if qc and qpx and qc not in snaps:
                            snaps[qc] = {
                                'price': qpx,
                                'prev_close': num(q.get('previous_close'), 3),
                                'pct': num(q.get('pct'), 2),
                            }
            return shape_portfolio(st, snaps, self.ths_boards(pos_codes))
        return self.cached('portfolio', ttl, load, force)

    def short_term_paper(self, force=False):
        ttl = 15 if in_trading_session() else 120
        return self.cached('short_term_paper', ttl,
                           lambda: shape_short_term_paper(self.fetch('/api/paper-short-term')), force)

    def maxims(self, force=False):
        ttl = 20 if in_trading_session() else 120
        return self.cached('maxims', ttl, lambda: shape_maxims(self.fetch('/api/market-maxims')), force)

    def search(self, q):
        q = (q or '').strip()[:20]
        if not q:
            return []
        if CODE_RE.fullmatch(q):
            local = [{'code': q, 'name': q, 'market': 'sh' if q.startswith(('5', '6', '9')) else 'sz', 'kind': 'stock'}]
        else:
            local = []

        cache_key = ('search', q.lower())
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(cache_key)
            if hit and now - hit[0] < 3600:
                return hit[1] or local

        url = 'https://smartbox.gtimg.cn/s3/?' + urlencode({'v': 2, 'q': q, 't': 'all'})
        try:
            with _WEB_OPENER.open(Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=5) as res:
                found = parse_smartbox(res.read().decode('utf-8', 'replace'))
        except (URLError, TimeoutError, OSError):
            # Do not poison the 1-hour cache on transient network errors.
            return local
        with self._cache_lock:
            self._cache[cache_key] = (time.time(), found)
        return found or local


ROUTES = {
    'market': 'market',
    'picks': 'picks',
    'recommendations': 'recommendations',
    'portfolio': 'portfolio',
    'maxims': 'maxims',
    'short-term-paper': 'short_term_paper',
}


_SCANNER_PATH_RE = re.compile(
    r'(?:\.php$|^/(?:Public|public|wap|relayApi|ajax|dist_customer|common|client|site|index)/)',
    re.IGNORECASE,
)


def make_handler(gw: Gateway):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'HengshiMP/' + VERSION
        protocol_version = 'HTTP/1.1'
        timeout = 20  # Prevent idle HTTP/1.1 keep-alive connections from leaking worker threads.

        def log_message(self, fmt, *args):
            path = getattr(self, 'path', '') or ''
            if _SCANNER_PATH_RE.search(path.split('?', 1)[0]):
                return
            sys.stderr.write('[%s] %s %s\n' % (datetime.now(CST).strftime('%H:%M:%S'),
                                               self.address_string(), fmt % args))

        def send_json(self, status, payload):
            raw_body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            accept_enc = (self.headers.get('Accept-Encoding') or '').lower()
            use_gzip = 'gzip' in accept_enc and len(raw_body) > 1024
            body = gzip.compress(raw_body, compresslevel=5) if use_gzip else raw_body
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            if use_gzip:
                self.send_header('Content-Encoding', 'gzip')
                self.send_header('Vary', 'Accept-Encoding')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Keep-Alive', 'timeout=15, max=100')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def send_web_asset(self, asset):
            filename, content_type = asset
            try:
                raw_body = (ROOT / 'static' / filename).read_bytes()
            except OSError:
                return self.send_json(503, {'ok': False, 'error': '网页正在更新'})
            accept_enc = (self.headers.get('Accept-Encoding') or '').lower()
            use_gzip = 'gzip' in accept_enc and len(raw_body) > 1024
            body = gzip.compress(raw_body, compresslevel=5) if use_gzip else raw_body
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            if use_gzip:
                self.send_header('Content-Encoding', 'gzip')
                self.send_header('Vary', 'Accept-Encoding')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Keep-Alive', 'timeout=15, max=100')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', WEB_ASSET_CSP)
            self.end_headers()
            self.wfile.write(body)

        def send_public_market(self, path):
            client_ip = (self.headers.get('CF-Connecting-IP') or '').strip() or self.client_address[0]
            if not gw.allow(('kanpan', client_ip)):
                return self.send_json(429, {'ok': False, 'error': '请求过于频繁，请稍后再试'})
            try:
                if path == '/kanpan/market':
                    data = shape_web_market(gw.market())
                else:
                    data = shape_web_recommendations(gw.recommendations())
            except UpstreamError:
                return self.send_json(503, {'ok': False, 'error': '行情暂不可用，请稍后刷新'})
            except Exception as exc:
                sys.stderr.write(f'公开看盘接口异常：{type(exc).__name__}\n')
                return self.send_json(500, {'ok': False, 'error': '行情暂不可用，请稍后刷新'})
            return self.send_json(200, {'ok': True, 'data': data, 'server_time': now_iso()})

        def do_OPTIONS(self):
            self.send_json(405, {'ok': False, 'error': '仅支持 GET'})

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS

        def do_GET(self):
            url = urlparse(self.path)
            asset = WEB_ASSETS.get(url.path)
            if asset:
                return self.send_web_asset(asset)
            if url.path in ('/kanpan/market', '/kanpan/recommendations'):
                return self.send_public_market(url.path)
            parts = [p for p in url.path.split('/') if p]
            qs = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if parts[:3] != ['api', 'mp', 'v1']:
                return self.send_json(404, {'ok': False, 'error': '接口不存在'})
            parts = parts[3:]
            if parts == ['ping']:
                return self.send_json(200, {'ok': True, 'data': {'version': VERSION, 'time': now_iso()}})
            auth = self.headers.get('Authorization', '')
            token = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
            user = match_token(token, gw.tokens())
            if not user:
                return self.send_json(401, {'ok': False, 'error': '访问令牌无效，请在小程序「设置」里填写正确令牌'})
            if not gw.allow(user):
                return self.send_json(429, {'ok': False, 'error': '请求过于频繁，请稍后再试'})
            force = qs.get('refresh') in ('1', 'true')
            try:
                if parts == ['whoami']:
                    data = {'user': user, 'version': VERSION,
                            'upstream_ok': gw.fetch('/api/version', timeout=5, optional=True) is not None,
                            'ths_connected': bool(gw.ths_key())}
                elif len(parts) == 1 and parts[0] in ROUTES:
                    data = getattr(gw, ROUTES[parts[0]])(force=force)
                elif parts == ['events']:
                    data = gw.events(qs.get('month'), force=force)
                elif parts == ['search']:
                    data = gw.search(qs.get('q'))
                elif len(parts) == 2 and parts[0] == 'stock':
                    data = gw.stock(parts[1], force=force)
                else:
                    return self.send_json(404, {'ok': False, 'error': '接口不存在'})
            except UpstreamError as e:
                return self.send_json(e.status, {'ok': False, 'error': str(e)})
            except Exception as e:  # 兜底：不把堆栈暴露给客户端
                sys.stderr.write(f'网关内部错误：{type(e).__name__}: {e}\n')
                return self.send_json(500, {'ok': False, 'error': '网关内部错误'})
            return self.send_json(200, {'ok': True, 'data': data, 'server_time': now_iso()})

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description='衡势小程序只读网关')
    ap.add_argument('--host', default='127.0.0.1', help='监听地址；同一 Wi-Fi 下手机直连可用 0.0.0.0')
    ap.add_argument('--port', type=int, default=8766)
    ap.add_argument('--upstream', default=DEFAULT_UPSTREAM, help='衡势本地面板地址')
    ap.add_argument('--add-token', metavar='NAME', help='生成一个新的访问令牌并退出')
    ap.add_argument('--list-tokens', action='store_true', help='列出已登记的令牌名称')
    args = ap.parse_args(argv)
    if args.add_token:
        token = add_token(args.add_token)
        print(f'已为「{args.add_token}」生成访问令牌（只显示这一次，请复制保存）：\n\n  {token}\n')
        print(f'令牌哈希保存在 {TOKEN_FILE.name}（已加入 .gitignore）。')
        return 0
    if args.list_tokens:
        for t in load_tokens():
            print(f"{t.get('name')}\t{t.get('created_at')}")
        return 0
    if not load_tokens():
        print('还没有访问令牌，请先运行：python3 mp_gateway.py --add-token 我的手机', file=sys.stderr)
        return 2
    gw = Gateway(args.upstream)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(gw))
    server.daemon_threads = True
    print(f'衡势小程序网关 v{VERSION} 已启动：http://{args.host}:{args.port}/api/mp/v1/ping')
    print(f'上游面板：{args.upstream}（只读转发，不开放任何写操作）')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
