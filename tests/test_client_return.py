"""Synthetic paid orders only. All remote I/O and credential lookups are substituted."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import client_return as r
import transfer
from test_zip_result import archive, presentation, document


class Reply:
    def __init__(self, data, code=200):
        self.data, self.status_code = data, code

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def iter_content(self, size):
        yield self.data[:16]
        yield self.data[16:]


class Session(Reply):
    def __init__(self):
        self.calls = []
        self.answers = []
        self.cookies = {"session": "synthetic"}
        self.trust_env = True

    def get(self, url, **kwargs):
        if self.cookies or self.trust_env:
            raise AssertionError("ambient credential or proxy")
        self.calls.append((url, kwargs))
        self.cookies["session"] = "ignored"
        return self.answers.pop(0)


class ClientReturnTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.thread = "synthetic-thread"
        self.order = dict(job_id="a"*32, thread_id=self.thread, sha256={"material": "b"*64},
                          price={"unit": "ppt_page_credit", "amount": 2}, credits=2,
                          page_count=2, format="zip", mode=r.MODE, verified=True,
                          billing="settled", status="queued")
        self.approval = dict(self.order, approved=True, pages=["one", "two"])
        r.write(self.root/"order.json", self.order)
        r.write(self.root/"approval.json", self.approval)
        self.raw = archive([(r.PAIR[0], archive(presentation().items())),
                            (r.PAIR[1], archive(document().items()))])
        self.meta = dict(bytes=len(self.raw), sha256=sha256(self.raw).hexdigest(), page_count=2,
                         url="https://untrusted.invalid/")
        self.session = Session()
        for ctx in (patch.dict(os.environ, CODEX_THREAD_ID=self.thread),
                    patch.object(r, "credential", return_value="test-only"),
                    patch.object(r.requests, "Session", return_value=self.session),
                    patch.object(r, "launch", side_effect=AssertionError("unexpected launch"))):
            ctx.start()
            self.addCleanup(ctx.stop)

    def reply(self, status="completed", **extra):
        info = dict(self.order, files={"material": {"sha256": "b"*64}}, result=self.meta,
                    queue=dict(position=4, ahead=3, waiting=123, processing=234),
                    private_detail="never-echo")
        info.update(status=status)
        info.update(extra)
        return Reply(json.dumps(info).encode())

    def call(self, action):
        return r.dispatch(action, self.root, self.thread)

    def test_exact_two_read_requests_and_ack_is_idempotent(self):
        self.session.answers = [self.reply(), Reply(self.raw)]
        result = self.call("check")
        self.assertEqual(result["status"], "ready")
        self.assertEqual((self.root/"交付"/r.ARCHIVE).read_bytes(), self.raw)
        self.assertEqual(self.call("start"), result)
        self.assertTrue(self.call("ack")["acknowledged"])
        self.assertTrue(self.call("ack")["acknowledged"])
        self.assertEqual(len(self.session.calls), 2)
        for (url, kwargs), suffix in zip(self.session.calls, ("", "/result")):
            self.assertEqual(url, r.API + "/jobs/" + "a"*32 + suffix)
            self.assertEqual(kwargs, dict(headers={"Authorization": "Bearer test-only"},
                                          stream=True, allow_redirects=False, timeout=(8, 30)))
        for name in (r.STATE, r.READY, "job-progress.json"):
            data = (self.root/name).read_text(encoding="utf8")
            for marker in ("test-only", "never-echo", "untrusted.invalid", str(self.root)):
                self.assertNotIn(marker, data)
        self.assertNotIn(self.thread, json.dumps(result))
        self.assertNotIn(self.order["job_id"], json.dumps(result))

    def test_wrong_thread_paid_flag_or_sha_cannot_read_or_start(self):
        with self.assertRaises(r.Failure):
            r.dispatch("start", self.root, "different")
        with patch.dict(os.environ, CODEX_THREAD_ID="foreign"), self.assertRaises(r.Failure):
            self.call("check")
        for changes in (dict(approved=False), dict(sha256={"material": "0"*64}),
                        dict(pages=["only"]), dict(thread_id="foreign")):
            r.write(self.root/"approval.json", dict(self.approval, **changes))
            with self.assertRaises(r.Failure):
                self.call("check")
        self.assertFalse(self.session.calls)

    def test_mismatched_supply_does_not_download(self):
        self.session.answers = [self.reply(files={"material": {"sha256": "0"*64}})]
        self.assertEqual(self.call("check")["status"], "attention")
        self.assertEqual(len(self.session.calls), 1)
        self.assertFalse((self.root/r.READY).exists())

    def test_queue_mapped_locally(self):
        self.session.answers = [self.reply("queued")]
        self.assertEqual(self.call("check")["order_status"], "queued")
        data = r.read(self.root/"job-progress.json")
        self.assertEqual(data["queue"], {"position": 4, "ahead": 3})
        self.assertEqual(data["thread_id"], self.thread)
        self.call("status")
        self.assertEqual(len(self.session.calls), 1)

    def test_stop_blocks_start_and_resume_reuses_order(self):
        self.call("stop")
        for action in ("start", "check", "status"):
            self.assertEqual(self.call(action)["status"], "stopped")
        self.assertFalse(self.session.calls)
        self.session.answers = [self.reply(), Reply(self.raw)]
        r.run(self.root, self.order, resume=True, once=True)
        self.assertEqual(self.call("status")["status"], "ready")
        self.assertEqual(r.read(self.root/"order.json"), self.order)

    def test_lock_prevents_second_reader(self):
        with r.order_lock(self.root/"receiver.lock"):
            for action in ("start", "check", "resume"):
                self.assertTrue(self.call(action)["active"])
        self.assertFalse(self.session.calls)

    def test_backoff_then_recovery(self):
        self.session.answers = [Reply(b"", 429), self.reply("processing"), self.reply(), Reply(self.raw)]
        with patch.object(r, "POLL_SECONDS", 0):
            r.run(self.root, self.order)
        self.assertEqual(self.call("status")["status"], "ready")
        self.assertIsNone(r.read(self.root/r.STATE)["last_error"])
        self.assertEqual(len(self.session.calls), 4)

    def test_redirect_not_followed_or_echoed(self):
        self.session.answers = [Reply(b"never-echo", 302)]
        result = self.call("check")
        self.assertEqual(result["status"], "attention")
        self.assertNotIn("never-echo", json.dumps(result))
        self.assertEqual(len(self.session.calls), 1)
        self.assertEqual(self.call("start")["status"], "attention")

    def test_bad_hash_cannot_publish(self):
        self.meta["sha256"] = "0"*64
        self.session.answers = [self.reply(), Reply(self.raw)]
        self.assertEqual(self.call("check")["status"], "attention")
        self.assertFalse((self.root/r.READY).exists())
        self.assertFalse((self.root/"交付").exists())
        self.assertFalse(list(self.root.glob(".receiving-*")))

    def test_unverified_contents_cannot_publish(self):
        invalid = archive([("secret.txt", b"never-echo")])
        self.meta.update(sha256=sha256(invalid).hexdigest(), bytes=len(invalid))
        self.session.answers = [self.reply(), Reply(invalid)]
        self.assertEqual(self.call("check")["status"], "attention")
        self.assertFalse((self.root/r.READY).exists())
        self.assertFalse((self.root/"交付").exists())

    def test_refuse_to_overwrite_or_resend(self):
        self.session.answers = [self.reply(), Reply(self.raw)]
        self.assertEqual(self.call("check")["status"], "ready")
        f = self.root/"交付"/r.PAIR[0]
        f.write_bytes(b"user-edited")
        with self.assertRaises(r.Failure):
            self.call("start")
        self.assertEqual(f.read_bytes(), b"user-edited")
        self.assertEqual(len(self.session.calls), 2)

    def test_stop_mid_download_and_restart(self):
        data, root, call = self.raw, self.root, self.call
        class Interrupt(Reply):
            def iter_content(self, size):
                yield data[:16]
                if call("stop")["status"] != "stopping":
                    raise AssertionError("did not signal active download")
                yield data[16:]
        self.session.answers = [self.reply(), Interrupt(data)]
        self.assertEqual(self.call("check")["status"], "stopped")
        self.assertFalse((root/"交付").exists())
        self.assertFalse((root/r.READY).exists())

    def test_timeout_requires_explicit_resume(self):
        with patch.object(r, "LIFETIME", 0):
            self.assertEqual(self.call("check")["status"], "attention")
        self.assertEqual(self.call("start")["status"], "attention")
        self.assertFalse(self.session.calls)

    def test_deadline_expires_during_stream(self):
        clock = [100.0]
        class Delayed(Reply):
            def iter_content(self, size):
                yield self.data[:16]
                clock[0] += r.LIFETIME + 1
                yield self.data[16:]
        self.session.answers = [self.reply(), Delayed(self.raw)]
        with patch.object(r.time, "time", side_effect=lambda: clock[0]):
            result = self.call("check")
        self.assertEqual(result["message"], r.ERRORS["timeout"])
        self.assertFalse((self.root/r.READY).exists())
        self.assertFalse((self.root/"交付").exists())

    def test_shared_temp_file_untouched(self):
        previous = (self.root/r.STATE).with_suffix(".tmp")
        previous.write_bytes(b"existing")
        self.session.answers = [self.reply("processing")]
        self.assertEqual(self.call("check")["order_status"], "processing")
        self.assertEqual(previous.read_bytes(), b"existing")
        self.assertFalse(list(self.root.glob(".state-*.tmp")))

    def test_no_legacy_actions_after_paid_zip(self):
        for action in ("submit", "upload", "play-elements"):
            with patch.object(sys, "argv", ["transfer.py", action, str(self.root)]), \
                 patch.object(transfer, "load_credential", side_effect=AssertionError), \
                 redirect_stdout(StringIO()):
                self.assertEqual(transfer.main(), 1)
        self.assertFalse(self.session.calls)


if __name__ == "__main__":
    unittest.main()
