"""Browser preview and confirmation for the independent simulated ledger."""
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import fcntl
import json
from pathlib import Path
import re

from itsdangerous import BadData, URLSafeTimedSerializer

import paper_contest as engine

PREVIEW_SECONDS = 30
REVIEW_SECONDS = 120


class PaperTradeConflict(ValueError):
    pass


def trade_input(body):
    if not isinstance(body, dict):
        raise ValueError('请填写模拟交易资料')
    code, side, quantity, reason = (body.get(key) for key in ('code', 'side', 'quantity', 'reason'))
    if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code) or side not in ('buy', 'sell'):
        raise ValueError('请选择买卖方向并填写六位证券代码')
    if type(quantity) is not int or not 0 < quantity <= 100_000_000:
        raise ValueError('请输入大于零的整数数量')
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300:
        raise ValueError('请填写模拟操作原因，最多 300 字')
    return {'code': code, 'side': side, 'quantity': quantity, 'reason': reason.strip()}


def _read(store):
    try:
        state = json.loads((store / 'state.json').read_text(encoding='utf-8'))
        if not isinstance(state, dict):
            raise ValueError('模拟账本格式无效')
        engine.validate_state(state)
        engine.refresh_continuation_calendar(state, store, engine.clock_now())
        engine.validate_state(state)
        return state
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        raise PaperTradeConflict('模拟账本校验未通过') from error


