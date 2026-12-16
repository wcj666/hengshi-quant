"""V1 planned-risk constraints. No orders, invented stops or account resets."""
from __future__ import annotations
import math
from trade_levels import config_plan, make_levels, num
from pnl_engine import calculate as calculate_pnl
from portfolio_risk_overlay import (
    combine_risk_scaling, cppi_drawdown_scale, drawdown_scale,
    dynamic_fee_reserve, progressive_exposure_scale, resolve_dynamic_limits,
)
from strategy_defaults import MAX_CONFIGURED_EXPOSURE_PCT, V1_DEFAULTS, V2_RECOMMENDED, initial_stop_limits
from v1_execution import entry_economics, execution_fee


def enabled(cfg):
    value=cfg.get('strategy_v1',{})
    return isinstance(value, dict) and value.get('enabled') is True


def _finite(value, minimum=None):
    if isinstance(value,bool):return None
    try:value=float(value)
    except (TypeError,ValueError):return None
    if not math.isfinite(value) or (minimum is not None and value<minimum):return None
    return value


def strategy_prefs(cfg):
    """Read explicit strategy settings within their supported limits."""
    raw=cfg.get('strategy_v1',{})
    raw=raw if isinstance(raw,dict) else {}
    effective = dict(V1_DEFAULTS)
    for key, default in V1_DEFAULTS.items():
        value = _finite(raw.get(key), 0)
        if value is not None:
            ceiling = MAX_CONFIGURED_EXPOSURE_PCT if key == 'max_exposure_pct' else default
            effective[key] = max(value, default) if key in ('min_fees', 'min_reward_risk') else min(value, ceiling)
    # Legacy and canonical names sometimes coexist in imported configurations.
    # A conflict must not enlarge the usable budget or reduce the fee reserve.
    fee = _finite(raw.get('fee_reserve'), 0)
    budget = _finite(raw.get('account_risk_budget'), 0)
    if fee is not None:
        effective['min_fees'] = max(fee, effective['min_fees'])
    if budget is not None:
        effective['loss_budget'] = min(budget, effective['loss_budget'])
    effective['reduce_drawdown'] = min(effective['reduce_drawdown'], effective['loss_budget'])
    effective['pause_drawdown'] = min(effective['pause_drawdown'], effective['reduce_drawdown'])
    for key in ('max_positions', 'max_daily_opens'):
        effective[key] = int(effective[key])
    return {**effective, 'fee_reserve': effective['min_fees'],
            'account_risk_budget': effective['loss_budget']}


def _sector(plan,position=None):
    value=plan.get('sector')
    if isinstance(value,str) and value.strip():return value.strip()
    value=(position or {}).get('sector')
    return value.strip() if isinstance(value,str) and value.strip() else None


def asset_type_for(code, item=None):
    item=item or {}
    value=item.get('type',item.get('asset_type'))
    if value in ('stock','etf','convertible'):return value
    return 'etf' if str(code).startswith(('15','51','56','58')) else 'stock'


