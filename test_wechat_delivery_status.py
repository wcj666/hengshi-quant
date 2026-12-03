from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from wechat_delivery_status import CN, delivery_status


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


if __name__ == "__main__":
    unittest.main()
