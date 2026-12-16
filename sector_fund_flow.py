"""Real-time Tonghuashun sector capital flow, holding board mapping, and WeChat anomaly alerts.

Combines:
1. Tonghuashun real-time industry (90) & concept (380+) capital flow rankings (via AKShare)
   with broad-market noise filtering, deduplication, price-vs-flow divergence detection,
   and short-term net-flow delta tracking.
2. Tonghuashun official open API (`fuyao.aicubes.cn`) stock-to-board lookup
   (`ths_reference.fetch_stock_boards`) to accurately map current holdings to their official
   Tonghuashun industry and hot concepts, with a 24h local cache and graceful fallback.
3. Deduplicated intraday WeChat bot queue alerts (`wechat_queue.enqueue_wechat_notice`) for
   holding-sector heavy net outflows (`trade-alert`) and hot-sector inflows (`market-activity`).

All fund-flow figures are third-party estimated active/large-order flows for decision support
only — never official exchange disclosures and never automated trade triggers.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

import ths_reference

CN = ZoneInfo('Asia/Shanghai')
_LOGGER = logging.getLogger(__name__)

SNAPSHOT_FILE = 'sector_fund_flow.json'
BOARDS_CACHE_FILE = 'ths_stock_boards_cache.json'
ALERTS_LOG_FILE = 'sector_flow_alerts_today.json'
BACKOFF_FILE = 'sector_fund_flow_backoff.json'
LOCK_FILE = 'sector_fund_flow.lock'

INTERVAL_SECONDS = 60
MANUAL_COOLDOWN_SECONDS = 15
ERROR_BACKOFF_SECONDS = 90
BOARD_CACHE_TTL_SECONDS = 24 * 3600
DELTA_MIN_SECONDS = 20
DELTA_MAX_SECONDS = 1200  # 20 minutes

METHODOLOGY_NOTE = (
    '同花顺资金流属第三方按主动买卖/大单估算的盘中参考口径，非交易所官方机构净流入，'
    '不直接触发交易；持仓所属行业与热门概念联动同花顺官方 API 自动归类。'
)

# Wide-market basket, margin, northbound/southbound, and generic factor tags excluded
# from thematic hot-concept rankings and hot-concept alerts so real themes stay clear.
BROAD_CONCEPT_NOISE = frozenset({
    '融资融券', '转融券标的', '沪股通', '深股通',
    'MSCI概念', '标普道琼斯A股', '富时罗素概念', '富时罗素概念股',
    '证金持股', '同花顺漂亮100', '同花顺中特估100',
    '机构重仓', '社保重仓', 'QFII重仓', '基金重仓',
    '昨日涨停', '昨日连板', '昨日首板', '昨日触板',
    '高价股', '百元股', '低价股', '破净股', 'ST板块', '摘帽',
    '送转填权', '高送转', '业绩预增', '年报预增', '中报预增', '季报增长', '三季报预增',
    '次新股', '核准制次新股', '注册制次新股',
})

_NOISE_CONCEPT_RE = re.compile(r'^(?:\d{4})?(?:年报|中报|一季报|三季报|季报|业绩)(?:预增|增长|预亏|预减|扭亏)$')


def is_noise_concept(name: str) -> bool:
    return name in BROAD_CONCEPT_NOISE or bool(_NOISE_CONCEPT_RE.match(name))

DEFAULT_ALERT_SETTINGS = {
    'enabled': True,
    'holding_outflow_yi': 30.0,
    'hot_industry_inflow_yi': 8.0,
    'hot_concept_inflow_yi': 15.0,
    'surge_delta_yi': 4.0,
    'max_hot_alerts_per_day': 8,
}

_REFRESH_LOCK = Lock()
_AK_FLOW_LOCK = Lock()
_LAST_MANUAL_MONOTONIC = 0.0


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
        encoding='utf-8',
    )
    os.replace(tmp, path)


def normalize_alert_settings(raw=None) -> dict:
    src = raw if isinstance(raw, dict) else {}
    def _num(key, lo, hi):
        default = DEFAULT_ALERT_SETTINGS[key]
        try:
            v = float(src.get(key, default))
        except (TypeError, ValueError):
            return default
        if not math.isfinite(v):
            return default
        return round(max(lo, min(hi, v)), 2)

    enabled = src.get('enabled', DEFAULT_ALERT_SETTINGS['enabled'])
    enabled = bool(enabled) if isinstance(enabled, bool) else str(enabled).lower() not in ('0', 'false', 'off', 'no')
    try:
        cap = int(src.get('max_hot_alerts_per_day', DEFAULT_ALERT_SETTINGS['max_hot_alerts_per_day']))
    except (TypeError, ValueError):
        cap = DEFAULT_ALERT_SETTINGS['max_hot_alerts_per_day']
    cap = max(1, min(30, cap))
    return {
        'enabled': enabled,
        'holding_outflow_yi': _num('holding_outflow_yi', 5.0, 500.0),
        'hot_industry_inflow_yi': _num('hot_industry_inflow_yi', 1.0, 200.0),
        'hot_concept_inflow_yi': _num('hot_concept_inflow_yi', 3.0, 500.0),
        'surge_delta_yi': _num('surge_delta_yi', 1.0, 100.0),
        'max_hot_alerts_per_day': cap,
    }


def _parse_float(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    text = str(value).strip().replace(',', '').replace('%', '')
    if not text or text in ('-', '--', '—', 'nan', 'NaN', 'None', 'null'):
        return None
    try:
        v = float(text)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _parse_yi(value):
    """Parse monetary flow value in 亿元 (handles raw floats and suffixed strings)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return round(v, 2) if math.isfinite(v) else None
    text = str(value).strip().replace(',', '')
    if not text or text in ('-', '--', '—', 'nan', 'NaN', 'None'):
        return None
    mult = 1.0
    if text.endswith('亿元'):
        text = text[:-2]
    elif text.endswith('亿'):
        text = text[:-1]
    elif text.endswith('万元'):
        text = text[:-2]
        mult = 1e-4
    elif text.endswith('万'):
        text = text[:-1]
        mult = 1e-4
    elif text.endswith('元'):
        text = text[:-1]
        mult = 1e-8
    num = _parse_float(text)
    if num is None:
        return None
    return round(num * mult, 2)


