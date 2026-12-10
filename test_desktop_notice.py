"""Regression tests for per-notice Mac handoff without launching Notification Center."""
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from time import time
import unittest
from unittest.mock import patch

import desktop_notice as notice


class DesktopNoticeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.native = Path(folder.name)
        self.app = self.native / '衡势通知.app'
        for name, value in (
            ('platform.system', 'Darwin'),
            ('prepare_desktop_notifier', self.app),
        ):
            patcher = patch('desktop_notice.' + name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_each_clicked_notice_can_read_its_own_complete_private_packet(self):
        launched = []

        def launch(args, **kwargs):
            self.assertEqual(args[:4], ['/usr/bin/open', '-g', '-a', str(self.app)])
            self.assertEqual(len(args), 5)
            packet = Path(args[-1])
            launched.append(packet)
            packet.with_name(packet.name + '.receipt').write_text('submitted')

        with patch.object(subprocess, 'run', side_effect=launch):
            self.assertIs(notice.submit_desktop_notification('祖训', '沪电股份', '怎么办\n原计划。'), True)
            self.assertIs(notice.submit_desktop_notification('盘中提醒', '中材科技', '第二条\n详情。', sound=True), True)

        self.assertNotEqual(*launched)
        first, second = [json.loads(path.read_text()) for path in launched]
        self.assertEqual(first['body'], '怎么办\n原计划。')
        self.assertEqual(second['body'], '第二条\n详情。')
        self.assertFalse(first['sound'])
        self.assertTrue(second['sound'])
        for packet in launched:
            self.assertEqual(stat.S_IMODE(packet.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(launched[0].parent.stat().st_mode), 0o700)
        self.assertEqual(len(list(launched[0].parent.iterdir())), 2)

    def test_rejection_removes_the_packet(self):
        def launch(args, **kwargs):
            packet = Path(args[-1])
            packet.with_name(packet.name + '.receipt').write_text('rejected')

        with patch.object(subprocess, 'run', side_effect=launch):
            self.assertIs(notice.submit_desktop_notification('祖训', '沪电股份', '内容'), False)
        self.assertEqual(list((self.native / 'desktop-notices').iterdir()), [])

    def test_uncertain_submission_keeps_the_full_record_for_late_clicks(self):
        with patch.object(subprocess, 'run'), patch.object(notice, '_SUBMISSION_TIMEOUT', 0):
            self.assertIsNone(notice.submit_desktop_notification('祖训', '沪电股份', '晚到的内容'))
        packets = list((self.native / 'desktop-notices').iterdir())
        self.assertEqual(len(packets), 1)
        self.assertEqual(json.loads(packets[0].read_text())['body'], '晚到的内容')

    def test_very_old_records_are_cleaned_without_touching_other_files(self):
        directory = self.native / 'desktop-notices'
        directory.mkdir()
        old = directory / ('a' * 32 + '.hengshi-notice')
        other = directory / 'unrelated.txt'
        for path in (old, other):
            path.touch()
            age = time() - notice._PACKET_RETENTION_SECONDS - 60
            os.utime(path, (age, age))
        notice._create_packet(self.app, '祖训', '沪电股份', '新通知', False, None)
        self.assertFalse(old.exists())
        self.assertTrue(other.exists())


if __name__ == '__main__':
    unittest.main()
