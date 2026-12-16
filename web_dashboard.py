"""Local A-share research dashboard and independent simulated trading."""
from __future__ import annotations
import argparse
import csv
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from tempfile import NamedTemporaryFile

from flask import Flask, jsonify, render_template, request, send_file
from app import code_str, load_config, stock_history, score_stock
from risk_engine import compute, risk_prefs
from trade_levels import breakeven_stop_estimate, build_cost_auto_plan, make_levels, validate_plan
from chan_history_engine import CHAN_WINDOW_LABEL, analyze_chan_history, chan_window, limit_daily_window
from asset_history import history_by_asset
from technical_engine import analyze_technical, combine_chan_technical
from signal_review import inspect as inspect_signal
from swing_analysis import analyze_swing
from portfolio_quotes import snapshot_selected_akshare, snapshot_selected_tencent
from market_activity import MarketActivity, start_market_activity_worker
from market_maxims import MarketMaxims
from live_daily_observe import LiveDailyObserve
from close_review import build_close_review
from quote_health import parse_provider_time
from risk_extensions import simulate_reduction
from portfolio_journal import read_lines,log_manual_trade,daily_curve
from account_snapshot import holding_codes, load_display_snapshot
from action_center import holding_reminders
from broker_snapshot import latest_broker_snapshot
from release_build import release_info
import strategy_runtime as strategy
import t_runtime as t_runtime
import trade_reconciliation as reconcile
from suggested_exit import build_exit_suggestion
from paper_short_term import PaperLedgerError

ROOT = Path(__file__).resolve().parent
CSRF = secrets.token_urlsafe(32)
_EXIT_SECRET=secrets.token_bytes(32)
_TRADE_SECRET=secrets.token_bytes(32)
WRITE_LOCK = threading.RLock()
JOB_LOCK = threading.Lock()
JOB = {'running':False,'message':'尚未在本次网页会话启动扫描','started':None,'finished':None,'returncode':None}
ALLOWED_MODES = {'live','demo'}
MARKET_CODE = re.compile(r'^(?:(?:00|30|60)\d{4}|688\d{3})$')
ETF_CODE = re.compile(r'^(?:15|51|56|58)\d{4}$')
BACKTEST_FILES = frozenset(('result.json', 'fills.csv', 'closed_trades.csv', 'equity_curve.csv', 'decisions.csv'))


def clean_number(x, lower=None, upper=None, integer=False):
    n=float(x)
    if not math.isfinite(n) or (lower is not None and n<lower) or (upper is not None and n>upper):
        raise ValueError('数值超出允许范围')
    if integer:
        if n != int(n): raise ValueError('数量必须是整数')
        return int(n)
    return n


def code_of(x):
    code=str(x).strip()
    if not (MARKET_CODE.fullmatch(code) or ETF_CODE.fullmatch(code)):
        raise ValueError('请输入沪深股票或ETF的6位证券代码')
    return code


