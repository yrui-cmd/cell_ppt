"""Receive one paid ZIP order and optionally hand a verified result to its owner."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile

if __name__ == "__main__":
    sys.modules.setdefault("client_return", sys.modules[__name__])

import requests

from job_progress import POLL_SECONDS, STATUSES, load as progress, observe
from ppt_credentials import API, load as credential
from transfer import MODE, order_lock, read, sha, write
from zip_result import ZIP_LIMIT, validate_zip

STATE, READY, STOP = "receive-state.json", "return-ready.json", "receiver.stop"
LIFETIME = 24 * 3600
PAIR = ("汇报.pptx", "演讲稿.docx")
ARCHIVE = "成品.zip"
SHA = re.compile("[0-9a-f]{64}")
ACTIONS = ("start", "resume", "stop", "status", "check", "ack", "listen")
ERRORS = {"network": "连接暂时中断，正在重试", "timeout": "本次等待到期，可恢复",
          "credential": "请检查客户端凭据", "order": "订单状态需要核对",
          "result": "回传文件核验未通过，原文件已保留", "service": "查询被拒绝，请核对原订单",
          "local": "本地接收未完成，请检查目录和空间", "binding": "原订单信息已改变"}


class Failure(ValueError):
    pass


class Paused(Exception):
    pass


def require(ok, reason="binding"):
    if not ok:
        raise Failure(reason)


def bound(root, thread):
    env = os.environ.get("CODEX_THREAD_ID")
    require(isinstance(thread, str) and thread.strip() and (not env or thread == env))
    return _validated_records(root, thread)


def _validated_records(root, thread):
    for name in ("order.json", "approval.json", STATE, READY, STOP, "job-progress.json",
                 "receiver.lock", "receiver-start.lock", "job-progress.lock"):
        require(not (root / name).is_symlink())
    order, approval = read(root / "order.json"), read(root / "approval.json")
    require(isinstance(thread, str) and thread.strip()
            and thread == order.get("thread_id") == approval.get("thread_id")
            and order.get("format") == approval.get("format") == "zip"
            and order.get("mode") == MODE and order.get("billing") == "settled"
            and order.get("verified") is True and approval.get("approved") is True
            and order.get("status") in STATUSES and re.fullmatch("[a-f0-9]{32}", order["job_id"]))
    count = order["credits"]
    pages = approval["pages"]
    if isinstance(pages, list):
        pages = len(pages)
    require(all(type(n) is int and n == count for n in
                (count, order["page_count"], approval["credits"], pages))
            and 1 <= count <= 500 and order["price"] == {"amount": count, "unit": "ppt_page_credit"}
            and set(order["sha256"]) == {"material"} and SHA.fullmatch(order["sha256"]["material"])
            and approval["sha256"] == order["sha256"])
    return order


def identity(order):
    return dict(job_id=order["job_id"], thread_id=order["thread_id"], format="zip",
                material_sha256=order["sha256"]["material"], pages=order["credits"])


def local(root, order, name):
    path = root / name
    if not path.exists():
        return {}
    doc = read(path)
    require(all(doc.get(k) == v for k, v in identity(order).items()))
    return doc


def checkpoint(root, deadline):
    if (root / STOP).exists():
        raise Paused()
    require(time.time() < deadline, "timeout")


def guard(root, order, deadline):
    checkpoint(root, deadline)
    require(identity(bound(root, order["thread_id"])) == identity(order))


@contextmanager
def fetch(session, token, order, *, result=False):
    # Never derive hosts, query strings, paths or headers from a response.
    require(API.startswith("https://") and re.fullmatch("[0-9a-f]{32}", order["job_id"]))
    url = API + "/jobs/" + order["job_id"] + ("/result" if result else "")
    session.cookies.clear()
    with session.get(url, headers={"Authorization": "Bearer " + token}, stream=True,
                     timeout=(8, 30), allow_redirects=False) as response:
        code = response.status_code
        if code in (408, 425, 429) or 500 <= code < 600:
            raise requests.ConnectionError()
        require(code == 200, "credential" if code in (401, 403) else "service")
        yield response


def query(root, session, token, order, deadline):
    data = bytearray()
    with fetch(session, token, order) as response:
        for block in response.iter_content(32768):
            checkpoint(root, deadline)
            data.extend(block)
            require(len(data) <= 512 * 1024, "order")
    try:
        reply = json.loads(data)
        require(reply["job_id"] == order["job_id"] and reply["mode"] == MODE
                and reply["status"] in STATUSES and reply["page_count"] == order["credits"]
                and reply["price"] == order["price"] and set(reply["files"]) == {"material"}
                and reply["files"]["material"]["sha256"] == order["sha256"]["material"]
                and (reply["status"] in ("failed", "expired", "cancelled")
                     or reply["billing"] == "settled"), "order")
        return reply
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeError):
        raise Failure("order") from None


def intact(root, receipt):
    folder = root / "交付"
    files = receipt.get("files")
    require(folder.is_dir() and folder.resolve() == folder and receipt.get("status") == "ready"
            and isinstance(files, dict) and set(files) == set(PAIR), "result")
    for name, digest in [(ARCHIVE, receipt.get("sha256")), *files.items()]:
        path = folder / name
        require(path.is_file() and path.resolve() == path and sha(path) == digest, "result")


def receive(root, order, session, token, result, deadline):
    require(isinstance(result, dict), "result")
    size, digest = result.get("bytes"), result.get("sha256")
    require(type(size) is int and 0 < size <= ZIP_LIMIT and isinstance(digest, str)
            and SHA.fullmatch(digest) and result.get("page_count", order["credits"]) == order["credits"],
            "result")
    guard(root, order, deadline)
    dest = root / "交付"
    with TemporaryDirectory(dir=root, prefix=".receiving-") as temp:
        stage = Path(temp) / "verified"
        stage.mkdir()
        existing = dest.exists()
        archive = (dest if existing else stage) / ARCHIVE
        if existing:
            # Handles interruption after publication but before the completion receipt.
            require(dest.resolve() == dest and archive.resolve() == archive and archive.is_file(), "result")
        else:
            with fetch(session, token, order, result=True) as response, archive.open("xb") as stream:
                for block in response.iter_content(512 * 1024):
                    checkpoint(root, deadline)
                    require(stream.tell() + len(block) <= size, "result")
                    stream.write(block)
        require(archive.stat().st_size == size and sha(archive) == digest, "result")
        checkpoint(root, deadline)
        try:
            files = validate_zip(archive, order["credits"])
        except ValueError:
            raise Failure("result") from None
        require(set(files) == set(PAIR), "result")
        receipt = dict(identity(order), status="ready", sha256=digest, files=files)
        if existing:
            intact(root, receipt)
        else:
            with ZipFile(archive) as bundle:
                for name in PAIR:
                    with bundle.open(name) as source, (stage / name).open("xb") as target:
                        shutil.copyfileobj(source, target, length=512 * 1024)
                    require(sha(stage / name) == files[name], "result")
            guard(root, order, deadline)
            require(not dest.exists() and not dest.is_symlink(), "result")
            stage.rename(dest)
        guard(root, order, deadline)
        write(root / READY, receipt)


def save(root, state, status, error=None):
    state.update(status=status, updated_at=time.time(), last_error=error)
    write(root / STATE, state)


def running(root):
    try:
        with order_lock(root / "receiver.lock"):
            return False
    except (BlockingIOError, PermissionError):
        return True


def run(root, order, *, once=False, resume=False, notify=False):
    with order_lock(root / "receiver.lock"):
        prior = local(root, order, STATE)
        if resume:
            (root / STOP).unlink(missing_ok=True)
        elif (root / STOP).exists() or prior.get("status") in {"stopped", "attention"}:
            return
        now = time.time()
        deadline = now + LIFETIME if resume else prior.get("deadline", now + LIFETIME)
        wake = prior.get("wake_state", "unavailable")
        if wake in {"unavailable", "pending"}:
            wake = "pending" if notify and not once else "unavailable"
        state = dict(identity(order), pid=os.getpid(), started_at=now, deadline=deadline,
                     wake_state=wake)
        save(root, state, "waiting")
        try:
            guard(root, order, deadline)
            receipt = local(root, order, READY)
            if receipt:
                intact(root, receipt)
                save(root, state, "ready")
                return
            require(prior.get("status") != "ready", "result")
            try:
                token = credential()
            except (ValueError, OSError):
                raise Failure("credential") from None
            delay = POLL_SECONDS
            with requests.Session() as session:
                session.trust_env = False
                while time.time() < deadline:
                    guard(root, order, deadline)
                    try:
                        reply = query(root, session, token, order, deadline)
                        guard(root, order, deadline)
                        observe(root, order, reply)
                        status = reply["status"]
                        if status == "completed":
                            receive(root, order, session, token, reply.get("result"), deadline)
                            save(root, state, "ready")
                            return
                        require(status in {"queued", "processing"}, "order")
                        save(root, state, "waiting")
                        delay = POLL_SECONDS
                    except requests.exceptions.SSLError:
                        raise Failure("service") from None
                    except requests.RequestException:
                        save(root, state, "waiting", "network")
                        delay = min(60, 2 * delay)
                    if once:
                        return
                    end = min(deadline, time.time() + delay)
                    while time.time() < end:
                        if (root / STOP).exists():
                            raise Paused()
                        time.sleep(min(0.3, max(0, end - time.time())))
                raise Failure("timeout")
        except Paused:
            save(root, state, "stopped")
        except Failure as error:
            save(root, state, "attention", str(error))
        except Exception:
            save(root, state, "attention", "local")


def summary(root, order):
    state = local(root, order, STATE)
    info = progress(root, order)
    status = state.get("status", "idle")
    require(status in {"idle", "ready", "waiting", "attention", "stopped"})
    active = running(root)
    view = dict(status=status, active=active, pages=order["credits"])
    if info.get("status") in STATUSES:
        view["order_status"] = info["status"]
        value = info.get("progress_percent")
        if type(value) is int and 0 <= value < 100 and info["status"] in ("queued","processing","completed"):
            view["progress_percent"] = value
    if status == "ready":
        intact(root, local(root, order, READY))
        view.update(progress_percent=100, files=["交付/" + n for n in (ARCHIVE, *PAIR)],
                    acknowledged=state.get("wake_state") == "acknowledged")
    if state.get("last_error") in ERRORS:
        view["message"] = ERRORS[state["last_error"]]
    if (root / STOP).exists() and status != "ready":
        view["status"] = "stopping" if active else "stopped"
    return view


def launch(root, order, resume):
    command = [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "listen", str(root)]
    if resume:
        command.append("--restart")
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   cwd=Path(__file__).resolve().parent, close_fds=True,
                   env=dict(os.environ, CODEX_THREAD_ID=order["thread_id"]))
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(command, **options)
    for _ in range(100):
        time.sleep(0.1)
        state = local(root, order, STATE)
        if state.get("pid") == process.pid and (running(root) or state.get("status") != "waiting"):
            return
        if process.poll() is not None:
            break
    raise Failure("local")


def dispatch(action, root, thread, *, restart=False):
    root = Path(root).resolve()
    order = bound(root, thread)
    require(action in ACTIONS)
    if action == "listen":
        import zip_wake
        wake = zip_wake.enabled(root, resuming=restart)
        run(root, order, resume=restart, notify=wake)
        if wake:
            zip_wake.notify(root, order)
        return {}
    if action == "status":
        return summary(root, order)
    if action == "stop" and local(root, order, STATE).get("status") == "ready":
        (root / STOP).touch(exist_ok=True)
        return summary(root, order)
    # A foreground check may be streaming the result while it holds the startup lock.
    if action == "stop" and running(root):
        if local(root, order, STATE).get("status") != "ready":
            (root / STOP).touch(exist_ok=True)
        return summary(root, order)
    with order_lock(root / "receiver-start.lock"):
        prior = local(root, order, STATE)
        if action == "ack":
            with order_lock(root / "receiver.lock"):
                state = local(root, order, STATE)
                require(state.get("status") == "ready", "result")
                intact(root, local(root, order, READY))
                if state.get("wake_state") != "acknowledged":
                    state["wake_state"] = "acknowledged"
                    save(root, state, "ready")
                    if state.get("wake_code"):
                        from zip_wake import forget
                        forget(state["wake_code"], root)
        elif prior.get("status") != "ready":
            if action == "stop":
                (root / STOP).touch()
                if not running(root):
                    save(root, dict(identity(order), wake_state="unavailable"), "stopped")
            elif not running(root):
                paused = (root / STOP).exists() or prior.get("status") in ("stopped", "attention")
                if action == "check" and not paused:
                    run(root, order, once=True)
                elif action == "resume" or not paused:
                    launch(root, order, action == "resume")
        return summary(root, order)


def execute(action, root, thread, *, restart=False):
    try:
        value = dispatch(action, root, thread, restart=restart)
        if action != "listen":
            print(json.dumps(value, ensure_ascii=False, indent=2))
        return int(value.get("status") == "attention")
    except Exception as error:
        reason = str(error) if isinstance(error, Failure) else "local"
        print(json.dumps({"status": "attention", "error": ERRORS.get(reason, ERRORS["local"])},
                         ensure_ascii=False))
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("root", type=Path)
    parser.add_argument("--thread-id", default=os.environ.get("CODEX_THREAD_ID"))
    parser.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    return execute(args.action, args.root, args.thread_id, restart=args.restart)


if __name__ == "__main__":
    raise SystemExit(main())
