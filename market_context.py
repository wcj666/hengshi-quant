"""Read-only pre-open auction and global indices. Fails closed on stale/ambiguous timestamps.

A-share pre-open minute bars are not the official exchange opening auction feed.
Every display value carries source timestamp and quality label. No pre-open risk trading triggers.
"""
from __future__ import annotations
import csv
import datetime as dt
import io
import json
import math
import os
from pathlib import Path
import secrets
from threading import Event, Lock, Thread
from time import monotonic
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo

import requests

CST=ZoneInfo('Asia/Shanghai')
MARKETS={
 'SP500':{'name':'标普500','region':'US','keywords':['标普500','标普 500','S&P 500','S&P500','标准普尔500'],'codes':['SPX','SP500']},
 'NASDAQ':{'name':'纳斯达克综合','region':'US','keywords':['纳斯达克综合','纳斯达克指数','纳斯达克','NASDAQ COMPOSITE'],'codes':['IXIC','COMP']},
 'DOW':{'name':'道琼斯','region':'US','keywords':['道琼斯工业','道琼斯指数','道琼斯','道指'],'codes':['DJI','DJIA']},
 'NIKKEI':{'name':'日经225','region':'JP','keywords':['日经225','日经 225','日经平均','NIKKEI225'],'codes':['N225','NI225']},
 'TOPIX':{'name':'日本TOPIX','region':'JP','keywords':['东证股价','TOPIX'],'codes':['TOPIX']},
 'KOSPI':{'name':'韩国KOSPI','region':'KR','keywords':['韩国综合','韩国KOSPI','KOSPI','韩国股价综合'],'codes':['KOSPI']},
 'KOSDAQ':{'name':'韩国KOSDAQ','region':'KR','keywords':['韩国创业板','KOSDAQ'],'codes':['KOSDAQ']},
}
TZ={'US':ZoneInfo('America/New_York'),'JP':ZoneInfo('Asia/Tokyo'),'KR':ZoneInfo('Asia/Seoul')}


def num(value):
    try:
        x=float(value)
        return x if math.isfinite(x) else None
    except (ValueError, TypeError):return None


def parse_time(value,region):
    if value is None:return None
    if isinstance(value,dt.datetime):t=value
    else:
        raw=str(value).strip().replace('/','-')
        try:t=dt.datetime.fromisoformat(raw)
        except ValueError:return None
    if t.tzinfo is None:t=t.replace(tzinfo=TZ[region])
    return t.astimezone(dt.timezone.utc)


def match_index(name,code):
    name=str(name).upper().replace(' ','')
    code=str(code).upper().strip()
    # Distinguish broad indexes from NASDAQ100 and KOSPI200 to avoid false comparisons.
    if '纳斯达克100' in name or 'NASDAQ100' in name or code in ('NDX','NAS100'):return None
    if 'KOSPI200' in name or '韩国200' in name or code=='KOSPI200':return None
    # Exact codes are only accepted for indexes with unambiguous symbols.
    for k,meta in MARKETS.items():
        if code in meta['codes']:return k
    for k,meta in MARKETS.items():
        if any(kw.upper().replace(' ','') in name for kw in meta['keywords']):return k
    return None


