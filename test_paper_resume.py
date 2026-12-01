"""Offline recovery review of fictional paper portfolios."""
from copy import deepcopy
from datetime import datetime, timedelta
import unittest

from paper_contest import CN, observe
from paper_resume import resume_review
from test_paper_contest import account, quote


NOW = datetime(2026, 11, 16, 10, tzinfo=CN)


def holding(code, quantity):
    return {'code': code, 'name': code, 'type': 'stock', 'quantity': quantity,
            'available_quantity': quantity, 'cost': 10., 'screenshot_price': 10.,
            'market_value': 10. * quantity}


def exit_plan(stop=9.99, sector='测试行业'):
    return {'stop_loss': stop, 'entry_price': 10., 'take_profit_1': 10.2,
            'take_profit_2': 10.4, 'sector': sector}


class PaperResumeTests(unittest.TestCase):
    def test_review_never_mutates_and_needs_a_paused_account(self):
        state = account()
        self.assertIn('无需恢复', resume_review(state, NOW)['blockers'][0])
        state['paused'] = True
        self.assertFalse(resume_review(state, NOW)['eligible'])
        observe(state, {}, NOW)
        before = deepcopy(state)
        review = resume_review(state, NOW)
        self.assertTrue(review['eligible'])
        self.assertEqual(review['drawdown'], 0)
        self.assertEqual(review['remaining_risk'], 1000)
        self.assertEqual(state, before)

    def test_stale_marks_and_observation_before_latest_trade_are_blocked(self):
        state = account([holding('600406', 100)])
        state['paused'] = True
        state['plans']['600406'] = exit_plan()
        observe(state, {'600406': quote(NOW)}, NOW)
        self.assertTrue(resume_review(state, NOW)['eligible'])
        self.assertFalse(resume_review(state, NOW + timedelta(seconds=91))['eligible'])
        state['last_position_marks']['600406']['quantity'] = 200
        self.assertIn('数量', resume_review(state, NOW)['blockers'][0])
        state['last_position_marks']['600406']['quantity'] = 100
        later = NOW + timedelta(seconds=1)
        state['trades'].append({'at': later.isoformat()})
        self.assertIn('成交之后', resume_review(state, later)['blockers'][0])

    def test_missing_exit_and_single_position_excess_are_both_reported(self):
        state = account([holding('600406', 1600)])
        state['paused'] = True
        observe(state, {'600406': quote(NOW)}, NOW)
        review = resume_review(state, NOW)
        self.assertFalse(review['eligible'])
        self.assertEqual(review['exposure_pct'], 16.)
        self.assertTrue(any('缺少固定止损' in reason for reason in review['blockers']))
        self.assertTrue(any('缺少行业分类' in reason for reason in review['blockers']))
        self.assertTrue(any('单一证券' in reason for reason in review['blockers']))

    def test_sector_and_aggregate_risk_caps(self):
        codes = ('600406', '600641', '002463')
        state = account([holding(code, 1100) for code in codes])
        state['paused'] = True
        state['plans'] = {code: exit_plan(stop=9.7) for code in codes}
        observe(state, {code: quote(NOW) for code in codes}, NOW)
        review = resume_review(state, NOW)
        self.assertFalse(review['eligible'])
        self.assertEqual(review['remaining_risk'], -50.)
        self.assertTrue(any('同行业' in reason for reason in review['blockers']))
        self.assertTrue(any('预算不足' in reason for reason in review['blockers']))

    def test_drawdown_must_be_strictly_below_pause_line(self):
        state = account([holding('600406', 1000)])
        state['plans']['600406'] = exit_plan(stop=9.4)
        observe(state, {'600406': quote(NOW, 9.5)}, NOW)
        review = resume_review(state, NOW)
        self.assertFalse(review['eligible'])
        self.assertEqual(review['drawdown'], 500.)
        self.assertTrue(any('回撤已达500' in reason for reason in review['blockers']))

    def test_three_losses_wait_for_the_next_verified_close(self):
        state = account()
        state['paused'] = True
        last_day = datetime(2026, 11, 13, 15, 8, tzinfo=CN)
        state['closed_trades'] = [{'net_pnl': -1., 'closed_at': last_day.replace(hour=10+i).isoformat()}
                                  for i in range(3)]
        observe(state, {}, last_day, closing=True)
        self.assertFalse(resume_review(state, last_day)['eligible'])
        observe(state, {}, NOW)
        self.assertFalse(resume_review(state, NOW)['eligible'])
        close = NOW.replace(hour=15, minute=8)
        observe(state, {}, close, closing=True)
        self.assertTrue(resume_review(state, close + timedelta(hours=2))['eligible'])


if __name__ == '__main__':
    unittest.main()