def classify_divergence(kind: str, change_pct, net_yi):
    """Identify notable price-vs-capital-flow divergence."""
    if change_pct is None or net_yi is None:
        return None, ''
    if kind == 'industry':
        if change_pct >= 0.30 and net_yi <= -5.0:
            return 'up_outflow', '涨但大流出（分歧兑现）'
        if change_pct <= -0.30 and net_yi >= 1.5:
            return 'down_inflow', '跌但大流入（逆势低吸）'
    else:
        if change_pct >= 0.30 and net_yi <= -30.0:
            return 'up_outflow', '涨但大流出（分歧兑现）'
        if change_pct <= -0.30 and net_yi >= 3.0:
            return 'down_inflow', '跌但大流入（逆势低吸）'
    return None, ''


def _iter_records(table_like):
    if table_like is None:
        return []
    if hasattr(table_like, 'to_dict'):
        try:
            return table_like.to_dict(orient='records')
        except Exception:
            return []
    if isinstance(table_like, list):
        return [r for r in table_like if isinstance(r, dict)]
    return []


def normalize_flow_rows(table_like, kind: str, *, filter_noise: bool = False, prev_net_map=None):
    """Convert raw AKShare industry/concept DataFrame or list of dicts into clean typed rows."""
    prev_map = prev_net_map if isinstance(prev_net_map, dict) else {}
    deduped = {}
    filtered_noise = 0
    for rec in _iter_records(table_like):
        name = str(rec.get('行业') or rec.get('概念') or rec.get('名称') or rec.get('name') or '').strip()
        if not name:
            continue
        if filter_noise and is_noise_concept(name):
            filtered_noise += 1
            continue
        net_yi = _parse_yi(rec.get('净额', rec.get('net_yi')))
        if net_yi is None:
            continue
        inflow_yi = _parse_yi(rec.get('流入资金', rec.get('inflow_yi')))
        outflow_yi = _parse_yi(rec.get('流出资金', rec.get('outflow_yi')))
        change_pct = _parse_float(rec.get('行业-涨跌幅', rec.get('涨跌幅', rec.get('change_pct'))))
        change_pct = round(change_pct, 2) if change_pct is not None else None
        index_val = _parse_float(rec.get('行业指数', rec.get('index_val')))
        index_val = round(index_val, 2) if index_val is not None else None
        leader_name = str(rec.get('领涨股', rec.get('leader_name')) or '').strip()
        leader_pct = _parse_float(rec.get('领涨股-涨跌幅', rec.get('leader_pct')))
        leader_pct = round(leader_pct, 2) if leader_pct is not None else None
        comp_raw = _parse_float(rec.get('公司家数', rec.get('company_count')))
        company_count = int(comp_raw) if comp_raw is not None and comp_raw >= 0 else None
        div_code, div_label = classify_divergence(kind, change_pct, net_yi)

        delta_net_yi = None
        if name in prev_map:
            prev_val = _parse_float(prev_map.get(name))
            if prev_val is not None:
                delta_net_yi = round(net_yi - prev_val, 2)

        row = {
            'name': name,
            'kind': kind,
            'index_val': index_val,
            'change_pct': change_pct,
            'inflow_yi': inflow_yi,
            'outflow_yi': outflow_yi,
            'net_yi': net_yi,
            'delta_net_yi': delta_net_yi,
            'company_count': company_count,
            'leader_name': leader_name,
            'leader_pct': leader_pct,
            'divergence': div_code,
            'divergence_label': div_label,
        }
        existing = deduped.get(name)
        if existing is None or abs(net_yi) > abs(existing['net_yi']):
            deduped[name] = row

    rows = list(deduped.values())
    return rows, filtered_noise


def fetch_ths_sector_flows():
    """Fetch real-time Tonghuashun industry and concept fund flows sequentially.

    AKShare invokes `py_mini_racer.MiniRacer()` (V8) inside both calls to compute
    the Tonghuashun token. Concurrent V8 initialization across threads aborts
    `libmini_racer` on macOS, so both calls MUST run sequentially under a lock.
    Isolates partial failures so a concept-page error does not discard fresh industries.
    """
    import akshare as ak

    ind_df, con_df = None, None
    ind_err, con_err = None, None
    with _AK_FLOW_LOCK:
        try:
            ind_df = ak.stock_fund_flow_industry(symbol='即时')
        except Exception as exc:
            ind_err = exc
        try:
            con_df = ak.stock_fund_flow_concept(symbol='即时')
        except Exception as exc:
            con_err = exc
    if ind_df is None and con_df is None:
        raise ind_err or con_err or RuntimeError('THS sector flow unavailable')
    return ind_df, con_df


def _held_stock_positions(cfg):
    out = []
    for pos in (cfg or {}).get('positions') or ():
        if not isinstance(pos, dict) or (pos.get('quantity') or 0) <= 0:
            continue
        code = str(pos.get('code') or '').strip()
        if not re.fullmatch(r'[0-9]{6}', code):
            continue
        out.append({
            'code': code,
            'name': str(pos.get('name') or code),
            'type': str(pos.get('type') or 'stock'),
            'sector': str(pos.get('sector') or '').strip(),
        })
    return out