def parse_global(frame, now):
    """Return named market rows; accept only records with usable source timestamp.
       US: most recent *completed* regular session in NY; JP/KR: current local day.
    """
    now=now.astimezone(dt.timezone.utc)
    result={}
    for _,r in frame.iterrows():
        key=match_index(r.get('名称',''),r.get('代码',''))
        if not key:continue
        meta=MARKETS[key];region=meta['region']
        stamp=parse_time(r.get('最新行情时间'),region)
        price=num(r.get('最新价'));pct=num(r.get('涨跌幅'))
        if not stamp or not price or price<=0 or pct is None or stamp>now+dt.timedelta(minutes=5):continue
        local=stamp.astimezone(TZ[region]);localnow=now.astimezone(TZ[region])
        age=(now-stamp).total_seconds()/60
        if region=='US':
            # A-share early morning occurs well after NY cash close. Ignore still-open US cash sessions.
            completed=(local.hour>=16 or local.date()<localnow.date())
            good=completed and age<=6*24*60 and local.date()<=localnow.date()
            label='美股最近已完成交易日收盘' if good else '美股时点不符合已完成交易日'
        else:
            good=local.date()==localnow.date() and age<=35
            label='日韩当日行情（可能延迟）' if good else '日韩数据过期或休市'
        row={'key':key,'name':meta['name'],'region':region,'price':round(price,3),'pct':round(pct,3),
             'source_time':local.isoformat(timespec='seconds'),'source_timezone':str(TZ[region]),
             'source_age_minutes':round(age,1),'usable':bool(good),'quality':label}
        # Preserve the newest update for duplicate names/codes.
        old=result.get(key)
        if not old or row['source_time']>old['source_time']:result[key]=row
    # Return all slots so users can distinguish unavailable data from zero change.
    rows=[]
    for key,meta in MARKETS.items():
        rows.append(result.get(key,{'key':key,'name':meta['name'],'region':meta['region'],
            'price':None,'pct':None,'source_time':None,'usable':False,'quality':'未找到带有效时间的行情'}))
    return rows


def get_global(now):
    """AKShare's global-index snapshot: one request for US+JP+KR, no invented fallback."""
    try:
        import akshare as ak
        frame=ak.index_global_spot_em()
        if frame is None or frame.empty:raise ValueError('全球指数快照为空')
        for col in ('名称','最新价','涨跌幅','最新行情时间'):
            if col not in frame.columns:raise ValueError('全球指数缺少字段 '+col)
        return {'source':'AKShare / 东方财富全球指数','rows':parse_global(frame,now),
            'fetched_at':now.isoformat(timespec='seconds'),'error':None}
    except Exception as e:
        return {'source':'AKShare / 东方财富全球指数','rows':parse_global(__import__('pandas').DataFrame([]),now),
                'fetched_at':now.isoformat(timespec='seconds'),'error':f'{type(e).__name__}: {e}'}


def current_auction_phase(now):
    t=now.astimezone(CST)
    if t.weekday()>=5:return 'closed'
    minutes=t.hour*60+t.minute
    if 555<=minutes<560:return 'cancellable' # 09:15-09:20
    if 560<=minutes<565:return 'locked'      # 09:20-09:25
    if 565<=minutes<570:return 'confirmation'# 09:25-09:30; no auction orders being accepted
    return 'closed'


def parse_auction(frame,code,name,now,previous_close=None):
    now=now.astimezone(CST)
    if frame is None or frame.empty or '时间' not in frame.columns:
        return {'code':code,'name':name,'price':None,'source_time':None,'usable':False,'quality':'无有效盘前分钟数据'}
    candidates=[]
    for _,r in frame.iterrows():
        try:
            at=dt.datetime.fromisoformat(str(r['时间']).strip().replace('/','-'))
            if at.tzinfo is None:at=at.replace(tzinfo=CST)
            at=at.astimezone(CST)
        except (ValueError,TypeError):continue
        if at.date()!=now.date() or at.time()<dt.time(9,15) or at.time()>dt.time(9,26) or at>now+dt.timedelta(seconds=20):continue
        price=num(r.get('收盘'))
        if not price or price<=0:continue
        candidates.append((at,price,r))
    if not candidates:
        return {'code':code,'name':name,'price':None,'source_time':None,'usable':False,'quality':'数据源尚未返回今天的竞价分钟线'}
    at,price,r=max(candidates,key=lambda x:x[0])
    age=(now-at).total_seconds()/60
    # At 09:25/26 the upstream time label may encode auction result; do not claim official status.
    is_final_hint=at.time()>=dt.time(9,25)
    usable=age<=5
    pct=(price/previous_close-1)*100 if previous_close and previous_close>0 else None
    return {'code':code,'name':name,'price':round(price,3),'source_time':at.isoformat(timespec='seconds'),
        'usable':usable,'quality':('源时间已过期' if not usable else '9:25后参考行情（非交易所认证结果）' if is_final_hint else '竞价参考价格（非实际成交）'),
        'source':'AKShare stock_zh_a_hist_pre_min_em','previous_close':previous_close,
        'indicative_change_pct':round(pct,2) if pct is not None else None,
        'auction_volume_lots':None,'matching_volume_verified':False,
        'status':'结果观察' if is_final_hint else '动态参考'}


