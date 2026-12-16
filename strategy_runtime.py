"""V1 journals and verified evidence. Local research only; never executes orders."""
from __future__ import annotations
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, date, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import fcntl
import hashlib
import json
import logging
import math
import os
import secrets
import threading
from portfolio_risk_overlay import resolve_dynamic_limits
from sell_execution import unsynced_cycle_codes
from strategy_defaults import (
    MAX_CONFIGURED_EXPOSURE_PCT, T_V2_RECOMMENDED, V1_DEFAULTS, V2_RECOMMENDED,
    default_risk_percentages, v2_setup_kwargs,
)
from strategy_v1 import enabled, strategy_prefs

CST=ZoneInfo('Asia/Shanghai')
DEFAULTS = V1_DEFAULTS
_LOGGER = logging.getLogger(__name__)
_EVIDENCE_LOCK=threading.Lock()
_EVIDENCE_ATTEMPTS={}
_PREPARE_POOL=ThreadPoolExecutor(max_workers=1,thread_name_prefix='v1-prepare')
_PREPARE_LOCK=threading.Lock()
_PREPARE_FLIGHT=None
_PREPARE_KEY=None


def read(path,default=None):
    try:return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError,ValueError):return {} if default is None else default


def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.'+secrets.token_hex(4)+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    os.replace(tmp,path)


@contextmanager
def locked(output):
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    with (output/'strategy.lock').open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        try:yield
        finally:fcntl.flock(f,fcntl.LOCK_UN)


def number(value,low=0,high=1e12):
    try:x=float(value)
    except (ValueError,TypeError):raise ValueError('需要有效数值')
    if not math.isfinite(x) or not low<=x<=high:raise ValueError('数值超出允许范围')
    return x


def iso_day(value):
    try:d=date.fromisoformat(str(value))
    except (TypeError,ValueError):raise ValueError('日期应为 YYYY-MM-DD')
    if d>datetime.now(CST).date():raise ValueError('日期不能晚于今天')
    return str(d)


def _as_cst(value):
    stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return stamp.replace(tzinfo=CST) if stamp.tzinfo is None else stamp.astimezone(CST)


def ledger_hash(cfg):
    rows=[{k:p.get(k) for k in ('code','type','quantity','cost')} for p in cfg.get('positions',[]) if int(p.get('quantity',0))>0]
    raw_frozen=cfg.get('frozen_cash',0)
    if raw_frozen is None:
        frozen=0.0
    elif isinstance(raw_frozen,bool):
        frozen=raw_frozen
    elif isinstance(raw_frozen,(int,float)):
        frozen=float(raw_frozen)
    else:
        frozen=raw_frozen
    state={'cash':cfg.get('cash'),'frozen_cash':frozen,'positions':sorted(rows,key=lambda p:p['code'])}
    checked=cfg.get('trade_reconciliation',{}).get('broker_asof')
    if checked:state['trade_reconciliation']=checked
    return hashlib.sha256(json.dumps(state,sort_keys=True).encode()).hexdigest()


def settings(cfg):
    return strategy_prefs(cfg)


def validate_settings(body):
    # Enforce the configured total exposure ceiling and the other design limits.
    keys = ('per_trade_risk', 'min_fees', 'max_position_pct', 'max_sector_pct',
            'max_exposure_pct', 'max_positions', 'loss_budget', 'pause_drawdown', 'reduce_drawdown')
    ranges = {key: (1, V1_DEFAULTS[key]) for key in keys}
    ranges['max_exposure_pct'] = (1, MAX_CONFIGURED_EXPOSURE_PCT)
    ranges['min_fees'] = (V1_DEFAULTS['min_fees'], 10_000)
    out = {key: number(body.get(key, V1_DEFAULTS[key]), *ranges[key]) for key in keys}
    if out['max_positions']!=int(out['max_positions']):raise ValueError('最大持仓数必须为整数')
    out['max_positions']=int(out['max_positions'])
    if not out['pause_drawdown']<=out['reduce_drawdown']<=out['loss_budget']:raise ValueError('暂停、减风险阈值不能超过总预算')
    if out['min_fees']>=out['per_trade_risk']:raise ValueError('费用预留需低于单笔风险')
    return out


def v2_recommended_view():
    return {
        **V2_RECOMMENDED,
        't_adaptive_atr': T_V2_RECOMMENDED['adaptive_atr'],
        't_strong_trend_guard': T_V2_RECOMMENDED['strong_trend_guard'],
    }


def v2_settings_view(cfg):
    from replay_parameters import strategy_rules
    rules = strategy_rules(cfg)
    t_raw = cfg.get('t_settings') if isinstance(cfg.get('t_settings'), dict) else {}
    percentages = {
        key: value if (value := rules[key]) is not None else default
        for key, default in default_risk_percentages(rules['loss_budget_pct']).items()
    }
    return {
        'sizing_mode': rules['sizing_mode'],
        **percentages,
        'max_per_trade_risk_yuan': rules['max_per_trade_risk_yuan'],
        'vol_target_pct': rules['vol_target_pct'],
        'min_close_position': rules['min_close_position'],
        'breakeven_r': rules['breakeven_r'],
        'max_pair_correlation': rules['max_pair_correlation'],
        'correlation_action': rules['correlation_action'],
        'pullback_mode': rules['pullback_mode'],
        'trailing_mode': rules['trailing_mode'],
        'trailing_atr_mult': rules['trailing_atr_mult'],
        'cppi_drawdown': rules['cppi_drawdown'],
        'drawdown_scaling': rules['drawdown_scaling'],
        'regime_sizing': rules['regime_sizing'],
        'correlation_guard': rules['correlation_guard'],
        'progressive_exposure': rules['progressive_exposure'],
        'dynamic_fee_reserve': rules['dynamic_fee_reserve'],
        'adaptive_stop_cap': rules['adaptive_stop_cap'],
        'require_positive_rs': rules['require_positive_rs'],
        'rank_by_strength': rules['rank_by_strength'],
        't_adaptive_atr': t_raw.get('adaptive_atr') is True,
        't_strong_trend_guard': t_raw.get('strong_trend_guard') is True,
    }