def resolve_holding_boards(output, cfg, *, now=None, load_key_fn=None, fetch_boards_fn=None):
    """Map current held stocks to Tonghuashun official industry & concepts with 24h local cache."""
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    held = _held_stock_positions(cfg)
    cache_path = out / BOARDS_CACHE_FILE
    cache = _read_json(cache_path, {})
    if not isinstance(cache, dict):
        cache = {}
    entries = cache.get('boards') if isinstance(cache.get('boards'), dict) else {}

    stock_codes = [p['code'] for p in held if p['type'] == 'stock']
    fresh_boards = {}
    missing = []
    for code in stock_codes:
        item = entries.get(code)
        ts = None
        if isinstance(item, dict) and item.get('updated_at'):
            try:
                ts = datetime.fromisoformat(str(item['updated_at'])).astimezone(CN)
            except ValueError:
                ts = None
        if isinstance(item, dict) and ts is not None and 0 <= (clock - ts).total_seconds() <= BOARD_CACHE_TTL_SECONDS:
            fresh_boards[code] = item
        else:
            missing.append(code)

    key_loader = load_key_fn or ths_reference.load_key
    boards_fetcher = fetch_boards_fn or ths_reference.fetch_stock_boards
    ths_connected = False
    board_source = 'cache' if fresh_boards else 'config'
    board_error = None

    try:
        key = key_loader()
    except Exception:
        key = None
        board_error = '本机同花顺 API Key 暂不可用，持仓板块使用缓存/配置回退。'

    if key:
        ths_connected = True
        if missing:
            try:
                fetched = boards_fetcher(key, missing)
                updated = False
                for code, info in (fetched or {}).items():
                    if not isinstance(info, dict):
                        continue
                    record = {
                        'thscode': info.get('thscode'),
                        'industry': info.get('industry'),
                        'industry_code': info.get('industry_code'),
                        'region': info.get('region'),
                        'concepts': list(info.get('concepts') or []),
                        'updated_at': clock.isoformat(timespec='seconds'),
                        'source': 'ths_fuyao',
                    }
                    entries[code] = record
                    fresh_boards[code] = record
                    updated = True
                if updated:
                    try:
                        _write_json(cache_path, {'updated_at': clock.isoformat(timespec='seconds'), 'boards': entries})
                    except OSError:
                        _LOGGER.warning('Failed to save Tonghuashun board cache')
                    board_source = 'ths_fuyao'
            except Exception as exc:
                board_error = str(exc) if isinstance(exc, ths_reference.ReferenceError) else '同花顺板块映射暂不可用，已回退缓存。'
        elif fresh_boards:
            board_source = 'ths_fuyao'

    # Fall back to stale cache or config.json sector if API unavailable
    result = {}
    for pos in held:
        code = pos['code']
        item = fresh_boards.get(code) or entries.get(code)
        if isinstance(item, dict) and (item.get('industry') or item.get('concepts')):
            result[code] = {
                'industry': item.get('industry') or pos['sector'] or None,
                'industry_code': item.get('industry_code'),
                'concepts': list(item.get('concepts') or []),
                'source': item.get('source') or 'cache',
            }
        else:
            result[code] = {
                'industry': pos['sector'] or None,
                'industry_code': None,
                'concepts': [],
                'source': 'config' if pos['sector'] else 'none',
            }
    if not held:
        board_source = 'ths_fuyao' if ths_connected else 'none'
    return {
        'boards': result,
        'ths_api_connected': ths_connected,
        'board_source': board_source,
        'board_error': board_error,
    }


def map_holdings_to_flows(cfg, boards_info, industry_rows, concept_rows):
    """Attach live industry & top-concept capital flows to each current holding."""
    held = _held_stock_positions(cfg)
    ind_by_name = {r['name']: r for r in industry_rows}
    con_by_name = {r['name']: r for r in concept_rows}

    inflow_rank = {r['name']: i + 1 for i, r in enumerate(sorted(industry_rows, key=lambda x: x['net_yi'], reverse=True)) if r['net_yi'] > 0}
    outflow_rank = {r['name']: i + 1 for i, r in enumerate(sorted(industry_rows, key=lambda x: x['net_yi'])) if r['net_yi'] < 0}

    boards = (boards_info or {}).get('boards') or {}
    holding_flows = {}
    holding_list = []

    for pos in held:
        code = pos['code']
        name = pos['name']
        b = boards.get(code) or {}
        industry = b.get('industry') or pos['sector'] or None
        ind_row = ind_by_name.get(industry) if industry else None

        matched_concepts = []
        for cname in b.get('concepts') or ():
            if is_noise_concept(cname):
                continue
            crow = con_by_name.get(cname)
            if crow:
                matched_concepts.append({
                    'name': crow['name'],
                    'net_yi': crow['net_yi'],
                    'change_pct': crow['change_pct'],
                    'delta_net_yi': crow.get('delta_net_yi'),
                    'divergence': crow.get('divergence'),
                    'divergence_label': crow.get('divergence_label') or '',
                })
        # Rank concepts by absolute capital flow magnitude so the most impactful themes appear first
        matched_concepts.sort(key=lambda x: abs(x['net_yi']), reverse=True)
        top_concepts = matched_concepts[:4]

        ind_net = ind_row['net_yi'] if ind_row else None
        ind_pct = ind_row['change_pct'] if ind_row else None
        ind_delta = ind_row.get('delta_net_yi') if ind_row else None
        ind_div = ind_row.get('divergence') if ind_row else None
        ind_div_label = ind_row.get('divergence_label') or '' if ind_row else ''

        worst_concept_net = min((c['net_yi'] for c in top_concepts), default=0.0)
        if ind_net is not None and (ind_net <= -25.0 or (ind_net <= -10.0 and (ind_pct or 0.0) <= -1.0)):
            risk_level = 'warning'
            risk_label = '板块大流出'
        elif ind_net is not None and ind_net >= 2.0 and (ind_pct is None or ind_pct >= 0):
            risk_level = 'positive'
            risk_label = '资金净流入'
        elif (ind_net is not None and ind_net <= -8.0) or ind_div == 'up_outflow' or worst_concept_net <= -150.0:
            risk_level = 'caution'
            risk_label = '资金偏弱/分歧'
        else:
            risk_level = 'neutral'
            risk_label = '资金平稳'

        parts = []
        if industry and ind_net is not None:
            pct_txt = f'({ind_pct:+.2f}%)' if ind_pct is not None else ''
            parts.append(f'{industry} {ind_net:+.2f}亿{pct_txt}')
            if ind_div_label:
                parts.append(ind_div_label)
        elif industry:
            parts.append(f'{industry}（暂未匹配实时资金）')
        else:
            parts.append('板块待映射')
        if top_concepts:
            c0 = top_concepts[0]
            parts.append(f'主关联概念 {c0["name"]} {c0["net_yi"]:+.2f}亿')

        entry = {
            'code': code,
            'name': name,
            'source': b.get('source') or 'none',
            'industry': industry,
            'industry_net_yi': ind_net,
            'industry_change_pct': ind_pct,
            'industry_delta_yi': ind_delta,
            'industry_divergence': ind_div,
            'industry_divergence_label': ind_div_label,
            'industry_rank_in': inflow_rank.get(industry) if industry else None,
            'industry_rank_out': outflow_rank.get(industry) if industry else None,
            'top_concepts': top_concepts,
            'risk_level': risk_level,
            'risk_label': risk_label,
            'summary': ' · '.join(parts),
        }
        holding_flows[code] = entry
        holding_list.append(entry)

    return holding_flows, holding_list


