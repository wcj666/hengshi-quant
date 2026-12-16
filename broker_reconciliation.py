"""Preview and adopt a complete broker snapshot in a single account write."""
from __future__ import annotations

import csv
import hmac
import io
import re
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

from flask import jsonify, request

from broker_snapshot import adopted_broker_snapshot, latest_broker_snapshot
from trade_levels import build_cost_auto_plan, cost_reference_levels
from trade_reconciliation import (CN, CODE, cents, decimal, digest, integer, ledger_anchor,
                                  matches_receipt, position_signature, prepare_archive, timestamp)


POSITION_COLUMNS = {
    '代码': 'code', '证券代码': 'code', '名称': 'name', '证券名称': 'name', '类型': 'type', '证券类型': 'type',
    '持仓': 'quantity', '持仓数量': 'quantity', '可卖': 'available_quantity', '可卖数量': 'available_quantity',
    '成本': 'cost', '成本价': 'cost', '现价': 'screenshot_price', '当前价': 'screenshot_price', '市值': 'market_value',
    '参考市值': 'market_value', '持仓盈亏': 'broker_floating_pnl', '浮动盈亏': 'broker_floating_pnl',
    '当日盈亏': 'broker_daily_pnl', '当日参考盈亏': 'broker_daily_pnl',
}
REQUIRED_COLUMNS = {'code', 'quantity', 'cost', 'screenshot_price', 'market_value'}
OPTIONAL_BALANCES = {'broker_total_pnl': '券商总盈亏', 'broker_daily_reference_pnl': '当日参考盈亏',
                     'positions_floating_pnl': '持仓浮动盈亏', 'released_pnl': '已清仓盈亏'}
GROUPED_NUMBER = re.compile(r'[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?')


def _currency(value, label, *, minimum='0', optional=False):
    if optional and value in (None, ''):
        return None
    amount = decimal(value, label, minimum)
    if amount != cents(amount):
        raise ValueError(f'{label}最多保留两位小数')
    return cents(amount)


def _table_cell(key, value):
    value = value.strip()
    if key not in ('code', 'name', 'type') and GROUPED_NUMBER.fullmatch(value):
        return value.replace(',', '')
    return value


def _holding_rows(body):
    if 'positions' in body:
        rows = body['positions']
    else:
        table = body.get('holdings_table', '')
        if not isinstance(table, str) or len(table) > 100_000:
            raise ValueError('持仓表过大')
        table = table.lstrip('\ufeff').strip('\r\n')
        if not table.strip():
            rows = []
        else:
            delimiter = '\t' if '\t' in table.splitlines()[0] else ','
            try:
                reader = csv.reader(io.StringIO(table, newline=''), delimiter=delimiter, strict=True)
                fields = [POSITION_COLUMNS.get(value.strip(), value.strip()) for value in next(reader, [])]
                if len(fields) != len(set(fields)) or not REQUIRED_COLUMNS <= set(fields):
                    raise ValueError('持仓表头须包含代码、持仓、成本、现价、市值，且列名不能重复')
                rows = []
                for row in reader:
                    if not any(value.strip() for value in row):
                        continue
                    if len(row) > len(fields):
                        raise ValueError(f'持仓表第 {reader.line_num} 行超过表头列数')
                    rows.append({key: _table_cell(key, value) for key, value in zip(fields, row)})
            except csv.Error as exc:
                raise ValueError(f'持仓表格式错误。{exc}') from exc
    if not isinstance(rows, list) or len(rows) > 500:
        raise ValueError('持仓表最多支持 500 只证券')
    if not rows and body.get('empty_positions') is not True:
        raise ValueError('确认券商完整持仓为空后，才能将本地台账同步为零持仓')
    if rows and body.get('empty_positions') is True:
        raise ValueError('持仓表有证券，请取消零持仓选项')
    return rows


