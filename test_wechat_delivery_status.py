from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from wechat_delivery_status import CN, channel_health, delivery_status
import wechat_queue


class WechatDeliveryStatusTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "logs").mkdir()
        (self.root / "state").mkdir()
        self.now = datetime(2026, 12, 2, 15, 40, tzinfo=CN)

    def put(self, file, value):
        (self.root / "state" / file).write_text(json.dumps(value), encoding="utf-8")

    def test_today_merges_legacy_normal_and_close_records_without_duplication(self):
        (self.root / "logs" / "hengshi-event-bridge.out.log").write_text(
            "2026-12-01T11:03:00+08:00 market-maxims accepted\n"
            "2026-12-02T11:03:00+08:00 market-maxims accepted\n"
            "2026-12-02T12:01:00+08:00 market-maxims accepted\n", encoding="utf-8"
        )
        self.put("hengshi-event-bridge.json", {
            "delivery_history_started_at": "2026-12-02T12:00:00+08:00",
            "delivery_history": [
                {"event_id": "maxims:abc", "category": "market-maxims", "status": "accepted",
                 "updated_at": "2026-12-02T12:01:00+08:00", "attempts": 1, "message": "PRIVATE_BODY"},
                {"event_id": "trade:bad", "category": "trade-stop", "status": "rejected",
                 "queued_at": "2026-12-02T13:05:00+08:00", "updated_at": "2026-12-02T13:05:02+08:00",
                 "expires_at": "2026-12-02T13:07:00+08:00"},
            ]
        })
        self.put("hengshi-close-summary.json", {
            "day": "2026-12-02", "event_id": "close-summary:2026-12-02", "status": "pending_data",
            "updated_at": "2026-12-02T15:30:00+08:00", "attempt": 0, "recipient": "PRIVATE_TO",
        })
        result = delivery_status(self.root, self.now)
        self.assertEqual(result["counts"], {"accepted": 2, "expired": 1, "pending_data": 1})
        self.assertEqual(result["recent"][0]["category"], "close-summary")
        self.assertNotIn("PRIVATE", str(result))

    def test_missing_and_malformed_logs_are_safe(self):
        self.put("hengshi-event-bridge.json", {"delivery_history": ["junk", {"status": "accepted"}]})
        self.assertEqual(delivery_status(self.root, self.now)["recent"], [])

    def test_channel_health_detects_ret_minus_2_and_recovers_on_accepted(self):
        failing = {
            "recent": [
                {"category": "trade-stop", "status": "expired", "error": "expired_before_retry", "updated_at": "2026-12-04T11:13:31+08:00"},
                {"category": "market-maxims", "status": "rejected", "error": "wechat_prepare_failed", "updated_at": "2026-12-04T11:03:00+08:00"},
                {"category": "trade-test", "status": "accepted", "error": None, "updated_at": "2026-12-04T09:25:00+08:00"},
            ]
        }
        h = channel_health(failing)
        self.assertFalse(h["healthy"])
        self.assertTrue(h["needs_keepalive"])
        self.assertEqual(h["state"], "expired_session")
        self.assertEqual(h["consecutive_failures"], 2)
        self.assertEqual(h["failed_urgent_count"], 1)

        recovered = {
            "recent": [
                {"category": "trade-test", "status": "accepted", "error": None, "updated_at": "2026-12-04T11:40:02+08:00"},
                *failing["recent"],
            ]
        }
        h2 = channel_health(recovered)
        self.assertTrue(h2["healthy"])
        self.assertFalse(h2["needs_keepalive"])
        self.assertEqual(h2["consecutive_failures"], 0)

    def test_keepalive_and_health_desktop_alerts_dedup_and_cooldown(self):
        calls = []
        def fake_desktop(title, subtitle, body, sound=False):
            calls.append((title, subtitle, sound))
            return True

        cfg = {"wechat_preferences": wechat_queue.RECOMMENDED_WECHAT_PREFS}
        out = self.root / "out"
        out.mkdir()
        # 1) 09:21 AM keepalive fires once
        am = datetime(2026, 12, 4, 9, 21, tzinfo=CN)
        self.assertEqual(wechat_queue.check_wechat_channel_health(
            out, cfg, now=am, delivery={"recent": []}, send_desktop=fake_desktop), 1)
        self.assertEqual(wechat_queue.check_wechat_channel_health(
            out, cfg, now=am, delivery={"recent": []}, send_desktop=fake_desktop), 0)
        # 2) 12:56 PM keepalive fires once
        pm = datetime(2026, 12, 4, 12, 56, tzinfo=CN)
        self.assertEqual(wechat_queue.check_wechat_channel_health(
            out, cfg, now=pm, delivery={"recent": []}, send_desktop=fake_desktop), 1)
        # 3) Live ret=-2 failure fires desktop alert with 15-min cooldown
        live_t = datetime(2026, 12, 4, 10, 45, tzinfo=CN)
        bad = {"recent": [{"category": "trade-stop", "status": "rejected", "error": "wechat_prepare_failed", "updated_at": "2026-12-04T10:44:00+08:00"}]}
        self.assertEqual(wechat_queue.check_wechat_channel_health(
            out, cfg, now=live_t, delivery=bad, send_desktop=fake_desktop), 1)
        self.assertEqual(wechat_queue.check_wechat_channel_health(
            out, cfg, now=datetime(2026, 12, 4, 10, 50, tzinfo=CN), delivery=bad, send_desktop=fake_desktop), 0)
        self.assertEqual(wechat_queue.check_wechat_channel_health(
            out, cfg, now=datetime(2026, 12, 4, 11, 2, tzinfo=CN), delivery=bad, send_desktop=fake_desktop), 1)
        self.assertEqual(len(calls), 4)


if __name__ == "__main__":
    unittest.main()
