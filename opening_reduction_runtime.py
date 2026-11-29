"""One trading day's opening reduction preview and desktop reminder."""
from datetime import datetime, time
import hashlib
import json
from pathlib import Path

from flask import jsonify, render_template

from opening_reduction_plan import build_plan
from reduction_preview import inventory_evidence, quote_context
from strategy_runtime import CST, read, write
from trade_reconciliation import matches_receipt
import t_runtime

REQUEST_FILE = 'opening_reduction_request.json'
RESULT_FILE = 'opening_reduction_result.json'
DETAILS_PATH = '/opening-reduction'


def _holdings(cfg):
    return {str(row['code']): row for row in cfg['positions'] if row['quantity'] > 0}


def _config_hash(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _plan_result(plan, cfg, output, now):
    holdings = _holdings(cfg)
    targets = {code: holdings[code] for code in plan['codes'] if code in holdings}
    book = t_runtime.ledger(output, cfg, now)
    receipt = cfg.get('trade_reconciliation') or {}
    if not matches_receipt(cfg, receipt):
        receipt = {}
    inventory = inventory_evidence(targets, cfg, book, receipt, now)
    unsynced = {row['code'] for row in book['cycles'] if row.get('date') == plan['date']
                and row.get('status') == 'open' and row.get('ledger_sync_required')}
    missing = [code for code in targets if code not in inventory or code in unsynced]
    result = {'date': plan['date'], 'target_pct': plan['target_pct'], 'checked_at': now.isoformat(),
              'holdings': [{'code': code, 'name': row['name'], 'quantity': row['quantity'],
                            'available': inventory[code][1] if code in inventory and code not in unsynced else None,
                            'confirmed_at': inventory[code][0].astimezone(CST).isoformat() if code in inventory and code not in unsynced else None}
                           for code, row in targets.items()]}
    if missing:
        result.update(status='needs_inventory', message='先录入两只 ETF 今天在国金证券显示的实际可卖量。',
                      missing=[targets[code]['name'] for code in missing])
        return result

    state = read(Path(output)/'intraday_status.json')
    cfg_hash = _config_hash(cfg)
    if state.get('config_hash') != cfg_hash:
        result.update(status='needs_quotes', message='正在等待后台用最新持仓核验盘中报价。')
        return result
    mode, quotes, asof, expires, source, pause = quote_context(state, holdings, now, completed_day=None)
    if mode != 'live':
        result.update(status='needs_quotes', message=pause or '正在等待完整盘中报价。')
        return result

    previous = {str(row['code']): row.get('previous_close') for row in (state.get('risk') or {}).get('positions', [])}
    selected = {code: {**quote, 'previous_close': quote.get('previous_close') or previous.get(code)}
                for code, quote in quotes.items()}
    plan_view = build_plan(plan, cfg, selected, {code: inventory[code][1] for code in targets})
    result.update(plan_view, status='ready', message=plan_view['reason'],
                  config_hash=cfg_hash,
                  quote_at=asof.astimezone(CST).isoformat(), quote_expires=expires.astimezone(CST).isoformat(),
                  quote_source=source, limit_down=[targets[code]['name'] for code in targets
                                                 if selected[code].get('at_limit_down') is True])
    return result


def check_opening_reduction(output, cfg, now):
    """Update the detail page and return a notice for the existing deduplicator."""
    output = Path(output)
    now = now.astimezone(CST)
    plan = read(output/REQUEST_FILE)
    if not plan or plan.get('date') != now.date().isoformat():
        return None
    view = _plan_result(plan, cfg, output, now)
    saved = read(output/RESULT_FILE)
    if view['status'] != 'ready' and saved.get('date') == plan['date'] and saved.get('status') == 'ready':
        write(output/RESULT_FILE, {**saved, 'holdings': view['holdings'], 'message': view['message'],
                                   'quote_expires': now.isoformat()})
    else:
        write(output/RESULT_FILE, view)
    base = {'subject': 'opening-reduction:' + plan['date'], 'scope': '科创半导 · 创业100',
            'moment': '盘中', 'url': 'http://127.0.0.1:8765' + DETAILS_PATH}
    if view['status'] == 'needs_inventory':
        return dict(base, id=1, label='待核对可卖量',
                    action='打开详情，录入国金证券今天的实际可卖量。', evidence='核对后将按盘中价格重算至约 60%。')
    if view['status'] != 'ready':
        return None

    active = [leg for leg in view['legs'] if leg['quantity']]
    if active:
        quantities = [f"{ordinal}{leg['name']} {leg['quantity']:,} 份"
                      for ordinal, leg in zip(('先减', '再减'), active)]
        if len(active) == 1:
            quantities += [f"{leg['name']} 暂减 0 份" for leg in view['legs'] if leg['quantity'] == 0]
        action = '，'.join(quantities) + '。'
    else:
        action = '当前仓位已到目标。' if view['target_reached'] else '核对可卖量，当前两只均无法按本计划减仓。'
    evidence = f"预计总仓位 {view['current_pct']:.2f}% → {view['after_pct']:.2f}%（未计费用）。"
    if not view['target_reached']:
        evidence += '可卖量不足，尚未达到目标。'
    return dict(base, id=2, label='减仓顺序与份数', action=action, evidence=evidence)


def _detail_state(output, cfg, now):
    plan = read(output/REQUEST_FILE)
    if not plan:
        return {}, {}
    holdings = _holdings(cfg)
    view = read(output/RESULT_FILE)
    if view.get('date') != plan['date']:
        view = {'status': 'scheduled', 'message': '等待计划日开盘后核对持仓报价和券商可卖量。'}
    moment = now.astimezone(CST).time()
    in_session = time(9, 30) <= moment < time(11, 30) or time(13) <= moment < time(15)
    expiry = view.get('quote_expires')
    view['is_today'] = now.date().isoformat() == plan['date']
    view['stale'] = (not view['is_today'] or not in_session or not expiry or datetime.fromisoformat(expiry) <= now
                     or view.get('config_hash') != _config_hash(cfg))
    confirmed = {row['code']: row for row in view.get('holdings', [])}
    view['holdings'] = [{**confirmed.get(code, {}), 'code': code,
                         'quantity': holdings[code]['quantity'], 'name': holdings[code]['name']}
                        for code in plan['codes'] if code in holdings]
    for key in ('checked_at', 'quote_at'):
        if view.get(key):
            view[key+'_label'] = datetime.fromisoformat(view[key]).astimezone(CST).strftime('%H:%M:%S')
    return plan, view


def register_opening_reduction(app, output, config, csrf):
    @app.get(DETAILS_PATH)
    def opening_reduction_details():
        now = datetime.now(CST)
        plan, view = _detail_state(output, config(), now)
        return render_template('opening_reduction.html', csrf=csrf, plan=plan, view=view)

    @app.get('/api/opening-reduction')
    def opening_reduction_status():
        plan, view = _detail_state(output, config(), datetime.now(CST))
        return jsonify(plan=plan, result=view)