def _normalize_position(row, existing, watched):
    if not isinstance(row, dict):
        raise ValueError('持仓行格式无效')
    code = str(row.get('code') or '').strip()
    if not CODE.fullmatch(code):
        raise ValueError('券商证券代码须为 6 位数字')
    previous, watch = existing.get(code, {}), watched.get(code, {})
    known_type = previous.get('type') or watch.get('type')
    name = str(row.get('name') or previous.get('name') or watch.get('name') or '').strip()
    kind = str(row.get('type') or known_type or '').strip().lower()
    kind = {'股票': 'stock', '可转债': 'convertible', '转债': 'convertible'}.get(kind, kind)
    if not name or len(name) > 36 or kind not in ('stock', 'etf', 'convertible'):
        raise ValueError(f'{code} 请填写证券名称及类型，类型支持股票、ETF、可转债')
    if previous.get('type') and kind != previous['type']:
        raise ValueError(f'{code} 证券类型与现有持仓不一致')
    qty = integer(row.get('quantity'), f'{code} 持仓数量', '1')
    sellable_value = row.get('available_quantity')
    sellable = integer(sellable_value, f'{code} 可卖数量') if sellable_value not in (None, '') else None
    if sellable is not None and sellable > qty:
        raise ValueError(f'{code} 可卖数量不能超过持仓量')
    cost = decimal(row.get('cost'), f'{code} 持仓成本（须为正）', '.00000001', '100000')
    quote = decimal(row.get('screenshot_price'), f'{code} 截图现价', '.000001', '100000')
    market_value = _currency(row.get('market_value'), f'{code} 截图市值')
    if abs(quote * qty - market_value) > Decimal('.011'):
        raise ValueError(f'{code} 持仓数量 × 截图现价与该行市值不一致')
    snapshot = dict(code=code, name=name, type=kind, quantity=qty, cost=float(cost),
                    screenshot_price=float(quote), market_value=float(market_value), available_quantity=sellable)
    for key, label in (('broker_floating_pnl', '持仓盈亏'), ('broker_daily_pnl', '当日盈亏')):
        value = _currency(row.get(key), f'{code} {label}', minimum='-10000000000', optional=True)
        if value is not None:
            snapshot[key] = float(value)
    position = {**previous, 'code': code, 'name': name, 'type': kind, 'quantity': qty, 'cost': float(cost),
                'baseline_price': previous.get('baseline_price') or float(quote)}
    position.pop('available_quantity', None)
    return snapshot, position, market_value


def _auto_cost_plans_enabled(cfg, body):
    if isinstance(body, dict) and 'auto_cost_plans' in body:
        return body.get('auto_cost_plans') is True
    prefs = cfg.get('broker_sync_preferences')
    return isinstance(prefs, dict) and prefs.get('auto_cost_plans') is True


