"""ZIP progress uses local synthetic observations only. No sockets, Office or workers."""
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import progress_panel as panel


class ZipPanelTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.binding = dict(job_id="a" * 32, thread_id="synthetic-thread")
        self.order = dict(self.binding, format="zip", billing="settled", credits=4,
                          status="queued", sha256={"material": "1" * 64})
        self.receipt = dict(self.binding, format="zip", status="ready", sha256="2" * 64,
                            files={"汇报.pptx": "3" * 64, "演讲稿.docx": "4" * 64})
        panel.write(self.root / "order.json", self.order)
        self.receiver("waiting")
        for target, attr in ((panel, "load_credential"), (panel, "Client"),
                             (panel.requests, "Session"), (panel, "load_progress"),
                             (panel, "worker_alive"), (panel, "result_for"),
                             (panel.threading, "Thread"), (panel, "HTTPConnection"),
                             (panel, "ThreadingHTTPServer"), (panel.subprocess, "Popen")):
            guard = self.enterContext(patch.object(target, attr, side_effect=AssertionError(attr)))
            self.addCleanup(guard.assert_not_called)

    def receiver(self, status, **extra):
        panel.write(self.root / "receive-state.json", dict(self.binding, status=status, **extra))

    def observe(self, status, at=100, **extra):
        panel.write(self.root / "job-progress.json", dict(self.binding, status=status, checked_at=at, **extra))

    def view(self, now=105):
        return panel.zip_snapshot(self.root, self.order, now)

    def test_reported_percentage_is_not_a_timer_or_an_unverified_completion(self):
        from job_progress import observe
        def update(at, value, status="processing"):
            observe(self.root,self.order,dict(job_id=self.order["job_id"],status=status,
                    progress_percent=value,detail="secret-note"),now=at)
        update(90,None)
        self.assertFalse(self.view()["has_percent"])
        update(100,37)
        update(101,32)
        update(102,True)
        update(103,"secret-note")
        update(104,100)
        for now in (105,90000):
            view = self.view(now)
            self.assertTrue(view["reported"])
            self.assertEqual(view["percent"],37)
            self.assertNotIn("secret-note",json.dumps(view))
            self.assertNotIn("remaining_seconds",view)
        update(106,100,"completed")
        self.assertEqual(self.view(107)["percent"],99)
        self.receiver("ready")
        panel.write(self.root/"return-ready.json",self.receipt)
        self.assertEqual(self.view(108)["percent"],100)

    def test_waiting_discloses_only_ahead_not_rank_identity_or_error(self):
        self.receiver("waiting", last_error="SyntheticError", nonce="private", worker_pid=912345)
        self.observe("queued", queue=dict(ahead=2, position=3, waiting=7345, processing=991),
                     playback_label="private", path="C:/private", customer="private")
        view = self.view()
        self.assertEqual(view["pages"], 4)
        self.assertEqual(view["estimate_seconds"], 3600)
        self.assertEqual(view["updated_at"], 100)
        self.assertEqual(view["queue_text"], "前面还有 2 单")
        self.assertFalse(view["counting"])
        self.assertTrue(view["updating"])
        public = json.dumps(view, ensure_ascii=False)
        for secret in (*self.binding.values(), "private", "SyntheticError", "912345", "7345",
                       "991", "position", "wake_state", "last_error", "nonce", "credits"):
            self.assertNotIn(secret, public)
        for ahead in (-1, True, 2.5, "private", None):
            self.observe("queued", queue=dict(ahead=ahead))
            self.assertEqual(self.view()["queue_text"], "")

    def test_order_status_before_receiver_start_cannot_prove_delivery(self):
        (self.root / "receive-state.json").unlink()
        self.assertEqual(self.view()["status"], "queued")
        self.order["status"] = "processing"
        self.assertFalse(self.view()["counting"])
        self.order["status"] = "completed"
        panel.write(self.root / "return-ready.json", self.receipt)
        self.assertFalse(self.view()["terminal"])
        self.assertTrue(self.view()["updating"])
        self.assertNotEqual(self.view()["percent"], 100)

    def test_reject_invalid_orders_before_launch(self):
        for invalid in (dict(thread_id=""), dict(sha256={"material": "wrong"}),
                        dict(billing="pending"), dict(credits=True), dict(job_id="invalid")):
            panel.write(self.root / "order.json", dict(self.order, **invalid))
            with self.assertRaises(ValueError):
                panel.start(self.root, self.binding["thread_id"])

    def test_panel_health_check_never_follows_redirects_or_nonlocal_urls(self):
        token = "f" * 48
        for url in (f"http://example.invalid:1234/{token}/", f"http://127.0.0.1:65536/{token}/",
                    f"http://127.0.0.1:1234/{token}/?key=private", None):
            self.assertFalse(panel.alive(url))
        url = f"http://127.0.0.1:1234/{token}/"
        self.assertIsNone(panel._live_url({"url": url, "token": "b" * 48}))
        with patch.object(panel, "HTTPConnection") as create:
            response = create.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            self.assertFalse(panel.alive(url))
            create.assert_called_once_with("127.0.0.1", 1234, timeout=0.5)
            create.return_value.request.assert_called_once_with("GET", f"/{token}/status")
            response.status = 200
            response.read.return_value = b'{"estimate_seconds": 600}'
            self.assertEqual(panel._live_url({"url": url, "token": token}), url)

    def test_estimate_pauses_on_sleep_or_error_and_recovers_after_new_observation(self):
        self.observe("processing", processing_started_at_unix=30)
        self.assertEqual(self.view()["elapsed_seconds"], 75)
        stale = self.view(9000)
        self.assertEqual(stale["elapsed_seconds"], 70)
        self.assertTrue(stale["updating"])
        self.observe("processing", at=9000, processing_started_at_unix=30)
        current = self.view(9002)
        self.assertFalse(current["updating"])
        self.assertTrue(current["overdue"])
        self.assertEqual(current["percent"], 99)
        self.assertFalse(current["terminal"])
        self.receiver("waiting", last_error="TemporaryError")
        self.assertEqual(self.view(9002)["elapsed_seconds"], 8970)
        self.observe("processing", processing_started_at_unix="private")
        self.assertFalse(self.view()["counting"])

    def test_verified_receipt_and_receiver_both_required_for_completion(self):
        self.order.update(status="completed", received_at=101)
        self.observe("completed")
        self.assertEqual(self.view()["status"], "receiving")
        self.receiver("ready")
        self.assertNotEqual(self.view()["percent"], 100)
        path = self.root / "return-ready.json"
        for incorrect in ({"format": "pdf"}, {"status": "waiting"}, {"sha256": "wrong"},
                          {"files": {"汇报.pptx": "3" * 64}}, {"files": {"演讲稿.docx": "4" * 64}}):
            panel.write(path, dict(self.receipt, **incorrect))
            self.assertNotEqual(self.view()["percent"], 100)
        panel.write(path, self.receipt)
        self.receiver("waiting")
        self.assertFalse(self.view()["terminal"])
        for wake in ("pending", "sent", "acknowledged", "uncertain", "unavailable"):
            self.receiver("ready", wake_state=wake)
            current = self.view()
            self.assertEqual(current["percent"], 100)
            self.assertTrue(current["terminal"])
            self.assertNotIn(wake, json.dumps(current))
            self.assertNotIn("唤醒", current["note"])
            self.assertNotIn("汇报.pptx", json.dumps(current, ensure_ascii=False))
        self.observe("processing")
        self.assertNotEqual(self.view()["percent"], 100)

    def test_mismatch_malformed_or_missing_thread_never_completes(self):
        self.receiver("ready")
        self.observe("completed")
        panel.write(self.root / "return-ready.json", self.receipt)
        for name in ("job-progress.json", "receive-state.json", "return-ready.json"):
            path = self.root / name
            valid = panel.read(path)
            for invalid in (dict(valid, job_id="b" * 32), dict(valid, thread_id="other"),
                            dict(valid, thread_id=None), [], None):
                panel.write(path, invalid)
                self.assertNotEqual(self.view()["percent"], 100)
            path.write_text("{", encoding="utf-8")
            self.assertNotEqual(self.view()["percent"], 100)
            panel.write(path, valid)
            self.assertEqual(self.view()["percent"], 100)

    def test_stopped_attention_failure_and_resumption_do_not_retain_success(self):
        self.observe("completed")
        panel.write(self.root / "return-ready.json", self.receipt)
        for state in ("stopped", "attention"):
            self.receiver(state, last_error="private", updated_at=104)
            self.assertEqual(self.view()["status"], state)
            self.assertTrue(self.view()["terminal"])
            self.assertEqual(self.view()["percent"], 0)
        for state in ("failed", "expired", "cancelled"):
            self.observe(state)
            self.assertEqual(self.view()["status"], state)
        self.receiver("waiting")
        self.observe("queued")
        self.assertFalse(self.view()["terminal"])

    def test_start_and_serve_local_only_bound_to_original_thread(self):
        with patch.dict(panel.os.environ, {"CODEX_THREAD_ID": ""}):
            with self.assertRaises(ValueError):
                panel.start(self.root)
        with self.assertRaises(ValueError):
            panel.start(self.root, "other")
        meta_path = self.root / "progress-panel.json"
        def launch(*args, **kwargs):
            meta = panel.read(meta_path)
            self.assertFalse(meta["remote_polling"])
            self.assertEqual(meta["thread_id"], self.order["thread_id"])
            panel.write(meta_path, dict(meta, url=f"http://127.0.0.1:1234/{meta['token']}/"))
            return Mock(poll=Mock(return_value=None))
        with patch.object(panel.subprocess, "Popen", side_effect=launch) as spawn, \
                patch.object(panel, "alive", return_value=True), \
                patch.dict(panel.os.environ, {"CODEX_THREAD_ID": self.order["thread_id"]}):
            url = panel.start(self.root)
            self.assertEqual(url, panel.start(self.root))
            spawn.assert_called_once()
        server = MagicMock(server_port=1234, last_access=0)
        server.__enter__.return_value = server
        # First request blocks during simulated sleep, second request runs after resumption.
        def receive():
            clock[0] += 7200 if server.handle_request.call_count == 1 else 1
            if server.handle_request.call_count > 1:
                server.last_access = 0
        clock = [10]
        server.handle_request.side_effect = receive
        with patch.object(panel, "make_server", return_value=server), \
                patch.object(panel.time, "monotonic", side_effect=lambda: clock[0]):
            panel.serve(self.root)
        self.assertEqual(server.handle_request.call_count, 2)
        panel.refresh(server, self.root, self.order, "unused")
        meta = panel.read(meta_path)
        panel.write(meta_path, dict(meta, thread_id="other"))
        with self.assertRaises(ValueError):
            panel.serve(self.root)

    def test_loopback_only_http_response_is_private_and_reread_each_request(self):
        token = "d" * 48
        server = SimpleNamespace(server_port=1234)
        with patch.object(panel, "ThreadingHTTPServer", return_value=server) as make:
            panel.make_server(self.order, token, self.root)
        endpoint, handler = make.call_args.args
        self.assertEqual(endpoint, ("127.0.0.1", 0))
        def get(path, host="127.0.0.1:1234"):
            request = Mock()
            request.makefile.return_value = BytesIO(f"GET /{path} HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            out = BytesIO()
            request.sendall.side_effect = out.write
            handler(request, ("127.0.0.1", 5678), server)
            return out.getvalue()
        self.assertIn(b" 403 ", get(token + "/status", "other"))
        self.assertIn(b" 404 ", get("wrong/status"))
        self.observe("queued", queue=dict(ahead=1, waiting=55))
        first = get(token + "/status")
        self.assertIn(b"Cache-Control: no-store", first)
        self.assertIn(b"Referrer-Policy: no-referrer", first)
        self.assertNotIn(token.encode(), first)
        self.assertNotIn(self.order["job_id"].encode(), first)
        self.assertEqual(json.loads(first.split(b"\r\n\r\n")[1])["status"], "queued")
        self.observe("completed")
        self.assertEqual(json.loads(get(token + "/status").split(b"\r\n\r\n")[1])["status"], "receiving")
        page = get(token + "/")
        self.assertIn("PPT 和讲稿已返回".encode(), page)
        self.assertNotIn(b"Notification", page)
        self.assertIn(b"redirect: 'error'", page)


if __name__ == "__main__":
    unittest.main()