@contextmanager
def _locked(store):
    with (store / 'paper.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PaperTradeConflict('模拟账本正在刷新，请几秒后重试') from error
        yield


def _revision(state):
    # Quote observations replace state.json every 30 seconds. They don't change
    # the holdings, cash or trade sequence reviewed by the user.
    fields = {key: state[key] for key in ('fixed_rules_hash', 'cash', 'positions', 'plans', 'trades')}
    fields['continuation_hash'] = state.get('continuation_hash')
    encoded = json.dumps(fields, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return sha256(encoded).hexdigest()


def _control_revision(state):
    return [_revision(state), state['paused'], len(state['events'])]


class PaperOperations:
    def __init__(self, store, secret):
        self.store = Path(store)
        self.signer = URLSafeTimedSerializer(secret, salt='paper-contest-trade-preview')
        self.control_signer = URLSafeTimedSerializer(secret, salt='paper-contest-risk-review')

    def preview_control(self, kind, body):
        if not isinstance(body, dict):
            raise ValueError('请填写模拟风控复核资料')
        state = _read(self.store)
        now = engine.clock_now()
        if kind == 'exit-plan':
            from paper_exit_plans import propose_exit_plan
            code = body.get('code')
            if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
                raise ValueError('请选择一只模拟持仓证券')
            classification = body.get('classification')
            if classification is not None and (not isinstance(classification, dict) or any(
                    not isinstance(classification.get(key), str) or not 0 < len(classification[key]) <= limit
                    for key, limit in (('sector', 40), ('source', 500)))):
                raise ValueError('请填写行业或ETF类别及核验来源')
            review = propose_exit_plan(state, code, now, self.store.parent)
            payload = {'code': code, 'review': review, 'classification': classification}
            eligible = review['adoptable'] or (review.get('status') == 'preserved'
                and review.get('classification_allowed') and classification is not None)
            if eligible:
                # Validate the identical change against a copy before signing it.
                from paper_exit_plans import adopt_exit_plan
                working = deepcopy(state)
                adopt_exit_plan(working, code, review, now, classification=classification)
                if len(working['events']) == len(state['events']):
                    eligible = False
                    review = {**review, 'reason': '当前退出计划和行业分类已保存'}
        else:
            from paper_resume import resume_review
            reason = body.get('reason')
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300:
                raise ValueError('请填写恢复开仓依据，最多 300 字')
            review = resume_review(state, now)
            payload = {'reason': reason.strip()}
            eligible = review['eligible']
        token = None
        if eligible:
            token = self.control_signer.dumps(
                {'kind': kind, 'revision': _control_revision(state), 'payload': payload})
        return {'ok': True, 'review': review, 'token': token, 'expires_in': REVIEW_SECONDS if token else None}

    def confirm_control(self, kind, body):
        token = body.get('token') if isinstance(body, dict) else None
        if not isinstance(token, str) or len(token) > 16384:
            raise ValueError('请先预览本次模拟风控调整')
        try:
            reviewed = self.control_signer.loads(token, max_age=REVIEW_SECONDS)
        except BadData as error:
            raise PaperTradeConflict('复核已过期或无效，请重新预览') from error
        if reviewed['kind'] != kind:
            raise PaperTradeConflict('本次确认与预览的操作不一致')
        request_id = sha256(token.encode()).hexdigest()
        with _locked(self.store):
            state = _read(self.store)
            saved = next((event for event in reversed(state['events'])
                          if event.get('control_preview_id') == request_id), None)
            if saved:
                return {'ok': True, 'message': saved['message'], 'repeated': True}
            if _control_revision(state) != reviewed['revision']:
                raise PaperTradeConflict('模拟账本已变化，请重新预览')
            now = engine.clock_now()
            payload = reviewed['payload']
            if kind == 'exit-plan':
                from paper_exit_plans import adopt_exit_plan
                prior_events = len(state['events'])
                try:
                    adopt_exit_plan(state, payload['code'], payload['review'], now,
                                    classification=payload['classification'])
                except ValueError as error:
                    raise PaperTradeConflict(str(error)) from error
                if len(state['events']) == prior_events:
                    return {'ok': True, 'message': '当前退出计划和行业分类已保存', 'repeated': True}
                message = '模拟退出计划已核验保存'
            else:
                from paper_resume import resume_review
                review = resume_review(state, now)
                if not review['eligible']:
                    raise PaperTradeConflict('；'.join(review['blockers']))
                state['paused'] = False
                state['events'].append({'kind': 'paper_buying_resumed', 'at': now.isoformat(),
                                        'reason': payload['reason'], 'risk_review': review})
                message = '已恢复模拟开仓资格，仍须逐笔通过买入计划和盘口核验'
            state['events'][-1].update(control_preview_id=request_id, message=message)
            engine.validate_state(state)
            engine._write(self.store / 'state.json', state)
        return {'ok': True, 'message': message, 'repeated': False}

    def preview(self, body):
        trade = trade_input(body)
        state = _read(self.store)
        engine._session(state, engine.clock_now(), trade['side'])
        quotes, _ = engine.fetch_quotes(state)
        estimate = engine.preview_trade(state, quotes=quotes, now=engine.clock_now(), **trade)
        if not estimate['allowed']:
            return {'ok': False, 'error': estimate['error'], 'preview': estimate}
        token = self.signer.dumps({'trade': trade, 'revision': _revision(state),
                                   'price': estimate['price'], 'cash_after': estimate['cash_after']})
        estimate.update(quantity=trade['quantity'], fee_total=estimate['fee']['total'],
                        source_asof=estimate['quote_asof'])
        return {'ok': True, 'preview': estimate, 'token': token, 'expires_in': PREVIEW_SECONDS}

    def _confirmation(self, token):
        try:
            return self.signer.loads(token, max_age=PREVIEW_SECONDS)
        except BadData as error:
            raise PaperTradeConflict('预览已过期或无效，请重新预览') from error

    def confirm(self, body):
        if not isinstance(body, dict) or not isinstance(body.get('token'), str) or len(body['token']) > 4096:
            raise ValueError('请先预览这笔模拟操作')
        trade = trade_input(body.get('trade'))
        token = body['token']
        preview = self._confirmation(token)
        if preview['trade'] != trade:
            raise PaperTradeConflict('操作内容已变化，请重新预览')
        request_id = sha256(token.encode()).hexdigest()
        state = _read(self.store)
        previous = next((row for row in state['trades'] if row.get('preview_id') == request_id), None)
        if previous:
            return previous, True, None
        if _revision(state) != preview['revision']:
            raise PaperTradeConflict('模拟账本已变化，请重新预览')
        engine._session(state, engine.clock_now(), trade['side'])
        quotes, _ = engine.fetch_quotes(state)

        # Network I/O takes place before the lock. Re-check under the same lock
        # used by the quote worker and CLI before saving any fill.
        with _locked(self.store):
            self._confirmation(token)
            current = _read(self.store)
            previous = next((row for row in current['trades'] if row.get('preview_id') == request_id), None)
            if previous:
                return previous, True, None
            if _revision(current) != preview['revision']:
                raise PaperTradeConflict('模拟账本已变化，请重新预览')
            now = engine.clock_now()
            working = deepcopy(current)
            try:
                fill = engine.execute(working, quotes=quotes, now=now, **trade)
            except ValueError as error:
                raise PaperTradeConflict(str(error)) from error
            worse_price = fill['price'] > preview['price'] if trade['side'] == 'buy' else fill['price'] < preview['price']
            if worse_price or working['cash'] < preview['cash_after']:
                raise PaperTradeConflict('最新盘口的成交价或回款劣于预览，请重新预览')

            fill['preview_id'] = request_id
            warning = None
            try:
                engine.observe(working, quotes, now)
            except ValueError as error:
                warning = '虚拟成交已记录，完整持仓估值待刷新'
                working['events'].append({'at': now.isoformat(), 'kind': 'valuation_pending', 'reason': str(error)})
            engine.validate_state(working)
            engine._write(self.store / 'state.json', working)
            try:
                (self.store / 'REPORT.md').write_text(engine.report(working), encoding='utf-8')
            except OSError:
                warning = '虚拟成交已记录，报告待后台刷新'
            return fill, False, warning