def _sync_cost_plans(cfg, existing, positions, *, stamp, apply_plans):
    """Compute cost-based stop/TP levels for every synced holding and optionally apply auto plans."""
    next_plans = deepcopy(cfg.get('trade_plans') or {})
    cost_levels = {}
    plan_changes = []
    for code in sorted(positions):
        pos = positions[code]
        levels = cost_reference_levels(cfg, pos)
        if not levels:
            continue
        prior = next_plans.get(code) if isinstance(next_plans.get(code), dict) else None
        was_held = code in existing
        is_auto = bool(prior and prior.get('auto_cost_plan') is True)
        is_stale_rebuy = bool(
            not was_held and prior and (
                prior.get('legacy_exit_only') is True
                or prior.get('stop_only') is True
                or is_auto
            )
        )
        if not prior:
            action, label = 'created', '按成本自动生成'
        elif is_stale_rebuy:
            action, label = 'rebuilt_rebuy', '重新买入·按新成本重算'
        elif is_auto:
            prior_cost = prior.get('cost_basis', prior.get('entry_price'))
            same_cost = (isinstance(prior_cost, (int, float))
                         and abs(float(prior_cost) - levels['cost']) < 1e-8)
            same_levels = (
                isinstance(prior.get('stop_loss'), (int, float))
                and isinstance(prior.get('take_profit_1'), (int, float))
                and isinstance(prior.get('take_profit_2'), (int, float))
                and abs(float(prior['stop_loss']) - levels['stop_loss']) < 1e-8
                and abs(float(prior['take_profit_1']) - levels['take_profit_1']) < 1e-8
                and abs(float(prior['take_profit_2']) - levels['take_profit_2']) < 1e-8
            )
            if same_cost and (same_levels or prior.get('breakeven_stop_raised') is True):
                action, label = 'unchanged', '沿用成本计划'
            else:
                action, label = 'updated', '成本变动·已重算'
        else:
            action, label = 'preserved_manual', '保留手工计划'
        cost_levels[code] = {
            **levels,
            'name': pos['name'],
            'action': action,
            'action_label': (label if apply_plans or action in ('preserved_manual', 'unchanged') else '仅参考预览'),
        }
        if apply_plans and action in ('created', 'rebuilt_rebuy', 'updated'):
            new_plan = build_cost_auto_plan(
                cfg, pos, synced_asof=stamp.isoformat(), prior_plan=prior,
                preserve_stop_floor=bool(was_held and action == 'updated'),
            )
            if new_plan:
                prior_qty = int((existing.get(code) or {}).get('quantity') or 0)
                prior_stop = prior.get('stop_loss') if isinstance(prior, dict) else None
                if (was_held and pos['quantity'] > prior_qty and isinstance(prior_stop, (int, float))
                        and levels['cost'] <= float(prior_stop)):
                    new_plan['add_on_warning'] = '下跌通道破位补仓警告：已锁定原固定止损，绝不随补仓下移'
                cost_levels[code].update({
                    'stop_loss': new_plan['stop_loss'],
                    'take_profit_1': new_plan['take_profit_1'],
                    'take_profit_2': new_plan['take_profit_2'],
                    'stop_floor_locked': bool(new_plan.get('stop_floor_locked')),
                    'add_on_warning': new_plan.get('add_on_warning'),
                })
                next_plans[code] = new_plan
                plan_changes.append({
                    'code': code,
                    'name': pos['name'],
                    'action': action,
                    'label': label,
                    'cost': levels['cost'],
                    'stop_loss': new_plan['stop_loss'],
                    'take_profit_1': new_plan['take_profit_1'],
                    'take_profit_2': new_plan['take_profit_2'],
                    'stop_floor_locked': bool(new_plan.get('stop_floor_locked')),
                    'add_on_warning': new_plan.get('add_on_warning'),
                })
    if apply_plans:
        for code in sorted(set(existing) - set(positions)):
            prior = next_plans.get(code)
            if isinstance(prior, dict) and prior.get('auto_cost_plan') is True:
                next_plans.pop(code, None)
                plan_changes.append({
                    'code': code,
                    'name': existing[code].get('name', code),
                    'action': 'removed_auto',
                    'label': '已清仓·移除成本计划',
                })
    return cost_levels, next_plans, plan_changes


def _position_changes(existing, updated):
    fields = ('quantity', 'cost', 'name', 'type')
    changes = []
    for code in sorted(set(existing) | set(updated)):
        before, after = existing.get(code, {}), updated.get(code, {})
        if all(before.get(key) == after.get(key) for key in fields):
            continue
        changes.append({'code': code, 'name': (after or before)['name'],
                        'before': {key: before.get(key) for key in ('quantity', 'cost')},
                        'after': {key: after.get(key) for key in ('quantity', 'cost')},
                        'kind': 'updated' if before and after else 'added' if after else 'removed'})
    return changes


