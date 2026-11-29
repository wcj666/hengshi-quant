from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from maxim_notifications import notification_tick
from opening_reduction_runtime import CST, REQUEST_FILE, RESULT_FILE, _config_hash, _detail_state
from strategy_runtime import read, write
from t_runtime import confirm_available


class OpeningReductionRuntimeTests(unittest.TestCase):
    def test_today_confirmed_counts_and_new_quotes_send_one_actionable_notice(self):
        now = datetime(2026, 11, 26, 9, 31, tzinfo=CST)
        day = now.date().isoformat()
        cfg = dict(max_additional_loss=100, baseline_equity=47300, cash=59.9, positions=[
            dict(code='002384', name='东山精密', type='stock', quantity=100, cost=73, baseline_price=70),
            dict(code='588170', name='科创半导', type='etf', quantity=30100, cost=.73, baseline_price=.631),
            dict(code='159971', name='创业100', type='etf', quantity=27800, cost=.834, baseline_price=.765),
        ])
        notice = Mock(return_value=True)
        maxims = Mock()
        maxims.read.return_value = dict(date=day, phase='开盘', status='clear', matches=[])
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            output = app/'output'
            write(app/'config.json', cfg)
            write(output/'strategy_calendar.json', dict(verified=True, dates=[day]))
            write(output/REQUEST_FILE, dict(date=day, codes=['588170', '159971'], target_pct=60))
            confirm_available(output, cfg, {'code':'588170', 'available_quantity':14200}, now-timedelta(days=1))
            for offset in range(2):
                notification_tick(app, maxims, now+timedelta(seconds=offset), send_reduction=notice)
            notice.assert_called_once()
            self.assertEqual(notice.call_args.args[0]['id'], 1)
            self.assertEqual(read(output/RESULT_FILE)['status'], 'needs_inventory')

            for code in ('588170', '159971'):
                confirm_available(output, cfg, {'code':code, 'available_quantity':14200}, now)
            state = dict(config_hash=_config_hash(cfg), mode='live', calendar_ok=True, market_session=True,
                         fetch_finished_at=now.isoformat(), risk={'valid': True},
                         quote_health={'all_held_usable': True, 'block_trade_signals': False},
                         quotes=[dict(code=code, held=True, price=price, source_timestamp=now.isoformat())
                                 for code, price in (('002384', 69.8), ('588170', .631), ('159971', .765))])
            write(output/'intraday_status.json', state)
            for offset in (3, 15):
                notification_tick(app, maxims, now+timedelta(seconds=offset), send_reduction=notice)
            self.assertEqual([call.args[0]['id'] for call in notice.call_args_list], [1, 2])
            result = read(output/RESULT_FILE)
            self.assertLessEqual(result['after_pct'], 60)
            self.assertTrue(all(leg['quantity'] <= 14200 for leg in result['legs']))
            self.assertEqual(result['legs'][0]['name'], '创业100')

            notification_tick(app, maxims, now+timedelta(minutes=2), send_reduction=notice)
            self.assertEqual(notice.call_count, 2)
            self.assertTrue(_detail_state(output, cfg, now+timedelta(minutes=2))[1]['stale'])
            self.assertEqual(read(output/RESULT_FILE)['legs'], result['legs'])