def get_auction(cfg,now,limit=12):
    """Only watchlist+positions to avoid hammering upstream per-stock endpoint."""
    allcodes={str(x['code']).zfill(6):x['name'] for x in cfg.get('positions',[]) if x.get('code') and x.get('type')=='stock'}
    allcodes.update({str(x['code']).zfill(6):x['name'] for x in cfg.get('watchlist',[]) if x.get('code')})
    items=list(allcodes.items())[:limit]
    if current_auction_phase(now)=='closed':return {'rows':[],'errors':[],'limited':len(allcodes)>limit,'count':0}
    try:import akshare as ak
    except Exception as e:return {'rows':[],'errors':[str(e)],'limited':False,'count':0}
    rows=[];errors=[]
    def pull(item):
        code,name=item
        f=ak.stock_zh_a_hist_pre_min_em(symbol=code,start_time='09:15:00',end_time='09:27:00')
        return parse_auction(f,code,name,now)
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures={pool.submit(pull,item):item for item in items}
        for fut in as_completed(futures):
            try:rows.append(fut.result())
            except Exception as e:
                code,name=futures[fut];errors.append(f'{code} {name}: {type(e).__name__}: {e}')
                rows.append({'code':code,'name':name,'price':None,'source_time':None,'usable':False,'quality':'上游请求失败'})
    rows.sort(key=lambda x:x['code'])
    return {'rows':rows,'errors':errors,'limited':len(allcodes)>limit,'count':len(items)}


_VIX_CACHE_FILE = 'vix_snapshot.json'
_VIX_ACTIVE_ALERT_FILE = 'vix_alert_active.json'
_VIX_ALERT_TIERS = (35, 30, 28)
_VIX_LOCK = Lock()
_VIX_LAST_MANUAL = 0.0
_VIX_HEADERS = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}


def classify_vix_regime(value, *, day_high=None):
    """Classify CBOE VIX water level with clear plain-Chinese regime tags."""
    if value is None or not math.isfinite(value) or value <= 0:
        return {'level': 'unavailable', 'label': '暂不可用', 'hint': '尚未获取到有效 VIX 报价。'}
    peak = max(value, day_high) if (day_high is not None and math.isfinite(day_high)) else value
    if value >= 35.0:
        return {
            'level': 'extreme',
            'label': '极端恐慌（≥35）',
            'hint': '外盘进入极端恐慌区；切勿在单边飙升时盲目满仓接飞刀，优先等 VIX 见顶回落确认，警惕金融危机肥尾风险。',
        }
    if value >= 28.0:
        return {
            'level': 'panic',
            'label': '恐慌脉冲（≥28）',
            'hint': '市场情绪显著承压，短线易出现情绪错杀与均值回归机会；建议结合 VIX 回落拐点与轻仓分批原则观察。',
        }
    if value >= 25.0 or peak >= 28.0:
        return {
            'level': 'caution',
            'label': '警戒升温（25~28）',
            'hint': '盘面波动放大、外盘避险情绪升温，A 股科技成长易受情绪传导，操作以控仓防守为主。',
        }
    if value >= 18.0:
        return {
            'level': 'elevated',
            'label': '偏紧震荡（18~25）',
            'hint': '情绪略偏谨慎、盘中分歧加大，适合精选强趋势与低吸回踩，不宜追高。',
        }
    return {
        'level': 'calm',
        'label': '风平浪静（<18）',
        'hint': '美股隐含波动率处于常规低位，外盘情绪平稳。',
    }