def json_hash(cfg):
    return hashlib.sha256(json.dumps(cfg,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def safe_csv(path, limit=100):
    if not path.is_file(): return []
    rows=[]
    with path.open(encoding='utf-8-sig', newline='') as f:
        for row in csv.DictReader(f):
            clean={}
            for key,value in row.items():
                if value is None or value in ('','nan','NaN','None'):
                    clean[key]=None
                else:clean[key]=value
            rows.append(clean)
            if len(rows)>=limit:break
    return rows


def create_app(folder:Path=ROOT, *, market_maxim_service=None, market_activity_service=None):
    folder=Path(folder).resolve()
    app=Flask(__name__, template_folder=str(ROOT/'templates'), static_folder=str(ROOT/'static'))
    app.json.ensure_ascii=False
    release = release_info(ROOT)
    confpath=folder/'config.json'
    output=folder/'output'
    if market_maxim_service is None:
        market_maxim_service = MarketMaxims()
    if market_activity_service is None:
        market_activity_service = MarketActivity(output)
    daily_observe_service = LiveDailyObserve(output=output)
    from stock_recommendations import RecommendationContext, build_recommendations
    recommendation_context = RecommendationContext(output)
    from paper_operations import PaperOperations
    paper_store = output/'paper_contest_20261113_20261119'
    paper_operations = PaperOperations(paper_store, secrets.token_hex(32))

    def config():
        return load_config(confpath)

    from opening_reduction_runtime import register_opening_reduction
    register_opening_reduction(app, output, config, CSRF)

    def save_config(cfg):
        # Persist using an atomic replace to prevent partial reads by the scheduled scanner.
        load_config_values(cfg)
        path = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, delete=False) as handle:
                path = Path(handle.name)
                json.dump(cfg, handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            path.replace(confpath)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    def load_config_values(cfg):
        if cfg.get('baseline_equity',0)<=0 or cfg.get('max_additional_loss',0)<=0 or cfg.get('cash',-1)<0:
            raise ValueError('账户基准、市值预算必须为正，现金不能为负')
        from risk_engine import cash_balances
        cash_balances(cfg)
        for p in cfg.get('positions',[]):
            if p['type'] not in ('stock','etf','convertible') or p['quantity']<0 or p['baseline_price']<=0:
                raise ValueError('持仓台账异常')

    def exit_suggestion(cfg,code):
        position=next((p for p in cfg.get('positions',[]) if code_str(p['code'])==code and int(p.get('quantity',0))>0),None)
        if not position:raise ValueError('退出建议仅用于已有持仓；新开仓仍须核验V1形态和账户额度')
        evidence=strategy.evidence(output,code)
        if not isinstance(evidence,dict):evidence={}
        try:dates=strategy.calendar_dates(output)
        except (TypeError,AttributeError,ValueError):dates=[]
        try:history=strategy.history_frame(evidence)
        except (TypeError,AttributeError,ValueError):history=None
        result=build_exit_suggestion(history,position,trading_dates=dates,existing_plan=cfg.get('trade_plans',{}).get(code))
        result.update(code=code,name=position['name'])
        refresh_status=strategy.read(output/'strategy_evidence'/'status.json')
        refresh_info=refresh_status.get('by_code',{}).get(code,{}) if isinstance(refresh_status,dict) else {}
        result['refresh_status']={**refresh_info,'attempted_at':refresh_status.get('at') if isinstance(refresh_status,dict) else None}
        if not result.get('technical',{}).get('valid') and refresh_info.get('refresh_error'):
            problem=refresh_info['refresh_error']
            if 'RateLimit' in problem:problem='上游日线接口限流，等待重试'
            detail=f"缓存截至{refresh_info.get('asof') or '无数据'}，应更新至{refresh_info.get('expected_asof') or '待核验交易日'}；最近刷新失败：{problem}"
            if result.get('preserved'):result.setdefault('warnings',[]).append(detail)
            else:result['reason']=(result.get('reason') or '完整日线待更新')+'；'+detail
        if strategy.enabled(cfg) and (not result.get('valid') or not result.get('technical',{}).get('valid')):
            strategy.refresh_evidence_async(output,cfg)
        if result.get('valid') and result.get('adoptable') and not result.get('preserved'):
            # A private per-process key signs the current cache + account
            # configuration. The browser cannot turn an exit draft into entry
            # authority, or silently adopt a changed/older source after refresh.
            payload={'code':code,'config_hash':json_hash(cfg),'asof':result.get('asof'),
                     'plan':result.get('plan'),'evidence_hash':hashlib.sha256(json.dumps(evidence,sort_keys=True,ensure_ascii=False).encode()).hexdigest()}
            result['suggestion_token']=hmac.new(_EXIT_SECRET,json.dumps(payload,sort_keys=True,ensure_ascii=False).encode(),hashlib.sha256).hexdigest()
        return result

    def exit_suggestions(cfg):
        if not strategy.enabled(cfg):return {}
        return {code_str(p['code']):exit_suggestion(cfg,code_str(p['code']))
                for p in cfg.get('positions',[]) if int(p.get('quantity',0))>0}

    @app.route('/api/exit-suggestions')
    def all_exit_suggestions():
        with WRITE_LOCK:cfg=config()
        return jsonify(suggestions=exit_suggestions(cfg),status='完整日线技术观察与剩余仓位退出草案；采用前不是已锁定止损，不产生新增额度')

    @app.route('/api/exit-suggestion/<code>')
    def get_exit_suggestion(code):
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位持仓代码')
        with WRITE_LOCK:cfg=config()
        return jsonify(exit_suggestion(cfg,code))

    @app.route('/api/exit-suggestion/<code>/adopt',methods=['POST'])
    def adopt_exit_suggestion(code):
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位持仓代码')
        body=request.get_json(silent=True) or {}
        with WRITE_LOCK:
            cfg=config();suggestion=exit_suggestion(cfg,code)
            if suggestion.get('preserved'):
                return jsonify(ok=True,preserved=True,message='已有固定退出计划已保留；不会用最新建议覆盖原止损和目标。')
            if not suggestion.get('adoptable'):
                raise ValueError(suggestion.get('reason') or '当前草案不适合采用，请先复核风险或等待近端结构')
            token=str(body.get('suggestion_token',''))
            if not suggestion.get('valid') or not token or not hmac.compare_digest(token,suggestion.get('suggestion_token','')):
                raise ValueError('建议数据已变更、过期或尚未核验，请点击“刷新系统建议”后再采用')
            proposed=suggestion['plan'];fixed=validate_plan(proposed)
            fixed=strategy.validate_metadata(output,cfg,code,{'legacy_exit_only':True,'sector':body.get('sector',proposed.get('sector',''))},fixed)
            for key in ('source_asof','reference_kind','suggestion_method'):
                if key in proposed:fixed[key]=proposed[key]
            fixed.update(strategy_version='1.0',legacy_exit_only=True,setup_verified=False)
            with strategy.locked(output):
                revisions=strategy.read(output/'strategy_plan_revisions.json',[])
                revisions.append({'code':code,'at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),'before':cfg.get('trade_plans',{}).get(code),'after':fixed,'source':'采用系统退出建议'})
                strategy.write(output/'strategy_plan_revisions.json',revisions)
            cfg.setdefault('trade_plans',{})[code]=fixed;save_config(cfg)
        return jsonify(ok=True,plan=fixed,message='已锁定系统建议退出价；不下单、不补造买入日期，不据此放开新增额度。')

    @app.before_request
    def check_security():
        # Defensive checks for local browser apps (including DNS rebinding / CSRF).
        if request.host not in ('127.0.0.1:8765','localhost:8765','127.0.0.1','localhost'):
            return jsonify(error='无效Host。仅支持本机访问'),403
        if request.method in ('POST','PUT','PATCH','DELETE'):
            origin=request.headers.get('Origin')
            if origin and origin not in ('http://127.0.0.1:8765','http://localhost:8765'):
                return jsonify(error='跨站操作已拒绝'),403
            if not secrets.compare_digest(request.headers.get('X-CSRF-Token',''),CSRF):
                return jsonify(error='安全校验失败，请刷新页面',code='csrf_expired'),403

    @app.after_request
    def headers(res):
        res.headers['Cache-Control']='no-store'
        res.headers['X-Content-Type-Options']='nosniff'
        res.headers['X-Frame-Options']='DENY'
        res.headers['Referrer-Policy']='no-referrer'
        res.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'"
        return res

    @app.errorhandler(ValueError)
    def validation_error(exc):return jsonify(error=str(exc)),400

    @app.errorhandler(PaperLedgerError)
    def unavailable_paper_ledger(exc):
        return jsonify(error=str(exc), code='paper_ledger_unavailable'), 503

    @app.route('/')
    def index(): return render_template('dashboard.html', csrf=CSRF, release=release)

    @app.route('/api/version')
    def api_version():
        return jsonify(release)

    @app.route('/quote-source')
    def quote_source_page():
        from ths_reference import ReferenceError, load_key

        try:
            status = '已保存同花顺 API Key。' if load_key() else '等待配置同花顺 API Key。'
        except (OSError, ReferenceError):
            status = '无法读取本机同花顺 API Key，请重新配置。'
        return render_template('quote_source.html', csrf=CSRF, status=status)

    @app.route('/api/quote-source/tonghuashun', methods=['PUT', 'DELETE'])
    def configure_tonghuashun():
        from ths_reference import remove_key, save_key

        try:
            if request.method == 'DELETE':
                remove_key()
                return jsonify(ok=True, message='已移除本机同花顺 API Key。')
            body = request.get_json(silent=True)
            key = body.get('api_key') if isinstance(body, dict) else None
            save_key(key)
        except OSError:
            return jsonify(error='无法更新本机同花顺 API Key。'), 503
        return jsonify(ok=True, message='同花顺取数验证通过。盘中持仓页将在下一轮更新参考价。')

    @app.route('/trade-reconcile')
    def trade_reconcile_page():
        return render_template('trade_reconcile.html', csrf=CSRF)

    @app.route('/trade-reconcile/template.csv')
    def trade_reconcile_template():
        return app.response_class(
            '\ufeff' + ','.join(reconcile.FIELDS) + '\r\n',
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename="hengshi-trades.csv"'},
        )

    @app.route('/api/trade-reconcile')
    def trade_reconcile_data():
        with WRITE_LOCK:
            return jsonify(broker_reconcile_status(config(), output))

    def trade_preview(cfg, body):
        snapshot = latest_broker_snapshot(output, cfg) or {}
        from alert_journal import validate_fill_link
        def resolve_alert(fill, trades):
            return validate_fill_link(output, fill, trades)
        return reconcile.prepare(
            cfg, body, previous_snapshot=snapshot,
            legacy_flows=strategy.read(output/'strategy_cashflows.json', []), resolve_alert=resolve_alert,
        )

    def trade_signature(cfg, data):
        return hmac.new(_TRADE_SECRET, reconcile.digest([cfg, data]).encode(), hashlib.sha256).hexdigest()

    from broker_reconciliation import broker_reconcile_status, register_broker_reconciliation
    register_broker_reconciliation(app, output=output, config=config, save_config=save_config,
                                   trade_signature=trade_signature, write_lock=WRITE_LOCK)

    @app.route('/api/broker-snapshot/ocr', methods=['POST'])
    def read_broker_screenshot():
        from broker_screenshot_ocr import MAX_IMAGE_BYTES, recognize

        request.max_content_length = 2 * MAX_IMAGE_BYTES + 64 * 1024
        if request.content_length and request.content_length > request.max_content_length:
            return jsonify(error='两张截图合计不得超过 16 MB'), 413
        with WRITE_LOCK:
            cfg = config()
        return jsonify(recognize(request.files.getlist('screenshots'), cfg, output))

    @app.route('/api/broker-snapshot/inbox')
    def broker_screenshot_inbox_status():
        from screenshot_inbox import scan_inbox
        with WRITE_LOCK:
            cfg = config()
        return jsonify(scan_inbox(output, cfg))

    @app.route('/api/broker-snapshot/inbox/ocr', methods=['POST'])
    def broker_screenshot_inbox_ocr():
        from screenshot_inbox import recognize_inbox
        with WRITE_LOCK:
            cfg = config()
        return jsonify(recognize_inbox(output, cfg))

    @app.route('/api/broker-snapshot/inbox/archive', methods=['POST'])
    def broker_screenshot_inbox_archive():
        from screenshot_inbox import archive_inbox
        body = request.get_json(silent=True) or {}
        with WRITE_LOCK:
            cfg = config()
        return jsonify(archive_inbox(output, body.get('fingerprint'), body.get('files'), cfg=cfg))

    @app.route('/api/trade-reconcile/preview', methods=['POST'])
    def preview_broker_trades():
        body = request.get_json(silent=True)
        with WRITE_LOCK:
            cfg = config()
            _, preview = trade_preview(cfg, body)
        token = trade_signature(cfg, body) if not preview['differences'] and preview['events'] else None
        return jsonify(**preview, token=token)

    @app.route('/api/trade-reconcile/confirm', methods=['POST'])
    def confirm_broker_trades():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get('token'), str):
            raise ValueError('请先预览并核对本批成交')
        with WRITE_LOCK:
            cfg = config()
            data = body.get('data')
            updated, preview = trade_preview(cfg, data)
            if not preview['events']:
                return jsonify(ok=True, message='这些流水已确认。本次无新增记录。')
            if (preview['differences'] or not hmac.compare_digest(body['token'], trade_signature(cfg, data))):
                return jsonify(error='账户或本批数据发生变化，请重新预览。'), 409
            save_config(updated)
        return jsonify(ok=True, message='成交、持仓和现金已同步。盘中额度仍需完整实时行情核验。',
                       count=len(preview['events']), cash=updated['cash'])

    def balance_preview(cfg, data):
        from account_balance import prepare
        return prepare(cfg, data, previous_snapshot=latest_broker_snapshot(output, cfg))

    @app.route('/api/account-balance/preview', methods=['POST'])
    def preview_account_balance():
        data = request.get_json(silent=True)
        with WRITE_LOCK:
            cfg = config()
            _, preview = balance_preview(cfg, data)
            token = trade_signature(cfg, ['balance_only', data]) if not preview['differences'] else None
        return jsonify(**preview, token=token)

    @app.route('/api/account-balance/confirm', methods=['POST'])
    def confirm_account_balance():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get('token'), str):
            raise ValueError('请先预览无新增流水的账户余额')
        with WRITE_LOCK:
            cfg = config()
            data = body.get('data')
            updated, preview = balance_preview(cfg, data)
            if preview['differences'] or not hmac.compare_digest(body['token'], trade_signature(cfg, ['balance_only', data])):
                return jsonify(error='账户或核对数据发生变化，请重新预览。'), 409
            save_config(updated)
        return jsonify(ok=True, message='账户余额及今日可卖记录已核对；未新增成交或资金流水，风控仍须实时行情核验。')

    @app.route('/alert-journal')
    def alert_journal_page():
        return render_template('alert_journal.html')

    @app.route('/api/alert-journal')
    def alert_journal_data():
        from alert_journal import load_journal
        cfg = config()
        held = holding_codes(cfg)
        return jsonify(load_journal(output, cfg.get('reconciled_trades', []),
                                    codes=held | {'PORT'} if held else held))

    @app.route('/backtest/validation')
    def backtest_validation_page():
        return render_template('v1_validation.html')

    @app.route('/api/backtest/validation')
    def backtest_validation_report():
        from reminder_policy import compare_live_parameters

        path = output / 'v1_validation' / 'comparison.json'
        if not path.is_file():
            return jsonify(error='尚未生成区间对照报告。'), 404
        report = strategy.read(path)
        if not isinstance(report, dict) or not isinstance(report.get('meta'), dict) or not isinstance(report.get('periods'), list):
            return jsonify(error='区间对照报告损坏，请重新生成。'), 409
        return jsonify({**report, 'current_parameter_note': compare_live_parameters(output, report['meta'])})

    @app.route('/api/backtest/analytics')
    def backtest_analytics_api():
        from backtest_analytics import build_analytics
        comparison = strategy.read(output / 'v1_validation' / 'comparison.json')
        meta = comparison.get('meta', {}) if isinstance(comparison, dict) else {}
        run_id = meta.get('run_id') if isinstance(meta, dict) else None
        periods_out = []
        if isinstance(run_id, str) and re.fullmatch(r'[0-9a-f]{32}', run_id) and isinstance(comparison.get('periods'), list):
            for period in comparison['periods']:
                key = period.get('key')
                if key not in ('development', 'validation', 'holdout'):
                    continue
                res_path = output / 'v1_validation' / 'runs' / run_id / key / 'result.json'
                res = strategy.read(res_path) if res_path.is_file() else {}
                eq_curve = res.get('equity_curve') if isinstance(res, dict) else None
                closed = res.get('closed_trades') if isinstance(res, dict) else []
                summary = (res.get('summary') if isinstance(res, dict) else None) or period.get('summary') or {}
                init_cash = summary.get('initial_cash') or meta.get('initial_cash') or 100000.0
                analytics = summary.get('analytics') or (build_analytics(init_cash, eq_curve, closed) if eq_curve else None)
                periods_out.append({
                    'key': key,
                    'start': period.get('start'),
                    'end': period.get('end'),
                    'summary': summary,
                    'analytics': analytics,
                })
        ablation = None
        ablation_demo = False
        ablation_path = output / 'v1_validation' / 'ablation.json'
        if ablation_path.is_file():
            saved = strategy.read(ablation_path)
            if isinstance(saved, dict) and isinstance(saved.get('variants'), list):
                ablation = saved
                ablation_demo = bool(saved.get('demo'))
        elif request.args.get('ablation') == 'demo':
            from strategy_ablation import compare_enhancements
            from v1_backtest_data import demo_bundle
            bundle = demo_bundle()
            cal = bundle['calendar']
            ablation = compare_enhancements(bundle, cal[-3], cal[-1], initial_cash=100000.0)
            ablation['demo'] = True
            ablation_demo = True
        return jsonify({
            'has_validation': bool(periods_out),
            'demo': bool(meta.get('demo')) if periods_out else ablation_demo,
            'source': meta.get('source'),
            'periods': periods_out,
            'ablation': ablation,
        })

    @app.route('/api/backtest/history-collection')
    def history_collection_status():
        from history_collection import SUBDIR, absent_status
        status = strategy.read(output / SUBDIR / 'status.json')
        return jsonify(status if isinstance(status, dict) and 'positions' in status else absent_status())

    @app.route('/api/backtest/history-evidence')
    def history_collection_evidence():
        from history_collection import SUBDIR
        records = strategy.read(output / SUBDIR / 'evidence.json')
        return jsonify(records if isinstance(records, dict) else {})

    @app.route('/api/backtest/history-trial')
    def history_collection_trial():
        from history_collection import SUBDIR
        report = strategy.read(output / SUBDIR / 'trial.json')
        if not isinstance(report, dict) or 'coverage' not in report:
            return jsonify(error='尚未生成真实历史行情试跑'), 404
        return jsonify(report)

    @app.route('/api/backtest/reminder-validation')
    def reminder_validation_report():
        from reminder_policy import compare_live_parameters
        from reminder_validation import no_data
        comparison = strategy.read(output / 'v1_validation' / 'comparison.json')
        meta = comparison.get('meta', {}) if isinstance(comparison, dict) else {}
        run_id = meta.get('run_id') if isinstance(meta, dict) else None
        if not isinstance(run_id, str) or not re.fullmatch(r'[a-f0-9]{32}', run_id):
            return jsonify(no_data())
        path = output / 'v1_validation' / 'runs' / run_id / 'reminder_validation.json'
        if not path.is_file():
            return jsonify(no_data())
        report = strategy.read(path)
        if (not isinstance(report, dict) or not isinstance(report.get('meta'), dict)
                or not isinstance(report.get('periods'), list) or not isinstance(report.get('recommendations'), list)):
            return jsonify(error='提醒验证报告损坏，请重新运行区间回放。'), 409
        return jsonify({**report, 'current_parameter_note': compare_live_parameters(output, meta)})

    @app.route('/backtest/validation/download')
    def download_backtest_comparison():
        path = output / 'v1_validation' / 'comparison.json'
        if not path.is_file():
            return jsonify(error='尚未生成区间对照报告。'), 404
        return send_file(path, as_attachment=True)

    @app.route('/backtest/validation/download/<run_id>/<period>/<name>')
    def download_backtest_period(run_id, period, name):
        if (not re.fullmatch(r'[0-9a-f]{32}', run_id)
                or period not in ('development', 'validation', 'holdout') or name not in BACKTEST_FILES):
            return jsonify(error='未知区间报告文件。'), 404
        path = output / 'v1_validation' / 'runs' / run_id / period / name
        if not path.is_file():
            return jsonify(error='尚未生成该区间报告文件。'), 404
        return send_file(path, as_attachment=True)

    @app.route('/paper-contest')
    def paper_contest_page():
        return render_template('paper_contest.html')

    @app.route('/api/paper-contest')
    def api_paper_contest():
        from paper_view import load_snapshot
        try:return jsonify(load_snapshot(paper_store))
        except FileNotFoundError:return jsonify(error='尚未建立独立模拟账本；不会使用实盘配置代替。'),404
        except (ValueError,KeyError,TypeError,OverflowError):return jsonify(error='模拟账本校验未通过，暂不展示。'),409

    @app.route('/api/paper-contest/refresh',methods=['POST'])
    def refresh_paper_contest():
        from paper_runtime import refresh_store
        from paper_view import load_snapshot
        result=refresh_store(paper_store)
        if result['status']=='missing':return jsonify(error=result['message']),404
        try:return jsonify(snapshot=load_snapshot(paper_store),refresh=result)
        except (ValueError,KeyError,TypeError,OverflowError):return jsonify(error='模拟账本校验未通过，暂不展示。'),409

    @app.route('/api/paper-contest/risk/<any("exit-plan",resume):kind>/<any(preview,confirm):step>', methods=['POST'])
    def review_paper_risk(kind, step):
        from paper_operations import PaperTradeConflict
        operation = paper_operations.preview_control if step == 'preview' else paper_operations.confirm_control
        try:
            return jsonify(operation(kind, request.get_json(silent=True)))
        except FileNotFoundError:
            return jsonify(error='尚未建立独立模拟账本'), 404
        except PaperTradeConflict as error:
            return jsonify(error=str(error)), 409

    @app.route('/api/paper-contest/trade/preview', methods=['POST'])
    def preview_paper_trade():
        from paper_operations import PaperTradeConflict
        try:
            result = paper_operations.preview(request.get_json(silent=True))
        except FileNotFoundError:
            return jsonify(error='尚未建立独立模拟账本'), 404
        except PaperTradeConflict as error:
            return jsonify(error=str(error)), 409
        return jsonify(result), 200 if result['ok'] else 409

    @app.route('/api/paper-contest/trade/confirm', methods=['POST'])
    def confirm_paper_trade():
        from paper_operations import PaperTradeConflict
        from paper_view import load_snapshot
        try:
            trade, repeated, warning = paper_operations.confirm(request.get_json(silent=True))
        except FileNotFoundError:
            return jsonify(error='尚未建立独立模拟账本'), 404
        except PaperTradeConflict as error:
            return jsonify(error=str(error)), 409
        try:
            snapshot = load_snapshot(paper_store)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            snapshot = None
        message = f'模拟成交 #{trade["sequence"]} 已记录' if repeated else f'已记录模拟成交 #{trade["sequence"]}'
        return jsonify(ok=True, trade=trade, snapshot=snapshot, message=warning or message, repeated=repeated)

    @app.route('/api/paper-short-term')
    def api_paper_short_term():
        from paper_short_term import build_short_term_view
        return jsonify(build_short_term_view(output))

    @app.route('/api/paper-short-term/tick', methods=['POST'])
    def tick_paper_short_term():
        from paper_short_term import run_short_term_tick
        result = run_short_term_tick(output, confpath, force=True)
        return jsonify(result), (200 if result.get('ok') else 409)

    @app.route('/api/paper-short-term/settings', methods=['PUT'])
    def settings_paper_short_term():
        from paper_short_term import update_short_term_settings
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('请提供有效的短线模拟参数')
        return jsonify(update_short_term_settings(output, body))

    @app.route('/api/paper-short-term/trade', methods=['POST'])
    def manual_trade_paper_short_term():
        from paper_short_term import execute_manual_short_trade
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('请提供有效的模拟交易参数')
        qty = body.get('quantity')
        if isinstance(qty, bool) or not isinstance(qty, int):
            raise ValueError('模拟买卖数量须为 100 的正整数倍')
        return jsonify(execute_manual_short_trade(
            output,
            str(body.get('code') or ''),
            str(body.get('side') or ''),
            qty,
            str(body.get('reason') or ''),
        ))

    @app.route('/api/paper-short-term/reset', methods=['POST'])
    def reset_paper_short_term():
        from paper_short_term import reset_short_term_account
        body = request.get_json(silent=True) or {}
        initial_cash = body.get('initial_cash', 100000.0) if isinstance(body, dict) else 100000.0
        return jsonify(reset_short_term_account(output, initial_cash=initial_cash))

    @app.route('/api/session')
    def session_token():
        # Same-origin JSON only. No CORS: third-party pages cannot read tokens.
        # Keep the Host/Origin/Fetch-Metadata checks rather than disabling CSRF.
        if (request.headers.get('Sec-Fetch-Site')=='cross-site' or
            request.headers.get('Origin') not in (None,'http://127.0.0.1:8765','http://localhost:8765')):
            return jsonify(error='跨站请求已拒绝'),403
        return jsonify(csrf_token=CSRF)

    @app.route('/api/state')
    def api_state():
        with WRITE_LOCK: cfg=config()
        revision = json_hash(cfg)
        metadata={}
        try:metadata=json.loads((output/'run_meta.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):pass
        scan_ok=metadata.get('scan_ok',True)
        fresh=False
        minutes_old=None
        reason='尚未运行，或者报告没有来源标识'
        if metadata:
            stamp=metadata.get('generated_at')
            try:
                dt=datetime.fromisoformat(stamp)
                if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
                minutes_old=max(0.0,(datetime.now(timezone.utc)-dt.astimezone(timezone.utc)).total_seconds()/60)
            except (TypeError, ValueError):pass
            if not scan_ok:reason='本次扫描失败，旧报告已停用：'+str(metadata.get('failure') or '请重新执行联网筛选')[-300:]
            elif metadata.get('mode')!='live':reason='当前报告为演示数据，不能用于交易'
            elif metadata.get('config_hash')!=revision:reason='修改了设置或持仓，请重新运行真实行情'
            elif minutes_old is None or minutes_old>20:reason='快照超过20分钟，请重新扫描'
            else:
                fresh=True
                reason='仅代表近期抓取快照，未核验交易所时间戳'
        qrows=safe_csv(output/'watch_quotes.csv',6000) if metadata.get('mode')=='live' and scan_ok else []
        # Watch quotes come from the same complete market snapshot as the report.
        lookup={r['code']:r for r in qrows if r.get('code')}
        watches=[]
        for p in cfg.get('watchlist',[]):
            code=code_str(p['code']); quote=lookup.get(code,{}) if fresh else {}
            price=quote.get('price')
            try:price=float(price) if price is not None else None
            except (ValueError,TypeError):price=None
            holding=next((x for x in cfg.get('positions',[]) if code_str(x['code'])==code and int(x.get('quantity',0))>0),None)
            plan=make_levels(cfg,code,price=price,position=holding,asset_type=holding['type'] if holding else p.get('type','stock'),price_label='行情快照价')
            watches.append({'code':code,'name':p['name'],'price':price,
                            'asset_type':p.get('type','stock'),
                            'pct':quote.get('pct'),'amount':quote.get('amount'),
                            'volume_ratio':quote.get('volume_ratio'),'levels':plan})
        pdata=safe_csv(output/'portfolio.csv',500) if fresh and scan_ok else []
        quotes={}
        for item in pdata:
            try:
                x=float(item['当前快照价'])
                if x>0 and math.isfinite(x):quotes[item['代码']]=x
            except (ValueError,TypeError,KeyError):pass
        previous_closes={}
        for item in pdata:
            try:
                from pnl_engine import valid_price
                prev=valid_price(item.get('昨收参考'))
                if prev is not None: previous_closes[item['代码']]=prev
            except (TypeError, ValueError, KeyError):
                pass
        # The scan is a research snapshot. Only the intraday monitor validates
        # the market session and the source time needed for new-entry sizing.
        account_context={**strategy.get_account(output,cfg),'verified':False}
        risk=compute(cfg,quotes,fresh=fresh,previous_closes=previous_closes,
                     strategy_account=account_context)
        risk['available_new_risk']=None
        held = holding_codes(cfg)
        risk['sizing'] = holding_reminders(held, risk['sizing'])
        # Sizing needs a valid account state, plus current quote for that particular watch.
        private_history = {'reconciled_trades', 'reconciled_cashflows', 'trade_reconciliation',
                           'broker_snapshot_adoption', 'broker_snapshot_history', 'archived_trades',
                           'trade_archive_anchor'}
        visible_cfg={k:v for k,v in cfg.items() if k not in private_history}
        from data_source_failover import HISTORY_FAILOVER
        from market_breadth import load_breadth
        from sector_fund_flow import load_saved_snapshot, public_snapshot
        result={'config':visible_cfg,'account_revision':revision,'watchlist':watches,'risk':risk,'meta':metadata,
                'exit_suggestions':exit_suggestions(cfg),
                'display_snapshot':load_display_snapshot(output/'last_account_snapshot.json',cfg),
                'broker_snapshot':latest_broker_snapshot(output,cfg),
                'market_breadth':load_breadth(output),
                'sector_fund_flow':public_snapshot(load_saved_snapshot(output), output, cfg),
                'data_sources':HISTORY_FAILOVER.health_snapshot(),
                'fresh':fresh,'fresh_reason':reason,'minutes_old':round(minutes_old,1) if minutes_old is not None else None,
                'scan_ok':scan_ok,'scan_failure':metadata.get('failure'),
                'latest_completed_day':strategy.latest_completed_day(output),
                'top':safe_csv(output/'verified_top.csv',30) if scan_ok else [],
                'candidates':safe_csv(output/'market_candidates.csv',30) if scan_ok else [],
                'sectors':safe_csv(output/'sector_rank.csv',25) if scan_ok else [],
                'alerts':holding_reminders(held, safe_csv(output/'alerts.csv',50)) if scan_ok else [],
                'job':scan_job_state()}
        return jsonify(result)

    @app.route('/api/data-sources')
    def data_sources_health():
        from data_source_failover import HISTORY_FAILOVER
        return jsonify(HISTORY_FAILOVER.health_snapshot())

    @app.route('/api/market-breadth')
    def market_breadth_state():
        from market_breadth import load_breadth
        data = load_breadth(output)
        if not data:
            return jsonify(valid=False, label='尚未采集全市场宽度，运行一次联网盘后扫描后生成。')
        return jsonify(data)

    @app.route('/api/market-pulse')
    def market_pulse_api():
        from market_pulse import build_market_pulse
        with WRITE_LOCK:
            cfg = config()
        force = request.args.get('refresh') in ('1', 'true')
        return jsonify(build_market_pulse(output, cfg, force=force))

    @app.route('/api/event-calendar')
    def event_calendar_api():
        from event_calendar import build_event_calendar
        month = request.args.get('month') or None
        fetch_sh = request.args.get('offline') not in ('1', 'true')
        return jsonify(build_event_calendar(output, month=month, fetch_sh=fetch_sh))

    _bg_sector_refresh_lock = threading.Lock()
    _bg_sector_refresh_running = {'active': False}

    @app.route('/api/sector-fund-flow')
    def sector_fund_flow_api():
        from sector_fund_flow import (
            INTERVAL_SECONDS,
            load_saved_snapshot,
            public_snapshot,
            refresh_sector_fund_flow,
        )
        with WRITE_LOCK:
            cfg = config()
        saved = load_saved_snapshot(output)
        force = request.args.get('refresh') in ('1', 'true')
        if request.args.get('cached') in ('1', 'true') and saved:
            return jsonify(public_snapshot(saved, output, cfg))
        # Stale-while-revalidate: never block WSGI workers on slow THS scrapes when a snapshot exists.
        if not force and saved and saved.get('status') == 'ready':
            try:
                age = (datetime.now(strategy.CST) - datetime.fromisoformat(str(saved['asof'])).astimezone(strategy.CST)).total_seconds()
            except (ValueError, KeyError):
                age = 1e9
            if age > INTERVAL_SECONDS:
                with _bg_sector_refresh_lock:
                    if not _bg_sector_refresh_running['active']:
                        _bg_sector_refresh_running['active'] = True

                        def _bg_refresh():
                            try:
                                refresh_sector_fund_flow(output, cfg, force=False)
                            finally:
                                with _bg_sector_refresh_lock:
                                    _bg_sector_refresh_running['active'] = False

                        threading.Thread(target=_bg_refresh, daemon=True, name='sector-flow-bg').start()
            return jsonify(public_snapshot(saved, output, cfg))
        snap = refresh_sector_fund_flow(output, cfg, force=force)
        return jsonify(public_snapshot(snap, output, cfg))

    @app.route('/api/sector-fund-flow/alerts', methods=['PUT'])
    def sector_fund_flow_alerts_api():
        from sector_fund_flow import normalize_alert_settings
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('请提供有效的板块资金提醒参数')
        with WRITE_LOCK:
            cfg = config()
            merged = {**(cfg.get('sector_flow_alerts') or {}), **body}
            normalized = normalize_alert_settings(merged)
            cfg['sector_flow_alerts'] = normalized
            save_config(cfg)
        return jsonify(ok=True, alert_settings=normalized, message='板块实时资金流微信提醒阈值已保存。')

    @app.route('/api/v1-screen')
    def v1_screen_api():
        from v1_screen import build_screen

        with WRITE_LOCK:
            cfg = config()
        clock = datetime.now(strategy.CST)
        meta = strategy.read(output/'run_meta.json')
        if not isinstance(meta,dict):
            meta = {}
        expected = strategy.latest_completed_day(output, clock)
        running = scan_job_state()['running']
        records, state = [], {}
        screen_meta = meta.get('v1_screen') or {}
        if (not running and strategy.enabled(cfg) and expected and meta.get('mode') == 'live'
                and meta.get('scan_ok') is True and meta.get('verified_asof') == expected
                and screen_meta.get('market_gate') == 'pass'):
            codes = set(screen_meta.get('eligible_codes') or [])
            if codes:
                records = [row for row in safe_csv(output/'verified_top.csv',6500) if row.get('股票代码') in codes]
            if any(cfg.get('trade_plans', {}).get(row.get('股票代码')) for row in records):
                state = intraday_state().get_json()
        return jsonify(build_screen(cfg, meta, records, state, expected_day=expected, now=clock, running=running))

    @app.route('/api/after-close-picks')
    def after_close_picks_api():
        from after_close_picks import build_after_close_picks

        with WRITE_LOCK:
            cfg = config()
        clock = datetime.now(strategy.CST)
        expected_day = strategy.latest_completed_day(output, clock)
        calendar = strategy.calendar_dates(output, clock)
        meta_path = output/'run_meta.json'
        meta = strategy.read(meta_path)
        meta = meta if isinstance(meta, dict) else {}
        running = scan_job_state()['running']
        records = []
        if (not running and expected_day and meta.get('mode') == 'live'
                and meta.get('scan_ok') is True and meta.get('verified_asof') == expected_day):
            records = safe_csv(output/'verified_top.csv', 6500)
            running = scan_job_state()['running'] or strategy.read(meta_path) != meta
        result = build_after_close_picks(cfg, meta, records, expected_day=expected_day,
                                         calendar=calendar, now=clock, running=running)
        account = strategy.get_account(output, cfg, clock)
        if account.get('needs_reconcile'):
            result['account_message'] = '账户与成交、资金流水待对账。补齐后再核验新增额度。'
        elif account.get('paused'):
            result['account_message'] = '账户处于暂停新增状态。'
        return jsonify(result)

    @app.route('/api/intraday')
    def intraday_state():
        """Show external polling worker state. Never claim it is a live exchange feed."""
        with WRITE_LOCK:
            current_cfg = config()
        revision = json_hash(current_cfg)
        try:
            state=json.loads((output/'intraday_status.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            return jsonify(status='尚未启动盘中监控',stale=True,quotes=[],alerts=[],risk=None,
                           account_revision=revision, broker_snapshot=latest_broker_snapshot(output,current_cfg),
                           display_snapshot=load_display_snapshot(output/'last_account_snapshot.json',current_cfg),
                           warning='请在终端运行 intraday_monitor.py，或安装 macOS 登录任务')
        try:
            updated=datetime.fromisoformat(state.get('fetch_finished_at') or state['updated_at'])
            if updated.tzinfo is None:raise ValueError('必须有时区')
            age=max(0,(datetime.now(timezone.utc)-updated).total_seconds())
            state['seconds_since_update']=int(age)
            max_age=max(45,int(state.get('interval_seconds',10))*4) if state.get('market_session') else 660
            state['stale']=bool(age>max_age)
        except (KeyError,TypeError,ValueError):
            state['stale']=True
        reminder_lists = ('alerts', 'recent_alerts', 'trade_signals',
                          'new_trade_signals', 'recent_trade_signals')
        # Polling results must match the account ledger used by the current webpage.
        # Editing a position or cash invalidates old P&L until a fresh poll finishes.
        state['account_revision'] = revision
        try:
            held = holding_codes(current_cfg)
            for key in reminder_lists:
                state[key] = holding_reminders(held, state.get(key, []))
            if state.get('risk'):
                state['risk']['sizing'] = holding_reminders(held, state['risk'].get('sizing', []))
            if isinstance(state.get('t_observe'), dict):
                for key in ('rows', 'signals'):
                    t_data = state['t_observe']
                    t_data[key] = holding_reminders(held, t_data.get(key, []))
            state['display_snapshot']=load_display_snapshot(output/'last_account_snapshot.json',current_cfg)
            state['broker_snapshot']=latest_broker_snapshot(output,current_cfg)
            state['exit_suggestions']=exit_suggestions(current_cfg)
            from v1_execution import normalize_execution_costs
            from replay_parameters import read_broker_terms
            current_costs=normalize_execution_costs(read_broker_terms(output))
            if (state.get('entry_execution_costs') or normalize_execution_costs()) != current_costs:
                state['entry_costs_stale']=True
                if state.get('risk'):
                    state['risk']['sizing']=[]
                for key in ('trade_signals','new_trade_signals'):
                    state[key]=[x for x in state.get(key,[]) if x.get('trigger')!='v1_entry']
            if t_runtime.settings(current_cfg)['enabled'] or (output/'t_ledger.json').is_file():
                book=t_runtime.ledger(output,current_cfg)
                if (state.get('t_observe') or {}).get('ledger_revision')!=book.get('revision'):
                    for key in ('trade_signals','new_trade_signals'):
                        state[key]=[x for x in state.get(key,[]) if x.get('category')!='t']
                inventory_blockers = book.get('sell_inventory_blockers') or {}
                for key in ('trade_signals', 'new_trade_signals'):
                    for signal in state.get(key, []):
                        if signal.get('category') == 'reduce' and (blocker := inventory_blockers.get(signal.get('code'))):
                            signal.update(executable_shares=None, sell_execution_blocker=blocker)
            if state.get('config_hash')!=revision:
                state['config_mismatch']=True
                state['stale']=True
                state['status']='账户配置已改变，等待下一轮行情采集后重新计算；旧风险数值已停用'
                state['risk']=None
                state['trade_signals']=[]
                state['new_trade_signals']=[]
        except Exception as exc:
            state['stale']=True
            state['risk']=None
            for key in reminder_lists:
                state[key] = []
            state.pop('t_observe', None)
            state['status']=f'无法验证账户配置：{type(exc).__name__}'
        if state['stale']:
            state['trade_signals']=[]
            state['new_trade_signals']=[]
            state.pop('ths_reference', None)
            if not state.get('config_mismatch') and not state['status'].startswith('无法验证'):
                state['status']='监控数据已过期；请检查后台进程、网络或电脑休眠'
        return jsonify(state)

    def current_risk_snapshot():
        with WRITE_LOCK:cfg=config()
        try:state=json.loads((output/'intraday_status.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):raise ValueError('当前没有有效的盘中持仓快照')
        try:
            stamp=datetime.fromisoformat(state.get('fetch_finished_at') or state['updated_at'])
            age=(datetime.now(timezone.utc)-stamp.astimezone(timezone.utc)).total_seconds()
        except (KeyError,ValueError,TypeError):age=1e9
        if not(0<=age<=45 and state.get('mode')=='live' and state.get('calendar_ok') and state.get('market_session') and
               state.get('config_hash')==json_hash(cfg) and (state.get('risk') or {}).get('valid') and
               state.get('quote_health',{}).get('all_held_usable') and not state.get('quote_health',{}).get('block_new_signals')):
            raise ValueError('行情过期、异常、账户配置变动或不在有效盘中，暂停减仓测算')
        prices={x['code']:x['price'] for x in state.get('quotes',[]) if x.get('held') and x.get('price') is not None}
        return cfg,prices

    @app.route('/api/reduction',methods=['POST'])
    def reduce_preview():
        body=request.get_json(silent=True) or {}
        cfg,prices=current_risk_snapshot()
        code=str(body.get('code',''))
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位持仓代码')
        quantity=clean_number(body.get('quantity'),1,100000000,integer=True)
        return jsonify(simulate_reduction(cfg,prices,code,quantity,strategy_account=strategy.get_account(output,cfg)))

    @app.route('/api/strategy')
    def strategy_state():
        from portfolio_risk_overlay import resolve_dynamic_limits
        cfg=config();result=strategy.status(output,cfg)
        live=strategy.read(output/'intraday_status.json')
        ref_equity=None; ref_source=None
        if live.get('config_hash')==json_hash(cfg):
            risk=live.get('risk') or {}
            result['risk']=risk.get('strategy')
            if isinstance(risk.get('settings'),dict):
                result['effective_settings']=risk['settings']
            result['blockers']=list(dict.fromkeys(result['blockers']+(risk.get('strategy') or {}).get('blockers',[])))
            if isinstance(risk.get('equity'),(int,float)) and float(risk['equity'])>0:
                ref_equity=float(risk['equity']); ref_source='实时/最新盘中估值'
        if ref_equity is None:
            for snap,label in ((load_display_snapshot(output/'last_account_snapshot.json',cfg),'最近行情快照'),
                               (latest_broker_snapshot(output,cfg),'券商截图快照')):
                eq=((snap or {}).get('risk') or {}).get('equity')
                if isinstance(eq,(int,float)) and float(eq)>0:
                    ref_equity=float(eq); ref_source=label; break
        if ref_equity is not None:
            dyn=resolve_dynamic_limits(ref_equity, result['settings'], cfg.get('strategy_v1'))
            result['dynamic_preview']={
                'equity':round(ref_equity,2),'source':ref_source,
                'sizing_mode':dyn.get('sizing_mode'),
                'per_trade_risk':dyn.get('per_trade_risk'),
                'per_trade_risk_pct':dyn.get('per_trade_risk_pct'),
                'account_risk_budget':dyn.get('account_risk_budget'),
                'loss_budget_pct':dyn.get('loss_budget_pct'),
                'pause_drawdown':dyn.get('pause_drawdown'),
                'pause_drawdown_pct':dyn.get('pause_drawdown_pct'),
                'reduce_drawdown':dyn.get('reduce_drawdown'),
                'reduce_drawdown_pct':dyn.get('reduce_drawdown_pct'),
            }
        return jsonify(result)

    @app.route('/api/strategy/settings',methods=['PUT'])
    def strategy_settings():
        body=dict(request.get_json(silent=True) or {})
        for alias,key in [('fee_reserve','min_fees'),('account_risk_budget','loss_budget')]:
            if alias in body:
                if key in body and strategy.number(body[alias]) != strategy.number(body[key]):
                    raise ValueError('同一设置提交了两个不一致的数值')
                body[key]=body[alias]
        with WRITE_LOCK:
            cfg=config();values=strategy.validate_settings({**strategy.settings(cfg),**body})
            cfg.setdefault('strategy_v1',{}).update(values)
            # Canonical aliases are kept equal for old clients and the risk engine.
            cfg['strategy_v1'].update(fee_reserve=values['min_fees'],account_risk_budget=values['loss_budget'])
            save_config(cfg)
        return jsonify(ok=True,message='V1约束已保存，等待下一轮真实行情复核。')

    @app.route('/api/strategy/v2-settings',methods=['PUT'])
    def strategy_v2_settings():
        body=request.get_json(silent=True) or {}
        v1_patch,t_patch=strategy.validate_v2_settings(body)
        with WRITE_LOCK:
            cfg=config()
            cfg.setdefault('strategy_v1',{}).update(v1_patch)
            cfg.setdefault('t_settings',{}).update(t_patch)
            save_config(cfg)
        return jsonify(ok=True,v2_settings=strategy.v2_settings_view(cfg),
                       message='V2 动态风控与交易体系开关已保存，下一轮行情自动按新规则核算。')

    @app.route('/api/strategy/cashflows',methods=['POST'])
    def strategy_flow():
        with WRITE_LOCK:entry=strategy.add_flow(output,config(),request.get_json(silent=True) or {})
        return jsonify(ok=True,flow=entry,message='外部转账已登记，请同步现金/持仓后核对；高水位不会重置。')

    @app.route('/api/strategy/reconcile',methods=['POST'])
    def strategy_reconcile():
        with WRITE_LOCK:
            cfg,prices=current_risk_snapshot()
            account = strategy.get_account(output, cfg)
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict):
                raise ValueError('账户核对请求格式错误')
            if account.get('example_unconfirmed') and body.get('confirmed_actual_account') is not True:
                raise ValueError('首次核对前请确认台账已更新为你的实际持仓和现金')
            state=strategy.read(output/'intraday_status.json')
            if state.get('quote_health',{}).get('block_trade_signals'):
                raise ValueError('行情源时间未核验，暂不能核对 V1 账户')
            equity=float(cfg['cash'])+float(cfg.get('frozen_cash',0))+sum(prices[str(p['code'])]*int(p['quantity']) for p in cfg['positions'] if int(p['quantity'])>0)
            account=strategy.observe(output,cfg,equity,verified=True,reconcile=True)
        return jsonify(ok=True,account=account,message='已按当前台账和已核验报价核对，高水位与历史回撤保留。')

    @app.route('/api/strategy/reviews',methods=['POST'])
    def strategy_review():
        with WRITE_LOCK:review=strategy.add_review(output,config(),request.get_json(silent=True) or {})
        return jsonify(ok=True,review=review,message='完整交易复盘已记录；亏损与违规按规则触发冷静期。')

    @app.route('/api/strategy/resume',methods=['POST'])
    def strategy_resume():
        with WRITE_LOCK:account=strategy.resume(output,config(),request.get_json(silent=True) or {})
        return jsonify(ok=True,account=account,message='预算耗尽锁定已复盘确认；历史高水位保留，其他暂停条件继续生效。')

    @app.route('/api/strategy/prepare/<code>',methods=['POST'])
    def strategy_prepare(code):
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位证券代码')
        return jsonify(strategy.prepare_bounded(output,config(),code))

    @app.route('/api/t-observe')
    def t_observe():
        cfg=config();state=strategy.read(output/'intraday_status.json')
        payload=dict(state.get('t_observe') or {})
        book=t_runtime.ledger(output,cfg)
        now=datetime.now(strategy.CST)
        try:
            at=datetime.fromisoformat(state.get('fetch_finished_at',''))
            age=(now-at.astimezone(timezone.utc)).total_seconds() if at.tzinfo else 1e9
        except (ValueError,TypeError):age=1e9
        pause_reason = next((detail for passed, detail in (
            (state.get('mode')=='live', '未读取到有效实盘监控数据'),
            (state.get('calendar_ok'), '交易日历尚未核验'),
            (state.get('market_session'), '当前不在连续交易时段'),
            (0<=age<=45, '后台行情更新已超过45秒或时间未核验'),
            (state.get('config_hash')==json_hash(cfg), '持仓或设置已更新，等待后台按新台账核验'),
            (payload.get('ledger_revision')==book.get('revision'), '做T台账已更新，等待重新核对成交与可卖量'),
            (not state.get('quote_health',{}).get('block_trade_signals'), '持仓报价或行情来源时间未通过核验'),
            ((state.get('risk') or {}).get('valid'), '完整账户行情或风险数据待核验'),
        ) if not passed), None)
        valid = pause_reason is None
        if not payload:
            payload={'rows':[],'signals':[],'status':'等待后台采集当前分钟数据后核验做T条件'}
        current={str(p['code']):p for p in cfg.get('positions',[]) if int(p.get('quantity',0))>0 and p.get('type') in ('stock','etf')}
        old_rows={str(row.get('code')):row for row in payload.get('rows',[])}
        payload['rows']=[{**old_rows.get(code,{}),'code':code,'name':p.get('name',code)} for code,p in current.items()]
        settings=t_runtime.settings(cfg,book)
        payload.update(enabled=settings['enabled'],settings=settings,
                       cycles=book['cycles'][-30:],availability=book['availability'],stale=not valid)
        def paused_row(row, reason):
            return {'code':row['code'],'name':row['name'],'quantity':None,'tradable':False,
                    'last_status':row.get('status'),'status':'暂停提示','reason':reason,
                    'blockers':[reason]}
        if not valid:
            payload['signals']=[]
            payload['status']=pause_reason+'，暂停做T提示'
            payload['rows']=[paused_row(row, pause_reason) for row in payload['rows']]
        else:
            from action_center import fresh
            from reminder_policy import apply_policy

            expired=set()
            for i,row in enumerate(payload['rows']):
                if row.get('minute_asof') and not (fresh(row.get('quote_asof'),now)
                        and fresh(row.get('minute_source_at'),now) and fresh(row['minute_asof'],now,150)):
                    expired.add(row['code'])
                    payload['rows'][i]=paused_row(row, '个股报价或分钟数据已过期，等待重新核验')
            signals=[s for s in holding_reminders(set(current), payload.get('signals', []))
                     if s.get('code') not in expired or s.get('ledger_notice')]
            payload['signals'] = apply_policy(output, cfg, signals, now=now)
            limited = {(s['code'], s['trigger']): s for s in payload['signals']
                       if s.get('validation_status') in ('pending', 'excluded')}
            for row in payload['rows']:
                signal = limited.get((row['code'], row.get('phase')))
                if signal:
                    row.update(quantity=None, tradable=False, status=signal['title'],
                               blockers=signal['blockers'], validation_status=signal['validation_status'])
        return jsonify(payload)

    def notification_status(row):
        if row is None:
            return '已触发，等待后台登记提醒'
        status = row['status']
        handled = {'seen': '你已看到提醒', 'deferred': '已选择暂不执行',
                   'partial': '已登记部分成交', 'filled': '已登记成交', 'linked': '已关联成交'}
        if status in handled:
            return handled[status]
        if not row.get('active'):
            return '上一条提醒已失效，等待重新核验'
        if not row.get('native'):
            return '仅显示条件观察'
        result = row.get('notification') or {}
        outcome = result.get('outcome')
        wechat = row.get('wechat_notification') or {}
        wechat_text = ('微信已入队，送达以回执为准' if wechat.get('submitted')
                       else '微信入队失败' if wechat.get('outcome') == 'failed'
                       else '微信入队状态待确认' if wechat.get('outcome') in ('unknown', 'sending')
                       else '')
        if outcome == 'failed':
            desktop_text = '桌面通知提交失败'
        elif outcome in ('sending', 'unknown'):
            desktop_text = '桌面通知送达状态待确认'
        elif result.get('submitted'):
            desktop_text = '桌面提醒已提交给系统'
        else:
            desktop_text = '条件已触发，桌面通知尚未提交'
        return ' · '.join(part for part in (desktop_text, wechat_text) if part)

    @app.route('/api/reduction-preview', methods=['GET', 'POST'])
    def reduction_preview_api():
        from reduction_preview import build_reduction_preview

        quantities = {}
        if request.method == 'POST':
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or not isinstance(body.get('quantities'), dict):
                raise ValueError('请按证券代码提交预览卖出数量')
            quantities = body['quantities']
            if len(quantities) > 100:
                raise ValueError('预览最多支持100个证券代码')
        with WRITE_LOCK:
            cfg = config()
            state = intraday_state().get_json()
            now = datetime.now(strategy.CST)
            book = t_runtime.ledger(output, cfg, now=now)
            book['fee_samples'] = t_runtime.fee_samples(cfg, book)
            result = build_reduction_preview(cfg, state, book, quantities, now=now,
                                             completed_day=strategy.latest_completed_day(output, now))
        return jsonify(result)

    @app.route('/api/action-center')
    def action_center_api():
        from action_center import build_actions
        from alert_journal import load_journal, notification_policy, held_observation
        from wechat_queue import queue_status
        with WRITE_LOCK:
            cfg=config()
            state=intraday_state().get_json()
            mc = strategy.read(output/'market_context.json')
            if isinstance(mc, dict):
                state['market_context'] = mc
            book=t_runtime.ledger(output,cfg)
            book['fee_samples']=t_runtime.fee_samples(cfg,book)
            payload=build_actions(cfg,state,book,output=output)
            journal=load_journal(output,cfg.get('reconciled_trades',[]))
        live_by_id = {signal['id']: signal for signal in payload['signals']}
        cards_by_id = {card['alert_id']: card for card in payload['cards'] if card['alert_id']}
        relevant = {ident for ident, signal in live_by_id.items()
                    if signal['code'] == 'PORT' or held_observation(signal) or signal.get('ledger_notice')
                    or signal.get('validation_status') == 'pending' and signal.get('held') is True} | cards_by_id.keys()
        archived = {row['id']: row for row in journal['rows'] if row['id'] in relevant}
        payload['alerts'] = []
        for ident, row in archived.items():
            row.update(notification_policy(live_by_id[ident]))
        for ident, card in cards_by_id.items():
            card['notification'] = notification_status(archived.get(ident))
        for ident, row in archived.items():
            if not row['active'] or row['status'] in ('filled', 'linked', 'expired', 'inactive'):
                continue
            current = live_by_id[ident]
            card = cards_by_id.get(ident)
            row.update(price=current.get('price'), level=current.get('level'), reason=current.get('reason'),
                       blockers=current.get('blockers') or [],
                       quantity=card.get('quantity') if card else None,
                       expires_at=(payload.get('signal_expires_at') or {}).get(ident) or (card or payload)['expires_at'])
            for key in ('ledger_notice', 'portfolio_quote_limited', 'cycle_id', 'closeout', 'validation_status', 'validation_reason',
                        'followup', 'remaining_target', 'original_target', 'filled_before'):
                if key in current:
                    row[key] = current[key]
            if not card:
                row['side'] = None
            if card and card['quantity'] is None:
                row['side'] = None
                if current.get('category') == 'add' or (
                        current.get('category') == 't' and current.get('trigger') != 'sell_watch'):
                    row['native'] = False
            payload['alerts'].append(row)
        enabled = state.get('desktop_notifications_enabled')
        payload['preferences'] = {'mode': payload['mode'],
            'native_sound': (cfg.get('execution_preferences') or {}).get('native_sound') is True}
        payload['desktop_status'] = ('后台桌面通知已开启；提交成功不等于横幅已送达' if enabled is True else
                                     '后台桌面通知未开启' if enabled is False else '后台桌面通知状态未上报')
        errors = state.get('errors') or []
        if any(message.startswith('提醒记录保存失败') for message in errors if isinstance(message, str)):
            payload['desktop_status'] = '提醒记录保存失败，请检查后台运行状态'
        payload['validation_note']='软件运行测试不等于策略盈利验证；实际成交、样本外回测与费用证据不足时，策略保持待验证。'
        from reminder_policy import summary
        payload['validation_policy'] = summary(output, cfg)
        from wechat_delivery_status import channel_health, delivery_status
        from wechat_queue import wechat_preferences
        deliv = delivery_status()
        payload['wechat_queue'] = {
            **queue_status(output),
            'delivery': deliv,
            'health': channel_health(deliv),
            'preferences': wechat_preferences(cfg),
        }
        return jsonify(payload)

    desktop_test_at = None
    wechat_test_at = None

    @app.route('/api/wechat-queue/status')
    def wechat_queue_status_api():
        from wechat_queue import queue_status, wechat_preferences
        from wechat_delivery_status import channel_health, delivery_status
        with WRITE_LOCK:
            cfg = config()
        deliv = delivery_status()
        return jsonify(
            **queue_status(output),
            delivery=deliv,
            health=channel_health(deliv),
            preferences=wechat_preferences(cfg),
        )

    @app.route('/api/wechat-queue/preferences', methods=['PUT'])
    def wechat_queue_preferences_api():
        from wechat_queue import normalize_wechat_preferences
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('请提供有效的微信推送偏好设置')
        with WRITE_LOCK:
            cfg = config()
            merged = {**(cfg.get('wechat_preferences') or {}), **body}
            normalized = normalize_wechat_preferences(merged)
            cfg['wechat_preferences'] = normalized
            save_config(cfg)
        return jsonify(ok=True, preferences=normalized, message='微信推送降噪与防漏单设置已保存。')

    @app.route('/api/wechat-queue/test', methods=['POST'])
    def wechat_queue_test_api():
        from wechat_queue import enqueue_wechat_notice, queue_ready
        nonlocal wechat_test_at
        with WRITE_LOCK:
            now_m = time.monotonic()
            if wechat_test_at is not None and now_m - wechat_test_at < 10:
                return jsonify(error='请间隔10秒再测试微信机器人推送'), 429
            wechat_test_at = now_m
        if not queue_ready(output):
            return jsonify(error='未检测到本机微信机器人队列目录（output/wechat_notification_queue）'), 503
        ok = enqueue_wechat_notice(
            output, 'trade-test',
            '衡势 · 【微信机器人联通测试】',
            '本地队列投递测试',
            '本次测试已写入本地队列。实际微信送达以接收器回执或微信收信为准；接收器须支持 trade-*、opening-reduction、market-maxims 和 market-activity 类别。\n注：此为联通测试消息，非实盘信号。',
        )
        if ok:
            return jsonify(ok=True, message='测试消息已入队，实际送达请核对接收器回执或微信收信。')
        return jsonify(error='测试消息投递失败，请检查队列目录权限'), 503

    @app.route('/api/trade-plan/<code>/raise-stop', methods=['POST'])
    def raise_trade_plan_stop(code):
        if not re.fullmatch(r'\d{6}', code):
            raise ValueError('请输入6位证券代码')
        body = request.get_json(silent=True) or {}
        new_stop = clean_number(body.get('stop_loss'), 0.0001, 1e6)
        reason = str(body.get('reason') or '浮盈后复核并上移止损')[:120]
        with WRITE_LOCK:
            cfg = config()
            holding = next((p for p in cfg.get('positions', []) if code_str(p['code']) == code and int(p.get('quantity', 0)) > 0), None)
            if not holding:
                raise ValueError('仅可对当前持仓上移固定止损')
            plans = cfg.setdefault('trade_plans', {})
            prior = dict(plans.get(code) or {})
            if not prior or not prior.get('stop_loss'):
                raise ValueError('该持仓尚未锁定原始固定计划，请先设置完整退出计划')
            original_levels = make_levels(cfg, code, position=holding, asset_type=holding.get('type', 'stock'))
            if not original_levels or not original_levels['fixed'] or not original_levels['valid_order']:
                raise ValueError('原固定计划的价格顺序或记录不完整，请先复核退出计划')
            old_stop = float(prior['stop_loss'])
            if new_stop <= old_stop + 1e-8:
                raise ValueError(f'新止损 {new_stop:.3f} 必须高于原固定止损 {old_stop:.3f}')
            tp1 = prior.get('take_profit_1')
            if tp1 is not None and new_stop >= float(tp1):
                raise ValueError(f'新止损 {new_stop:.3f} 不能高于或等于第一止盈 {float(tp1):.3f}')
            updated = dict(prior)
            updated.setdefault('initial_stop_loss', old_stop)
            updated['stop_loss'] = round(new_stop, 4)
            from replay_parameters import read_broker_terms
            from v1_execution import normalize_execution_costs
            costs = normalize_execution_costs(read_broker_terms(output))
            breakeven = breakeven_stop_estimate(cfg, holding, updated, execution_costs=costs)
            if breakeven and abs(updated['stop_loss'] - breakeven['price']) <= 1e-8:
                updated['breakeven_stop_raised'] = True
                updated['breakeven_stop_adopted'] = breakeven['price']
            proposed_cfg = {**cfg, 'trade_plans': {**plans, code: updated}}
            proposed_levels = make_levels(proposed_cfg, code, position=holding,
                                          asset_type=holding.get('type', 'stock'))
            if not proposed_levels or not proposed_levels['fixed'] or not proposed_levels['valid_order']:
                raise ValueError('上移后须保留有效固定计划，TP1 前请按最新估算保本价复核')
            with strategy.locked(output):
                revisions = strategy.read(output / 'strategy_plan_revisions.json', [])
                revisions.append({
                    'code': code, 'at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
                    'before': prior, 'after': updated, 'source': reason,
                })
                strategy.write(output / 'strategy_plan_revisions.json', revisions)
            plans[code] = updated
            save_config(cfg)
        return jsonify(ok=True, plan=updated, message=f'已将 {holding.get("name", code)} 固定止损从 {old_stop:.3f} 安全上移至 {new_stop:.3f}。')

    @app.route('/api/trade-plan/<code>/apply-cost-plan', methods=['POST'])
    def apply_cost_trade_plan(code):
        if not re.fullmatch(r'\d{6}', code):
            raise ValueError('请输入6位证券代码')
        body = request.get_json(silent=True) or {}
        overwrite_manual = body.get('overwrite_manual') is True
        with WRITE_LOCK:
            cfg = config()
            holding = next((p for p in cfg.get('positions', []) if code_str(p['code']) == code and int(p.get('quantity', 0)) > 0), None)
            if not holding:
                raise ValueError('仅可对当前持仓按买入成本生成止损止盈计划')
            plans = cfg.setdefault('trade_plans', {})
            prior = dict(plans.get(code) or {})
            is_full_manual = bool(
                prior and prior.get('auto_cost_plan') is not True and prior.get('stop_only') is not True
            )
            if is_full_manual and not overwrite_manual:
                raise ValueError('该持仓已有手工锁定的固定计划；如需按买入成本覆盖，请确认后再提交')
            new_plan = build_cost_auto_plan(
                cfg, holding, prior_plan=prior,
                preserve_stop_floor=bool(prior and prior.get('stop_loss') is not None),
            )
            if not new_plan:
                raise ValueError('当前持仓缺少有效买入成本价，无法自动测算止损止盈')
            if strategy.enabled(cfg):
                with strategy.locked(output):
                    revisions = strategy.read(output / 'strategy_plan_revisions.json', [])
                    revisions.append({
                        'code': code,
                        'at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
                        'before': prior or None,
                        'after': new_plan,
                        'source': '按买入成本锁定止损止盈',
                    })
                    strategy.write(output / 'strategy_plan_revisions.json', revisions)
            plans[code] = new_plan
            save_config(cfg)
        return jsonify(
            ok=True,
            plan=new_plan,
            message=(
                f"已按买入成本 {new_plan['entry_price']:g} 锁定 {holding.get('name', code)}："
                f"止损 {new_plan['stop_loss']:g} / 一盈 {new_plan['take_profit_1']:g} / 二盈 {new_plan['take_profit_2']:g}。"
            ),
        )

    @app.route('/api/action-desktop-test', methods=['POST'])
    def action_desktop_test():
        from intraday_monitor import native_notice
        nonlocal desktop_test_at
        with WRITE_LOCK:
            now = time.monotonic()
            if desktop_test_at is not None and now - desktop_test_at < 10:
                return jsonify(error='请间隔10秒再测试桌面通知'), 429
            desktop_test_at = now
            sound = (config().get('execution_preferences') or {}).get('native_sound') is True
        submitted = native_notice({'name': '衡势', 'kind': '桌面提醒测试', 'sound': sound, 'test': True})
        if submitted is True:
            return jsonify(message='测试通知已提交，点击通知可查看完整正文。')
        if submitted is None:
            return jsonify(error='通知尚未确认，请查看 Mac 是否出现通知授权提示'), 503
        return jsonify(error='本机未能提交桌面通知，请在系统设置的「通知」中检查衡势通知权限'), 503

    @app.route('/api/action-feedback/<ident>',methods=['POST'])
    def action_feedback(ident):
        from alert_journal import set_feedback
        body=request.get_json(silent=True) or {}
        result=set_feedback(output,ident,body.get('action'),day=body.get('day'))
        return jsonify(ok=True,feedback=result,message='已记录处理状态，不代表已经成交。')

    @app.route('/api/execution-preferences',methods=['PUT'])
    def execution_preferences():
        body=request.get_json(silent=True) or {}
        if body.get('mode') not in ('normal','exit_only') or type(body.get('native_sound')) is not bool:
            raise ValueError('请选择正常观察或退出休息，并明确是否启用桌面通知音效')
        with WRITE_LOCK:
            cfg=config();cfg['execution_preferences']={'mode':body['mode'],'native_sound':body['native_sound']}
            save_config(cfg)
        return jsonify(ok=True,message='已保存；等待下一轮有效行情重新核验。恢复正常观察不会解除原有风控限制。')

    @app.route('/api/t-performance')
    def t_performance_api():
        from t_performance import build_review
        with WRITE_LOCK:
            cfg=config();book=t_runtime.ledger(output,cfg);state=intraday_state().get_json()
        usable=not state.get('stale') and not state.get('config_mismatch') and state.get('mode')=='live'
        quotes={r['code']:r for r in state.get('quotes',[])} if usable else {}
        return jsonify(build_review(book,quotes))

    @app.route('/api/t-availability',methods=['PUT'])
    def t_available():
        with WRITE_LOCK:entry=t_runtime.confirm_available(output,config(),request.get_json(silent=True) or {})
        return jsonify(ok=True,availability=entry,message='已记录今日券商可卖数量；仍须核对实际委托与T+1，不自动交易。')

    @app.route('/api/t-fees',methods=['PUT'])
    def t_fees():
        with WRITE_LOCK:
            model=t_runtime.save_fee_model(output,config(),request.get_json(silent=True) or {})
        return jsonify(ok=True,fee_model=model,message='已保存费用参数，下轮盘中核验将按新参数估算。')

    @app.route('/api/t-cycles',methods=['POST'])
    def t_sell():
        body=request.get_json(silent=True) or {}
        with WRITE_LOCK:cycle=t_runtime.record_sell(output,config(),body)
        message='已关联对账中的实际卖出。' if body.get('broker_fill_id') else '已登记实际做T卖出；请同步持仓与现金并对账。'
        return jsonify(ok=True,cycle=cycle,message=message)

    @app.route('/api/t-cycles/<cycle_id>/buyback',methods=['POST'])
    def t_buyback(cycle_id):
        body=request.get_json(silent=True) or {}
        with WRITE_LOCK:cycle=t_runtime.record_buyback(output,config(),cycle_id,body)
        message='已关联对账中的实际接回。' if body.get('broker_fill_id') else '已登记实际接回；请同步持仓与现金。'
        return jsonify(ok=True,cycle=cycle,message=message)

    @app.route('/api/t-cycles/<cycle_id>/close',methods=['POST'])
    def t_leave_cash(cycle_id):
        with WRITE_LOCK:cycle=t_runtime.close_cycle(output,config(),cycle_id,request.get_json(silent=True) or {})
        return jsonify(ok=True,cycle=cycle,message='本轮记录已结束，未接回部分保留为现金；不会追价买回。')

    @app.route('/api/trades',methods=['GET','POST'])
    def manual_trades():
        path=output/'manual_trade_log.jsonl'
        if request.method=='GET':
            rows = read_lines(path,200) + config().get('reconciled_trades', [])[-200:]
            rows.sort(key=lambda row: (row.get('date', ''), row.get('executed_at', row.get('logged_at', ''))), reverse=True)
            return jsonify(rows=rows[:200])
        with WRITE_LOCK:
            entry=log_manual_trade(path,request.get_json(silent=True) or {})
        return jsonify(ok=True,trade=entry,message='成交记录已保存；仍需在持仓与现金台账中同步实际成交变化。')

    @app.route('/api/equity-curve')
    def equity_curve():
        rows=daily_curve(output/'equity_observations.jsonl')
        return jsonify(rows=rows,source='公开行情持仓估算快照，每日最后一次记录；非券商净值，交易和现金变动会影响曲线连续性。',
                       count=len(rows))

    @app.route('/api/market-maxims')
    def market_maxims():
        now = datetime.now(ZoneInfo('Asia/Shanghai'))
        with WRITE_LOCK:
            cfg = config()
        return jsonify(market_maxim_service.read(now, strategy.calendar_dates(output, now), cfg))

    @app.route('/api/market-activity')
    def market_activity():
        return jsonify(market_activity_service.read(datetime.now(strategy.CST)))

    @app.route('/api/market-context')
    def market_context():
        """Read-only display; never claim a quote is exchange-realtime without a source timestamp."""
        path=output/'market_context.json'
        try:d=json.loads(path.read_text(encoding='utf-8'))
        except (OSError,ValueError):return jsonify(status='还没有盘前或海外行情数据',stale=True,auction={'rows':[]},global_market={'rows':[]})
        try:
            t=datetime.fromisoformat(d['generated_at'])
            if t.tzinfo is None:raise ValueError('missing tz')
            age=(datetime.now(timezone.utc)-t.astimezone(timezone.utc)).total_seconds()
            d['seconds_since_update']=max(0,int(age))
            d['stale']=age>600
        except (KeyError,TypeError,ValueError):d['stale']=True
        # Do not serve old auction reference quotes as actionable, even if local file was retained.
        if d['stale']:
            for r in d.get('auction',{}).get('rows',[]):r['usable']=False
        from market_context import get_vix_cached, load_active_vix_alert
        vix = get_vix_cached(output)
        d['vix'] = {**vix, 'active_alert': load_active_vix_alert(output)} if isinstance(vix, dict) else vix
        return jsonify(d)

    @app.route('/api/vix')
    def vix_snapshot_api():
        from market_context import dispatch_vix_alert, get_vix_cached, load_active_vix_alert
        from maxim_notifications import submit_desktop_notification
        force = request.args.get('refresh') in ('1', 'true')
        vix = get_vix_cached(output, force=force)
        if isinstance(vix, dict) and vix.get('usable') and not vix.get('stale'):
            with WRITE_LOCK:
                cfg = config()
            dispatch_vix_alert(output, vix, cfg=cfg, send_desktop=submit_desktop_notification)
        active_alert = load_active_vix_alert(output)
        return jsonify({**vix, 'active_alert': active_alert} if isinstance(vix, dict) else vix)

    @app.route('/api/daily-observe')
    def daily_observe():
        now = datetime.now(strategy.CST)
        with WRITE_LOCK:
            cfg = config()
        return jsonify(daily_observe_service.read(now, strategy.calendar_dates(output, now), cfg))

    @app.route('/api/stock-recommendations')
    def stock_recommendations():
        now = datetime.now(strategy.CST)
        with WRITE_LOCK:
            cfg = config()
        calendar = strategy.calendar_dates(output, now)
        completed = strategy.latest_completed_day(output, now)
        live = daily_observe_service.read(now, calendar, cfg, include_candidates=True)
        meta_path = output/'run_meta.json'
        meta = strategy.read(meta_path)
        rows = []
        if (live['phase'] == 'live' and completed and isinstance(meta, dict) and meta.get('mode') == 'live'
                and meta.get('scan_ok') is True and meta.get('verified_asof') == completed):
            rows = safe_csv(output/'verified_top.csv', 6500)
            if strategy.read(meta_path) != meta:
                meta, rows = {}, []
        return jsonify(build_recommendations(cfg, meta if isinstance(meta, dict) else {}, rows, live,
                                             recommendation_context, now=now, completed_day=completed))

    @app.route('/close-review')
    def close_review_page():
        return render_template('close_review.html', csrf=CSRF)

    @app.route('/api/close-execution-review')
    def close_execution_review_api():
        from alert_journal import close_review_day, load_close_review, review_days
        from t_close_marks import load_marks
        from t_performance import build_close_review as build_t_close_review

        now = datetime.now(strategy.CST)
        with WRITE_LOCK:
            cfg = config()
            book = t_runtime.ledger(output, cfg, now=now)
        held = holding_codes(cfg)
        book = {**book, 'cycles': [row for row in book.get('cycles', []) if row.get('code') in held]}
        latest = strategy.latest_completed_day(output, now)
        days = set(review_days(output))
        days.update(row['date'] for row in book.get('cycles', []) if isinstance(row.get('date'), str))
        if latest:
            days.add(latest)
        available = []
        for item in sorted(days, reverse=True):
            try:
                available.append(close_review_day(item, now))
            except ValueError:
                continue
        selected = request.args.get('day')
        day = close_review_day(selected, now) if selected is not None else latest or next(iter(available), None)
        if day is None:
            return jsonify(day=None, available_days=[], status='等待最近完整交易日或本地复盘记录',
                           alerts={'summary': {}, 'rows': []},
                           t_review={'summary': {'cycle_count': 0, 'net_status': 'no_samples'}, 'rows': [], 'notes': []})
        snapshot = load_display_snapshot(output/'last_account_snapshot.json', cfg)
        marks = load_marks(output, day, now, snapshot)
        alerts = load_close_review(output, day, cfg.get('reconciled_trades', []),
                                   now=now, codes=held | {'PORT'} if held else held)
        t_review = build_t_close_review(book, day, marks, now=now)
        status = ('已读取当前持仓的提醒及做 T 记录' if alerts['rows'] or t_review['rows'] else
                  '当前持仓在该日暂无盘中提醒或做 T 记录')
        return jsonify(day=day, available_days=available[:90], status=status, alerts=alerts, t_review=t_review)

    @app.route('/api/discipline-report')
    def discipline_report_api():
        from alert_journal import discipline_report
        raw_days = request.args.get('days', '30')
        try:
            days = max(1, min(365, int(raw_days)))
        except ValueError:
            days = 30
        with WRITE_LOCK:
            cfg = config()
        return jsonify(discipline_report(output, cfg.get('reconciled_trades', []), days=days))

    @app.route('/api/premarket-check')
    def premarket_check_api():
        from premarket_check import build_premarket_check
        now = datetime.now(strategy.CST)
        with WRITE_LOCK:
            cfg = config()
            book = t_runtime.ledger(output, cfg, now=now)
        state = strategy.read(output / 'intraday_status.json', {})
        return jsonify(build_premarket_check(output, cfg, state, book, now=now))

    @app.route('/api/premarket-check/confirm-sellable', methods=['POST'])
    def premarket_confirm_sellable_api():
        from premarket_check import confirm_unchanged_sellable
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('请提交待确认的老持仓代码列表')
        with WRITE_LOCK:
            cfg = config()
            result = confirm_unchanged_sellable(output, cfg, body.get('codes') or [])
        return jsonify(result)

    @app.route('/api/close-execution-review/<ident>', methods=['POST'])
    def save_close_execution_review(ident):
        from alert_journal import record_close_review

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('复盘标记格式无效')
        with WRITE_LOCK:
            cfg = config()
            result = record_close_review(output, ident, body.get('day'), body.get('outcome'), body.get('reason'),
                                         cfg.get('reconciled_trades', []), codes=holding_codes(cfg))
        return jsonify(ok=True, review=result, message='复盘标记已更新')

    @app.route('/api/close-review')
    def close_review_api():
        """Build a read-only after-close plan from one complete quote batch."""
        with WRITE_LOCK:
            cfg = config()
            fee_book = t_runtime.ledger(output, cfg)
            fee_samples = t_runtime.fee_samples(cfg, fee_book)
        snapshot = latest_broker_snapshot(output, cfg)
        confirmed = reconcile.close_snapshot(cfg)
        if confirmed and (not snapshot or parse_provider_time(confirmed['asof']) >= parse_provider_time(snapshot['asof'])):
            snapshot = confirmed
        clock = datetime.now(strategy.CST)
        expected = strategy.latest_completed_day(output, clock)
        positions = (snapshot if snapshot is not None else cfg).get('positions', [])
        quote_cfg = {'positions': [row for row in positions if row.get('quantity', 0) > 0]}
        feed, errors = snapshot_selected_tencent(quote_cfg, include_watch=False, deadline_seconds=7.5)
        quotes = {}
        for (kind, code), quote in feed.items():
            quotes[code] = {'price': quote[0], 'name': quote[1], 'previous_close': quote[2],
                            'source_timestamp': quote[3]}
        complete_codes = {str(x.get('code')).zfill(6) for x in (snapshot or {}).get('positions', [])}
        def closing_stamp(value):
            stamp=parse_provider_time(value)
            return stamp.astimezone(strategy.CST) if stamp is not None else None
        def matches_close(stamp):
            return bool(stamp and stamp<=clock and stamp.date().isoformat()==expected and stamp.hour>=15)
        account_stamp=closing_stamp((snapshot or {}).get('asof'))
        stamps=[closing_stamp(quotes.get(code,{}).get('source_timestamp')) for code in sorted(complete_codes)]
        if not expected:errors.append('尚未核验最近完整交易日')
        if not matches_close(account_stamp):errors.append('券商快照未覆盖最近收盘，请更新持仓和现金')
        if not all(matches_close(stamp) for stamp in stamps):errors.append('部分证券缺少最近交易日的收盘报价')
        data_verified = bool(snapshot and expected and not errors)
        known_stamps=[stamp for stamp in stamps if stamp is not None]
        asof = min(known_stamps).isoformat() if known_stamps else None
        histories = {code: strategy.history_frame(strategy.evidence(output, code))
                     for code in complete_codes} if data_verified else {}
        return jsonify(build_close_review(cfg, snapshot, quotes,
                                          asof=asof, data_verified=data_verified,
                                          quote_errors=errors, fee_model=fee_book.get('fee_model'),
                                          fee_samples=fee_samples, histories=histories,
                                          trading_dates=strategy.calendar_dates(output, clock),
                                          review_clock=clock))

    @app.route('/api/daily-excludes',methods=['POST','DELETE'])
    def daily_exclude():
        body=request.get_json(silent=True) or {}
        code=code_of(body.get('code',''))
        with WRITE_LOCK:
            cfg=config()
            vals={str(x).zfill(6) for x in cfg.get('daily_excludes',[])}
            if request.method=='POST':vals.add(code)
            else:vals.discard(code)
            cfg['daily_excludes']=sorted(vals)
            save_config(cfg)
        return jsonify(ok=True,message='每日候选排除清单已更新；人工自选股没有被删除')

    @app.route('/api/watchlist',methods=['POST'])
    def add_watch():
        body=request.get_json(silent=True) or {}
        code=code_of(body.get('code',''))
        name=str(body.get('name','')).strip()
        if not name or len(name)>32:raise ValueError('填写1—32字的股票名称')
        with WRITE_LOCK:
            cfg=config()
            if any(code_str(p['code'])==code for p in cfg.get('watchlist',[])):raise ValueError('该股票已在自选池中')
            cfg.setdefault('watchlist',[]).append({'code':code,'name':name,'type':'etf' if ETF_CODE.fullmatch(code) else 'stock'})
            save_config(cfg)
        return jsonify(ok=True,message='已加入观察池，需重新扫描以更新行情')

    @app.route('/api/watchlist/<code>',methods=['DELETE'])
    def delete_watch(code):
        code=code_of(code)
        with WRITE_LOCK:
            cfg=config(); old=cfg.get('watchlist',[])
            cfg['watchlist']=[x for x in old if code_str(x['code'])!=code]
            if len(cfg['watchlist'])==len(old):raise ValueError('股票不在观察池中')
            save_config(cfg)
        return jsonify(ok=True,message='已删除自选分析股票；持仓与警报规则未修改')

    @app.route('/api/levels',methods=['PUT'])
    def update_levels():
        body=request.get_json(silent=True) or {}
        code=code_of(body.get('code',''))
        lo=body.get('below'); hi=body.get('above')
        lo=None if lo in ('',None) else clean_number(lo,0.001,100000)
        hi=None if hi in ('',None) else clean_number(hi,0.001,100000)
        if lo is not None and hi is not None and lo>=hi:raise ValueError('跌破价需低于突破价')
        with WRITE_LOCK:
            cfg=config()
            name=next((x['name'] for x in cfg.get('watchlist',[]) if x['code']==code),None)
            if not name:raise ValueError('请先加入自选池')
            levels=[x for x in cfg.get('alert_levels',[]) if code_str(x['code'])!=code]
            if lo is not None or hi is not None:
                entry={'code':code,'name':name}
                if lo is not None:entry['below']=lo
                if hi is not None:entry['above']=hi
                levels.append(entry)
            cfg['alert_levels']=levels; save_config(cfg)
        return jsonify(ok=True,message='已保存观察价位，非自动止损单')

    @app.route('/api/risk-settings',methods=['PUT'])
    def update_settings():
        body=request.get_json(silent=True) or {}
        v={}
        for k in ('stop_stock','stop_etf','stop_convertible'):
            v[k]=clean_number(body.get(k),0.5,30)
        for k in ('tp1_pct','tp2_pct'):
            v[k]=clean_number(body.get(k),1,100)
        if v['tp1_pct']>=v['tp2_pct']:
            raise ValueError('第一止盈百分比必须小于第二止盈百分比')
        v['per_trade_risk']=clean_number(body.get('per_trade_risk'),1,10000)
        v['max_position_pct']=clean_number(body.get('max_position_pct'),1,60)
        with WRITE_LOCK:old_settings=risk_prefs(config())
        v['min_reward_risk']=clean_number(body.get('min_reward_risk',old_settings['min_reward_risk']),1,10)
        v['max_breakout_extension_pct']=clean_number(body.get('max_breakout_extension_pct',old_settings['max_breakout_extension_pct']),0,10)
        with WRITE_LOCK:
            cfg=config()
            if v['per_trade_risk']>cfg['max_additional_loss']:raise ValueError('单笔计划损失不应高于账户预算')
            cfg['risk_settings']=v
            save_config(cfg)
        return jsonify(ok=True,message='规则已保存；重新扫描后才会给出当前买入数量')

    @app.route('/api/trade-plan/protective-stops', methods=['PUT'])
    def save_protective_stops():
        body = request.get_json(silent=True)
        rows = body.get('stops') if isinstance(body, dict) else None
        if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
            raise ValueError('请提交一至一百条持仓止损')
        with WRITE_LOCK:
            cfg = config()
            revision = body.get('account_revision')
            if revision is not None and revision != json_hash(cfg):
                return jsonify(error='持仓台账已变更，请刷新后重新核对止损'), 409
            if not strategy.enabled(cfg):
                raise ValueError('请先启用固定退出计划策略')
            held = {code_str(p['code']): p for p in cfg.get('positions', []) if p['quantity'] > 0}
            plans = cfg.setdefault('trade_plans', {})
            updates = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError('请按证券代码和止损价格提交')
                code = str(row.get('code', '')).strip()
                if code not in held or code in updates:
                    raise ValueError('仅可设置当前持仓，证券代码不能重复')
                raw_stop = row.get('stop_loss')
                if raw_stop is None or isinstance(raw_stop, bool):
                    raise ValueError('请输入有效的止损价格')
                stop = clean_number(raw_stop, .001, 1e6)
                precision = 2 if held[code].get('type', 'stock') == 'stock' else 3
                if stop != round(stop, precision):
                    raise ValueError(f'{code} 止损价最多保留 {precision} 位小数')
                prior = plans.get(code) or {}
                if prior and prior.get('stop_only') is not True and prior.get('auto_cost_plan') is not True:
                    raise ValueError(f'{code} 已有固定计划，请在原计划中管理止损')
                if prior and prior.get('auto_cost_plan') is not True and stop < float(prior['stop_loss']):
                    raise ValueError(f'{code} 的固定止损只允许上移')
                base_prior = {} if prior.get('auto_cost_plan') is True else prior
                updates[code] = {**base_prior, 'stop_loss': stop,
                                 'initial_stop_loss': base_prior.get('initial_stop_loss', stop),
                                 'stop_only': True, 'legacy_exit_only': True,
                                 'setup_verified': False, 'strategy_version': '1.0'}
            changes = [code for code in updates if plans.get(code) != updates[code]]
            if changes:
                with strategy.locked(output):
                    journal = output / 'strategy_plan_revisions.json'
                    revisions = strategy.read(journal, [])
                    timestamp = datetime.now(strategy.CST).isoformat()
                    revisions.extend({'code': code, 'at': timestamp, 'before': plans.get(code),
                                      'after': updates[code], 'source': '设置固定止损'}
                                     for code in changes)
                    strategy.write(journal, revisions)
                plans.update(updates)
                save_config(cfg)
        return jsonify(ok=True, plans=updates, message='固定止损提醒已保存。')

    @app.route('/api/trade-plan',methods=['PUT'])
    def update_trade_plan():
        body=request.get_json(silent=True) or {}
        code=str(body.get('code','')).strip()
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位证券代码')
        with WRITE_LOCK:
            cfg=config()
            held=any(code_str(p['code'])==code and int(p.get('quantity',0))>0 for p in cfg.get('positions',[]))
            raised=strategy.enabled(cfg) and held and float(body.get('tp1_sold_quantity') or 0)>0
            fixed=validate_plan(body,allow_raised_stop=raised) if strategy.enabled(cfg) else validate_plan(body)
            known=any(code_str(p['code'])==code for p in cfg.get('watchlist',[])) or any(code_str(p['code'])==code for p in cfg.get('positions',[]))
            if not known:raise ValueError('请先把股票加入观察池，或添加为持仓')
            if strategy.enabled(cfg):fixed=strategy.validate_metadata(output,cfg,code,body,fixed)
            if strategy.enabled(cfg):
                with strategy.locked(output):
                    revisions=strategy.read(output/'strategy_plan_revisions.json',[])
                    revisions.append({'code':code,'at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),'before':cfg.get('trade_plans',{}).get(code),'after':fixed})
                    strategy.write(output/'strategy_plan_revisions.json',revisions)
            cfg.setdefault('trade_plans',{})[code]=fixed
            save_config(cfg)
        return jsonify(ok=True,message='固定止盈止损参考价已保存；仅是提醒，不会自动买卖。请重新运行真实行情扫描。')

    @app.route('/api/trade-plan/<code>',methods=['DELETE'])
    def reset_trade_plan(code):
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位证券代码')
        with WRITE_LOCK:
            cfg=config()
            if strategy.enabled(cfg) and any(code_str(p['code'])==code and int(p.get('quantity',0))>0 for p in cfg.get('positions',[])):
                raise ValueError('仍有持仓时不能删除固定计划；请管理原退出计划，止损只允许上移')
            cfg.setdefault('trade_plans',{}).pop(code,None)
            save_config(cfg)
        return jsonify(ok=True,message='固定计划已移除；V1缺少固定计划时暂停新增额度，不生成模拟止损。')

    @app.route('/api/account',methods=['PUT'])
    def account():
        body=request.get_json(silent=True) or {}
        cash=clean_number(body.get('cash'),0,1e10)
        with WRITE_LOCK:
            cfg=config();cfg['cash']=cash;save_config(cfg)
        return jsonify(ok=True,message='现金已更新；请确认与券商一致，重新扫描行情')

    @app.route('/api/positions',methods=['POST','PUT'])
    def position():
        body=request.get_json(silent=True) or {}
        code=str(body.get('code','')).strip()
        if not re.fullmatch(r'\d{6}',code):raise ValueError('请输入6位证券代码')
        typ=body.get('type')
        if typ not in ('stock','etf','convertible'):raise ValueError('不支持的持仓类型')
        quantity=clean_number(body.get('quantity'),0,100000000,integer=True)
        cost=clean_number(body.get('cost'),0.001,1e7)
        baseline=clean_number(body.get('baseline_price'),0.001,1e7)
        name=str(body.get('name','')).strip()
        if not name or len(name)>36:raise ValueError('名称不能为空且不得超过36字')
        p={'code':code,'name':name,'type':typ,'quantity':quantity,'cost':cost,'baseline_price':baseline}
        sector=str(body.get('sector','')).strip()
        if len(sector)>40:raise ValueError('行业分类不应超过40字')
        if sector:p['sector']=sector
        if 'theme' in body:
            theme=str(body['theme'] or '').strip()
            if len(theme)>40:raise ValueError('主题归组不应超过40字')
            p['theme']=theme
        with WRITE_LOCK:
            cfg=config();old=cfg.setdefault('positions',[])
            idx=next((i for i,x in enumerate(old) if x['code']==code),None)
            if request.method=='POST' and idx is not None:raise ValueError('该代码已经存在，请使用修改功能')
            if request.method=='PUT' and idx is None:raise ValueError('该代码不存在，请先添加')
            if idx is None:old.append(p)
            else:old[idx]={**old[idx],**p}
            save_config(cfg)
        return jsonify(ok=True,message='仅更新本地持仓台账，不代表在券商成交；请同步现金并重新扫描')

    @app.route('/api/positions/<code>',methods=['DELETE'])
    def delete_position(code):
        if not re.fullmatch(r'\d{6}',code):raise ValueError('错误代码')
        with WRITE_LOCK:
            cfg=config();old=cfg.get('positions',[])
            cfg['positions']=[x for x in old if x['code']!=code]
            if len(cfg['positions'])==len(old):raise ValueError('未找到持仓')
            save_config(cfg)
        return jsonify(ok=True,message='已从本地台账移除。请更新现金，否则账户净值会错误。')

    def scan_job_state():
        with JOB_LOCK:
            return dict(JOB)

    def run_scan(mode,top):
        try:
            args=[sys.executable,str(folder/'phase2.py'),'--mode',mode,'--top',str(top)]
            if mode=='live':
                args.append('--full-v1')
            result=subprocess.run(args,cwd=str(folder),capture_output=True,text=True,timeout=1800)
            code=result.returncode
            msg=((result.stderr if code else result.stdout) or '').strip()[-1200:]
        except Exception as e:
            code=-1
            msg='扫描超时，请重试' if isinstance(e,subprocess.TimeoutExpired) else '无法启动扫描：'+str(e)
        if code not in (0,2,75):
            from phase2 import record_scan_failure
            try:
                record_scan_failure(output,mode,msg or '扫描失败')
            except OSError:
                app.logger.exception('无法保存扫描失败状态')
        with JOB_LOCK:
            JOB.update(running=False,finished=datetime.now(strategy.CST).isoformat(timespec='seconds'),
                       returncode=code,message=msg or ('扫描失败' if code else '扫描完成'))

    @app.route('/api/scan',methods=['POST'])
    def start_scan():
        body=request.get_json(silent=True) or {}
        mode=body.get('mode')
        if mode not in ALLOWED_MODES:raise ValueError('模式只允许live或demo')
        top=clean_number(body.get('top',30),1,150,integer=True)
        with JOB_LOCK:
            if JOB['running']:return jsonify(error='已有一个扫描正在运行'),409
            JOB.update(running=True,started=datetime.now(strategy.CST).isoformat(timespec='seconds'),
                       finished=None,returncode=None,message='扫描进行中…')
            queued=dict(JOB)
        threading.Thread(target=run_scan,args=(mode,top),daemon=True).start()
        return jsonify(ok=True,message='扫描任务已启动，网页会持续刷新状态',job=queued)

    @app.route('/api/job')
    def job_state():return jsonify(scan_job_state())

    @app.route('/api/analyze/<code>')
    def analyze(code):
        code=str(code).strip()
        if not re.fullmatch(r'\d{6}',code):raise ValueError('证券代码必须为6位数字')
        mode=request.args.get('mode','live')
        if mode not in ALLOWED_MODES:raise ValueError('无效分析模式')
        cfg=config()
        holding=next((x for x in cfg.get('positions',[]) if code_str(x['code'])==code and int(x.get('quantity',0))>0),None)
        watch=next((x for x in cfg.get('watchlist',[]) if code_str(x['code'])==code),None)
        if not MARKET_CODE.fullmatch(code) and not holding and not (watch and ETF_CODE.fullmatch(code)):
            raise ValueError('ETF及可转债仅支持已经录入持仓的代码')
        asset_type=holding['type'] if holding else (watch or {}).get('type','stock')
        name=next((x['name'] for x in cfg.get('watchlist',[]) if x['code']==code),holding['name'] if holding else code)
        now_cn=datetime.now(ZoneInfo('Asia/Shanghai'))
        window_start, cutoff=chan_window(now_cn)
        if mode=='demo':
            import numpy as np
            import pandas as pd
            rng=np.random.default_rng(int(code))
            days=pd.bdate_range(start=window_start,end=cutoff)
            closes=12+pd.Series(rng.normal(0.03,0.2,len(days))).cumsum()
            raw_history=pd.DataFrame({'date':days,'open':closes,'close':closes,
                                      'high':closes+0.25,'low':closes-0.25,'volume':rng.integers(50000,180000,len(days))})
        else:
            try:raw_history=history_by_asset(code,asset_type,window_start.strftime('%Y%m%d'))
            except Exception as e:return jsonify(error=f'真实日线获取失败，不能使用演示价格代替：{type(e).__name__} {e}'),502
        hist=limit_daily_window(raw_history,window_start,cutoff)
        analysis_window={'label':CHAN_WINDOW_LABEL,'start':window_start.isoformat(),'end':cutoff.isoformat(),
                         'data_start':str(hist.iloc[0]['date'])[:10] if len(hist) else None,
                         'data_end':str(hist.iloc[-1]['date'])[:10] if len(hist) else None}
        chan=analyze_chan_history(hist)
        technical=analyze_technical(hist)
        integrated=combine_chan_technical(chan,technical)
        try:score=score_stock(code,name,hist)
        except Exception:
            # newly listed convertible bonds must still yield a truthful
            # insufficient-data result, not be replaced with imaginary prices.
            last=hist.iloc[-1] if len(hist) else None
            score={'日期':str(last.date.date()) if last is not None else '未知',
                   '收盘':round(float(last.close),3) if last is not None else None,
                   '涨跌幅%':None,'观察评分':'不可评分', 'MA5':None,'MA20':None,
                   '量比5日':None,'20日突破':'不可判定','说明':'日线数量不足，不评分'}
        history=[{'date':str(r.date.date()),'close':round(float(r.close),3)} for r in hist.itertuples()]
        levels=(make_levels(cfg,code,price=float(hist.iloc[-1]['close']),position=holding,
                           asset_type=asset_type,price_label='最新完整历史日线收盘价') if len(hist) else None)
        snapshot={};quote={};now_cn=datetime.now(ZoneInfo('Asia/Shanghai'))
        if mode=='live':
            snapshot=intraday_state().get_json()
            if snapshot.get('config_hash')==json_hash(cfg):
                quote=next((q for q in snapshot.get('quotes',[]) if q['code']==code),{})
            source=parse_provider_time(quote.get('source_timestamp'))
            if not source or not 0<=(now_cn.astimezone(timezone.utc)-source).total_seconds()<=90:
                # One selected security, never request an all-market stock frame.
                try:
                    selected,errors=snapshot_selected_akshare({'positions':[{'code':code,'type':asset_type,'quantity':1}]},include_watch=False,deadline_seconds=4)
                    q=selected.get((asset_type,code))
                    quote={'price':q[0],'source_timestamp':q[3] if len(q)>3 else None} if q else {}
                    if q and len(q)>4 and isinstance(q[4],dict):quote.update(q[4])
                    if q and name==code and q[1]:name=q[1]
                except Exception:quote={}
        if strategy.enabled(cfg):snapshot['strategy_account']=strategy.get_account(output,cfg)
        swing=analyze_swing(hist,technical,chan,cfg,code,position=holding,quote=quote,
                            snapshot=snapshot,now=now_cn,mode=mode,
                            benchmark_hist=strategy.history_frame(strategy.evidence(output,'benchmark')),
                            trading_dates=strategy.calendar_dates(output))
        from stock_diagnosis import build_ohlcv_series, build_stock_diagnosis, fetch_stock_fundamentals
        ohlcv_daily, ohlcv_weekly = build_ohlcv_series(hist)
        try:
            fundamentals = fetch_stock_fundamentals(code, output, asset_type=asset_type, mode=mode)
        except Exception:
            fundamentals = {'available': False, 'reason': '基本面暂不可用'}
        diagnosis = build_stock_diagnosis(ohlcv_daily, ohlcv_weekly, technical, chan, fundamentals)
        return jsonify({'name':name,'code':code,'asset_type':asset_type,'mode':mode,
                        'analysis_window':analysis_window,
                        'score':score,'history':history,'ohlcv_daily':ohlcv_daily,'ohlcv_weekly':ohlcv_weekly,
                        'diagnosis':diagnosis,'levels':levels,'chan':chan,
                        'technical':technical,'integrated':integrated,'swing':swing,'signal_review':inspect_signal(chan,technical,integrated),
                        'disclaimer':('演示合成数据，禁止交易' if mode=='demo' else
                                      ('真实历史日线；股票前复权、ETF/转债未复权；严格一二三类点仍需次级别确认；行情可能滞后。'))})

    @app.route('/report')
    def report():
        meta=strategy.read(output/'run_meta.json')
        if meta.get('scan_ok') is False:return '本次扫描未完成，请在筛选页面查看失败原因。',503
        path=output/'report_v2.html'
        if not path.is_file():return '尚未生成报告；请先运行扫描。',404
        return send_file(path, mimetype='text/html')

    return app


def main():
    arg=argparse.ArgumentParser(description='A股本地网页版研究面板（不下单）')
    arg.add_argument('--open',action='store_true',help='自动打开浏览器')
    args=arg.parse_args()
    if args.open:
        threading.Timer(1.2,lambda:webbrowser.open('http://127.0.0.1:8765')).start()
    print('A股量化网页： http://127.0.0.1:8765 （仅在本机访问；关闭终端会停止网页服务）')
    from market_context import start_vix_monitor_worker
    from paper_short_term import start_short_term_worker
    activity = MarketActivity(ROOT / 'output')
    app = create_app(market_activity_service=activity)
    stop_activity = start_market_activity_worker(activity, ROOT / 'config.json')
    stop_vix = start_vix_monitor_worker(ROOT / 'output', ROOT / 'config.json')
    stop_short_term = start_short_term_worker(ROOT / 'output', ROOT / 'config.json')
    try:
        app.run(host='127.0.0.1',port=8765,debug=False,use_reloader=False,threaded=True)
    finally:
        stop_short_term.set()
        stop_vix.set()
        stop_activity.set()

if __name__=='__main__': main()