def validate_v2_settings(body):
    if not isinstance(body, dict):
        raise ValueError('V2 参数格式无效')
    sizing_mode = body.get('sizing_mode', 'percent')
    if sizing_mode not in ('percent', 'fixed_yuan'):
        raise ValueError('定仓模式须为 percent（净值百分比）或 fixed_yuan（固定金额）')
    pullback_mode = body.get('pullback_mode', 'fixed_3d')
    if pullback_mode not in ('fixed_3d', 'vcp'):
        raise ValueError('回调形态模式须为 fixed_3d 或 vcp')
    trailing_mode = body.get('trailing_mode', 'fixed')
    if trailing_mode not in ('fixed', 'atr', 'ma10', 'ema10', 'ema20'):
        raise ValueError('跟踪止盈模式无效')
    corr_action = body.get('correlation_action', V2_RECOMMENDED['correlation_action'])
    if corr_action not in ('halve', 'block', 'warn'):
        raise ValueError('高相关处理方式须为 halve、block 或 warn')

    def opt_num(key, low, high, label):
        raw = body.get(key)
        if raw in (None, ''):
            return None
        if isinstance(raw, bool):
            raise ValueError(f'{label}须为有效数值')
        val = number(raw, low, high)
        return round(val, 4)

    risk_pct = opt_num('per_trade_risk_pct', 0.05, 1.5, '单笔计划风险占比（0.05%~1.5%）')
    budget_pct = opt_num('loss_budget_pct', 0.5, 10.0, '账户总回撤预算占比（0.5%~10%）')
    pause_pct = opt_num('pause_drawdown_pct', 0.25, 10.0, '暂停新增回撤占比')
    reduce_pct = opt_num('reduce_drawdown_pct', 0.25, 10.0, '减风险复核回撤占比')
    if sizing_mode == 'percent':
        defaults = default_risk_percentages(budget_pct)
        risk_pct = defaults['per_trade_risk_pct'] if risk_pct is None else risk_pct
        budget_pct = defaults['loss_budget_pct']
        pause_pct = defaults['pause_drawdown_pct'] if pause_pct is None else pause_pct
        reduce_pct = defaults['reduce_drawdown_pct'] if reduce_pct is None else reduce_pct
        if not pause_pct <= reduce_pct <= budget_pct:
            raise ValueError('暂停线 ≤ 减风险线 ≤ 总回撤预算占比')
    v1_patch = {
        'sizing_mode': sizing_mode,
        'per_trade_risk_pct': risk_pct,
        'loss_budget_pct': budget_pct,
        'pause_drawdown_pct': pause_pct,
        'reduce_drawdown_pct': reduce_pct,
        'max_per_trade_risk_yuan': opt_num('max_per_trade_risk_yuan', 50.0, 1e8, '单笔风险绝对封顶'),
        'vol_target_pct': opt_num('vol_target_pct', 5.0, 40.0, '市场年化波动率目标（5%~40%）'),
        'min_close_position': opt_num('min_close_position', 0.0, 1.0, '强收盘位置门槛（0~1）'),
        'breakeven_r': opt_num('breakeven_r', 0.5, 5.0, '浮盈保本倍数（0.5~5R）'),
        'max_pair_correlation': (opt_num('max_pair_correlation', 0.5, 0.95, '最大两两相关系数（0.5~0.95）')
                                 or V2_RECOMMENDED['max_pair_correlation']),
        'correlation_action': corr_action,
        'pullback_mode': pullback_mode,
        'trailing_mode': trailing_mode,
        'trailing_atr_mult': opt_num('trailing_atr_mult', 1.0, 5.0, 'ATR跟踪倍数（1~5）') or 2.0,
    }
    for flag in ('cppi_drawdown', 'drawdown_scaling', 'regime_sizing', 'correlation_guard',
                 'progressive_exposure', 'dynamic_fee_reserve', 'adaptive_stop_cap',
                 'require_positive_rs', 'rank_by_strength'):
        v1_patch[flag] = body.get(flag) is True
    if v1_patch['cppi_drawdown'] and v1_patch['drawdown_scaling']:
        raise ValueError('CPPI平滑控回撤与阶梯回撤降速互斥，请仅开启其中一项（推荐开启CPPI并配合渐进式敞口）')
    t_patch = {
        'adaptive_atr': body.get('t_adaptive_atr') is True,
        'strong_trend_guard': body.get('t_strong_trend_guard') is True,
    }
    return v1_patch, t_patch


def calendar_dates(output, now=None):
    cache=read(Path(output)/'strategy_calendar.json')
    ds=cache.get('dates',[])
    if not cache.get('verified') or not isinstance(ds,list):return []
    try:
        ds=sorted(set(str(date.fromisoformat(x)) for x in ds))
        if not ds or ds[-1]<str((now or datetime.now(CST)).date()):return []
    except (TypeError,ValueError):return []
    return ds