def _vix_stats_from_bars(bars):
    """Compute recent 1-month high and threshold breach counts from daily OHLC bars."""
    valid = [b for b in bars if b.get('close') is not None and b['close'] > 0]
    if not valid:
        return {}
    recent = valid[-22:]
    highs = [b['high'] if b.get('high') else b['close'] for b in recent]
    return {
        'high_30d': round(max(highs), 2),
        'low_30d': round(min(b['low'] if b.get('low') else b['close'] for b in recent), 2),
        'days_over_28': sum(1 for h in highs if h >= 28.0),
        'days_over_30': sum(1 for h in highs if h >= 30.0),
        'days_over_35': sum(1 for h in highs if h >= 35.0),
    }


def parse_yahoo_vix(payload, now):
    result = ((payload or {}).get('chart') or {}).get('result') or []
    if not result or not isinstance(result[0], dict):
        raise ValueError('Yahoo VIX 返回结构为空')
    node = result[0]
    meta = node.get('meta') or {}
    timestamps = node.get('timestamp') or []
    quote = (((node.get('indicators') or {}).get('quote') or [{}])[0]) or {}
    opens = quote.get('open') or []
    highs = quote.get('high') or []
    lows = quote.get('low') or []
    closes = quote.get('close') or []

    bars = []
    for i, ts in enumerate(timestamps):
        c = num(closes[i] if i < len(closes) else None)
        if c is None or c <= 0:
            continue
        bars.append({
            'ts': ts,
            'open': num(opens[i] if i < len(opens) else None),
            'high': num(highs[i] if i < len(highs) else None),
            'low': num(lows[i] if i < len(lows) else None),
            'close': c,
        })

    price = num(meta.get('regularMarketPrice'))
    if price is None and bars:
        price = bars[-1]['close']
    if price is None or price <= 0:
        raise ValueError('Yahoo VIX 缺少有效报价')

    prev_close = num(meta.get('previousClose'))
    if prev_close is None and len(bars) >= 2:
        # Compare against previous trading day's close
        prev_close = bars[-2]['close'] if abs(bars[-1]['close'] - price) < 1e-6 else bars[-1]['close']
    if prev_close is None:
        prev_close = num(meta.get('chartPreviousClose'))

    pct = round((price - prev_close) / prev_close * 100, 2) if (prev_close and prev_close > 0) else None
    change = round(price - prev_close, 2) if (prev_close and prev_close > 0) else None
    day_high = num(meta.get('regularMarketDayHigh')) or (bars[-1]['high'] if bars else None)
    day_low = num(meta.get('regularMarketDayLow')) or (bars[-1]['low'] if bars else None)

    mkt_ts = meta.get('regularMarketTime')
    if isinstance(mkt_ts, (int, float)) and mkt_ts > 0:
        src_dt = dt.datetime.fromtimestamp(mkt_ts, tz=dt.timezone.utc).astimezone(TZ['US'])
        source_time = src_dt.isoformat(timespec='seconds')
    elif bars and isinstance(bars[-1].get('ts'), (int, float)):
        src_dt = dt.datetime.fromtimestamp(bars[-1]['ts'], tz=dt.timezone.utc).astimezone(TZ['US'])
        source_time = src_dt.isoformat(timespec='seconds')
    else:
        source_time = None

    stats = _vix_stats_from_bars(bars)
    regime = classify_vix_regime(price, day_high=day_high)
    return {
        'usable': True,
        'symbol': '^VIX',
        'name': '美股 VIX 恐慌指数',
        'price': round(price, 2),
        'prev_close': round(prev_close, 2) if prev_close else None,
        'change': change,
        'pct': pct,
        'day_high': round(day_high, 2) if day_high else None,
        'day_low': round(day_low, 2) if day_low else None,
        **stats,
        'regime': regime,
        'source': 'Yahoo Finance (^VIX)',
        'source_time': source_time,
        'fetched_at': now.astimezone(CST).isoformat(timespec='seconds'),
        'error': None,
    }