def _prev_snapshot_maps(prev_snapshot, clock: datetime):
    if not isinstance(prev_snapshot, dict) or prev_snapshot.get('status') != 'ready':
        return None, None, None
    asof = prev_snapshot.get('asof')
    if not asof:
        return None, None, None
    try:
        prev_dt = datetime.fromisoformat(str(asof)).astimezone(CN)
    except ValueError:
        return None, None, None
    if prev_dt.date() != clock.date():
        return None, None, None
    gap = (clock - prev_dt).total_seconds()
    if not (DELTA_MIN_SECONDS <= gap <= DELTA_MAX_SECONDS):
        return None, None, None
    ind_map = prev_snapshot.get('_industry_net_map')
    con_map = prev_snapshot.get('_concept_net_map')
    return (
        ind_map if isinstance(ind_map, dict) else None,
        con_map if isinstance(con_map, dict) else None,
        int(round(gap)),
    )


def build_sector_flow_snapshot(
    output,
    cfg,
    ind_raw,
    con_raw,
    *,
    now=None,
    prev_snapshot=None,
    load_key_fn=None,
    fetch_boards_fn=None,
):
    """Build normalized, JSON-serializable sector fund flow snapshot with holding mappings."""
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    prev_ind_map, prev_con_map, delta_window = _prev_snapshot_maps(prev_snapshot, clock)

    ind_rows, _ = normalize_flow_rows(ind_raw, 'industry', filter_noise=False, prev_net_map=prev_ind_map)
    con_rows, filtered_noise = normalize_flow_rows(con_raw, 'concept', filter_noise=True, prev_net_map=prev_con_map)

    if not ind_rows and not con_rows:
        return {
            'status': 'unavailable',
            'asof': clock.isoformat(timespec='seconds'),
            'stale': True,
            'error': '同花顺实时板块资金流返回为空。',
            'source': '同花顺即时资金流',
            'board_source': 'none',
            'ths_api_connected': False,
            'note': METHODOLOGY_NOTE,
            'industries_inflow': [],
            'industries_outflow': [],
            'industries_divergence': [],
            'concepts_inflow': [],
            'concepts_outflow': [],
            'concepts_divergence': [],
            'holding_flows': {},
            'holding_list': [],
            'alert_settings': normalize_alert_settings((cfg or {}).get('sector_flow_alerts')),
            'alerts_today': load_today_alerts(out, now=clock),
        }

    boards_info = resolve_holding_boards(
        out, cfg, now=clock, load_key_fn=load_key_fn, fetch_boards_fn=fetch_boards_fn,
    )
    holding_flows, holding_list = map_holdings_to_flows(cfg, boards_info, ind_rows, con_rows)

    ind_inflow = sorted([r for r in ind_rows if r['net_yi'] > 0], key=lambda x: x['net_yi'], reverse=True)[:10]
    ind_outflow = sorted([r for r in ind_rows if r['net_yi'] < 0], key=lambda x: x['net_yi'])[:10]
    ind_div = sorted([r for r in ind_rows if r['divergence']], key=lambda x: abs(x['net_yi']), reverse=True)[:8]

    con_inflow = sorted([r for r in con_rows if r['net_yi'] > 0], key=lambda x: x['net_yi'], reverse=True)[:10]
    con_outflow = sorted([r for r in con_rows if r['net_yi'] < 0], key=lambda x: x['net_yi'])[:10]
    con_div = sorted([r for r in con_rows if r['divergence']], key=lambda x: abs(x['net_yi']), reverse=True)[:8]

    return {
        'status': 'ready',
        'asof': clock.isoformat(timespec='seconds'),
        'stale': False,
        'error': boards_info.get('board_error'),
        'source': f'同花顺即时资金流（{len(ind_rows)} 行业 / {len(con_rows)} 主题概念）',
        'board_source': boards_info.get('board_source') or 'none',
        'ths_api_connected': bool(boards_info.get('ths_api_connected')),
        'note': METHODOLOGY_NOTE,
        'delta_window_seconds': delta_window,
        'industry_total': len(ind_rows),
        'concept_total': len(con_rows),
        'filtered_noise_count': filtered_noise,
        'industries_inflow': ind_inflow,
        'industries_outflow': ind_outflow,
        'industries_divergence': ind_div,
        'concepts_inflow': con_inflow,
        'concepts_outflow': con_outflow,
        'concepts_divergence': con_div,
        'holding_flows': holding_flows,
        'holding_list': holding_list,
        'alert_settings': normalize_alert_settings((cfg or {}).get('sector_flow_alerts')),
        'alerts_today': load_today_alerts(out, now=clock),
        '_industry_net_map': {r['name']: r['net_yi'] for r in ind_rows},
        '_concept_net_map': {r['name']: r['net_yi'] for r in con_rows},
        '_all_industries': ind_rows,
        '_all_concepts_slim': [
            {
                'name': r['name'], 'net_yi': r['net_yi'], 'change_pct': r['change_pct'],
                'delta_net_yi': r.get('delta_net_yi'), 'divergence': r.get('divergence'),
                'divergence_label': r.get('divergence_label') or '',
            }
            for r in con_rows
        ],
    }