def prepare_snapshot(cfg, body, *, now=None, previous_snapshot=None):
    now = now or datetime.now(CN)
    if not isinstance(body, dict) or body.get('complete') is not True:
        raise ValueError('请确认已核对同一账户同一时间的完整持仓和现金')
    stamp = timestamp(body.get('asof'), '券商账户时间', now)
    anchor = ledger_anchor(cfg, previous_snapshot, now=now)
    if anchor and stamp < anchor[0]:
        raise ValueError('券商截图早于当前台账截止时间，请使用更新的截图')
    prior_events = cfg.get('reconciled_trades', []) + cfg.get('reconciled_cashflows', [])
    for event in prior_events:
        if event.get('executed_at') and stamp < timestamp(event['executed_at'], '已确认流水时间', now):
            raise ValueError('券商截图早于已确认的实际流水，请使用更新的截图')

    available = _currency(body.get('available_cash'), '券商可用现金')
    frozen = _currency(body.get('frozen_cash'), '券商冻结资金')
    withdrawable = _currency(body.get('withdrawable_cash'), '券商可取资金', optional=True)
    if withdrawable is not None and withdrawable > available:
        raise ValueError('券商可取资金不能超过可用现金')
    total_assets = _currency(body.get('total_assets'), '券商总资产', minimum='.01')
    declared_market = _currency(body.get('total_market_value'), '券商持仓总市值', optional=True)
    existing = {str(row['code']).zfill(6): row for row in cfg.get('positions', []) if row['quantity'] > 0}
    watched = {str(row.get('code')).zfill(6): row for row in cfg.get('watchlist', [])}
    holdings, positions, market_value = {}, {}, Decimal('0')
    for row in _holding_rows(body):
        view, position, row_value = _normalize_position(row, existing, watched)
        code = position['code']
        if code in holdings:
            raise ValueError(f'{code} 重复出现，请核对完整持仓表')
        holdings[code], positions[code] = view, position
        market_value += row_value
    if declared_market is not None and abs(market_value - declared_market) > Decimal('.01'):
        raise ValueError('各证券市值合计与券商持仓总市值不一致')
    screenshot_market = market_value if declared_market is None else declared_market
    if abs(screenshot_market + available + frozen - total_assets) > Decimal('.01'):
        raise ValueError('持仓总市值、可用现金及冻结资金之和与券商总资产不一致')

    snapshot = {'asof': stamp.isoformat(), 'source': '已核对的券商截图', 'available_cash': float(available),
                'frozen_cash': float(frozen), 'withdrawable_cash': float(withdrawable) if withdrawable is not None else None,
                'total_assets': float(total_assets), 'total_market_value': float(screenshot_market),
                'positions': list(holdings.values())}
    for key, label in OPTIONAL_BALANCES.items():
        value = _currency(body.get(key), label, minimum='-10000000000', optional=True)
        if value is not None:
            snapshot[key] = float(value)
    daily_return = body.get('broker_daily_reference_pct')
    if daily_return not in (None, ''):
        snapshot['broker_daily_reference_pct'] = float(decimal(daily_return, '当日参考收益率', '-100000', '100000'))
    if 'broker_total_pnl' in snapshot:
        snapshot['broker_pnl_label'] = '总盈亏'
    snapshot['positions'].sort(key=lambda row: row['code'])

    changes = _position_changes(existing, positions)
    apply_cost_plans = _auto_cost_plans_enabled(cfg, body)
    cost_levels, next_plans, cost_plan_changes = _sync_cost_plans(
        cfg, existing, positions, stamp=stamp, apply_plans=apply_cost_plans
    )
    fingerprint = digest(snapshot)
    adoption = cfg.get('broker_snapshot_adoption') or {}
    same_account = not changes and cfg['cash'] == float(available) and cfg.get('frozen_cash', 0) == float(frozen)
    repeated = fingerprint == adoption.get('digest') and same_account and not cost_plan_changes
    prior = adopted_broker_snapshot(cfg)
    if prior.get('asof') == snapshot['asof'] and (
            not same_account or snapshot['available_cash'] != prior['available_cash']
            or snapshot['frozen_cash'] != prior['frozen_cash']
            or position_signature(snapshot['positions']) != position_signature(prior['positions'])):
        raise ValueError('这个券商时间已同步持仓与现金。调整台账请使用更新的券商页面')
    balances = {'cash_before': cfg['cash'], 'cash_after': float(available),
                'frozen_before': cfg.get('frozen_cash', 0), 'frozen_after': float(frozen)}
    preview = dict(snapshot=snapshot, changes=changes, duplicate=repeated,
                   cost_levels=cost_levels, cost_plan_changes=cost_plan_changes,
                   auto_cost_plans_enabled=apply_cost_plans, **balances)
    updated = deepcopy(cfg)
    if not repeated:
        updated.update(cash=float(available), frozen_cash=float(frozen), positions=list(positions.values()),
                       broker_snapshot_adoption={'snapshot': snapshot, 'digest': fingerprint, 'adopted_at': now.isoformat()})
        if cost_plan_changes:
            updated['trade_plans'] = next_plans
        history_entry = {'adopted_at': now.isoformat(), 'snapshot_asof': stamp.isoformat(), 'digest': fingerprint,
                         'changes': changes, **balances}
        if cost_plan_changes:
            history_entry['cost_plan_changes'] = cost_plan_changes
        updated.setdefault('broker_snapshot_history', []).append(history_entry)
    return updated, preview


