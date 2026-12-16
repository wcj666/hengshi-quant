"""Exercise the real producer paths with a temporary queue and no deliveries."""
from datetime import datetime, timedelta
import json
import multiprocessing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import intraday_monitor
import market_context
import maxim_notifications
import wechat_queue


def _run_concurrent_producer(output, cfg, live, now, barrier, auction_first):
    def desktop(title, subtitle, body, *, sound):
        with (output / 'desktop-submissions').open('a', encoding='utf-8') as submitted:
            submitted.write(title + '\n')
        return True

    barrier.wait(timeout=10)
    if auction_first:
        wechat_queue.dispatch_timed_reminders(output, cfg, live, {}, now=now, send_desktop=desktop)
    market_context.dispatch_vix_alert(
        output, {'usable': True, 'price': 31, 'source_time': now.isoformat()},
        now=now, send_desktop=desktop,
    )
    if not auction_first:
        wechat_queue.dispatch_timed_reminders(output, cfg, live, {}, now=now, send_desktop=desktop)


class WeChatProducerTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.output = Path(self.folder.name)
        self.queue = self.output / wechat_queue.QUEUE_DIRNAME
        self.queue.mkdir()
        self.now = datetime(2026, 12, 2, 9, 26, tzinfo=wechat_queue.CN)
        self.cfg = {
            'positions': [{'code': '600406', 'name': '国电南瑞', 'type': 'stock', 'quantity': 200}],
            'trade_plans': {'600406': {'stop_loss': 19.5}},
        }
        self.live = {'mode': 'live', 'calendar_ok': True}

    def auction_context(self, timestamp, *, generated=None, mode='live'):
        context = {
            'mode': mode,
            'generated_at': (generated or self.now).isoformat(),
            'auction': {'rows': [{'code': '600406', 'price': 19.2,
                                  'usable': True, 'source_time': timestamp.isoformat()}]},
        }
        (self.output / 'market_context.json').write_text(json.dumps(context), encoding='utf-8')

    def queued_events(self):
        return [json.loads(path.read_text(encoding='utf-8')) for path in self.queue.glob('*.json')]

    def test_queue_write_failure_keeps_dedup_available_for_retry(self):
        args = (self.output, 'trade-test', '测试标题', '测试副标题', '测试内容')
        with patch.object(maxim_notifications.os, 'replace', side_effect=OSError('simulated write failure')):
            with self.assertLogs('maxim_notifications', level='WARNING'):
                self.assertFalse(wechat_queue.enqueue_wechat_notice(*args, dedup_key='one', now=self.now))
        self.assertEqual(self.queued_events(), [])
        self.assertEqual(list(self.output.glob('.wechat-notice-*')), [])
        for name in (wechat_queue.SENT_LOG_FILE, wechat_queue.HISTORY_LOG_FILE):
            self.assertFalse((self.output / name).exists())

        self.assertTrue(wechat_queue.enqueue_wechat_notice(*args, dedup_key='one', now=self.now))
        self.assertFalse(wechat_queue.enqueue_wechat_notice(*args, dedup_key='one', now=self.now))
        event, = self.queued_events()
        history, = json.loads((self.output / wechat_queue.HISTORY_LOG_FILE).read_text(encoding='utf-8'))
        self.assertEqual(event['submitted_at'], self.now.isoformat())
        self.assertEqual(event['event_id'], history['event_id'])

    def test_preopen_uses_only_verified_same_day_quotes(self):
        for source, mode, generated in (
            (self.now - timedelta(days=1), 'live', self.now),
            (self.now - timedelta(minutes=6), 'live', self.now),
            (self.now + timedelta(seconds=10), 'live', self.now),
            (self.now, 'demo', self.now),
            (self.now, 'live', self.now - timedelta(days=1)),
        ):
            with self.subTest(source=source, mode=mode, generated=generated):
                self.auction_context(source, generated=generated, mode=mode)
                self.assertEqual(wechat_queue.dispatch_timed_reminders(
                    self.output, self.cfg, self.live, {}, now=self.now), 0)
        self.auction_context(self.now)
        self.assertEqual(wechat_queue.dispatch_timed_reminders(
            self.output, self.cfg, {**self.live, 'calendar_ok': False}, {}, now=self.now), 0)
        self.assertEqual(self.queued_events(), [])

    def test_preopen_regular_cycle_dispatches_before_early_return(self):
        self.auction_context(self.now - timedelta(seconds=30))
        with (patch.object(intraday_monitor, 'STATUS_FILE', self.output / 'status.json'),
              patch.object(intraday_monitor, 'SIGNAL_HISTORY', self.output / 'signal_history.jsonl'),
              patch.object(intraday_monitor, 'now_cn', return_value=self.now),
              patch.object(intraday_monitor, 'load_config', return_value=self.cfg),
              patch.object(intraday_monitor, 'verified_trading_date', return_value=(True, 'fixture')),
              patch.object(intraday_monitor, 'refresh_context_async'),
              patch.object(intraday_monitor, 'snapshot_selected_akshare') as fetch,
              patch.object(maxim_notifications, 'submit_desktop_notification', return_value=True) as desktop):
            result = intraday_monitor.single_cycle(mode='live', notify=True)
            intraday_monitor.single_cycle(mode='live', notify=True)
        fetch.assert_not_called()
        desktop.assert_called_once()
        self.assertEqual(result['market_phase'], 'confirmation')
        self.assertFalse(result['market_session'])
        event, = self.queued_events()
        self.assertEqual(event['category'], 'trade-preopen')
        self.assertEqual(datetime.fromisoformat(event['expires_at']), self.now.replace(minute=30))

    def test_desktop_success_does_not_mark_an_absent_wechat_event(self):
        self.auction_context(self.now)
        desktop = Mock(return_value=True)
        with patch.object(wechat_queue, 'queue_desktop_notification', return_value=False):
            self.assertEqual(wechat_queue.dispatch_timed_reminders(
                self.output, self.cfg, self.live, {}, now=self.now, send_desktop=desktop), 1)
        self.assertEqual(self.queued_events(), [])
        self.assertFalse((self.output / wechat_queue.HISTORY_LOG_FILE).exists())

        self.assertEqual(wechat_queue.dispatch_timed_reminders(
            self.output, self.cfg, self.live, {}, now=self.now, send_desktop=desktop), 1)
        desktop.assert_called_once()
        self.assertEqual(len(self.queued_events()), 1)

    def test_concurrent_vix_and_auction_preserve_both_receipts_across_processes(self):
        self.auction_context(self.now)
        log = self.output / wechat_queue.SENT_LOG_FILE
        day = self.now.date().isoformat()
        log.write_text(json.dumps({'date': day, 'keys': ['legacy']}), encoding='utf-8')
        ctx = multiprocessing.get_context('spawn')
        barrier = ctx.Barrier(4)
        workers = [ctx.Process(target=_run_concurrent_producer, args=(
            self.output, self.cfg, self.live, self.now, barrier, i % 2 == 0,
        )) for i in range(4)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=15)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)

        events = self.queued_events()
        self.assertCountEqual([event['category'] for event in events], ['trade-preopen', 'trade-alert'])
        history = json.loads((self.output / wechat_queue.HISTORY_LOG_FILE).read_text(encoding='utf-8'))
        self.assertCountEqual([r['event_id'] for r in history], [event['event_id'] for event in events])
        self.assertEqual(len((self.output / 'desktop-submissions').read_text(encoding='utf-8').splitlines()), 2)
        keys = json.loads(log.read_text(encoding='utf-8'))['days'][day]
        self.assertIn('legacy', keys)
        wechat = {key for key in keys if key != 'legacy' and not key.startswith('desktop:')}
        self.assertEqual(len(wechat), 2)
        self.assertCountEqual(keys, ['legacy', *wechat, *(f'desktop:{key}' for key in wechat)])
        self.assertEqual(wechat_queue.dispatch_timed_reminders(
            self.output, self.cfg, self.live, {}, now=self.now, send_desktop=Mock(side_effect=AssertionError)), 0)

    def test_trade_event_identity_and_source_expiry(self):
        expiry = self.now + timedelta(seconds=40)
        signal = {'id': 'fixture-signal', 'code': '600406', 'trigger': 'stop',
                  'at': self.now.isoformat(), 'expires_at': expiry.isoformat()}
        self.assertTrue(wechat_queue.dispatch_trade_alert(self.output, signal, now=self.now))
        self.assertTrue(wechat_queue.dispatch_trade_alert(self.output, signal, now=self.now + timedelta(seconds=2)))
        self.assertFalse(wechat_queue.dispatch_trade_alert(self.output, signal, now=expiry))
        first, second = self.queued_events()
        self.assertEqual(first['event_id'], second['event_id'])
        self.assertTrue(first['event_id'].startswith('trade-stop:'))
        self.assertEqual(datetime.fromisoformat(first['expires_at']), expiry)

    def test_persisted_trade_round_is_idempotent_and_uses_quote_deadline(self):
        start = self.now.replace(minute=43)
        signal = {'id': 'fixture-stop', 'code': '600406', 'trigger': 'stop',
                  'quote_at': start.isoformat(), 'delivery_round': 1}
        self.assertTrue(wechat_queue.dispatch_trade_alert(self.output, signal, now=start))
        later = start + timedelta(seconds=30)
        self.assertTrue(wechat_queue.dispatch_trade_alert(self.output, {**signal, 'at': later.isoformat()}, now=later))
        first, = self.queued_events()
        self.assertEqual(datetime.fromisoformat(first['expires_at']), start + timedelta(seconds=90))
        self.assertTrue(wechat_queue.dispatch_trade_alert(
            self.output, {**signal, 'delivery_round': 2}, now=later))
        self.assertEqual(len({event['event_id'] for event in self.queued_events()}), 2)

    def test_opening_reduction_desktop_fallback_keeps_urgent_channel_category(self):
        match = {'subject': 'opening-reduction:fixture', 'scope': '测试', 'moment': '盘中',
                 'label': '待核对', 'id': 1, 'url': 'http://127.0.0.1:8765/opening-reduction',
                 'action': '核验', 'evidence': '测试来源'}
        with (patch('opening_reduction_desktop.send_reduction_notice', return_value=False),
              patch.object(maxim_notifications, 'submit_desktop_notification', return_value=True)):
            self.assertTrue(maxim_notifications._send_opening_reduction(match, queue_output=self.output))
        event, = self.queued_events()
        self.assertEqual(event['category'], 'opening-reduction')
        self.assertTrue(event['event_id'].startswith('opening-reduction:'))


if __name__ == '__main__':
    unittest.main()