def parse_cboe_vix_csv(csv_text, now):
    reader = csv.DictReader(io.StringIO(csv_text or ''))
    bars = []
    for row in reader:
        date_str = str(row.get('DATE') or '').strip()
        c = num(row.get('CLOSE'))
        if not date_str or c is None or c <= 0:
            continue
        bars.append({
            'date': date_str,
            'open': num(row.get('OPEN')),
            'high': num(row.get('HIGH')),
            'low': num(row.get('LOW')),
            'close': c,
        })
    if not bars:
        raise ValueError('CBOE VIX 历史表为空')
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else None
    price = last['close']
    prev_close = prev['close'] if prev else None
    pct = round((price - prev_close) / prev_close * 100, 2) if (prev_close and prev_close > 0) else None
    change = round(price - prev_close, 2) if (prev_close and prev_close > 0) else None
    try:
        d = dt.datetime.strptime(last['date'], '%m/%d/%Y').replace(hour=16, minute=0, tzinfo=TZ['US'])
        source_time = d.isoformat(timespec='seconds')
    except ValueError:
        source_time = last['date']
    stats = _vix_stats_from_bars(bars)
    regime = classify_vix_regime(price, day_high=last['high'])
    return {
        'usable': True,
        'symbol': '^VIX',
        'name': '美股 VIX 恐慌指数',
        'price': round(price, 2),
        'prev_close': round(prev_close, 2) if prev_close else None,
        'change': change,
        'pct': pct,
        'day_high': round(last['high'], 2) if last['high'] else None,
        'day_low': round(last['low'], 2) if last['low'] else None,
        **stats,
        'regime': regime,
        'source': 'CBOE 官方日线 (VIX_History)',
        'source_time': source_time,
        'fetched_at': now.astimezone(CST).isoformat(timespec='seconds'),
        'error': None,
    }


def fetch_vix(now=None):
    """Fetch CBOE VIX with 2-level failover: Yahoo Finance -> CBOE official CSV."""
    clock = (now or dt.datetime.now(CST)).astimezone(CST)
    errors = []
    with requests.Session() as session:
        session.trust_env = False
        try:
            resp = session.get(
                'https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX',
                params={'interval': '1d', 'range': '1mo'},
                headers=_VIX_HEADERS,
                timeout=(5, 7),
            )
            if resp.status_code == 200:
                return parse_yahoo_vix(resp.json(), clock)
            errors.append(f'Yahoo HTTP {resp.status_code}')
        except Exception as exc:
            errors.append(f'Yahoo {type(exc).__name__}')

        try:
            resp2 = session.get(
                'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv',
                headers=_VIX_HEADERS,
                timeout=(5, 10),
            )
            if resp2.status_code == 200:
                return parse_cboe_vix_csv(resp2.text, clock)
            errors.append(f'CBOE HTTP {resp2.status_code}')
        except Exception as exc:
            errors.append(f'CBOE {type(exc).__name__}')

    return {
        'usable': False,
        'symbol': '^VIX',
        'name': '美股 VIX 恐慌指数',
        'price': None,
        'prev_close': None,
        'change': None,
        'pct': None,
        'day_high': None,
        'day_low': None,
        'regime': classify_vix_regime(None),
        'source': 'Yahoo / CBOE',
        'source_time': None,
        'fetched_at': clock.isoformat(timespec='seconds'),
        'error': '暂时无法读取 VIX 恐慌指数（' + '；'.join(errors) + '）',
    }