def public_snapshot(snapshot, output=None, cfg=None, *, now=None):
    """Strip internal lookup maps before returning over HTTP API."""
    if not isinstance(snapshot, dict):
        return None
    clean = {k: v for k, v in snapshot.items() if not k.startswith('_')}
    if cfg is not None:
        clean['alert_settings'] = normalize_alert_settings(cfg.get('sector_flow_alerts'))
    if output is not None:
        clean['alerts_today'] = load_today_alerts(output, now=now)
    return clean


def sector_snapshot_fresh(snapshot, clock):
    from quote_health import parse_provider_time

    if not isinstance(snapshot, dict) or snapshot.get('status') != 'ready' or snapshot.get('stale'):
        return False
    stamp = parse_provider_time(snapshot.get('asof'))
    return bool(stamp and stamp.astimezone(CN).date() == clock.astimezone(CN).date()
                and 0 <= (clock - stamp).total_seconds() <= 180)


def load_saved_snapshot(output):
    data = _read_json(Path(output) / SNAPSHOT_FILE, None)
    return data if isinstance(data, dict) else None


def save_snapshot(output, snapshot):
    _write_json(Path(output) / SNAPSHOT_FILE, snapshot)


def load_today_alerts(output, *, now=None):
    clock = (now or datetime.now(CN)).astimezone(CN)
    day_str = clock.date().isoformat()
    data = _read_json(Path(output) / ALERTS_LOG_FILE, {'date': day_str, 'items': []})
    if not isinstance(data, dict) or data.get('date') != day_str:
        return []
    items = data.get('items')
    return items if isinstance(items, list) else []


def _record_today_alert(output, alert_item, *, now=None):
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    day_str = clock.date().isoformat()
    items = load_today_alerts(out, now=clock)
    items.append(alert_item)
    _write_json(out / ALERTS_LOG_FILE, {'date': day_str, 'items': items[-40:]})


def evaluate_sector_flow_alerts(snapshot, cfg=None, *, now=None):
    """Evaluate holding-sector outflow & hot-sector inflow anomalies from a live snapshot.

    Returns a list of structured alert specs ready for deduplicated WeChat dispatch.
    """
    if not isinstance(snapshot, dict) or snapshot.get('status') != 'ready' or snapshot.get('stale'):
        return []
    settings = normalize_alert_settings(
        (cfg or {}).get('sector_flow_alerts') or snapshot.get('alert_settings')
    )
    if not settings.get('enabled', True):
        return []

    clock = (now or datetime.now(CN)).astimezone(CN)
    day_str = clock.date().isoformat()
    alerts = []

    # 1) Holding-sector heavy net outflow warnings (grouped by industry so shared-sector holdings alert once)
    hold_thresh = settings['holding_outflow_yi']
    tiers_out = [
        (round(hold_thresh * 3.0, 1), f'{int(round(hold_thresh * 3.0))}亿'),
        (round(hold_thresh * 2.0, 1), f'{int(round(hold_thresh * 2.0))}亿'),
        (hold_thresh, f'{int(round(hold_thresh))}亿'),
    ]
    by_industry = {}
    for item in snapshot.get('holding_list') or ():
        ind = item.get('industry')
        net = item.get('industry_net_yi')
        if not ind or net is None or net > -hold_thresh:
            continue
        by_industry.setdefault(ind, {'net_yi': net, 'change_pct': item.get('industry_change_pct'),
                                     'divergence_label': item.get('industry_divergence_label') or '',
                                     'delta_yi': item.get('industry_delta_yi'),
                                     'stocks': []})
        by_industry[ind]['stocks'].append(f"{item['name']}({item['code']})")

    for ind, info in sorted(by_industry.items(), key=lambda kv: kv[1]['net_yi']):
        net = info['net_yi']
        tier_label = None
        for cutoff, label in tiers_out:
            if net <= -cutoff:
                tier_label = label
                break
        if not tier_label:
            continue
        pct_val = info.get('change_pct')
        pct_str = f'{pct_val:+.2f}%' if pct_val is not None else '—'
        stocks_str = '、'.join(info['stocks'])
        div_note = f"；盘中呈现「{info['divergence_label']}」" if info.get('divergence_label') else ''
        delta_note = f"（短时变化 {info['delta_yi']:+.2f}亿）" if info.get('delta_yi') is not None else ''
        alerts.append({
            'kind': 'holding_outflow',
            'priority': 'high',
            'category': 'trade-alert',
            'sector': ind,
            'net_yi': net,
            'change_pct': pct_val,
            'dedup_key': f'sector_hold_out|{day_str}|{ind}|{tier_label}',
            'title': f'衡势 · 【持仓板块流出预警】{ind}',
            'subtitle': f'{clock:%H:%M} · 净流出 {abs(net):.2f}亿（涨跌 {pct_str}）',
            'body': (
                f'涉及持仓：{stocks_str}\n'
                f'同花顺「{ind}」行业实时大资金净额 {net:+.2f} 亿{delta_note}，板块涨跌 {pct_str}{div_note}。\n'
                f'建议：暂勿仅凭资金流盘中恐慌操作，但请在 14:35–14:55 尾盘重点核对上述持仓承接与固定止损位。\n'
                f'口径：同花顺盘中大单估算参考，非自动委托指令。'
            ),
        })

    # 2) Hot industry strong net inflow & short-term surge alerts
    ind_thresh = settings['hot_industry_inflow_yi']
    surge_thresh = settings['surge_delta_yi']
    for row in snapshot.get('industries_inflow') or ():
        name = row.get('name')
        net = row.get('net_yi')
        pct_val = row.get('change_pct')
        delta = row.get('delta_net_yi')
        if not name or net is None:
            continue
        pct_str = f'{pct_val:+.2f}%' if pct_val is not None else '—'
        leader = f"{row.get('leader_name') or '—'}({row.get('leader_pct'):+.2f}%)" if row.get('leader_pct') is not None else (row.get('leader_name') or '—')

        if net >= ind_thresh and (pct_val is None or pct_val >= 0.8):
            tier_label = f'{int(round(ind_thresh * 2.5))}亿' if net >= ind_thresh * 2.5 else f'{int(round(ind_thresh))}亿'
            alerts.append({
                'kind': 'hot_industry_inflow',
                'priority': 'normal',
                'category': 'market-activity',
                'sector': name,
                'net_yi': net,
                'change_pct': pct_val,
                'dedup_key': f'sector_hot_ind|{day_str}|{name}|{tier_label}',
                'title': f'衡势 · 【热门行业资金流入】{name}',
                'subtitle': f'{clock:%H:%M} · 净流入 +{net:.2f}亿（{pct_str}）',
                'body': (
                    f'同花顺「{name}」行业实时净流入 +{net:.2f} 亿，涨幅 {pct_str}，领涨股 {leader}。\n'
                    f'口径：同花顺盘中大单估算参考，仅作热点跟踪、不作为追高买入依据。'
                ),
            })
        elif delta is not None and delta >= surge_thresh and net >= 3.0 and (pct_val is None or pct_val >= 0.5):
            alerts.append({
                'kind': 'industry_surge',
                'priority': 'normal',
                'category': 'market-activity',
                'sector': name,
                'net_yi': net,
                'change_pct': pct_val,
                'dedup_key': f'sector_surge_ind|{day_str}|{name}',
                'title': f'衡势 · 【板块资金短时加速】{name}',
                'subtitle': f'{clock:%H:%M} · 短时增量 +{delta:.2f}亿 / 累计 +{net:.2f}亿',
                'body': (
                    f'同花顺「{name}」行业短时资金加速流入 +{delta:.2f} 亿，当前累计净额 +{net:.2f} 亿，板块涨跌 {pct_str}，领涨股 {leader}。\n'
                    f'口径：同花顺盘中大单估算参考，注意识别脉冲拉升与持续性。'
                ),
            })

    # 3) Hot thematic concept strong inflow alerts (noise already filtered)
    con_thresh = settings['hot_concept_inflow_yi']
    for row in snapshot.get('concepts_inflow') or ():
        name = row.get('name')
        net = row.get('net_yi')
        pct_val = row.get('change_pct')
        if not name or net is None or is_noise_concept(name):
            continue
        if net >= con_thresh and (pct_val is None or pct_val >= 1.0):
            tier_label = f'{int(round(con_thresh * 2.5))}亿' if net >= con_thresh * 2.5 else f'{int(round(con_thresh))}亿'
            pct_str = f'{pct_val:+.2f}%' if pct_val is not None else '—'
            leader = f"{row.get('leader_name') or '—'}({row.get('leader_pct'):+.2f}%)" if row.get('leader_pct') is not None else (row.get('leader_name') or '—')
            alerts.append({
                'kind': 'hot_concept_inflow',
                'priority': 'normal',
                'category': 'market-activity',
                'sector': name,
                'net_yi': net,
                'change_pct': pct_val,
                'dedup_key': f'sector_hot_con|{day_str}|{name}|{tier_label}',
                'title': f'衡势 · 【热门概念资金流入】{name}',
                'subtitle': f'{clock:%H:%M} · 净流入 +{net:.2f}亿（{pct_str}）',
                'body': (
                    f'同花顺「{name}」概念实时净流入 +{net:.2f} 亿，涨幅 {pct_str}，领涨股 {leader}。\n'
                    f'口径：已过滤宽基噪音，仅作题材资金跟踪参考。'
                ),
            })

    return alerts


