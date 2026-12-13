"""Consent, binding, delivery and ambiguous desktop replies. Never send to a real chat."""
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import client_return as c
import test_client_return as fx
import zip_wake as w


class ZipWakeTests(unittest.TestCase):
    def setUp(self):
        self.job = fx.ClientReturnTests()
        self.addCleanup(self.job.doCleanups)
        self.job.setUp()
        self.root = self.job.root
        self.order = self.job.order
        self.thread = self.job.thread
        self.bridge = Mock()
        self.bridge._available_tools = {"send_message_to_thread"}
        self.bridge._desktop_tool.return_value = self.origin()
        self.bridge.submit.return_value = {"queued":True, "thread_id":self.thread}
        self.make = Mock(return_value=self.bridge)
        for ctx in (patch.object(w, "CONFIG", self.root/"config"),
                    patch("receive_and_wake.bridge_for", self.make)):
            ctx.start()
            self.addCleanup(ctx.stop)
        w.CONFIG.mkdir()
        (w.CONFIG/w.OPT_IN).write_text("verified-original-thread-once",encoding="utf8")

    def origin(self, status="idle", thread=None):
        return {"thread":{"id":thread or self.thread, "status":{"type":status}}}

    def run_worker(self):
        self.job.session.answers = [self.job.reply(), fx.Reply(self.job.raw)]
        self.job.call("listen")

    def code(self):
        return self.bridge.submit.call_args.args[1].split()[-1]

    def state(self):
        return c.read(self.root/c.STATE)["wake_state"]

    def test_success_only_after_verified_files_and_single_use_ticket(self):
        self.run_worker()
        self.assertEqual(self.state(),"sent")
        w.notify(self.root,self.order)
        self.bridge.submit.assert_called_once()
        target, prompt = self.bridge.submit.call_args.args
        self.assertEqual(target,self.thread)
        for marker in (self.thread,str(self.root),self.order["job_id"],'test-only','never-echo','https://'):
            self.assertNotIn(marker,prompt)
        self.assertEqual(len(self.job.session.calls),2)
        self.assertEqual([Path(f).name for f in w.collect(self.code())["files"]],[c.ARCHIVE,*c.PAIR])
        self.assertEqual(self.state(),"acknowledged")
        with self.assertRaises((OSError,ValueError)):
            w.collect(self.code())
        self.assertEqual(len(self.job.session.calls),2)

    def test_no_opt_in(self):
        (w.CONFIG/w.OPT_IN).unlink()
        self.run_worker()
        self.make.assert_not_called()
        self.assertEqual(self.job.call("status")["status"],"ready")

    def test_manual_check_never_triggers(self):
        self.job.session.answers=[self.job.reply(),fx.Reply(self.job.raw)]
        self.job.call('check')
        self.make.assert_not_called()
        self.assertTrue(self.job.call("ack")["acknowledged"])

    def test_single_order_opt_out(self):
        (self.root/w.OFF).touch()
        self.run_worker()
        self.make.assert_not_called()

    def test_busy_then_idle(self):
        self.bridge._desktop_tool.side_effect=[self.origin("active"),self.origin()]
        with patch.object(w.time,"sleep"):
            self.run_worker()
        self.assertEqual(self.bridge._desktop_tool.call_count,2)
        self.bridge.submit.assert_called_once()

    def test_user_collected_before_idle(self):
        self.bridge._desktop_tool.return_value=self.origin("active")
        with patch.object(w.time,"sleep",side_effect=lambda t:self.job.call('ack')):
            self.run_worker()
        self.bridge.submit.assert_not_called()
        self.assertEqual(self.state(),"acknowledged")

    def test_stop_while_chat_busy(self):
        self.bridge._desktop_tool.return_value=self.origin("active")
        with patch.object(w.time,"sleep",side_effect=lambda t:self.job.call('stop')):
            self.run_worker()
        self.bridge.submit.assert_not_called()
        self.assertEqual(self.job.call("status")["status"],"ready")

    def test_wrong_chat_even_if_idle(self):
        self.bridge._desktop_tool.return_value=self.origin(thread="other")
        self.run_worker()
        self.bridge.submit.assert_not_called()
        self.assertEqual(self.state(),"unavailable")
        self.assertTrue(self.job.call("ack")["acknowledged"])

    def test_incomplete_or_corrupt_result_never_wakes(self):
        self.job.session.answers=[self.job.reply(),fx.Reply(b"bad")]
        self.job.call("listen")
        self.make.assert_not_called()
        self.assertEqual(self.job.call("status")["status"],"attention")

    def test_changed_file_before_send(self):
        def alter(*args):
            (self.root/'交付'/c.PAIR[1]).write_bytes(b"bad")
            return self.origin()
        self.bridge._desktop_tool.side_effect = alter
        self.run_worker()
        self.bridge.submit.assert_not_called()

    def test_uncertain_never_resends(self):
        self.bridge.submit.side_effect=TimeoutError()
        self.run_worker()
        self.assertEqual(self.state(),"uncertain")
        w.notify(self.root,self.order)
        self.bridge.submit.assert_called_once()
        self.assertEqual(w.collect(self.code())["status"],"ready")

    def test_receipt_can_arrive_before_desktop_ack(self):
        def deliver(t,msg):
            w.collect(msg.split()[-1])
            return {"thread_id":t,"queued":True}
        self.bridge.submit.side_effect=deliver
        self.run_worker()
        self.assertEqual(self.state(),"acknowledged")

    def test_manual_ack_closes_ticket(self):
        self.run_worker()
        self.job.call("ack")
        self.assertFalse(w.ticket(self.code()).exists())

    def test_other_conversation_or_invalid_code_cannot_claim(self):
        self.run_worker()
        with patch.dict(os.environ,CODEX_THREAD_ID="another"), self.assertRaises(ValueError):
            w.collect(self.code())
        with self.assertRaises(ValueError):
            w.collect('../order')
        self.assertEqual(self.state(),"sent")
        self.assertTrue(w.ticket(self.code()).exists())

    def test_changed_result_after_send(self):
        self.run_worker()
        (self.root/'交付'/c.PAIR[0]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            w.collect(self.code())
        self.assertEqual(self.state(),"sent")

    def test_unavailable_desktop_leaves_manual_collection(self):
        self.bridge._available_tools=set()
        self.run_worker()
        self.assertEqual(self.state(),"unavailable")
        self.assertTrue(self.job.call("ack")["acknowledged"])
