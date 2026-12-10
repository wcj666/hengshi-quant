from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from maxim_notifications import notification_phase, notification_tick, notify_matches, send_desktop


TODAY = '2026-11-24'
TOMORROW = '2026-11-25'
SHANGHAI = ZoneInfo('Asia/Shanghai')


def match(subject='stock:000001', rule=17, *, moment='盘中', **changes):
    return dict(subject=subject, id=rule, scope='测试标的', label='测试命中',
                evidence='已核验的行情', moment=moment) | changes


def report(*matches, day=TODAY, phase='盘中'):
    return dict(date=day, phase=phase, status='triggered', matches=list(matches))


def clock(hour, minute, *, day=24):
    return datetime(2026, 11, day, hour, minute, tzinfo=SHANGHAI)


class MaximNotificationTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.ledger = self.folder / 'notices.sqlite3'

    def test_desktop_banner_places_the_same_action_before_the_evidence(self):
        action = '先核对券商可卖量，再复核减仓计划。'
        hit = match(action=action)
        with patch('maxim_notifications.submit_desktop_notification', return_value=True) as submit:
            self.assertTrue(send_desktop(hit, sound=True))
        submit.assert_called_once_with(f'衡势 · 大A祖训 · {hit["label"]}',
                                      f'{hit["scope"]} · {hit["moment"]}',
                                      f'怎么办：{action}\n{hit["evidence"]}', sound=True)

    def test_desktop_trade_notice_forwards_complete_explanation(self):
        from intraday_monitor import native_notice

        event = {'name': '测试标的', 'kind': '价格观察', 'price': 10, 'level': 11,
                 'reason': '触发原因一\n下一步，核对券商报价。', 'sound': True}
        with (patch('intraday_monitor.platform.system', return_value='Darwin'),
              patch('intraday_monitor.submit_desktop_notification', return_value=True) as submit,
              patch('intraday_monitor.voice_notice') as voice):
            self.assertTrue(native_notice(event))
        voice.assert_called_once_with(event)
        self.assertEqual(submit.call_args.args[1], '测试标的 · 价格观察')
        self.assertIn(event['reason'], submit.call_args.args[2])
        self.assertTrue(submit.call_args.kwargs['sound'])

    def test_one_notice_per_subject_rule_and_trading_day(self):
        send = Mock(return_value=True)
        hit = match()
        repeated = match(moment='收盘', scope='改名后的标的', label='另一个状态', evidence='最新行情')
        index = match(subject='index:000001')
        other_rule = match(rule=29)
        wanted = report(hit, repeated, index, other_rule)

        self.assertEqual(notify_matches(self.ledger, wanted, sound=True, send=send), 3)
        self.assertEqual([call.args[0] for call in send.call_args_list], [hit, index, other_rule])
        self.assertTrue(all(call.kwargs['sound'] for call in send.call_args_list))

        after_restart = Mock(return_value=True)
        self.assertEqual(notify_matches(self.ledger, report(repeated), send=after_restart), 0)
        after_restart.assert_not_called()
        self.assertEqual(notify_matches(self.ledger, report(repeated, day=TOMORROW), send=after_restart), 1)

    def test_retry_definite_failure_but_keep_claim_when_delivery_is_uncertain(self):
        hit = report(match())
        send = Mock(side_effect=[False, True])
        self.assertEqual(notify_matches(self.ledger, hit, send=send), 0)
        self.assertEqual(notify_matches(self.ledger, hit, send=send), 1)
        self.assertEqual(notify_matches(self.ledger, hit, send=send), 0)
        self.assertEqual(send.call_count, 2)

        other_hit = report(match(rule=28))
        uncertain = Mock(return_value=None)
        self.assertEqual(notify_matches(self.ledger, other_hit, send=uncertain), 0)
        self.assertEqual(notify_matches(self.ledger, other_hit, send=uncertain), 0)
        uncertain.assert_called_once()

    def test_verified_calendar_and_shanghai_session_windows(self):
        dates = [TODAY, '2026-11-28']
        at_utc = clock(9, 31).astimezone(timezone.utc)
        self.assertEqual(notification_phase(at_utc, dates), 'intraday')
        self.assertEqual(notification_phase(clock(13, 10), dates), 'intraday')
        self.assertEqual(notification_phase(clock(15, 5), dates), 'closing')
        self.assertEqual(notification_phase(clock(15, 55), dates), 'closing')
        for moment in (clock(9, 29), clock(12, 0), clock(15, 2),
                       clock(16, 0), clock(9, 45, day=25), clock(9, 45, day=28)):
            with self.subTest(moment=moment):
                self.assertIsNone(notification_phase(moment, dates))
        self.assertIsNone(notification_phase(clock(9, 31), []))

    def test_closing_tick_uses_underlying_maxims_and_skips_earlier_session_matches(self):
        output = self.folder / 'output'
        output.mkdir()
        (self.folder / 'config.json').write_text(json.dumps(dict(
            max_additional_loss=100, baseline_equity=1000, cash=1000, positions=[],
            execution_preferences={'native_sound': True},
        )), encoding='utf-8')
        (output / 'strategy_calendar.json').write_text(json.dumps(dict(
            verified=True, dates=[TODAY, TOMORROW],
        )), encoding='utf-8')
        closing = match(moment='收盘')
        held = match(rule=29, moment='持仓')
        tail = match(rule=6)
        maxims = Mock()
        maxims.read.return_value = report(match(), match(rule=0, moment='开盘'), closing, held, tail, phase='收盘')
        send = Mock(return_value=True)

        notification_tick(self.folder, maxims, clock(15, 2), send=send)
        maxims.read.assert_not_called()
        send.assert_not_called()
        notification_tick(self.folder, maxims, clock(15, 6), send=send)
        maxims.read.assert_called_once()
        self.assertEqual([call.args[0] for call in send.call_args_list], [closing, held, tail])
        notification_tick(self.folder, maxims, clock(15, 7), send=send)
        self.assertEqual(send.call_count, 3)


if __name__ == '__main__':
    main()