def latest_completed_day(output, now=None):
    clock = (now or datetime.now(CST)).astimezone(CST)
    today = clock.date().isoformat()
    include_today = clock.hour * 60 + clock.minute >= 905
    return next((day for day in reversed(calendar_dates(output, clock))
                 if day < today or (day == today and include_today)), None)


def entry_correlations(output, cfg, now):
    """Use verified local daily caches for plans that can be considered today."""
    from portfolio_risk_overlay import correlation_check
    from strategy_setup import completed_history

    held = {str(row['code']).zfill(6) for row in cfg.get('positions', []) if int(row.get('quantity', 0)) > 0}
    today = now.date().isoformat()
    candidates = {
        str(code).zfill(6) for code, plan in (cfg.get('trade_plans') or {}).items()
        if (plan.get('setup_verified') is True and not plan.get('legacy_exit_only')
            and plan.get('valid_on') == today)
    } - held
    expected = latest_completed_day(output, now)
    if not held or not candidates or expected is None:
        return {}

    def recent(code):
        saved = evidence(output, code)
        rows = saved.get('history') or []
        frame, error = completed_history(rows[-61:], now)
        return frame if not error and not frame.empty and frame.date.iloc[-1].isoformat() == expected else None

    raw = cfg['strategy_v1']
    threshold = raw.get('max_pair_correlation', V2_RECOMMENDED['max_pair_correlation'])
    try:
        threshold = number(threshold, 0.5, 0.95)
    except ValueError:
        threshold = V2_RECOMMENDED['max_pair_correlation']
    holdings = {code: recent(code) for code in sorted(held)}
    result = {}
    for code in sorted(candidates):
        report = correlation_check(recent(code), holdings, max_pair_corr=threshold)
        report.update(asof=expected, missing_codes=sorted(held - report['pairs'].keys()))
        result[code] = report
    return result


