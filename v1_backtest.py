"""Deterministic, offline A-share V1 minute replay. Uses only a supplied bundle."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path

import pandas as pd

from portfolio_risk_overlay import (
    correlation_check, dynamic_fee_reserve, market_regime,
    resolve_dynamic_limits, volatility_target_scale,
)
from price_review import structure_levels
from replay_parameters import ASSET_KINDS, broker_terms, load_account_profile, normalize_rules
from risk_engine import compute
from strategy_defaults import BACKTEST_ENGINE_FILES, SIMULATED_COSTS, SIM_PARTICIPATION, V2_RECOMMENDED
from strategy_setup import CN, TRAILING_MODES, build_setup, completed_atr14, first_target_quantity
from strategy_v1 import strategy_prefs
from v1_execution import (
    entry_economics, estimated_breakeven_stop, execution_fee, execution_price, normalize_execution_costs,
)
from v1_backtest_data import MINUTE_ENDS, audit_coverage, demo_bundle, load_bundle, validate_bundle
from v1_backtest_report import save_report, summarize


ROOT = Path(__file__).resolve().parent
PROFILE = 'v1-minutes-1'
REVIEW_FIELDS = ('fundamentals_ok', 'event_clear', 'corporate_action_clear', 'resistance_clear')
PROFIT_TARGETS = ('take_profit_1', 'take_profit_2')
DEFAULT_COSTS = {**SIMULATED_COSTS, 'prior_minute_participation': SIM_PARTICIPATION}


def simulation_costs(overrides=None):
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError('回放费用参数须为键值对象')
    values = dict(overrides or {})
    terms = values.pop('broker_terms', None)
    model = {**DEFAULT_COSTS, **values}
    if set(model) != set(DEFAULT_COSTS):
        raise ValueError('存在未知费用参数')
    for key, value in model.items():
        upper = 1e5 if key == 'minimum_commission' else 1
        if type(value) not in (int, float) or not 0 <= value <= upper:
            raise ValueError(f'费用或参与率参数无效：{key}')
    if model['slippage_rate'] >= 1:
        raise ValueError('滑点率须低于100%')
    if terms is not None:
        confirmed = broker_terms(terms)
        if not isinstance(terms, dict) or set(confirmed) != set(terms):
            raise ValueError('股票或ETF券商费率参数无效')
        model['broker_terms'] = confirmed
    return model


def effective_fee_terms(model):
    fallback = {'commission_per_10k': model['commission_rate'] * 10_000,
                'minimum_commission': model['minimum_commission']}
    return {kind: model.get('broker_terms', {}).get(kind, fallback) for kind in ASSET_KINDS}


def fee_sources(model):
    return {kind: 'broker_terms' if kind in model.get('broker_terms', {}) else 'simulation'
            for kind in ASSET_KINDS}


def fee_source_note(model):
    sources = fee_sources(model)
    labels = {'stock': '股票', 'etf': '股票ETF'}
    return '；'.join(f"{labels[kind]}{'采用已录入券商费率' if source == 'broker_terms' else '采用模拟费用（券商费率缺失）'}"
                    for kind, source in sources.items()) + '。滑点按回放模型估算。'


def execution_model(model):
    return normalize_execution_costs(effective_fee_terms(model), model['slippage_rate'],
                                     stock_sell_stamp_rate=model['stock_sell_stamp_rate'],
                                     stock_transfer_rate=model['stock_transfer_rate'],
                                     fee_rounding='ceil' if model.get('broker_terms') else 'half_up')


def money(value):
    return float(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def execution_time(day, label, *, open_of_bar=False):
    stamp = datetime.fromisoformat(f'{day}T{label}:00').replace(tzinfo=CN)
    return stamp - timedelta(minutes=1) if open_of_bar else stamp


def try_price(reference, kind, side, slippage):
    return execution_price(reference, kind, side, slippage)


def costs_for(kind, side, notional, model, *, execution_costs=None):
    fee_basis = execution_model(model) if execution_costs is None else execution_costs
    fees = execution_fee(kind, side, notional, fee_basis)
    stamp = money(notional * model['stock_sell_stamp_rate']) if kind == 'stock' and side == 'sell' else 0.0
    transfer = money(notional * model['stock_transfer_rate']) if kind == 'stock' else 0.0
    return dict(commission=money(fees - stamp - transfer), stamp_tax=stamp, transfer=transfer, fees=fees)


def round_lot(quantity):
    return max(0, int(quantity) // 100 * 100)


@dataclass
class Position:
    code: str
    kind: str
    plan: dict
    bought_on: str
    entry_price: float
    entry_fees: float
    initial_risk: float
    initial_quantity: int
    quantity: int
    realized_gross: float = 0.0
    exit_fees: float = 0.0
    tp1_sold: int = 0
    stop_signal_at: str | None = None
    stop_signal_kind: str = 'stop_loss'
    sell_fills: list[int] = field(default_factory=list)
    highest_price: float = 0.0
    tick_size: float = 0.01
    breakeven_price: float | None = None

    @property
    def stop(self):
        levels = [self.plan['stop_loss']]
        if self.tp1_sold:
            levels.append(self.entry_price)
        if self.breakeven_price is not None:
            levels.append(self.breakeven_price)
        return max(levels)

    @property
    def first_target_quantity(self):
        return first_target_quantity(self.initial_quantity)


class Replay:
    def __init__(self, bundle, start, end, initial_cash, costs, *, rules=None, disabled_profit_targets=()):
        self.bundle = bundle
        self.symbols = bundle['securities']
        self.calendar = bundle['calendar']
        if start not in self.calendar or end not in self.calendar or start > end:
            raise ValueError('开始和结束必须为数据包内已核验的交易日')
        if not isinstance(initial_cash, (int, float)) or isinstance(initial_cash, bool) or not 0.01 <= initial_cash < 1e12:
            raise ValueError('初始资金须为有限正数')
        self.start_index = self.calendar.index(start)
        self.end_index = self.calendar.index(end)
        self.cost_model = simulation_costs(costs)
        self.execution_costs = execution_model(self.cost_model)
        if (not isinstance(disabled_profit_targets, (list, tuple, set, frozenset))
                or any(target not in PROFIT_TARGETS for target in disabled_profit_targets)):
            raise ValueError('退出对照只能关闭第一或第二止盈')
        self.disabled_profit_targets = frozenset(disabled_profit_targets)
        self.initial_cash = self.cash = self.high_water = money(initial_cash)
        daily_fields = ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'complete']
        self.benchmark = self.daily_frame(bundle['benchmark'], daily_fields)
        self.histories = {code: self.daily_frame(item['daily'], daily_fields)
                          for code, item in self.symbols.items()}
        self.positions = {}
        self.last_close = {}
        self.fills = []
        self.closed_trades = []
        self.equity_curve = []
        self.decisions = []
        self.reminders = {}
        self.seen_decisions = set()
        self.missing_execution_data = set()
        self.halted = None
        self.pause_through = -1
        self.budget_locked = False
        self.observed_intraday_drawdown = 0.0
        self.technical_signal_count = 0
        self.rules = normalize_rules(rules)
        self.settings = strategy_prefs({'strategy_v1': self.rules})
        self.opens_today = 0
        self._structure_cache = {}
        self._regime_cache = {}
        self._vol_cache = {}
        self._ma10_cache = {}
        self._ema_cache = {}
        self._atr_cache = {}

    def structure_for(self, code, index):
        if index <= 0:
            return None
        prior_day = self.calendar[index - 1]
        key = (code, prior_day)
        if key not in self._structure_cache:
            daily = self.histories[code]
            prefix = daily.loc[(daily['date'] <= prior_day) & daily['complete']]
            if len(prefix) >= 60 and prefix.iloc[-1]['date'] == prior_day:
                self._structure_cache[key] = structure_levels(prefix)
            else:
                self._structure_cache[key] = None
        return self._structure_cache[key]

    def ma10_for(self, code, index):
        if index <= 0:
            return None
        prior_day = self.calendar[index - 1]
        key = (code, prior_day)
        if key not in self._ma10_cache:
            daily = self.histories[code]
            prefix = daily.loc[(daily['date'] <= prior_day) & daily['complete']]
            if len(prefix) >= 10 and prefix.iloc[-1]['date'] == prior_day:
                self._ma10_cache[key] = float(prefix['close'].tail(10).mean())
            else:
                self._ma10_cache[key] = None
        return self._ma10_cache[key]

    def ema_for(self, code, index, span):
        if index <= 0:
            return None
        prior_day = self.calendar[index - 1]
        key = (code, prior_day, span)
        if key not in self._ema_cache:
            daily = self.histories[code]
            prefix = daily.loc[(daily['date'] <= prior_day) & daily['complete']]
            if len(prefix) >= span and prefix.iloc[-1]['date'] == prior_day:
                self._ema_cache[key] = float(prefix['close'].ewm(span=span, adjust=False).mean().iloc[-1])
            else:
                self._ema_cache[key] = None
        return self._ema_cache[key]

    def atr_for(self, code, index):
        if index <= 0:
            return None
        prior_day = self.calendar[index - 1]
        key = (code, prior_day)
        if key not in self._atr_cache:
            daily = self.histories[code]
            prefix = daily.loc[(daily['date'] <= prior_day) & daily['complete']].tail(15)
            self._atr_cache[key] = (completed_atr14(prefix)
                                    if not prefix.empty and prefix.iloc[-1]['date'] == prior_day else None)
        return self._atr_cache[key]

    def consecutive_losses(self):
        losses = 0
        for row in reversed(self.closed_trades):
            if row['net_pnl'] < 0:
                losses += 1
            else:
                break
        return losses

    @staticmethod
    def daily_frame(records, fields):
        frame = pd.DataFrame.from_records(records) if records else pd.DataFrame(columns=fields)
        if records:
            frame['complete'] = [row.get('complete', True) for row in records]
        return frame

    def note(self, day, code, reason, *, at=None, detail=None, blockers=None):
        key = (day, code, reason)
        if key not in self.seen_decisions:
            self.seen_decisions.add(key)
            decision = dict(date=day, code=code, at=at, reason=reason, detail=detail)
            if blockers:
                decision['blockers'] = blockers
            self.decisions.append(decision)

    def reminder(self, kind, code, stamp, *, opened_on=None, target_quantity=None):
        day = stamp.date().isoformat()
        key = (code, opened_on or day, kind)
        if key not in self.reminders:
            self.reminders[key] = {
                'kind': kind, 'code': code, 'date': day, 'at': stamp.isoformat(),
                'opened_on': opened_on, 'target_quantity': target_quantity,
                'filled': False, 'filled_quantity': 0, 'fill_count': 0, 'blocked_reasons': [],
            }
        return self.reminders[key]

    @staticmethod
    def block_reminder(reminder, reason):
        if reason not in reminder['blocked_reasons']:
            reminder['blocked_reasons'].append(reason)

    @staticmethod
    def fill_reminder(reminder, fill):
        reminder['filled'] = True
        reminder['filled_quantity'] += fill['quantity']
        reminder['fill_count'] += 1
        reminder.setdefault('first_fill_at', fill['at'])
        reminder['last_fill_at'] = fill['at']

    def reminder_report(self):
        rows = sorted(self.reminders.values(), key=lambda row: (row['at'], row['code'], row['kind']))
        for row in rows:
            target = row['target_quantity']
            row['status'] = ('no_fill' if not row['filled'] else 'partial'
                             if target is not None and row['filled_quantity'] < target else 'filled')
            if not row['filled'] and not row['blocked_reasons']:
                # There may be no next eligible minute before the window ends.
                self.block_reminder(row, 'no_eligible_fill_in_window')
        return rows

    def setups_for(self, index):
        if not self.rules['enabled'] or self.rules['execution_mode'] == 'exit_only':
            return {}
        if index == 0:
            for code in self.symbols:
                self.note(self.calendar[index], code, 'signal_data_missing', detail='交易日历未覆盖前一交易日')
                self.missing_execution_data.add((self.calendar[index], code))
            return {}
        signal_day = self.calendar[index - 1]
        universe = self.bundle.get('universe')
        if universe is not None and signal_day not in universe:
            day = self.calendar[index]
            self.note(day, 'UNIVERSE', 'historical_universe_missing', detail='缺少信号日股票池记录')
            self.missing_execution_data.add((day, 'UNIVERSE'))
            return {}
        active_codes = universe[signal_day] if universe is not None else self.symbols
        clock = execution_time(signal_day, '15:05')
        benchmark = self.benchmark.loc[self.benchmark['date'] <= signal_day]
        self._regime_cache[signal_day] = market_regime(
            benchmark, base_exposure_pct=self.rules['max_exposure_pct'],
        )
        if self.rules.get('vol_target_pct'):
            self._vol_cache[signal_day] = volatility_target_scale(
                benchmark, target_annual_vol=self.rules['vol_target_pct'],
            )
        setups = {}
        for code in active_codes:
            if code in self.positions:
                continue
            item = self.symbols[code]
            history = self.histories[code]
            prefix = history.loc[history['date'] <= signal_day]
            if len(prefix) < 120 or len(benchmark) < 120 or prefix.iloc[-1]['date'] != signal_day or benchmark.iloc[-1]['date'] != signal_day:
                self.note(self.calendar[index], code, 'signal_data_missing', detail='信号日或基准缺少完整日线')
                self.missing_execution_data.add((self.calendar[index], code))
                continue
            review = item['reviews'].get(signal_day) or {}
            if review and datetime.fromisoformat(review['recorded_at'].replace('Z', '+00:00')) > clock:
                review = {}
            setup = build_setup(prefix, benchmark, asset_type=item['type'],
                                name=review.get('name', code), now=clock,
                                min_close_position=self.rules.get('min_close_position'),
                                require_positive_rs=self.rules.get('require_positive_rs', False),
                                pullback_mode=self.rules.get('pullback_mode', 'fixed_3d'),
                                adaptive_stop_cap=self.rules.get('adaptive_stop_cap', False))
            if setup['signal_date'] != signal_day:
                self.note(self.calendar[index], code, 'signal_data_missing',
                          detail='信号日或基准日线未确认完整')
                self.missing_execution_data.add((self.calendar[index], code))
            elif setup.get('eligible'):
                setups[code] = setup
        if self.rules.get('rank_by_strength'):
            return dict(sorted(setups.items(),
                               key=lambda x: (-x[1]['evidence']['composite_score'], -x[1]['evidence']['amount20'], x[0])))
        return dict(sorted(setups.items(), key=lambda x: (-x[1]['evidence']['amount20'], x[0])))

    def review_for(self, code, setup, now):
        item = self.symbols[code]
        review = item['reviews'].get(setup['signal_date'])
        if not review or datetime.fromisoformat(review['recorded_at'].replace('Z', '+00:00')) > now:
            return None
        return review

    def mark(self, prices):
        if self.positions.keys() - prices.keys():
            return None
        equity = money(self.cash + sum(p.quantity * prices[p.code] for p in self.positions.values()))
        self.high_water = max(self.high_water, equity)
        drawdown = money(self.high_water - equity)
        self.observed_intraday_drawdown = max(self.observed_intraday_drawdown, drawdown)
        eff_budget = resolve_dynamic_limits(equity, self.settings, self.rules)['loss_budget']
        if drawdown >= eff_budget:
            self.budget_locked = True
        return equity

    def record_fill(self, code, kind, side, quantity, reference, price, at, label, reason, *, signal_at=None, signal_date=None):
        notional = money(price * quantity)
        charges = costs_for(kind, side, notional, self.cost_model, execution_costs=self.execution_costs)
        sign = 1 if side == 'sell' else -1
        self.cash = money(self.cash + sign * notional - charges['fees'])
        fill = dict(sequence=len(self.fills) + 1, date=at.date().isoformat(), at=at.isoformat(),
                    price_bar_end=label, code=code, type=kind, side=side,
                    quantity=quantity, reference_price=reference, price=price, notional=notional,
                    reason=reason, signal_at=signal_at, signal_date=signal_date,
                    slippage=money(abs(price - reference) * quantity), **charges)
        self.fills.append(fill)
        return fill

    def risk_quantity(self, code, kind, plan, prices, price, equity, index):
        signal_day = plan.get('signal_date') or (self.calendar[index - 1] if index > 0 else None)
        corr_info = None
        if self.rules.get('correlation_guard') and self.positions and signal_day:
            cand_hist = self.histories[code].loc[self.histories[code]['date'] <= signal_day]
            held_hists = {
                held_code: self.histories[held_code].loc[self.histories[held_code]['date'] <= signal_day]
                for held_code in self.positions
            }
            bench_hist = self.benchmark.loc[self.benchmark['date'] <= signal_day]
            corr_info = correlation_check(
                cand_hist, held_hists, benchmark_frame=bench_hist,
                max_pair_corr=self.rules.get('max_pair_correlation', V2_RECOMMENDED['max_pair_correlation']),
            )
            corr_info['missing_codes'] = sorted(set(held_hists) - corr_info['pairs'].keys())
        cfg = {
            'baseline_equity': self.initial_cash,
            'max_additional_loss': self.settings['loss_budget'],
            'cash': self.cash,
            'positions': [
                dict(code=p.code, type=p.kind, name=p.plan['name'], quantity=p.quantity,
                     cost=p.entry_price, sector=p.plan['sector']) for p in self.positions.values()
            ],
            'trade_plans': {p.code: {**p.plan, 'stop_loss': p.stop} for p in self.positions.values()} | {code: plan},
            'strategy_v1': self.rules,
        }
        account = dict(initialized=True, verified=True, needs_reconcile=False, opens_today=self.opens_today,
                       paused=self.budget_locked or index <= self.pause_through, high_water=self.high_water,
                       drawdown=money(self.high_water - equity), adjusted_equity=equity, net_external_flow=0.0,
                       consecutive_losses=self.consecutive_losses(),
                       recent_pnls=[row['net_pnl'] for row in self.closed_trades[-5:]],
                       vol_target=self._vol_cache.get(signal_day),
                       market_regime=self._regime_cache.get(signal_day))
        result = compute(cfg, prices, fresh=True, strategy_account=account,
                         execution_costs=self.execution_costs,
                         watch_quotes=[dict(code=code, price=price, asset_type=kind, name=plan['name'],
                                            correlation=corr_info)])
        return result['sizing'][0], result['available_new_risk']

    def buy(self, index, label, code, setup, session, previous, bar, prices):
        day = self.calendar[index]
        now = execution_time(day, label, open_of_bar=True)
        at = now.isoformat()
        levels = setup['levels']
        trigger = levels['trigger_price']
        cap = levels['entry_price']
        if not trigger <= previous['close'] <= cap:
            return False
        tick_slippage = self.cost_model['slippage_rate']
        kind = self.symbols[code]['type']
        review = self.review_for(code, setup, now)
        if not review:
            self.note(day, code, 'point_in_time_review_missing', at=at)
            self.missing_execution_data.add((day, code))
            return False
        if (not all(review[key] for key in REVIEW_FIELDS)
                or (kind == 'etf' and not review['equity_etf'])):
            self.note(day, code, 'point_in_time_review_rejected', at=at)
            return False
        reminder = self.reminder('breakout', code, now)
        reference = bar['open']
        if not trigger <= reference <= cap:
            self.note(day, code, 'entry_outside_range', at=at)
            self.block_reminder(reminder, 'entry_outside_range')
            return False
        price = try_price(reference, kind, 'buy', tick_slippage)
        if not session['lower_limit'] < reference < session['upper_limit'] or price >= session['upper_limit']:
            self.note(day, code, 'entry_price_limit', at=at)
            self.block_reminder(reminder, 'entry_price_limit')
            return False
        if price > cap:
            self.note(day, code, 'slippage_above_cap', at=at)
            self.block_reminder(reminder, 'slippage_above_cap')
            return False
        equity = self.mark(prices)
        if equity is None:
            self.note(day, code, 'held_quotes_missing', at=at)
            self.block_reminder(reminder, 'held_quotes_missing')
            return False
        plan = {**levels, 'strategy_version': '1.0', 'setup_verified': True, 'name': review['name'],
                'sector': review['sector'], 'signal_date': setup['signal_date'],
                'setup_evidence': setup['evidence'],
                'review': {key: review[key] for key in REVIEW_FIELDS}, 'equity_etf': review.get('equity_etf')}
        sized, available_risk = self.risk_quantity(code, kind, plan, prices, price, equity, index)
        if not sized['max_buy_shares']:
            self.note(day, code, 'risk_blocked', at=at, detail=sized['reason'], blockers=sized['blockers'])
            self.block_reminder(reminder, 'risk_blocked')
            return False
        qty = min(sized['max_buy_shares'], round_lot(previous['volume'] * self.cost_model['prior_minute_participation']))
        eff_per_trade_risk = sized.get('effective_per_trade_risk', self.settings['per_trade_risk'])
        use_dynamic_fee = self.rules.get('dynamic_fee_reserve') is True
        while qty >= 100:
            fee_floor = (dynamic_fee_reserve(kind, qty * price, self.execution_costs)
                         if use_dynamic_fee else self.settings['fee_reserve'])
            economics = entry_economics(kind, qty, price, levels['stop_loss'], levels['take_profit_1'],
                                        fee_floor, self.execution_costs)
            buy_fee = economics['expected_entry_fee']
            risk = economics['total_planned_risk']
            reward_risk = economics['reward_risk']
            if (qty * price + buy_fee <= self.cash and risk <= min(eff_per_trade_risk, available_risk)
                    and reward_risk is not None and reward_risk + 1e-10 >= self.settings['min_reward_risk']):
                trade = self.record_fill(code, kind, 'buy', qty, reference, price, now, label, 'breakout',
                                         signal_at=now.isoformat(), signal_date=setup['signal_date'])
                trade.update(initial_risk=risk, stop_loss=levels['stop_loss'],
                             take_profit_1=levels['take_profit_1'], take_profit_2=levels['take_profit_2'],
                             entry_cap=cap, trigger_price=trigger, review_recorded_at=review['recorded_at'],
                             review_sources=review['sources'])
                self.fill_reminder(reminder, trade)
                self.positions[code] = Position(
                    code, kind, plan, day, price, buy_fee, risk, qty, qty,
                    highest_price=price,
                    tick_size=float(levels.get('tick_size', 0.001 if kind == 'etf' else 0.01)),
                )
                return True
            qty -= 100
        self.note(day, code, 'round_lot_cost_or_depth', at=at)
        self.block_reminder(reminder, 'round_lot_cost_or_depth')
        return False

    def exit_candidate(self, position, bar, index):
        if position.stop_signal_at:
            return position.stop_signal_kind, position.quantity
        trailing_mode = self.rules.get('trailing_mode')
        if (trailing_mode not in TRAILING_MODES and 'take_profit_2' not in self.disabled_profit_targets
                and bar['high'] >= position.plan['take_profit_2']):
            return 'take_profit_2', position.quantity
        remaining = position.first_target_quantity - position.tp1_sold
        if ('take_profit_1' not in self.disabled_profit_targets and remaining > 0
                and bar['high'] >= position.plan['take_profit_1']):
            return 'take_profit_1', remaining
        if remaining == 0:
            if trailing_mode == 'ma10':
                ma10 = self.ma10_for(position.code, index)
                if ma10 is not None and ma10 > position.stop and bar['close'] <= ma10:
                    return 'trailing_ma10', position.quantity
            elif trailing_mode in ('ema10', 'ema20'):
                # Qullamaggie close-confirmed EMA trail: evaluate near session close (>= 14:45) to avoid intraday shakeouts.
                span = 10 if trailing_mode == 'ema10' else 20
                ema = self.ema_for(position.code, index, span)
                if (ema is not None and ema > position.stop
                        and bar.get('time', '15:00') >= '14:45' and bar['close'] <= ema):
                    return f'trailing_{trailing_mode}', position.quantity
        if self.rules['exit_mode'] == 'time_first':
            age = index - self.calendar.index(position.bought_on) + 1
            if age >= 10:
                return 'time_10', position.quantity
            if age > 5:
                day5 = self.calendar[index - age + 5]
                daily = self.histories[position.code]
                row = daily.loc[(daily['date'] == day5) & daily['complete'], 'close']
                if (not row.empty and row.iloc[0] - position.entry_price
                        < position.entry_price - position.plan['stop_loss']):
                    return 'time_5', position.quantity
        return None

    def observe_entries(self, day, label, setups, current, unavailable):
        # The completed bar is known here even when no adjacent bar is supplied.
        # These windows are the signal times for the next-bar entry windows below.
        if not ('09:45' <= label <= '11:29' or '13:01' <= label <= '14:44'):
            return
        stamp = execution_time(day, label)
        for code, setup in setups.items():
            if code not in current or code in unavailable:
                continue
            trigger, cap = setup['levels']['trigger_price'], setup['levels']['entry_price']
            if not trigger <= current[code]['close'] <= cap:
                continue
            review = self.review_for(code, setup, stamp)
            if (review and all(review[key] for key in REVIEW_FIELDS)
                    and (self.symbols[code]['type'] != 'etf' or review['equity_etf'])):
                self.reminder('breakout', code, stamp)

    def sell(self, index, label, position, previous, bar, session):
        day = self.calendar[index]
        now = execution_time(day, label, open_of_bar=True)
        code = position.code
        candidate = self.exit_candidate(position, previous, index)
        if candidate is None:
            return
        reason, quantity = candidate
        signal_stamp = (datetime.fromisoformat(position.stop_signal_at) if position.stop_signal_at
                        else execution_time(day, previous['time']))
        reminder = self.reminder(reason, code, signal_stamp, opened_on=position.bought_on,
                                 target_quantity=quantity)
        if day <= position.bought_on:
            self.note(day, code, 't_plus_one', at=now.isoformat(), detail=reason)
            self.block_reminder(reminder, 't_plus_one')
            return
        reference = bar['open']
        if reference <= session['lower_limit']:
            self.note(day, code, 'exit_price_limit', at=now.isoformat(), detail=reason)
            self.block_reminder(reminder, 'exit_price_limit')
            return
        price = max(session['lower_limit'], try_price(reference, position.kind, 'sell', self.cost_model['slippage_rate']))
        if reason in PROFIT_TARGETS and price < position.plan[reason]:
            self.note(day, code, 'target_not_executable_at_next_open', at=now.isoformat(), detail=reason)
            self.block_reminder(reminder, 'target_not_executable_at_next_open')
            return
        quantity = min(quantity, round_lot(previous['volume'] * self.cost_model['prior_minute_participation']))
        if quantity < 100:
            self.note(day, code, 'exit_depth_insufficient', at=now.isoformat(), detail=reason)
            self.block_reminder(reminder, 'exit_depth_insufficient')
            return
        fill = self.record_fill(code, position.kind, 'sell', quantity, reference, price, now, label, reason,
                                signal_at=signal_stamp.isoformat(), signal_date=position.plan['signal_date'])
        self.fill_reminder(reminder, fill)
        position.quantity -= quantity
        position.realized_gross = money(position.realized_gross + (price - position.entry_price) * quantity)
        position.exit_fees = money(position.exit_fees + fill['fees'])
        position.sell_fills.append(fill['sequence'])
        if reason == 'take_profit_1':
            position.tp1_sold += quantity
        if position.quantity:
            return
        net = money(position.realized_gross - position.entry_fees - position.exit_fees)
        self.closed_trades.append(dict(code=code, type=position.kind, signal_date=position.plan['signal_date'],
                                       opened_on=position.bought_on, closed_on=day, entry_price=position.entry_price,
                                       quantity=position.initial_quantity, gross_pnl=position.realized_gross,
                                       net_pnl=net, fees=money(position.entry_fees + position.exit_fees),
                                       initial_risk=position.initial_risk, net_r=round(net / position.initial_risk, 6),
                                       exit_reason=reason, sell_fills=position.sell_fills))
        del self.positions[code]
        if len(self.closed_trades) >= 3 and all(row['net_pnl'] < 0 for row in self.closed_trades[-3:]):
            self.pause_through = index + 2

    def replay_day(self, index):
        day = self.calendar[index]
        self.opens_today = 0
        setups = self.setups_for(index)
        self.technical_signal_count += len(setups)
        cancelled = {}
        tracked = set(self.positions) | set(setups)
        sessions = {code: self.symbols[code]['sessions'].get(day) for code in tracked}
        for code in sorted(tracked):
            session = sessions[code]
            if not session or session.get('corporate_action_clear') is not True:
                reason = 'missing_execution_session' if not session else 'corporate_action_unverified'
                self.note(day, code, reason)
                self.missing_execution_data.add((day, code))
                if code in self.positions:
                    self.halted = dict(date=day, code=code, reason=reason)
                    return
            elif session['status'] == 'suspended':
                self.note(day, code, 'suspended')
            elif code in setups and session['open'] > setups[code]['levels']['entry_price']:
                self.note(day, code, 'open_above_cap', at=execution_time(day, '09:30').isoformat())
                cancelled[code] = 'open_above_cap'
        minutes = {code: {bar['time']: bar for bar in session['minutes']}
                   for code, session in sessions.items() if session and session['status']=='open'
                   and session['corporate_action_clear']}
        suspended = {code for code, session in sessions.items() if session and session['status']=='suspended'
                     and code in self.last_close}
        previous, broken = {}, set()
        opened_code = None
        for label in MINUTE_ENDS:
            current = {code: series[label] for code, series in minutes.items() if label in series}
            missing = set(minutes) - current.keys()
            for code in sorted(missing - broken):
                self.note(day, code, 'minute_gap', detail=label)
                if code in self.positions or (not opened_code and code not in cancelled):
                    self.missing_execution_data.add((day, code))
            broken.update(missing)
            # The first afternoon bar has no adjacent completed bar.
            if label == '13:01':
                previous = {}
            opening_prices = {code: bar['open'] for code, bar in current.items()}
            opening_prices.update({code: self.last_close[code] for code in suspended})
            self.mark(opening_prices)
            if label <= '14:57':
                for code, position in list(self.positions.items()):
                    if code in current and code in previous:
                        self.sell(index, label, position, previous[code], current[code], sessions[code])
            if not opened_code and not (self.positions.keys() & (broken | suspended)) and (
                '09:46' <= label <= '11:30' or '13:02' <= label <= '14:45'
            ):
                for code, setup in setups.items():
                    if code not in cancelled and code in previous and code in current and code not in broken:
                        if self.buy(index, label, code, setup, sessions[code], previous[code], current[code], opening_prices):
                            opened_code = code
                            self.opens_today += 1
                            break
            # Read high, low, close and volume only once this bar is complete.
            for code, position in self.positions.items():
                if code not in current:
                    continue
                bar = current[code]
                stamp = execution_time(day, label)
                if not position.stop_signal_at and bar['low'] <= position.stop:
                    position.stop_signal_at = stamp.isoformat()
                    if position.bought_on == day:
                        self.note(day, code, 't_plus_one', at=position.stop_signal_at, detail='止损已触发，等待可卖')
                elif (not position.stop_signal_at and self.rules.get('trailing_mode') == 'atr'
                      and position.tp1_sold >= position.first_target_quantity):
                    atr = self.atr_for(code, index)
                    if atr is not None:
                        trail = round(position.highest_price - self.rules.get('trailing_atr_mult', 2.0) * atr, 4)
                        if trail > position.stop and bar['low'] <= trail:
                            position.stop_signal_at = stamp.isoformat()
                            position.stop_signal_kind = 'trailing_atr'
                # A bar's new high may only arm protection for subsequent bars.
                position.highest_price = max(position.highest_price, bar['high'])
                be_r = self.rules.get('breakeven_r')
                if be_r is not None and position.breakeven_price is None:
                    r_share = position.entry_price - position.plan['stop_loss']
                    if r_share > 0 and position.highest_price >= position.entry_price + be_r * r_share:
                        estimate = estimated_breakeven_stop(
                            position.kind, position.entry_price, position.quantity, tick_size=position.tick_size,
                            execution_costs=self.execution_costs,
                            entry_fee=position.entry_fees * position.quantity / position.initial_quantity)
                        if estimate and estimate['price'] < min(bar['close'], position.plan['take_profit_1']):
                            position.breakeven_price = estimate['price']
                candidate = self.exit_candidate(position, bar, index)
                if candidate:
                    kind, quantity = candidate
                    signal_stamp = datetime.fromisoformat(position.stop_signal_at) if position.stop_signal_at else stamp
                    reminder = self.reminder(kind, code, signal_stamp, opened_on=position.bought_on,
                                             target_quantity=quantity)
                    if day <= position.bought_on:
                        self.block_reminder(reminder, 't_plus_one')
                elif self.rules['exit_mode'] == 'price_first':
                    levels = self.structure_for(code, index)
                    if levels and bar['close'] < levels['support']:
                        self.note(day, code, 'structure_support', at=stamp.isoformat(),
                                  detail='跌破结构支撑，记录为复核观察')
                    elif levels and levels['weakness_armed'] and bar['close'] < levels['ma20']:
                        self.note(day, code, 'structure_weakness', at=stamp.isoformat(),
                                  detail='量价结构走弱，记录为复核观察')
            if not opened_code and not (self.positions.keys() & (broken | suspended)):
                self.observe_entries(day, label, setups, current, broken | cancelled.keys())
            closing_prices = {code: bar['close'] for code, bar in current.items()}
            closing_prices.update({code: self.last_close[code] for code in suspended})
            self.mark(closing_prices)
            previous = current
        reasons_recorded = {code for date, code, _ in self.seen_decisions if date == day}
        suspended_held = bool(self.positions.keys() & suspended)
        for code in setups:
            if code != opened_code and code not in reasons_recorded:
                reason = ('daily_entry_limit' if opened_code else
                          'held_position_suspended' if suspended_held else 'trigger_not_filled')
                self.note(day, code, reason, at=execution_time(day, '14:45').isoformat())
        for code in setups:
            reminder = self.reminders.get((code, day, 'breakout'))
            if reminder and not reminder['filled']:
                if code in broken:
                    self.block_reminder(reminder, 'minute_gap')
                if opened_code and opened_code != code:
                    self.block_reminder(reminder, 'daily_entry_limit')
        self.last_close.update(closing_prices)
        missing_marks = sorted(self.positions.keys() - closing_prices.keys())
        equity = self.mark(closing_prices)
        self.equity_curve.append(dict(date=day, equity=equity, cash=self.cash,
                                      positions=len(self.positions), missing_marks=missing_marks))
        if missing_marks:
            for code in missing_marks:
                self.note(day, code, 'closing_mark_missing')
                self.missing_execution_data.add((day, code))

    def run(self):
        for index in range(self.start_index, self.end_index + 1):
            if not self.halted:
                self.replay_day(index)
            if self.halted:
                self.equity_curve.append(dict(date=self.calendar[index], equity=None, cash=self.cash,
                                              positions=len(self.positions), missing_marks=sorted(self.positions)))
        return self


def run_backtest(bundle, start, end, initial_cash=100000.0, *, bundle_sha256=None, costs=None, rules=None,
                 disabled_profit_targets=()):
    validate_bundle(bundle)
    simulation = Replay(bundle, start, end, initial_cash, costs, rules=rules,
                        disabled_profit_targets=disabled_profit_targets).run()
    summary = summarize(simulation.initial_cash, simulation.equity_curve, simulation.fills,
                        simulation.closed_trades, bundle['securities'], simulation.decisions)
    summary['execution_coverage_complete'] = not simulation.missing_execution_data and not simulation.halted
    summary['unverified_symbol_sessions'] = len(simulation.missing_execution_data)
    summary['technical_signal_count'] = simulation.technical_signal_count
    summary['observed_intraday_max_drawdown'] = simulation.observed_intraday_drawdown
    summary['coverage_reasons'] = dict(Counter(d['reason'] for d in simulation.decisions
                                               if (d['date'], d['code']) in simulation.missing_execution_data))
    return {
        'meta': {
            'engine': PROFILE, 'start': start, 'end': end, 'demo': bundle.get('demo') is True,
            'source': bundle['source'], 'calendar_source': bundle['calendar_source'],
            'universe_source': bundle.get('universe_source') if 'universe' in bundle else None,
            'universe_mode': 'dated' if 'universe' in bundle else 'fixed',
            'input_digests': bundle.get('input_digests', {}),
            'input_coverage': audit_coverage(bundle, start, end),
            'bundle_sha256': bundle_sha256 or hashlib.sha256(json.dumps(
                bundle, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest(),
            'engine_sha256': hashlib.sha256(b''.join((ROOT / f).read_bytes() for f in BACKTEST_ENGINE_FILES)).hexdigest(),
            'price_basis': bundle['price_basis'], 'initial_cash': simulation.initial_cash,
            'rules': simulation.rules, 'costs': simulation.cost_model, 'universe_size': len(bundle['securities']),
            'asset_kinds': sorted({item['type'] for item in bundle['securities'].values()}),
            'fee_sources': fee_sources(simulation.cost_model), 'fee_source_note': fee_source_note(simulation.cost_model),
            'rule_source': 'account' if rules is not None else 'defaults',
            'disabled_profit_targets': sorted(simulation.disabled_profit_targets),
            'reminder_counting': '买入按证券和信号交易日计一次，需完成分钟进入固定区间并通过当时的复核。'
                                 '止盈、止损按每次持仓及各类触发计一次。'
                                 '同一提醒有任意相关模拟成交即计为可成交，部分成交单独注明。'
                                 '重复触发及多笔分批成交合并。关闭止盈仅改变这一档退出，买入及止损规则保持不变。',
            'halted': simulation.halted,
            'execution_model': '收盘后计算信号。次交易日观察已完成分钟，按下一分钟开盘估算成交，'
                               '可成交量以此前一完整分钟成交量乘参与率估算。T+1，固定止损和两段目标，'
                               '同根分钟先判止损，退出在可卖且盘口价格限制满足时模拟。期末按完整分钟收盘估值。',
            'limitations': [
                '分钟K线无法核实盘口深度或开盘实际排队，分钟参与率为成交量代理。',
                '原始日线与分钟价统一。持仓遇到未核实公司行动或缺失整场行情时暂停结算。',
                '样本由数据包限定，需另外验证历史股票池、停牌退市、公告证据和样本外表现。',
                '历史股票池按信号日读取。固定名单可能存在幸存者偏差。',
                '净值曲线采用日终估值，策略风险闸门另按分钟开收盘观察。',
            ],
        },
        'summary': summary, 'fills': simulation.fills, 'closed_trades': simulation.closed_trades,
        'equity_curve': simulation.equity_curve, 'decisions': simulation.decisions,
        'reminders': simulation.reminder_report(),
        'open_positions': [
            dict(code=p.code, quantity=p.quantity, entry_price=p.entry_price, stop_loss=p.stop,
                 initial_risk=p.initial_risk, stop_pending=p.stop_signal_at is not None) for p in simulation.positions.values()
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--demo', action='store_true', help='运行明确标注的合成案例')
    source.add_argument('--bundle', type=Path, help='历史分钟、日线、交易日历和复核证据 JSON')
    source.add_argument('--write-demo-bundle', type=Path, help='将合成案例导出为数据包样例')
    parser.add_argument('--start', help='回放开始交易日 YYYY-MM-DD')
    parser.add_argument('--end', help='回放结束交易日 YYYY-MM-DD')
    parser.add_argument('--initial-cash', type=float, default=100000.0)
    parser.add_argument('--audit-only', action='store_true', help='只核对输入覆盖，输出JSON，不生成成交')
    parser.add_argument('--account-output', type=Path, default=ROOT / 'output',
                        help='实盘运行数据目录；回放读取同目录的券商费率及上一级的 config.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'output' / 'v1_backtest')
    args = parser.parse_args()
    try:
        if args.write_demo_bundle:
            with args.write_demo_bundle.open('x', encoding='utf-8') as file:
                json.dump(demo_bundle(), file, ensure_ascii=False, indent=2, allow_nan=False)
                file.write('\n')
            print(args.write_demo_bundle)
            return
        if args.demo:
            bundle, digest = demo_bundle(), None
            start = args.start or bundle['calendar'][-3]
            end = args.end or bundle['calendar'][-1]
        else:
            if not args.start or not args.end:
                parser.error('历史数据包须指定 --start 和 --end')
            bundle, digest = load_bundle(args.bundle)
            start, end = args.start, args.end
        if args.audit_only:
            coverage = audit_coverage(bundle, start, end)
            print(json.dumps({'bundle_sha256': digest, **coverage}, ensure_ascii=False, indent=2))
            return
        profile = load_account_profile(args.account_output) if args.bundle else None
        params = {key: profile[key] for key in ('rules', 'costs')} if profile is not None else {}
        result = run_backtest(bundle, start, end, args.initial_cash, bundle_sha256=digest, **params)
        save_report(result, args.output)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps({'report': str(args.output / 'result.json'), 'demo': result['meta']['demo'],
                      'summary': result['summary']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