def dispatch_sector_flow_alerts(output, cfg, snapshot, *, now=None, send_desktop=None):
    """Push deduplicated intraday sector-flow alerts into the WeChat bot queue."""
    from wechat_queue import enqueue_wechat_notice, wechat_preferences

    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    if clock.weekday() >= 5:
        return 0
    # Only emit intraday alerts during live A-share trading hours (09:30-11:30, 13:00-15:00)
    t = clock.time()
    if not ((time(9, 30) <= t <= time(11, 30)) or (time(13, 0) <= t <= time(15, 0))):
        return 0

    settings = normalize_alert_settings((cfg or {}).get('sector_flow_alerts'))
    if not settings.get('enabled', True):
        return 0
    allow_hot_wechat = wechat_preferences(cfg)['include_hot_sectors']

    candidates = evaluate_sector_flow_alerts(snapshot, cfg, now=clock)
    if not candidates:
        return 0

    today_log = load_today_alerts(out, now=clock)
    hot_sent_today = sum(1 for item in today_log if item.get('kind') != 'holding_outflow')
    max_hot = settings['max_hot_alerts_per_day']
    sound = ((cfg or {}).get('execution_preferences') or {}).get('native_sound') is True
    close_cutoff = clock.replace(hour=15, minute=5, second=0, microsecond=0)
    expires_at = min(clock + timedelta(minutes=15), close_cutoff).isoformat()

    dispatched = 0
    for alert in candidates:
        is_hot = alert['kind'] != 'holding_outflow'
        if is_hot and (not allow_hot_wechat or hot_sent_today >= max_hot):
            continue
        published = enqueue_wechat_notice(
            out,
            alert['category'],
            alert['title'],
            alert['subtitle'],
            alert['body'],
            dedup_key=alert['dedup_key'],
            expires_at=expires_at,
            now=clock,
        )
        if published:
            dispatched += 1
            if is_hot:
                hot_sent_today += 1
            _record_today_alert(out, {
                'at': clock.isoformat(timespec='seconds'),
                'kind': alert['kind'],
                'category': alert['category'],
                'sector': alert['sector'],
                'net_yi': alert['net_yi'],
                'change_pct': alert['change_pct'],
                'title': alert['title'],
                'subtitle': alert['subtitle'],
            }, now=clock)
            if send_desktop:
                try:
                    send_desktop(alert['title'], alert['subtitle'], alert['body'], sound=sound)
                except Exception:
                    _LOGGER.warning('Desktop notification failed for sector flow alert')
    return dispatched