def plan_blockers(cfg,code,asset_type='stock',name=''):
    """Entry-only checks; existing fixed stops remain visible without these passes."""
    code=str(code).zfill(6);plan=config_plan(cfg,code);out=[]
    levels=make_levels(cfg,code,asset_type=asset_type)
    if str(plan.get('strategy_version',''))!='1.0':out.append('交易计划版本未核验为1.0')
    if not levels or not levels.get('valid_order') or not levels.get('fixed'):
        out.append('缺少有效固定建仓、止损和两级目标')
    if not _sector(plan):out.append('缺少行业分类')
    if plan.get('setup_verified') is not True:out.append('回调转强形态未核验')
    review=plan.get('review') if isinstance(plan.get('review'),dict) else {}
    for key,label in (('fundamentals_ok','财报或ETF属性未核验'),
                      ('event_clear','公告与风险事项未核验'),
                      ('corporate_action_clear','除权除息口径未核验'),
                      ('resistance_clear','附近压力位的2R上行空间未核验')):
        if review.get(key) is not True:out.append(label)
    if asset_type=='stock':
        if not code.startswith(('00','60')):out.append('新开仓范围仅沪深主板普通A股')
        if 'ST' in str(name).upper() or '退' in str(name):out.append('风险警示证券不新开仓')
    elif asset_type=='etf':
        if plan.get('leveraged') is True or any(x in str(name) for x in ('杠杆','分级','反向')):
            out.append('杠杆、分级或反向产品不在策略范围')
        if plan.get('equity_etf') is False or any(x in str(name) for x in ('债券','货币','原油','黄金ETF')):
            out.append('新开ETF须为非杠杆股票ETF')
    else:out.append('该品种不在V1新开仓范围')
    if levels and levels.get('valid_order') and levels.get('fixed'):
        entry=levels['reference'];stop=levels['stop_loss']
        raw = cfg.get('strategy_v1') or {}
        adaptive = raw.get('adaptive_stop_cap') is True
        evidence = plan.get('setup_evidence')
        atr = num(evidence.get('atr14')) if isinstance(evidence, dict) and plan.get('setup_verified') is True else None
        limits = initial_stop_limits(entry, atr, adaptive=adaptive)
        if limits is None:
            _, maximum = initial_stop_limits(entry)
            if (entry-stop)/entry > maximum + 1e-9:
                out.append('初始止损距离超过6%，缺少已核验ATR14，须重新生成计划')
        else:
            minimum, maximum = limits
            if (entry-stop)/entry > maximum + 1e-9:
                out.append(f'初始止损距离超过{maximum:.4%}' if adaptive else '初始止损距离超过6%')
            if entry-stop + 1e-8 < minimum:
                out.append('初始止损距离不足0.8×ATR14')
        if levels['take_profit_1']+0.0001<entry+2*(entry-stop):out.append('第一目标不足固定初始价差的2倍')
        if levels['take_profit_2']+0.0001<entry+3*(entry-stop):out.append('第二目标不足固定初始价差的3倍')
        if plan.get('resistance_price') not in (None,''):
            resistance=num(plan['resistance_price'])
            if resistance is None or resistance+0.0001<max(levels['take_profit_1'],entry+2*(entry-stop)):
                out.append('已记录压力位不足固定第一目标与2R空间')
    return out


def _account_state(context,settings):
    account=dict(context) if isinstance(context,dict) else {}
    blockers=[]
    if account.get('initialized') is not True:blockers.append('V1账户基准尚未初始化')
    if account.get('verified') is not True:blockers.append('账户、资金流水和高水位尚未核验')
    required={'drawdown':0,'high_water':0,'net_external_flow':None,'adjusted_equity':None,'opens_today':0}
    for key,minimum in required.items():
        value=_finite(account.get(key),minimum)
        if value is None:
            blockers.append('账户统计不完整：'+key)
        else:account[key]=value
    opens=account.get('opens_today')
    if isinstance(opens,(float,int)) and opens!=int(opens):blockers.append('当日新开数量须为整数')
    if account.get('needs_reconcile') is not False:blockers.append('账户与成交、资金流水待对账')
    if account.get('unsynced_t_codes'):
        blockers.append('做 T 成交待同步：' + '、'.join(account['unsynced_t_codes']))
    if account.get('paused') is not False or account.get('pause_until'):
        blockers.append('策略暂停中，须复盘确认恢复')
    if _finite(account.get('drawdown'),0) is not None and float(account['drawdown'])>=settings['pause_drawdown']:
        blockers.append(f'调流后回撤已达{settings["pause_drawdown"]:g}元，暂停新开并复盘')
    verified=bool(account.get('initialized') is True and account.get('verified') is True
                  and not any(x.startswith('账户统计') or x.startswith('当日新开') for x in blockers)
                  and account.get('needs_reconcile') is False)
    return account,blockers,verified


