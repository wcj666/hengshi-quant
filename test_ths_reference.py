from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import ths_reference as ths
from web_dashboard import CSRF, create_app


class TonghuashunReferenceTests(TestCase):
    def test_snapshot_never_claims_a_provider_quote_time(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            'code': 0, 'data': {'timestamp': 1796264400000, 'item': [
                {'thscode': '000636.SZ', 'last_price': 34.92, 'prev_price': 34.57},
                {'thscode': '600000.SH', 'last_price': 1, 'prev_price': 2},
            ]},
        }
        with patch.object(ths.requests, 'Session') as session:
            get = session.return_value.__enter__.return_value.get
            get.return_value = response
            result = ths._fetch_result('fixture-key', ('000636.SZ',))
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['quotes'], {'000636': {'price': 34.92, 'prev_close': 34.57}})
        self.assertNotIn('source_timestamp', result)
        self.assertEqual(get.call_args.kwargs['params'], {'thscodes': '000636.SZ'})
        self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_reference_failure_and_cleared_key_never_return_old_rows(self):
        cfg = {'positions': [{'type': 'stock', 'quantity': 200, 'code': '000636'}]}
        feed = ths.ReferenceQuotes()
        self.addCleanup(feed._pool.shutdown)
        pending = Future()
        with patch.object(ths, 'load_key', return_value='fixture-key'), patch.object(
            feed._pool, 'submit', return_value=pending
        ):
            self.assertEqual(feed.read(cfg, active=True)['status'], 'unavailable')
            pending.set_exception(RuntimeError('an unexpected provider error'))
            failed = feed.read(cfg, active=True)
            self.assertEqual(failed['status'], 'unavailable')
            self.assertNotIn('unexpected provider', failed['error'])
        with patch.object(ths, 'load_key', return_value=None):
            self.assertEqual(feed.read(cfg, active=True)['status'], 'not_configured')
            self.assertEqual(feed.read(cfg, active=True)['quotes'], {})

    def test_local_setup_requires_csrf_and_saves_key_outside_dashboard(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            client = create_app(base).test_client()
            key_file = base / 'credentials' / 'tonghuashun.key'
            key = 'local-fixture-api-key'
            url = '/api/quote-source/tonghuashun'
            headers = {'Host': 'localhost', 'X-CSRF-Token': CSRF}
            with patch.object(ths, 'KEY_FILE', key_file), patch.object(ths, 'fetch_quotes') as fetch:
                self.assertEqual(client.put(url, json={'api_key': key}).status_code, 403)
                self.assertFalse(key_file.exists())
                fetch.side_effect = ths.ReferenceError('同花顺账号尚未开通行情接口权限。')
                reply = client.put(url, headers=headers, json={'api_key': key})
                self.assertEqual(reply.status_code, 400)
                self.assertFalse(key_file.exists())
                fetch.side_effect = None
                reply = client.put(url, headers=headers, json={'api_key': key})
                self.assertEqual(reply.status_code, 200)
                self.assertNotIn(key.encode(), reply.data)
                self.assertEqual(ths.load_key(), key)
                self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(key.encode(), client.get('/quote-source').data)
                self.assertEqual(client.delete(url, headers=headers).status_code, 200)
                self.assertIsNone(ths.load_key())