def refresh_sector_fund_flow(
    output,
    cfg,
    *,
    force=False,
    now=None,
    fetch_flows_fn=None,
    load_key_fn=None,
    fetch_boards_fn=None,
    dispatch_alerts=False,
    send_desktop=None,
):
    """Synchronously refresh or return cached snapshot (throttled for web API calls)."""
    global _LAST_MANUAL_MONOTONIC
    out = Path(output)
    clock = (now or datetime.now(CN)).astimezone(CN)
    saved = load_saved_snapshot(out)

    # Check whether saved snapshot is fresh enough
    if saved and saved.get('status') == 'ready' and not force:
        try:
            age = (clock - datetime.fromisoformat(str(saved['asof'])).astimezone(CN)).total_seconds()
        except (ValueError, KeyError):
            age = 1e9
        if 0 <= age <= INTERVAL_SECONDS:
            # Re-map holdings in case positions changed without re-fetching flows
            if saved.get('_all_industries') is not None and cfg is not None:
                boards_info = resolve_holding_boards(
                    out, cfg, now=clock, load_key_fn=load_key_fn, fetch_boards_fn=fetch_boards_fn,
                )
                h_flows, h_list = map_holdings_to_flows(
                    cfg, boards_info, saved['_all_industries'], saved.get('_all_concepts_slim') or [],
                )
                saved = {
                    **saved,
                    'holding_flows': h_flows,
                    'holding_list': h_list,
                    'ths_api_connected': bool(boards_info.get('ths_api_connected')),
                    'board_source': boards_info.get('board_source') or saved.get('board_source'),
                }
            return saved

    with _REFRESH_LOCK:
        # Cross-process file lock prevents web + intraday_monitor from hammering THS simultaneously.
        out.mkdir(parents=True, exist_ok=True)
        lock_path = out / LOCK_FILE
        backoff_path = out / BACKOFF_FILE
        with lock_path.open('a', encoding='utf-8') as lock_fd:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Re-read disk snapshot under lock in case another thread/process just refreshed it.
            latest_saved = load_saved_snapshot(out)
            if latest_saved and latest_saved.get('status') == 'ready':
                saved = latest_saved
                if not force:
                    try:
                        age = (clock - datetime.fromisoformat(str(saved['asof'])).astimezone(CN)).total_seconds()
                    except (ValueError, KeyError):
                        age = 1e9
                    if 0 <= age <= INTERVAL_SECONDS:
                        return saved

            # Respect shared cross-process error backoff on non-forced calls.
            if not force and saved and saved.get('status') == 'ready':
                backoff_state = _read_json(backoff_path, {})
                failed_at = backoff_state.get('failed_at') if isinstance(backoff_state, dict) else None
                if failed_at:
                    try:
                        fail_age = (clock - datetime.fromisoformat(str(failed_at)).astimezone(CN)).total_seconds()
                        if 0 <= fail_age < ERROR_BACKOFF_SECONDS:
                            return {**saved, 'stale': True, 'error': '同花顺实时板块资金流暂时限流退避中，已显示最近一次快照。'}
                    except ValueError:
                        pass

            mono = monotonic()
            if force and saved and saved.get('status') == 'ready' and (mono - _LAST_MANUAL_MONOTONIC) < MANUAL_COOLDOWN_SECONDS:
                return saved
            _LAST_MANUAL_MONOTONIC = mono
            fetcher = fetch_flows_fn or fetch_ths_sector_flows
            try:
                ind_raw, con_raw = fetcher()
                # Preserve previous industry or concept rows if one side partially failed.
                if ind_raw is None and saved and saved.get('_all_industries'):
                    ind_raw = [
                        {'行业': r['name'], '行业指数': r.get('index_val', r.get('index_value')), '行业-涨跌幅': r.get('change_pct'),
                         '流入资金': r.get('inflow_yi'), '流出资金': r.get('outflow_yi'), '净额': r.get('net_yi'),
                         '公司家数': r.get('company_count'), '领涨股': r.get('leader_name'), '领涨股-涨跌幅': r.get('leader_pct')}
                        for r in saved['_all_industries']
                    ]
                if con_raw is None and saved and saved.get('_all_concepts_slim'):
                    con_raw = [
                        {'行业': r['name'], '行业-涨跌幅': r.get('change_pct'), '净额': r.get('net_yi')}
                        for r in saved['_all_concepts_slim']
                    ]
                snap = build_sector_flow_snapshot(
                    out, cfg, ind_raw, con_raw,
                    now=clock, prev_snapshot=saved,
                    load_key_fn=load_key_fn, fetch_boards_fn=fetch_boards_fn,
                )
                if snap.get('status') == 'ready':
                    save_snapshot(out, snap)
                    try:
                        backoff_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if dispatch_alerts:
                        dispatch_sector_flow_alerts(out, cfg, snap, now=clock, send_desktop=send_desktop)
                        snap['alerts_today'] = load_today_alerts(out, now=clock)
                    return snap
            except Exception as exc:
                _LOGGER.warning('Real-time sector fund flow fetch failed: %s: %s', type(exc).__name__, str(exc)[:160])
                try:
                    _write_json(backoff_path, {'failed_at': clock.isoformat(timespec='seconds'), 'error': type(exc).__name__})
                except OSError:
                    pass
                if saved and saved.get('status') == 'ready':
                    return {**saved, 'stale': True, 'error': '同花顺实时板块资金流暂时刷新失败，已显示最近一次快照。'}
                return {
                    'status': 'unavailable',
                    'asof': clock.isoformat(timespec='seconds'),
                    'stale': True,
                    'error': '暂时无法读取同花顺实时板块资金流，请稍后重试。',
                    'source': '同花顺即时资金流',
                    'board_source': 'none',
                    'ths_api_connected': False,
                    'note': METHODOLOGY_NOTE,
                    'industries_inflow': [],
                    'industries_outflow': [],
                    'industries_divergence': [],
                    'concepts_inflow': [],
                    'concepts_outflow': [],
                    'concepts_divergence': [],
                    'holding_flows': {},
                    'holding_list': [],
                    'alert_settings': normalize_alert_settings((cfg or {}).get('sector_flow_alerts')),
                    'alerts_today': load_today_alerts(out, now=clock),
                }
    return saved