def get_vix_cached(output, *, force=False, now=None, ttl_seconds=150, fetch_fn=None):
    """Read cached VIX snapshot or refresh cleanly with cooldown protection."""
    global _VIX_LAST_MANUAL
    clock = (now or dt.datetime.now(CST)).astimezone(CST)
    cache_path = Path(output) / _VIX_CACHE_FILE
    saved = None
    try:
        saved = json.loads(cache_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        saved = None

    if isinstance(saved, dict) and saved.get('usable') and not force:
        try:
            age = (clock - dt.datetime.fromisoformat(str(saved['fetched_at'])).astimezone(CST)).total_seconds()
        except (KeyError, ValueError):
            age = 1e9
        if 0 <= age <= ttl_seconds:
            return saved

    with _VIX_LOCK:
        if not force:
            try:
                latest_saved = json.loads(cache_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                latest_saved = None
            if isinstance(latest_saved, dict) and latest_saved.get('usable'):
                try:
                    age = (clock - dt.datetime.fromisoformat(str(latest_saved['fetched_at'])).astimezone(CST)).total_seconds()
                except (KeyError, ValueError):
                    age = 1e9
                if 0 <= age <= ttl_seconds:
                    return latest_saved
        mono = monotonic()
        if force and isinstance(saved, dict) and saved.get('usable') and (mono - _VIX_LAST_MANUAL) < 15:
            return saved
        _VIX_LAST_MANUAL = mono
        data = (fetch_fn or fetch_vix)(clock)
        if data.get('usable'):
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_name(cache_path.name + '.' + secrets.token_hex(4) + '.tmp')
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                os.replace(tmp, cache_path)
            except OSError:
                pass
            return data
        if isinstance(saved, dict) and saved.get('usable'):
            return {**saved, 'stale': True, 'error': data.get('error')}
        return data


def _vix_source_fresh(vix, now_utc):
    raw_ts = (vix or {}).get('source_time')
    if not raw_ts:
        return False
    try:
        src = dt.datetime.fromisoformat(str(raw_ts))
        if src.tzinfo is None:
            src = src.replace(tzinfo=TZ['US'])
        age = (now_utc - src.astimezone(dt.timezone.utc)).total_seconds()
        return -300 <= age <= 24 * 3600
    except ValueError:
        return False


def evaluate_vix_alert(vix, *, now=None):
    """Return a structured VIX >= 28/30/35 alert payload when live VIX crosses a panic tier."""
    if not isinstance(vix, dict) or not vix.get('usable') or vix.get('stale'):
        return None
    price = num(vix.get('price'))
    if price is None or price < 28.0:
        return None
    clock = (now or dt.datetime.now(CST)).astimezone(CST)
    if not _vix_source_fresh(vix, clock.astimezone(dt.timezone.utc)):
        return None

    tier = next((t for t in _VIX_ALERT_TIERS if price >= t), None)
    if tier is None:
        return None

    # Key daily dedup by the US market date of the quote so overnight/weekend repeats don't duplicate
    try:
        us_day = dt.datetime.fromisoformat(str(vix['source_time'])).astimezone(TZ['US']).date().isoformat()
    except ValueError:
        us_day = clock.date().isoformat()

    pct = vix.get('pct')
    pct_txt = f'{pct:+.2f}%' if isinstance(pct, (int, float)) else '—'
    hl = (f"{vix['day_high']:.2f} / {vix['day_low']:.2f}"
          if vix.get('day_high') is not None and vix.get('day_low') is not None else '—')
    regime = vix.get('regime') or classify_vix_regime(price, day_high=vix.get('day_high'))
    title = f'衡势 · 【VIX 恐慌脉冲 ≥{tier}】当前 {price:.2f}'
    subtitle = f'美股 VIX {pct_txt} ｜ {regime.get("label", "")}'
    body = (
        f'CBOE VIX 当前 {price:.2f}（{pct_txt}，日内高低 {hl}），已突破 {tier} 警戒阈值。\n'
        f'{regime.get("hint", "")}\n'
        f'来源：{vix.get("source") or "Yahoo / CBOE"}（美东 {vix.get("source_time") or "—"}）。'
        f'注：仅作外盘恐慌情绪参考，警惕金融危机肥尾风险，不构成直接下单指令。'
    )
    return {
        'id': f'vix-{us_day}-{tier}',
        'dedup_key': f'vix_spike|{us_day}|{tier}',
        'tier': tier,
        'us_day': us_day,
        'category': 'vix',
        'target_section': 'premarket',
        'code': 'VIX',
        'name': '美股 VIX 恐慌指数',
        'price': round(price, 2),
        'level': float(tier),
        'pct': pct,
        'title': title,
        'subtitle': subtitle,
        'reason': f'CBOE VIX 当前 {price:.2f}（{pct_txt}），已突破 {tier} 恐慌阈值。{regime.get("hint", "")}',
        'body': body,
        'at': clock.isoformat(timespec='seconds'),
        'source_time': vix.get('source_time'),
    }


def load_active_vix_alert(output, *, now=None):
    """Load the active VIX popup alert if it is still within 12 hours."""
    clock = (now or dt.datetime.now(CST)).astimezone(CST)
    path = Path(output) / _VIX_ACTIVE_ALERT_FILE
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get('id') or not data.get('at'):
        return None
    try:
        at = dt.datetime.fromisoformat(str(data['at'])).astimezone(CST)
        if not (0 <= (clock - at).total_seconds() <= 12 * 3600):
            return None
    except ValueError:
        return None
    return data


def dispatch_vix_alert(output, vix, *, cfg=None, now=None, send_desktop=None):
    """Trigger bottom popup record + Mac desktop notification + WeChat queue when VIX >= 28."""
    from wechat_queue import enqueue_wechat_notice, send_desktop_once

    out = Path(output)
    clock = (now or dt.datetime.now(CST)).astimezone(CST)
    alert = evaluate_vix_alert(vix, now=clock)
    if not alert:
        return None

    dedup_key = alert['dedup_key']
    day_str = clock.date().isoformat()
    expires_at = (clock + dt.timedelta(minutes=30)).isoformat()

    # 1) Persist active alert for webpage bottom popup (updated when tier escalates)
    existing = load_active_vix_alert(out, now=clock)
    if not existing or existing.get('id') != alert['id']:
        try:
            out.mkdir(parents=True, exist_ok=True)
            path = out / _VIX_ACTIVE_ALERT_FILE
            tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
            tmp.write_text(json.dumps(alert, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            os.replace(tmp, path)
        except OSError:
            pass

    # 2) WeChat queue (uses high-priority `trade-alert` category, daily dedup per tier)
    wx_sent = enqueue_wechat_notice(
        out,
        'trade-alert',
        alert['title'],
        alert['subtitle'],
        alert['body'],
        dedup_key=dedup_key,
        expires_at=expires_at,
        now=clock,
    )

    # 3) Mac desktop notification (separate dedup key so WeChat & desktop don't block each other)
    desktop_sent = False
    desktop_key = f'desktop:{dedup_key}'
    if send_desktop is not None:
        sound = ((cfg or {}).get('execution_preferences') or {}).get('native_sound') is True
        desktop_sent = send_desktop_once(out, day_str, desktop_key, send_desktop,
                                         alert['title'], alert['subtitle'], alert['body'], sound=sound) is True

    return {**alert, 'wechat_enqueued': wx_sent, 'desktop_submitted': desktop_sent}


def _vix_poll_interval(now_cst: dt.datetime) -> int:
    """Poll every 2 min during US cash/pre-open or A-share sessions; 10 min otherwise."""
    us_now = now_cst.astimezone(TZ['US'])
    if us_now.weekday() < 5 and dt.time(8, 0) <= us_now.time() <= dt.time(17, 30):
        return 120
    if now_cst.weekday() < 5 and dt.time(9, 15) <= now_cst.time() <= dt.time(15, 10):
        return 120
    return 600


def start_vix_monitor_worker(output, config_path):
    """Run a lightweight 24x7 daemon checking VIX >= 28/30/35 across US & A-share hours."""
    from maxim_notifications import submit_desktop_notification
    from strategy_runtime import read

    stop = Event()
    out = Path(output)

    def run():
        print('Hengshi VIX panic alert worker started', flush=True)
        while not stop.is_set():
            now_cst = dt.datetime.now(CST)
            try:
                cfg = read(config_path)
                vix = get_vix_cached(out, force=False, now=now_cst, ttl_seconds=110)
                if isinstance(vix, dict) and vix.get('usable') and not vix.get('stale'):
                    dispatch_vix_alert(
                        out,
                        vix,
                        cfg=cfg if isinstance(cfg, dict) else {},
                        now=now_cst,
                        send_desktop=submit_desktop_notification,
                    )
            except Exception:
                pass
            stop.wait(_vix_poll_interval(now_cst))

    Thread(target=run, name='vix-panic-monitor', daemon=True).start()
    return stop