def _fees(plan,settings,remaining=False):
    # A remaining reserve may be separately recorded after an actual partial exit.
    key='remaining_fee_reserve' if remaining else 'fee_reserve'
    reserve=_finite(plan.get(key),0)
    if remaining and reserve is not None:return reserve
    if reserve is None:reserve=_finite(plan.get('fee_reserve'),0)
    return max(settings['fee_reserve'],reserve or 0)


def compute_strategy(cfg,quotes,fresh=False,watch_quotes=None,previous_closes=None,strategy_account=None,
                     legacy_settings=None,*,execution_costs=None,portfolio_risk_only=False):
    from risk_engine import cash_balances
    settings=dict(legacy_settings or {});settings.update(strategy_prefs(cfg))
    raw_v1=cfg.get('strategy_v1',{}) if isinstance(cfg.get('strategy_v1'),dict) else {}
    use_dynamic_fee=raw_v1.get('dynamic_fee_reserve') is True
    quotes=quotes or {};cash,frozen_cash=cash_balances(cfg);base=float(cfg['baseline_equity'])
    cap=settings['account_risk_budget'];rows=[];missing=[];breaches=[];unknown_stops=[];unknown_sectors=[]
    exposure=0.;stress=0.;sector_values={};single_excess=[]
    for position in cfg.get('positions',[]):
        quantity=int(position.get('quantity',0))
        if quantity<=0:continue
        code=str(position['code']).zfill(6);kind=position.get('type','stock')
        plan=config_plan(cfg,code);sector=_sector(plan,position)
        price=num(quotes.get(code)) if fresh else None
        levels=make_levels(cfg,code,price=price,position=position,asset_type=kind)
        fixed_stop=(levels['stop_loss'] if levels and levels.get('valid_order')
                    and (levels.get('fixed') or levels.get('stop_only')) else None)
        if fixed_stop is None:unknown_stops.append(code)
        if not sector:unknown_sectors.append(code)
        value=price*quantity if price is not None else None
        breached=bool(price is not None and fixed_stop is not None and price<=fixed_stop)
        if breached:breaches.append(code)
        if price is None:missing.append(code)
        else:
            exposure+=value
            if sector:sector_values[sector]=sector_values.get(sector,0)+value
        explicit_rem=_finite(plan.get('remaining_fee_reserve'),0)
        if explicit_rem is not None:
            fee=explicit_rem
        elif use_dynamic_fee and value is not None:
            fee=dynamic_fee_reserve(kind,value,execution_costs)
        else:
            fee=_fees(plan,settings,remaining=True)
        planned=max(price-fixed_stop,0)*quantity+fee if price is not None and fixed_stop is not None else None
        if planned is not None:stress+=planned
        rows.append({'code':code,'name':position.get('name',code),'type':kind,'quantity':quantity,
                     'cost':position.get('cost'),'price':round(price,4) if price else None,
                     'value':round(value,2) if value is not None else None,'levels':levels,
                     'sector':sector,'stop_breached':breached,'planned_stop_pct':None,
                     'future_fee_reserve':fee,'planned_stress':round(planned,2) if planned is not None else None})
    valid=bool(fresh and not missing)
    equity=round(cash+frozen_cash+exposure,2) if valid else None
    settings=resolve_dynamic_limits(equity,settings,raw_v1)
    cap=settings['account_risk_budget']
    pnl=calculate_pnl(cfg,quotes,previous_closes,valid=valid)
    for row in rows:row.update(pnl.get('positions',{}).get(row['code'],{}))
    account,blockers,account_verified=_account_state(strategy_account,settings)
    if raw_v1.get('regime_sizing') is True and account.get('market_pulse_blocker'):
        blockers.append(account['market_pulse_blocker'])
    used=_finite(account.get('drawdown'),0) if account_verified else None
    remaining=cap-used if used is not None else None
    planned_stress=round(stress,2) if valid and not unknown_stops else None
    available=max(0,remaining-planned_stress) if remaining is not None and planned_stress is not None else 0.
    if not valid:blockers.append('持仓行情缺失或过期')
    if unknown_stops:blockers.append('已有持仓缺少固定止损：'+','.join(unknown_stops))
    if unknown_sectors:blockers.append('已有持仓缺少行业分类：'+','.join(unknown_sectors))
    if breaches:blockers.append('已有持仓触及或跌破固定止损：'+','.join(breaches))
    count=len(rows);exposure_pct=100*exposure/equity if valid and equity>0 else None
    sector_exposure={key:{'value':round(value,2),'pct':round(100*value/equity,2) if valid and equity>0 else None}
                     for key,value in sector_values.items()}
    transition=[]
    if valid and equity>0:
        single_excess=[row['code'] for row in rows if row['value']>equity*settings['max_position_pct']/100+1e-8]
        if single_excess:transition.append(f"单一证券超过{settings['max_position_pct']:g}%上限："+','.join(single_excess))
        if exposure_pct>settings['max_exposure_pct']+1e-8:transition.append(f"权益总仓位超过{settings['max_exposure_pct']:g}%上限")
        if any(value>equity*settings['max_sector_pct']/100+1e-8 for value in sector_values.values()):
            transition.append(f"同行业仓位超过{settings['max_sector_pct']:g}%上限")
    elif valid:blockers.append('账户净值必须大于0')
    if count>settings['max_positions']:transition.append(f"现有持仓超过{settings['max_positions']}只上限")
    transition.extend(['已有持仓待补固定止损'] if unknown_stops else [])
    transition.extend(['已有持仓待补行业分类'] if unknown_sectors else [])
    blockers.extend(transition)
    if count>=settings['max_positions']:blockers.append('已达同时持仓数量上限')
    if account_verified and account['opens_today']>=settings['max_daily_opens']:
        blockers.append(f"已达每日新开{settings['max_daily_opens']}只上限")
    if remaining is not None and (remaining<=0 or (planned_stress is not None and planned_stress>=remaining)):
        blockers.append('账户剩余计划风险预算不足')
    dd_info=drawdown_scale(used,account.get('consecutive_losses',0),settings,
                           enabled=raw_v1.get('drawdown_scaling') is True)
    cppi_info=cppi_drawdown_scale(used,settings,enabled=raw_v1.get('cppi_drawdown') is True)
    vol_info=account.get('vol_target') if raw_v1.get('vol_target_pct') else None
    prog_info=progressive_exposure_scale(account.get('recent_pnls'),
                                         enabled=raw_v1.get('progressive_exposure') is True)
    account_overlay=combine_risk_scaling(
        settings, regime_info=account.get('market_regime'), dd_info=dd_info,
        vol_info=vol_info, progressive_info=prog_info, cppi_info=cppi_info,
        pulse_info=account.get('market_pulse_info'),
        regime_sizing=raw_v1.get('regime_sizing') is True,
        fee_floor=(10.0 if use_dynamic_fee else None),
    )
    if account_overlay['blocked']:
        blockers.extend(account_overlay['notes'])
    if blockers:available=0.
    blockers=list(dict.fromkeys(blockers))
    over_budget=bool(unknown_stops or not account_verified or breaches or remaining is not None and
                     (remaining<=0 or planned_stress is not None and planned_stress>remaining))
    summary={'status':blockers[0] if blockers else 'V1风险核验通过；仍须核验时段、形态与券商价格',
             'valid':valid,'baseline':base,'budget':cap,'equity':equity,
             'change':round(equity-base,2) if valid else None,'used':round(used,2) if used is not None else None,
             'remaining':round(remaining,2) if remaining is not None else None,
             'existing_planned_stress':planned_stress,'available_new_risk':round(available,2),
             'cash':cash,'frozen_cash':frozen_cash,'total_cash':round(cash+frozen_cash,2),
             'exposure':round(exposure,2) if valid else None,'missing':missing,
             'stop_breaches':breaches,'over_budget':over_budget,'positions':rows,'settings':settings,
             'sizing':[],'pnl':pnl,
             'strategy':{'enabled':True,'version':'1.0','sizing_mode':settings.get('sizing_mode','fixed_yuan'),
                         'blockers':blockers,'transition':transition,
                         'new_entries_allowed':not blockers,
                         'exposure_pct':round(exposure_pct,2) if exposure_pct is not None else None,
                         'position_count':count,'sector_exposure':sector_exposure,
                         'unknown_stops':unknown_stops,'unknown_sectors':unknown_sectors,
                         'single_excess':single_excess,'account':account,'account_verified':account_verified,
                         'drawdown_scale':dd_info,'cppi_scale':cppi_info,'vol_target':vol_info,
                         'progressive_exposure':prog_info,'risk_overlay':account_overlay,
                         'budget_occupancy':round(used+planned_stress,2) if used is not None and planned_stress is not None else None}}
    held={row['code']:row for row in rows}
    corr_guard=raw_v1.get('correlation_guard') is True
    corr_action=raw_v1.get('correlation_action',V2_RECOMMENDED['correlation_action'])
    account_correlations=account.get('entry_correlations') or {}
    for item in watch_quotes or []:
        code=str(item['code']).zfill(6);price=num(item.get('price'));plan=config_plan(cfg,code)
        kind=asset_type_for(code,item);levels=make_levels(cfg,code,price=price,asset_type=kind)
        reasons=list(blockers)+plan_blockers(cfg,code,kind,item.get('name',''))
        if code in held:reasons.append('V1不在已有仓位上加仓')
        if price is None:reasons.append('缺少有效证券行情')
        if price is not None and levels:
            if price<=levels['stop_loss']:reasons.append('现价已触及或跌破固定止损')
            if price>levels['reference']:reasons.append('现价超过允许最高成交价Ecap')
            trigger=num(plan.get('trigger_price'))
            if trigger is None:reasons.append('缺少固定触发下沿')
            elif trigger>levels['reference']:reasons.append('触发下沿高于Ecap，计划区间为空')
            elif price<trigger:reasons.append('现价尚未达到固定触发下沿')
        corr_info = (item.get('correlation') or account_correlations.get(code)) if corr_guard else None
        if corr_info is None and corr_guard and held:
            corr_info = {'missing_codes': sorted(held)}
        quantity=0;fee=_fees(plan,settings)
        if use_dynamic_fee and levels:
            fee=dynamic_fee_reserve(kind,levels['reference']*100,execution_costs)
        item_overlay=combine_risk_scaling(
            settings, regime_info=account.get('market_regime'), dd_info=dd_info,
            corr_info=corr_info,
            vol_info=vol_info, progressive_info=prog_info, cppi_info=cppi_info,
            regime_sizing=raw_v1.get('regime_sizing') is True,
            correlation_action=corr_action,
            fee_floor=(fee if use_dynamic_fee else None),
        )
        if item_overlay['blocked']:
            reasons.extend(item_overlay['notes'])
        eff_per_trade_risk=None if portfolio_risk_only else item_overlay['per_trade_risk']
        entry_budget=available if eff_per_trade_risk is None else min(eff_per_trade_risk,available)
        eff_exposure_pct=item_overlay['max_exposure_pct']
        economics={};notional=None;tested_quantity=None;one_lot=None
        if levels and levels.get('valid_order') and valid and equity and price and levels['reference']>levels['stop_loss']:
            entry=levels['reference'];stop=levels['stop_loss'];distance=entry-stop
            sector_value=sector_values.get(_sector(plan),0)
            known_entry_fee=execution_fee(kind,'buy',entry*100,execution_costs) if execution_costs else None
            initial_cash_fee=known_entry_fee if known_entry_fee is not None else fee
            limits={
                '可用现金':(cash-initial_cash_fee)/entry,
                f"单只仓位{settings['max_position_pct']:g}%":equity*settings['max_position_pct']/100/entry,
                f"总仓位{eff_exposure_pct:g}%":(equity*eff_exposure_pct/100-exposure)/entry,
                f"行业仓位{settings['max_sector_pct']:g}%":(equity*settings['max_sector_pct']/100-sector_value)/entry,
                '剩余账户风险':(available-fee)/distance,
            }
            if eff_per_trade_risk is not None:
                limits['单笔风险']=(eff_per_trade_risk-fee)/distance
            first_lot = entry_economics(kind,100,entry,stop,levels['take_profit_1'],fee,execution_costs)
            one_lot = {
                'shares':100, 'entry_cap':entry, 'notional':round(entry*100,2),
                'total_planned_risk':first_lot['total_planned_risk'],
                'binding_constraint':min(limits,key=limits.get),
            }
        if one_lot is not None and not reasons:
            shares=min(limits.values())
            quantity=max(0,math.floor((shares+1e-10)/100)*100)
            reasons.extend(f'{label}额度不足一手（100股/份）' for label, limit in limits.items() if limit+1e-8<100)
            while quantity>=100:
                tested_quantity=quantity
                leg_fee=dynamic_fee_reserve(kind,entry*quantity,execution_costs) if use_dynamic_fee else fee
                economics=entry_economics(kind,quantity,entry,stop,levels['take_profit_1'],leg_fee,execution_costs)
                entry_cost=economics['expected_entry_fee'] if economics.get('estimated_costs_known') else leg_fee
                if (economics['total_planned_risk']<=entry_budget
                        and entry*quantity+entry_cost<=cash+1e-8):
                    fee=leg_fee
                    break
                quantity-=100
            if tested_quantity is not None:
                if quantity<100:
                    leg_fee=dynamic_fee_reserve(kind,entry*tested_quantity,execution_costs) if use_dynamic_fee else fee
                    entry_cost=economics['expected_entry_fee'] if economics.get('estimated_costs_known') else leg_fee
                    if entry*tested_quantity+entry_cost>cash+1e-8:
                        reasons.append('按预计入场费用核算后可用现金不足一手')
                    if eff_per_trade_risk is not None and economics['total_planned_risk']>eff_per_trade_risk:
                        reasons.append('计入预计费用与滑点后单笔风险额度不足一手')
                    if economics['total_planned_risk']>available:
                        reasons.append('计入预计费用与滑点后剩余账户风险不足一手')
                elif (economics['reward_risk'] is None
                      or economics['reward_risk']+1e-10<settings['min_reward_risk']):
                    reasons.append(f"全仓假设在TP1退出的净价差筛选值不足{settings['min_reward_risk']:g}")
                    quantity=0
                if quantity:
                    notional=round(entry*quantity,2)
        net_rr=economics.get('reward_risk')
        overlay_notes=list(item_overlay['notes'])
        small_lot_friction=bool(notional is not None and notional < 3000.0)
        if small_lot_friction:
            overlay_notes.append('提示：单笔成交额不足 ¥3,000，券商双向最低 5 元佣金摩擦偏高')
        summary['sizing'].append({'code':code,'name':item.get('name',code),'price':price,
             'max_buy_shares':quantity,'levels':levels,'fee_reserve':fee,
             'effective_per_trade_risk':eff_per_trade_risk,'effective_max_exposure_pct':eff_exposure_pct,
             'risk_overlay_notes':overlay_notes,'small_lot_friction':small_lot_friction,
             'price_risk':None,'total_planned_risk':None,**economics,
             'reward_risk':round(net_rr,4) if net_rr is not None else None,
             'tested_quantity':tested_quantity,'max_notional':notional,'one_lot':one_lot,
             'blockers':list(dict.fromkeys(reasons)),
             'reason':'；'.join(dict.fromkeys(reasons)) if reasons else '按Ecap、费用及账户全部上限估算；须在券商核验后手工执行'})
    return summary