def compact_holding_summary(snapshot):
    """Return a lightweight holding-sector-flow payload safe to embed in intraday_state.json."""
    if not isinstance(snapshot, dict) or snapshot.get('status') != 'ready':
        return None
    flows = {}
    for code, item in (snapshot.get('holding_flows') or {}).items():
        flows[code] = {
            'industry': item.get('industry'),
            'industry_net_yi': item.get('industry_net_yi'),
            'industry_change_pct': item.get('industry_change_pct'),
            'industry_divergence': item.get('industry_divergence'),
            'industry_divergence_label': item.get('industry_divergence_label') or '',
            'risk_level': item.get('risk_level'),
            'risk_label': item.get('risk_label'),
            'source': item.get('source'),
            'top_concepts': (item.get('top_concepts') or [])[:3],
            'summary': item.get('summary') or '',
        }
    return {
        'asof': snapshot.get('asof'),
        'stale': bool(snapshot.get('stale')),
        'ths_api_connected': bool(snapshot.get('ths_api_connected')),
        'board_source': snapshot.get('board_source'),
        'holding_flows': flows,
    }


class SectorFundFlowMonitor:
    """Non-blocking background poller for intraday_monitor.py (never delays primary quotes)."""

    def __init__(self, *, fetch_flows_fn=None, load_key_fn=None, fetch_boards_fn=None):
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='sector-fund-flow')
        self._future = None
        self._cache = None
        self._next_fetch = 0.0
        self._fetch_flows_fn = fetch_flows_fn
        self._load_key_fn = load_key_fn
        self._fetch_boards_fn = fetch_boards_fn

    def _run_fetch(self, output, cfg, *, dispatch_alerts, send_desktop, now):
        saved = self._cache or load_saved_snapshot(output)
        fetcher = self._fetch_flows_fn or fetch_ths_sector_flows
        ind_raw, con_raw = fetcher()
        snap = build_sector_flow_snapshot(
            output, cfg, ind_raw, con_raw,
            now=now, prev_snapshot=saved,
            load_key_fn=self._load_key_fn, fetch_boards_fn=self._fetch_boards_fn,
        )
        if snap.get('status') == 'ready':
            save_snapshot(output, snap)
            if dispatch_alerts:
                dispatch_sector_flow_alerts(output, cfg, snap, now=now, send_desktop=send_desktop)
                snap['alerts_today'] = load_today_alerts(output, now=now)
        return snap

    def tick(self, output, cfg, *, active=False, notify=False, cal_ok=False, now=None, send_desktop=None):
        """Schedule an async refresh when due and immediately return the latest compact holding summary."""
        out = Path(output)
        clock = (now or datetime.now(CN)).astimezone(CN)
        mono = monotonic()

        if self._future is not None and self._future.done():
            fut = self._future
            self._future = None
            try:
                res = fut.result()
                if isinstance(res, dict) and res.get('status') == 'ready':
                    self._cache = res
                else:
                    self._next_fetch = mono + ERROR_BACKOFF_SECONDS
            except Exception:
                _LOGGER.warning('Background sector fund flow worker failed')
                self._next_fetch = mono + ERROR_BACKOFF_SECONDS

        if self._cache is None:
            saved = load_saved_snapshot(out)
            if isinstance(saved, dict) and saved.get('status') == 'ready':
                self._cache = saved

        if active and cal_ok and self._future is None and mono >= self._next_fetch:
            self._next_fetch = mono + INTERVAL_SECONDS
            self._future = self._pool.submit(
                self._run_fetch,
                out,
                cfg,
                dispatch_alerts=bool(notify and active and cal_ok),
                send_desktop=send_desktop,
                now=clock,
            )

        return compact_holding_summary(self._cache)


_INDUSTRY_ALIASES = {
    '半导体': '半导体',
    '半导体及元件': '半导体',
    '软件开发': '软件开发',
    '计算机应用': '软件开发',
    'it服务': '软件开发',
    '计算机设备': '计算机设备',
    '通信设备': '通信设备',
    '通信服务': '通信服务',
    '消费电子': '消费电子',
    '光学光电子': '光学光电子',
    '电子元件': '元件',
    '元件': '元件',
    '电网设备': '电网设备',
    '电源设备': '电源设备',
    '光伏设备': '光伏设备',
    '风电设备': '风电设备',
    '电池': '电池',
    '能源金属': '能源金属',
    '小金属': '小金属',
    '贵金属': '贵金属',
    '工业金属': '工业金属',
    '有色冶炼加工': '工业金属',
    '化学制品': '化学制品',
    '化学原料': '化学原料',
    '化学制药': '化学制药',
    '生物制品': '生物制品',
    '医疗器械': '医疗器械',
    '中药': '中药',
    '汽车整车': '汽车整车',
    '汽车零部件': '汽车零部件',
    '酿酒行业': '白酒',
    '白酒': '白酒',
    '国防军工': '国防军工',
    '军工装备': '国防军工',
    '军工电子': '国防军工',
    '航空装备': '国防军工',
    '证券': '证券',
    '银行': '银行',
    '保险': '保险',
    '多元金融': '多元金融',
    '通用设备': '通用设备',
    '专用设备': '专用设备',
    '自动化设备': '自动化设备',
    '工程机械': '工程机械',
    '电力': '电力',
    '煤炭开采': '煤炭',
    '煤炭开采加工': '煤炭',
    '煤炭行业': '煤炭',
    '石油加工贸易': '油气',
    '油气开采及服务': '油气',
    '石油行业': '油气',
    '房地产开发': '房地产',
    '房地产': '房地产',
    '传媒': '传媒',
    '游戏': '游戏',
    '文化传媒': '传媒',
    '玻璃玻纤': '建筑材料',
    '建筑材料': '建筑材料',
}


def canonical_industry_name(name: str | None) -> str:
    """Normalize Eastmoney / THS industry names to improve cross-source sector matching."""
    text = str(name or '').strip()
    if not text:
        return ''
    low = text.lower()
    if low in _INDUSTRY_ALIASES:
        return _INDUSTRY_ALIASES[low]
    trimmed = text.removesuffix('行业').removesuffix('Ⅱ').removesuffix('Ⅲ').strip()
    return _INDUSTRY_ALIASES.get(trimmed.lower(), trimmed)