def _account_view(output,cfg,account,now):
    account=dict(account)
    account['example_unconfirmed'] = cfg.get('account_profile') == 'example' and not account.get('initialized')
    account['needs_reconcile']=bool(account.get('needs_reconcile') or (account.get('initialized') and account.get('ledger_hash')!=ledger_hash(cfg)))
    # Displaying the journal never certifies that prices remain fresh.
    account['verified']=bool(account.get('verified') and not account['needs_reconcile'])
    trades=_lines(Path(output)/'manual_trade_log.jsonl')+cfg.get('reconciled_trades',[])
    today_str=str(now.date())
    t_book=read(Path(output)/'t_ledger.json',{})
    t_cycles=t_book.get('cycles',[]) if isinstance(t_book,dict) else []
    pending_t = unsynced_cycle_codes(t_cycles, cfg.get('positions', []), today_str)
    if pending_t:
        account.update(verified=False, needs_reconcile=True, unsynced_t_codes=sorted(pending_t))
    t_buyback_ids={str(leg.get('broker_fill_id')) for c in t_cycles if isinstance(c,dict)
                   for leg in (c.get('fills') or []) if isinstance(leg,dict) and leg.get('broker_fill_id')}
    t_buyback_keys=set()
    for c in t_cycles:
        if not isinstance(c,dict) or c.get('date')!=today_str:continue
        c_code=str(c.get('code','')).zfill(6)
        for leg in (c.get('fills') or []):
            if not isinstance(leg,dict):continue
            try:
                qty=int(leg.get('quantity',0));px=round(float(leg.get('price',0)),4)
                if qty>0 and px>0:t_buyback_keys.add((c_code,today_str,qty,px))
            except (TypeError,ValueError):pass
    def _is_t_buyback(trade):
        if trade.get('purpose')=='t_buyback' or trade.get('t_buyback') is True or trade.get('source_kind')=='actual_t_ledger':
            return True
        ident=str(trade.get('id') or trade.get('fill_id') or '')
        if ident and ident in t_buyback_ids:
            return True
        if trade.get('purpose')=='v1_open' or trade.get('trigger')=='v1_entry':
            return False
        try:
            key=(str(trade.get('code','')).zfill(6),trade.get('date'),int(trade.get('quantity',0)),round(float(trade.get('price',0)),4))
            return key in t_buyback_keys
        except (TypeError,ValueError):
            return False
    account['opens_today']=len({str(x.get('code','')).zfill(6) for x in trades
                                if isinstance(x,dict) and x.get('side')=='buy' and x.get('date')==today_str
                                and not _is_t_buyback(x)} |
                               {str(p['code']).zfill(6) for p in cfg.get('positions',[]) if int(p.get('quantity',0))>0
                                and cfg.get('trade_plans',{}).get(str(p['code']).zfill(6),cfg.get('trade_plans',{}).get(str(p['code']),{})).get('buy_date')==today_str
                                and cfg.get('trade_plans',{}).get(str(p['code']).zfill(6),cfg.get('trade_plans',{}).get(str(p['code']),{})).get('actual_entry')})
    reviews=read(Path(output)/'strategy_reviews.json',[])
    losses=0
    for review in reversed(reviews):
        if review.get('net_pnl',0)<0:losses+=1
        else:break
    account['consecutive_losses']=losses
    account['recent_pnls']=[float(r['net_pnl']) for r in reviews[-10:]
                            if isinstance(r,dict) and isinstance(r.get('net_pnl'),(int,float))
                            and not isinstance(r.get('net_pnl'),bool) and math.isfinite(float(r['net_pnl']))]
    raw_v1=cfg.get('strategy_v1') if isinstance(cfg.get('strategy_v1'),dict) else {}
    if raw_v1.get('correlation_guard') is True:
        account['entry_correlations'] = entry_correlations(output, cfg, now)
    if raw_v1.get('regime_sizing') is True or raw_v1.get('vol_target_pct'):
        from market_breadth import breadth_for_regime
        from portfolio_risk_overlay import market_regime, volatility_target_scale
        from strategy_setup import completed_history

        expected = latest_completed_day(output, now)
        asof = None
        try:
            bench, error = completed_history(evidence(output, 'benchmark').get('history'), now)
            if error or bench.empty:
                raise ValueError(error or '沪深300完整日线缺失')
            asof = bench.date.iloc[-1].isoformat()
            if not expected or asof != expected:
                raise ValueError(f'沪深300最近完整日线 {asof}，应至 {expected or "待核验交易日"}')
            if raw_v1.get('regime_sizing') is True:
                breadth, meta = breadth_for_regime(output, asof)
                regime = market_regime(bench, breadth_pct=breadth, base_exposure_pct=settings(cfg)['max_exposure_pct'])
                if regime['regime'] == 'unknown':
                    raise ValueError(regime['label'])
                account['market_regime'] = regime
                if meta:
                    account['market_breadth'] = meta
            if raw_v1.get('vol_target_pct'):
                account['vol_target'] = volatility_target_scale(bench, target_annual_vol=float(raw_v1['vol_target_pct']))
            account['benchmark_stale'] = False
            account.pop('benchmark_error', None)
        except Exception as exc:
            label = f'大盘待核验（{exc}）'
            account.update(benchmark_stale=True, benchmark_error=str(exc))
            if raw_v1.get('regime_sizing') is True:
                account['market_regime'] = dict(regime='stale', label=label, risk_multiplier=0.0,
                                                exposure_cap_pct=0.0, stale=True, asof=asof, expected_asof=expected)
            if raw_v1.get('vol_target_pct'):
                account['vol_target'] = dict(enabled=True, stale=True, vol_multiplier=None, realized_annual_vol_pct=None,
                                             reason=label, asof=asof, expected_asof=expected)
        account.update(benchmark_asof=asof, benchmark_expected_asof=expected)
        account.pop('market_pulse_blocker', None)
        account.pop('market_pulse_info', None)
        account.pop('tiered_market_gate', None)
        if (raw_v1.get('regime_sizing') is True and today_str in calendar_dates(output, now)
                and (time(9, 30) <= now.time() < time(11, 30) or time(13) <= now.time() < time(15))):
            from market_pulse import PULSE_FILE, resolve_tiered_market_gate, verified_pulse_score
            pulse_doc = read(Path(output) / PULSE_FILE)
            pulse_score = verified_pulse_score(pulse_doc, now)
            if pulse_score is None:
                account['market_pulse_blocker'] = '大盘情绪缺失或过期，暂停新增'
            else:
                pulse_tier = str(pulse_doc.get('tier') or '') if isinstance(pulse_doc, dict) else ''
                account['market_pulse_info'] = {'score': pulse_score, 'tier': pulse_tier}
                if pulse_score < 30.0 or pulse_tier == 'freeze':
                    account['market_pulse_blocker'] = f'大盘情绪冰点（{pulse_score:.0f}分），强制暂停新增'
                # Re-evaluate bear_defensive under 3-tier gradient gate (allows <=35% oscillation trial when safe).
                cur_reg = account.get('market_regime') or {}
                v1_g = 'pass' if cur_reg.get('regime') in ('strong_bull', 'weak_rebound') else ('blocked' if cur_reg.get('regime') == 'bear_defensive' else None)
                tg = resolve_tiered_market_gate(pulse_doc, v1_gate=v1_g)
                account['tiered_market_gate'] = tg
                if cur_reg.get('regime') == 'bear_defensive' and tg.get('tier') == 'cautious':
                    cap = min(float(settings(cfg)['max_exposure_pct']), 35.0)
                    account['market_regime'] = {
                        **cur_reg,
                        'regime': 'oscillation_trial',
                        'label': f'震荡轻仓低吸（总仓 ≤{cap:g}% · 单笔风险 0.5×）',
                        'risk_multiplier': 0.5,
                        'exposure_cap_pct': round(cap, 2),
                        'tiered_gate': tg,
                    }
    pauses=[x for x in reviews if x.get('pause_trigger')]
    if pauses:
        last=pauses[-1]; ds=calendar_dates(output)
        following=[d for d in ds if d>last['recorded_on']]
        account['pause_until']=following[1] if len(following)>=2 else None
        account['pause_calendar_pending']=len(following)<2
        account['paused']=bool(len(following)<2 or str(now.date())<=following[1])
        if not account['paused']:
            account['last_pause_until']=account['pause_until'];account['pause_until']=None
    else:account.update(paused=False,pause_until=None)
    if account.get('budget_exhausted'):
        account['paused']=True
        account['pause_reason']='V1 回撤预算已耗尽，需复盘并人工确认恢复；高水位不重置'
    return account


def _lines(path):
    try:
        return [json.loads(x) for x in path.read_text(encoding='utf-8').splitlines() if x.strip()]
    except (OSError,ValueError):return []