def broker_reconcile_status(cfg, output):
    receipt = cfg.get('trade_reconciliation') or {}
    snapshot = latest_broker_snapshot(output, cfg) or {}
    receipt_matches = bool(matches_receipt(cfg, receipt))
    snapshot_asof = snapshot.get('asof')
    receipt_asof = receipt.get('broker_asof')
    now = datetime.now(CN)
    use_receipt = receipt_matches and receipt_asof and (
        not snapshot_asof or timestamp(receipt_asof, '成交对账时间', now) >=
        timestamp(snapshot_asof, '券商截图时间', now))
    verified = receipt if use_receipt else snapshot
    anchor = ledger_anchor(cfg, snapshot, now=now)
    return {'cash': cfg['cash'], 'frozen_cash': cfg.get('frozen_cash', 0), 'positions': cfg.get('positions', []),
            'withdrawable_cash': verified.get('withdrawable_cash'),
            'cash_source': 'receipt' if use_receipt else 'snapshot' if snapshot else 'ledger',
            'last_checked': receipt_asof, 'last_checked_mode': receipt.get('mode', 'actual_events') if receipt else None,
            'last_checked_matches': receipt_matches, 'last_snapshot': snapshot_asof,
            'last_adopted': adopted_broker_snapshot(cfg).get('asof'),
            'archive_cutoff': anchor[0].isoformat() if anchor else None,
            'period_pnl': receipt.get('period_pnl') if use_receipt else None,
            'trades': list(reversed(cfg.get('reconciled_trades', [])[-100:])),
            'flows': list(reversed(cfg.get('reconciled_cashflows', [])[-100:])),
            'archived_trades': sorted(cfg.get('archived_trades', []), key=lambda item: item['executed_at'],
                                      reverse=True)[:100]}


def register_broker_reconciliation(app, *, output, config, save_config, trade_signature, write_lock):
    def register(name, prepare, has_changes, message, repeated_message):
        def preview():
            data = request.get_json(silent=True)
            with write_lock:
                cfg = config()
                previous = latest_broker_snapshot(output, cfg)
                _, result = prepare(cfg, data, previous_snapshot=previous)
                token = trade_signature(cfg, [name, data, previous]) if has_changes(result) else None
            return jsonify(**result, token=token)

        def confirm():
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or not isinstance(body.get('token'), str):
                raise ValueError('请先核对预览')
            with write_lock:
                cfg, data = config(), body.get('data')
                previous = latest_broker_snapshot(output, cfg)
                updated, result = prepare(cfg, data, previous_snapshot=previous)
                if not has_changes(result):
                    return jsonify(ok=True, message=repeated_message)
                signed = trade_signature(cfg, [name, data, previous])
                if not hmac.compare_digest(body['token'].encode(), signed.encode()):
                    return jsonify(error='本地台账或预览数据发生变化，请重新预览。'), 409
                save_config(updated)
                if name == 'broker-snapshot':
                    try:
                        import strategy_runtime as _sr
                        snap = result.get('snapshot') if isinstance(result, dict) else None
                        total_assets = (snap or {}).get('total_assets') if isinstance(snap, dict) else None
                        if _sr.enabled(updated) and isinstance(total_assets, (int, float)) and total_assets > 0:
                            _sr.observe(output, updated, float(total_assets), reconcile=True)
                    except Exception:
                        pass
            reply = message(result) if callable(message) else message
            return jsonify(ok=True, message=reply)

        app.add_url_rule(f'/api/{name}/preview', f'{name}_preview', preview, methods=['POST'])
        app.add_url_rule(f'/api/{name}/confirm', f'{name}_confirm', confirm, methods=['POST'])

    register(
        'broker-snapshot',
        prepare_snapshot,
        lambda result: not result['duplicate'],
        lambda result: (
            '已同步券商持仓与现金，并按买入成本自动更新止损/止盈位置；可返回主页「当前持仓行动」查看。'
            if result.get('cost_plan_changes')
            else '已同步券商持仓与现金。实际成交可在历史成交中归档。'
        ),
        '这份券商截图已同步。',
    )
    register('trade-archive', prepare_archive, lambda result: bool(result['events']),
             '实际成交已归档，当前持仓和现金保持原账。', '这些成交已记录。')
