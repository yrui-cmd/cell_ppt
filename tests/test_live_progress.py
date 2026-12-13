"""End-to-end local status projection using the existing synthetic ZIP server replies."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import test_client_return as fixtures
import client_return as client
import progress_panel as panel
import transfer


class LiveProgressTests(TestCase):
    def setUp(self):
        self.job = fixtures.ClientReturnTests()
        self.addCleanup(self.job.doCleanups)
        self.job.setUp()
        self.root = self.job.root

    def poll(self, status, **values):
        self.job.session.answers = [self.job.reply(status, **values)]
        if status == "completed":
            self.job.session.answers.append(fixtures.Reply(self.job.raw))
        self.job.call("check")
        return panel.panel_status(None, self.root, self.job.order)

    def test_one_line_no_timer_no_leaks_and_verified_completion(self):
        queued = self.poll("queued", progress_percent=0)
        self.assertEqual(queued["label"], "第 6 步 · 正在排队，前面还有 3 单")
        for view in (queued, self.poll("processing")):
            self.assertIsNone(view["percent"])
            self.assertFalse(view["has_percent"])
            self.assertFalse(set(view).intersection({"estimate_seconds", "remaining_seconds", "elapsed_seconds"}))
        short = self.poll("processing", progress_percent=42)
        self.assertEqual(short["label"], "第 6 步 · 正在制作 PPT")
        self.assertEqual(short["percent"], 42)
        self.assertNotIn("never-echo", json.dumps(short))
        self.assertEqual(self.poll("processing", progress_percent=20)["percent"], 42)
        done = self.poll("completed", progress_percent=100)
        self.assertTrue(done["terminal"])
        self.assertEqual(done["percent"], 100)

    def test_offline_does_not_count_up_or_forget_progress(self):
        self.poll("processing", progress_percent=51)
        rec = client.read(self.root / client.STATE)
        client.save(self.root, rec, "waiting", "network")
        view = panel.live_zip_status(self.root, self.job.order)
        self.assertIn("重新连接", view["label"])
        self.assertEqual(view["percent"], 51)
        self.assertEqual(self.poll("processing", progress_percent=58)["percent"], 58)
        self.assertEqual(self.poll("failed")["status"], "failed")

    def open_panel(self):
        buf = StringIO()
        with patch.object(sys, "argv", ["transfer.py", "progress", str(self.root)]), \
             patch.object(panel, "start", return_value="synthetic-local"), redirect_stdout(buf):
            self.assertEqual(transfer.main(), 0)
        return json.loads(buf.getvalue())

    def test_open_starts_or_reuses_one_receiver_and_never_submits(self):
        running = False
        def launch(*args):
            nonlocal running
            running = True
        with patch.object(client, "running", side_effect=lambda root: running), \
             patch.object(client, "launch", side_effect=launch) as start, \
             patch.object(transfer.Client, "submit", side_effect=AssertionError) as submit:
            for _ in range(2):
                result = self.open_panel()
                self.assertEqual(result["step"], 6)
                self.assertTrue(result["receiver_active"])
                self.assertEqual(result["next_action"], "end_turn")
            start.assert_called_once()
            submit.assert_not_called()

    def test_already_ready_directs_delivery_without_polling(self):
        self.poll("completed")
        calls = len(self.job.session.calls)
        self.assertEqual(self.open_panel()["next_action"], "deliver")
        self.assertEqual(len(self.job.session.calls), calls)

    def test_failed_start_never_promises_a_background_receiver(self):
        with patch.object(client, "launch"), patch.object(client, "running", return_value=False):
            self.assertEqual(self.open_panel()["next_action"], "report")
        self.assertFalse(self.job.session.calls)

    def test_stop_prevents_automatic_restart(self):
        self.job.call("stop")
        current = self.open_panel()
        self.assertFalse(current["receiver_active"])
        self.assertEqual(current["next_action"], "report")
        self.assertEqual(current["status"], "stopped")
        self.assertFalse(self.job.session.calls)