def get_account(output,cfg,now=None):
    now=now or datetime.now(CST)
    try:
        raw=json.loads((Path(output)/'strategy_account.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        raw={'initialized':False,'verified':False}
    except (OSError,ValueError):
        raw=None
    if not isinstance(raw,dict):raw={'initialized':False,'verified':False,'needs_reconcile':True,'error':'V1账户记录损坏，需恢复备份'}
    return _account_view(output,cfg,raw,now)


def cashflows(output,cfg):
    return read(Path(output)/'strategy_cashflows.json',[])+cfg.get('reconciled_cashflows',[])


def observe(output,cfg,equity,*,verified=False,at=None,reconcile=False):
    """Only a complete source-verified poll may initialize/advance the V1 high-water mark."""
    now=at or datetime.now(CST)
    if not enabled(cfg):return {}
    if not verified:return get_account(output,cfg,now)
    equity=number(equity,0.01)
    with locked(output):
        path=Path(output)/'strategy_account.json'
        try:
            a = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            a = {}
        except (OSError, ValueError) as error:
            raise ValueError('V1账户记录不可读，禁止重置高水位') from error
        if not isinstance(a,dict):raise ValueError('V1账户记录损坏，禁止重置高水位')
        book = read(Path(output) / 't_ledger.json', {})
        cycles = book.get('cycles', []) if isinstance(book, dict) else []
        if unsynced_cycle_codes(cycles, cfg.get('positions', []), now.date().isoformat()):
            if reconcile:
                raise ValueError('做 T 成交尚未同步持仓，请先完成成交对账')
            return _account_view(output, cfg, a, now)
        if cfg.get('account_profile') == 'example' and not a.get('initialized') and not reconcile:
            return _account_view(output, cfg, {'initialized': False, 'verified': False}, now)
        if a.get('initialized'):
            for key in ('initial_equity','high_water','adjusted_equity','drawdown','net_external_flow'):
                number(a.get(key),-1e12 if key in ('adjusted_equity','net_external_flow') else 0)
        fingerprint=ledger_hash(cfg)
        if a.get('initialized') and a.get('ledger_hash')!=fingerprint:a['needs_reconcile']=True
        if a.get('needs_reconcile') and not reconcile:
            a['verified']=False;write(path,a)
            return _account_view(output,cfg,a,now)
        flows=cashflows(output,cfg)
        if not a.get('initialized'):
            a={'initialized':True,'initial_equity':equity,'initialized_at':now.isoformat(),'high_water':equity,
               'flow_ids_at_start':[x['id'] for x in flows],'net_external_flow':0.0}
        flow_ids=set(a.get('flow_ids_at_start',[]))
        initialized_at=_as_cst(a['initialized_at'])
        flow=sum(float(x['amount']) for x in flows if x['id'] not in flow_ids
                 and ('executed_at' not in x or _as_cst(x['executed_at'])>=initialized_at))
        adjusted=equity-flow; high=max(float(a['high_water']),adjusted)
        dd=max(0,high-adjusted)
        a.update(verified=True,equity=round(equity,2),adjusted_equity=round(adjusted,2),
                 high_water=round(high,2),drawdown=round(dd,2),net_external_flow=round(flow,2),
                 ledger_hash=fingerprint,needs_reconcile=False,observed_at=now.isoformat())
        loss_budget = resolve_dynamic_limits(equity, settings(cfg), cfg.get('strategy_v1'))['loss_budget']
        if a['drawdown'] >= loss_budget:
            if not a.get('budget_exhausted'):
                a['budget_exhausted_at'] = now.isoformat()
                a['budget_exhausted_limit'] = loss_budget
            a['budget_exhausted']=True
        write(path,a)
    return _account_view(output,cfg,a,now)


def add_flow(output,cfg,body):
    amount=number(body.get('amount'),-1e9,1e9)
    if not amount:raise ValueError('净转账金额不能为零')
    day=iso_day(body.get('date')); a=get_account(output,cfg)
    if not a.get('initialized'):raise ValueError('先用完整真实行情初始化 V1，历史转账不计入新体系')
    if day<a['initialized_at'][:10]:raise ValueError('只能记录 V1 初始化后的净外部转账')
    entry={'id':secrets.token_hex(8),'date':day,'amount':amount,'note':str(body.get('note',''))[:300],
           'recorded_at':datetime.now(CST).isoformat()}
    with locked(output):
        path=Path(output)/'strategy_cashflows.json';flows=read(path,[])
        existing=flows+cfg.get('reconciled_cashflows',[])
        if any(x.get('date')==day and abs(float(x.get('amount',0))-amount)<1e-8 for x in existing if isinstance(x,dict)):
            raise ValueError('同日同额资金流水已存在，请核对实际流水编号')
        flows.append(entry);write(path,flows)
        a=read(Path(output)/'strategy_account.json');a.update(needs_reconcile=True,verified=False);write(Path(output)/'strategy_account.json',a)
    return entry


def add_review(output,cfg,body):
    code=str(body.get('code','')).strip()
    if len(code)!=6 or not code.isdigit():raise ValueError('复盘需要6位证券代码')
    opened=iso_day(body.get('opened_on'));closed=iso_day(body.get('closed_on'))
    if closed<opened:raise ValueError('平仓日期不能早于买入日期')
    pnl=number(body.get('net_pnl'),-1e9,1e9);risk=number(body.get('planned_risk'),0.01,1e9)
    review={'id':secrets.token_hex(8),'code':code,'opened_on':opened,'closed_on':closed,
            'net_pnl':pnl,'planned_risk':risk,'net_r':round(pnl/risk,4),'violation':body.get('violation') is True,
            'note':str(body.get('note',''))[:1000],'recorded_on':str(datetime.now(CST).date()),'recorded_at':datetime.now(CST).isoformat()}
    with locked(output):
        path=Path(output)/'strategy_reviews.json';rows=read(path,[])
        if any(x['code']==code and x['opened_on']==opened and x['closed_on']==closed for x in rows):raise ValueError('这笔完整交易已复盘，不能重复计数')
        losses=0
        for r in reversed(rows+[review]):
            if r['net_pnl']<0:losses+=1
            else:break
        review['pause_trigger']=review['violation'] or (pnl<0 and losses>=3)
        rows.append(review);write(path,rows)
    return review


def resume(output,cfg,body):
    if body.get('acknowledged') is not True:raise ValueError('需确认已完成复盘，恢复不会重置回撤')
    with locked(output):
        path=Path(output)/'strategy_account.json';a=read(path)
        if not a.get('budget_exhausted'):raise ValueError('当前没有预算耗尽锁定')
        reviews=read(Path(output)/'strategy_reviews.json',[])
        if not any(x.get('recorded_at','')>a.get('budget_exhausted_at','') for x in reviews):raise ValueError('先记录本次触发后的完整交易复盘')
        a['budget_exhausted']=False;a['resumed_at']=datetime.now(CST).isoformat();write(path,a)
    return get_account(output,cfg)


def status(output,cfg):
    account=get_account(output,cfg); plans=cfg.get('trade_plans',{})
    legacy=[]
    for p in cfg.get('positions',[]):
        if int(p.get('quantity',0))<=0:continue
        plan=plans.get(str(p['code']),{})
        missing=[]
        if not plan.get('stop_loss'):missing.append('固定退出价')
        if not (p.get('sector') or plan.get('sector')):missing.append('行业分类')
        if not plan.get('buy_date') and cfg.get('strategy_v1',{}).get('exit_mode')!='price_first':missing.append('真实买入日期')
        legacy.append({**p,'missing':missing,'legacy':str(p['code']) in cfg.get('strategy_v1',{}).get('legacy_codes',[])})
    blockers=[]
    if account.get('example_unconfirmed'):
        blockers.append('当前为示例台账，请填写并确认实际账户后建立 V1 基准')
    elif not account.get('initialized'):
        blockers.append('等待完整、源时间已核验的实时持仓行情初始化 V1')
    if account.get('needs_reconcile'):blockers.append('持仓或现金、外部转账发生变动，需核对台账')
    if account.get('unsynced_t_codes'):
        blockers.append('做 T 成交待同步：' + '、'.join(account['unsynced_t_codes']))
    if account.get('paused'):blockers.append(account.get('pause_reason') or '连续亏损/违规冷静期')
    blockers.extend(f"{p['name']}待补：{'、'.join(p['missing'])}" for p in legacy if p['missing'])
    return {'enabled':enabled(cfg),'settings':settings(cfg),'v2_settings':v2_settings_view(cfg),
            'v2_recommended':v2_recommended_view(),'account':account,'blockers':blockers,
            'legacy_positions':legacy,'plans':plans,'flows':cashflows(output,cfg),
            'reviews':read(Path(output)/'strategy_reviews.json',[]),'calendar_verified':bool(calendar_dates(output))}


def _frame_records(frame):
    import pandas as pd
    frame=frame.rename(columns={'日期':'date','开盘':'open','收盘':'close','最高':'high','最低':'low','成交量':'volume','成交额':'amount'}).copy()
    frame['date']=pd.to_datetime(frame['date'],errors='coerce')
    frame=frame.dropna(subset=['date']).sort_values('date').drop_duplicates('date')
    now=datetime.now(CST)
    # A daily bar is completed only after the market close dissemination buffer.
    cutoff=now.date() if now.hour*60+now.minute>=905 else now.date()-timedelta(days=1)
    frame=frame[frame.date.dt.date<=cutoff]
    frame['date']=frame.date.dt.strftime('%Y-%m-%d')
    cols=[x for x in ('date','open','high','low','close','volume','amount') if x in frame]
    return json.loads(frame[cols].to_json(orient='records'))


def evidence(output,code):
    return read(Path(output)/'strategy_evidence'/f'{code}.json')


def history_frame(item):
    import pandas as pd
    rows=item.get('history',[])
    if not rows:return None
    try:
        df=pd.DataFrame(rows);df['date']=pd.to_datetime(df['date']);return df
    except (KeyError,TypeError,ValueError):return None


def refresh_evidence(output,cfg,code=None):
    """Slow daily/history data is fetched off the 10-second quote polling path."""
    import akshare as ak
    from asset_history import history_by_asset, benchmark_history
    output=Path(output);errors=[];clock=datetime.now(CST);today=str(clock.date())
    cached_calendar=read(output/'strategy_calendar.json')
    if not (calendar_dates(output) and cached_calendar.get('fetched_at','')[:10]==today):
        try:
            dates=ak.tool_trade_date_hist_sina()['trade_date']
            ds=sorted(set(str(x)[:10] for x in dates))
            if today<=ds[-1]:write(output/'strategy_calendar.json',{'verified':True,'dates':ds,'fetched_at':clock.isoformat()})
        except Exception as exc:errors.append('交易日历：'+type(exc).__name__)
    expected=latest_completed_day(output, clock)
    refresh_errors={}
    def store_evidence(c,frame):
        rows=_frame_records(frame)
        actual=rows[-1].get('date') if rows else None
        if not expected or actual!=expected:
            raise ValueError(f'应更新至{expected or "待核验交易日"}，上游日线仅到{actual or "无数据"}')
        write(output/'strategy_evidence'/f'{c}.json',{'history':rows,'fetched_at':datetime.now(CST).isoformat()})
    def failed(c,label,exc):
        detail=type(exc).__name__+('：'+str(exc)[:160] if isinstance(exc,(ValueError,RuntimeError)) else '')
        refresh_errors[c]=detail;errors.append(label+'：'+detail)
    def ready(c):
        cache=evidence(output,c);rows=cache.get('history') or []
        return bool(expected and len(rows)>=120 and cache.get('fetched_at','')[:10]==today and rows[-1].get('date')==expected)
    begin=(clock-timedelta(days=3*365+60)).strftime('%Y%m%d')
    if not ready('benchmark'):
        try:
            store_evidence('benchmark',benchmark_history(begin,clock.strftime('%Y%m%d')))
        except Exception as exc:failed('benchmark','沪深300日线',exc)
    raw_v1=cfg.get('strategy_v1',{}) if isinstance(cfg.get('strategy_v1'),dict) else {}
    corr_guard=raw_v1.get('correlation_guard') is True
    items={str(p['code']).zfill(6):p for p in cfg.get('positions',[]) if int(p.get('quantity',0))>0 and (corr_guard or raw_v1.get('exit_mode')=='price_first' or cfg.get('trade_plans',{}).get(str(p['code']),{}).get('buy_date'))}
    watch_index={str(p['code']).zfill(6):p for p in cfg.get('positions',[])+cfg.get('watchlist',[])}
    for plan_code,plan in (cfg.get('trade_plans') or {}).items():
        if (isinstance(plan,dict) and plan.get('setup_verified') is True
                and not plan.get('legacy_exit_only') and plan.get('valid_on')==today):
            norm=str(plan_code).zfill(6)
            items.setdefault(norm,watch_index.get(norm,{'code':norm,'type':'stock'}))
    if code:
        norm_code=str(code).zfill(6)
        items[norm_code]=watch_index.get(norm_code,{'code':norm_code,'type':'stock'})
    for c,p in items.items():
        if ready(c):continue
        try:store_evidence(c,history_by_asset(c,p.get('type','stock'),begin))
        except Exception as exc:failed(c,c+'日线',exc)
    cached_asof={}
    for c in ['benchmark',*items]:
        rows=evidence(output,c).get('history') or []
        cached_asof[c]={'asof':rows[-1].get('date') if rows else None,'expected_asof':expected,
                        'refresh_error':refresh_errors.get(c)}
    write(output/'strategy_evidence'/'status.json',{'at':datetime.now(CST).isoformat(),'expected_asof':expected,
           'errors':errors,'by_code':cached_asof})
    return errors


def refresh_evidence_async(output,cfg):
    now=datetime.now(CST)
    # Crossing the daily-completion cutoff must bypass a recent intraday attempt;
    # otherwise a 14:59 fetch postpones the first complete closing bar to 15:14.
    phase='completed' if now.hour*60+now.minute>=905 else 'intraday'
    key=(str(Path(output).resolve()),str(now.date()),phase)
    # Retry at most every 15 min; don't slow or multiply quote requests.
    prior=_EVIDENCE_ATTEMPTS.get(key)
    if prior and (now-prior).total_seconds()<900:return
    if not _EVIDENCE_LOCK.acquire(False):return
    _EVIDENCE_ATTEMPTS[key]=now
    def run():
        try:refresh_evidence(output,cfg)
        finally:_EVIDENCE_LOCK.release()
    threading.Thread(target=run,daemon=True).start()


def prepare(output,cfg,code):
    from strategy_setup import build_setup
    import pandas as pd
    errors=refresh_evidence(output,cfg,code)
    item=next((p for p in cfg.get('positions',[])+cfg.get('watchlist',[]) if str(p['code'])==code),None)
    if item is None:raise ValueError('先添加为观察证券')
    hist=history_frame(evidence(output,code));bench=history_frame(evidence(output,'benchmark'))
    result=build_setup(hist if hist is not None else pd.DataFrame(),bench if bench is not None else pd.DataFrame(),asset_type=item.get('type','stock'),name=item.get('name',''),**v2_setup_kwargs(cfg))
    ds=calendar_dates(output)
    if not ds:result.setdefault('blockers',[]).append('交易日历未核验')
    if result.get('signal_date'):
        following=[d for d in ds if d>result['signal_date']]
        if not following:result.setdefault('blockers',[]).append('下一交易日尚未核验')
        else:result['valid_on']=following[0]
    valid=bool(result.get('valid') and not result.get('blockers'))
    pid=secrets.token_hex(16) if valid else None
    if pid:
        with locked(output):
            path=Path(output)/'strategy_prepared.json';rows=read(path);rows[pid]={'code':code,'setup':result,'created_at':datetime.now(CST).isoformat()};write(path,rows)
    return {'ok':valid,'setup':result,'prepared_id':pid,'blockers':result.get('blockers',[]),'data_errors':errors}


def prepare_bounded(output,cfg,code,timeout=15):
    """One slow daily-data job; an unavailable upstream must not occupy web workers."""
    global _PREPARE_FLIGHT,_PREPARE_KEY
    key=(str(Path(output).resolve()),code,hashlib.sha256(json.dumps(cfg,sort_keys=True).encode()).hexdigest())
    with _PREPARE_LOCK:
        if _PREPARE_FLIGHT is not None and _PREPARE_KEY!=key and not _PREPARE_FLIGHT.done():
            return {'ok':False,'blockers':['另一只证券的日线仍在核验，请稍后再试']}
        if _PREPARE_FLIGHT is None or _PREPARE_KEY!=key:
            _PREPARE_KEY=key;_PREPARE_FLIGHT=_PREPARE_POOL.submit(prepare,output,cfg,code)
        flight=_PREPARE_FLIGHT
    try:result=flight.result(timeout=timeout)
    except FutureTimeout:return {'ok':False,'blockers':['日线接口未及时返回，未生成可交易计划；稍后重试获取核验结果']}
    except Exception as exc:result={'ok':False,'blockers':['真实日线核验失败：'+type(exc).__name__]}
    with _PREPARE_LOCK:
        if _PREPARE_FLIGHT is flight:_PREPARE_FLIGHT=None;_PREPARE_KEY=None
    return result


def validate_metadata(output,cfg,code,body,fixed):
    """Server evidence, never a client setup_verified checkbox, grants entry eligibility."""
    holding=next((p for p in cfg.get('positions',[]) if str(p['code'])==code and int(p.get('quantity',0))>0),None)
    prior=cfg.get('trade_plans',{}).get(code,{})
    manual_override_auto=bool(prior.get('auto_cost_plan') is True)
    plan={**(prior if holding else {}),**fixed,'strategy_version':'1.0'}
    plan.pop('stop_only',None)
    if manual_override_auto:
        for key in ('auto_cost_plan','cost_basis','stop_pct','tp1_pct','tp2_pct','synced_asof'):
            plan.pop(key,None)
    plan['legacy_exit_only']=bool(holding and body.get('legacy_exit_only',prior.get('legacy_exit_only',True)))
    sector=str(body.get('sector',prior.get('sector',(holding or {}).get('sector','')))).strip()
    # Exit protection for an existing holding must not wait for industry entry
    # qualifications. Unknown sectors remain unknown and still block NEW risk.
    if len(sector)>40 or (not sector and not plan['legacy_exit_only']):raise ValueError('请填写行业/主题分类（同类ETF与股票使用同一分类）')
    plan['sector']=sector
    locked_plan=bool((holding and not manual_override_auto) or prior.get('valid_on','')>=str(datetime.now(CST).date()))
    if locked_plan and prior.get('stop_loss') and plan['stop_loss']<float(prior['stop_loss']):raise ValueError('固定止损只允许上移')
    plan['initial_stop_loss']=prior.get('initial_stop_loss',prior.get('stop_loss',plan['stop_loss'])) if locked_plan else plan['stop_loss']
    if prior and locked_plan:
        for key in ('entry_price','take_profit_1','take_profit_2'):
            if prior.get(key) and abs(float(prior[key])-plan[key])>1e-8:
                raise ValueError('已锁定的入场上限与目标价不可重写，请保留原计划复盘')
    if not plan['legacy_exit_only']:
        pid=str(body.get('prepared_id',prior.get('prepared_id','') if holding else '')); proof=read(Path(output)/'strategy_prepared.json').get(pid)
        if not proof or proof.get('code')!=code:raise ValueError('先获取服务器核验的 V1 形态计划')
        setup=proof['setup']
        executed=bool(holding and prior.get('prepared_id')==pid and prior.get('setup_verified') is True)
        if not executed and setup.get('valid_on','')<str(datetime.now(CST).date()):raise ValueError('次日计划已过期，请重新生成')
        for k,v in setup['levels'].items():
            if k=='stop_loss' and executed:
                # A filled plan retains its original targets/S0, while its
                # protective stop can move up during position management.
                continue
            if k in fixed and abs(float(fixed[k])-float(v))>1e-8:raise ValueError('固定价位必须与已核验形态一致')
            plan[k]=v
        plan['initial_stop_loss']=setup['levels']['stop_loss']
        plan.update(prepared_id=pid,setup_verified=True,signal_date=setup['signal_date'],valid_on=setup['valid_on'],setup_evidence=setup.get('evidence',{}))
        review=body.get('review',prior.get('review',{}) if executed else {})
        if not isinstance(review,dict):raise ValueError('人工核验字段无效')
        plan['review']={k:review.get(k) is True for k in ('fundamentals_ok','event_clear','corporate_action_clear')}
        if not all(plan['review'].values()):raise ValueError('财务/ETF资格、公告及除权变化须全部人工核验')
        plan['review']['resistance_clear']=review.get('resistance_clear') is True
        if not plan['review']['resistance_clear']:raise ValueError('须核验附近压力位，可见上行空间至少2R')
        if body.get('resistance_price') not in ('',None):
            plan['resistance_price']=number(body['resistance_price'],0.001)
            if plan['resistance_price']<plan['take_profit_1']:raise ValueError('附近压力位不足2R，跳过该计划')
    else:plan['setup_verified']=False
    for k in ('buy_date',):
        if body.get(k):
            value=iso_day(body[k])
            if holding and prior.get(k) and prior[k]!=value:raise ValueError('已锁定真实买入日期不能重写')
            plan[k]=value
    for k in ('actual_entry','initial_quantity','tp1_sold_quantity'):
        if body.get(k) not in ('',None):
            value=number(body[k],0 if k=='tp1_sold_quantity' else 0.001)
            if k!='actual_entry':
                if value!=int(value):raise ValueError('成交股数必须为整数')
                value=int(value)
            if holding and k in ('actual_entry','initial_quantity') and prior.get(k) and prior[k]!=value:raise ValueError('已锁定的原始成交价与数量不能重写')
            if k=='tp1_sold_quantity' and value<float(prior.get(k,0)):raise ValueError('已登记第一止盈成交数量不能减少')
            plan[k]=value
    if holding:
        initial=plan.get('initial_quantity',int(holding['quantity']))
        sold=plan.get('tp1_sold_quantity',0)
        if sold>initial or initial-sold<int(holding['quantity']):raise ValueError('初始数量、已卖数量与剩余持仓不一致')
        if sold and (not plan.get('actual_entry') or plan['stop_loss']<plan['actual_entry']):raise ValueError('第一止盈已成交后，剩余仓止损应至少上移至原成交价')
    return plan
