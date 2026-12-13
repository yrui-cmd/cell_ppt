"""Serve live ZIP progress or a legacy PDF estimate on loopback."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from zipfile import BadZipFile

import requests
from pptx.exc import PythonPptxError

from output_worker import result_for
from playback import worker_alive
from ppt_credentials import load as load_credential
from transfer import Client, MODE, check, order_lock, read, write
from job_progress import POLL_SECONDS, SECONDS_PER_PAGE, load as load_progress, observe

SECONDS_PER_CREDIT = SECONDS_PER_PAGE
LABELS = {
    "queued": "已入队",
    "processing": "制作中",
    "completed": "制作完成 · 待领取",
    "failed": "制作失败",
    "cancelled": "订单已取消",
    "expired": "订单已过期",
}
TERMINAL = {"completed", "failed", "cancelled", "expired"}
PANEL_VERSION = 9
PANEL_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})/([0-9a-f]{48})/")
SHA256 = re.compile(r"[0-9a-f]{64}")


def load_order(root):
    path = root / "order.json"
    order = read(path)
    check(isinstance(order, dict) and isinstance(order.get("job_id"), str)
          and re.fullmatch(r"[0-9a-f]{32}", order["job_id"])
          and type(order.get("credits")) is int and order["credits"] > 0
          and isinstance(order.get("status"), str) and order["status"] in LABELS
          and order.get("billing") == "settled", "需要已确认入队的原 PPT 订单")
    if order.get("format") == "zip":
        check(isinstance(order.get("thread_id"), str) and order["thread_id"].strip()
              and isinstance(order.get("sha256"), dict)
              and isinstance(order["sha256"].get("material"), str)
              and SHA256.fullmatch(order["sha256"]["material"]), "原订单信息不完整")
    order.setdefault("queued_at_unix", path.stat().st_mtime)
    return order


def _bound_record(root, order, name):
    path = root / name
    check(not path.is_symlink(), "进度记录不可用")
    record = read(path)
    check(isinstance(record, dict) and record.get("job_id") == order["job_id"]
          and record.get("thread_id") == order["thread_id"], "进度记录与原订单不符")
    return record


def _ready_receipt(record):
    files = record.get("files")
    return (record.get("format") == "zip" and record.get("status") == "ready"
            and isinstance(files, dict)
            and all(isinstance(value, str) and SHA256.fullmatch(value)
                    for value in (record.get("sha256"), files.get("汇报.pptx"), files.get("演讲稿.docx"))))


def zip_snapshot(root, order, now=None):
    """Project only public fields from the receiver's local records, on every request."""
    now = time.time() if now is None else now
    estimate = order["credits"] * SECONDS_PER_PAGE
    view = dict(pages=order["credits"], estimate_seconds=estimate, percent=0,
                status="waiting", label="等待进度更新", terminal=False, counting=False,
                queue_text="", updated_at=None, updating=True, note="可回到原对话查看进度。")
    try:
        try:
            receiver = _bound_record(root, order, "receive-state.json")
        except FileNotFoundError:
            # A panel may open between confirmation and receiver startup.
            receiver = {}
        state = receiver.get("status") if receiver else "waiting"
        view["retrying"] = receiver.get("last_error") == "network"
        updated = receiver.get("updated_at")
        if type(updated) in (int, float) and 0 < updated <= now:
            view["updated_at"] = updated
        if state == "stopped":
            return dict(view, status="stopped", label="已停止接收", updating=False,
                        terminal=True, note="如需继续，请回到原对话。")
        if state == "attention":
            view.update(status="attention", label="成品接收需要处理", updating=False,
                        terminal=True, note="请回到原对话查看详情。")
        if state not in ("waiting", "ready", "attention"):
            return view
        try:
            progress = _bound_record(root, order, "job-progress.json")
        except FileNotFoundError:
            progress = {}
        status = progress.get("status", order["status"])
        checked = progress.get("checked_at")
        if type(checked) in (int, float) and 0 < checked <= now:
            if state == "waiting":
                view["updated_at"] = checked
                view["updating"] = not receiver or now - checked > 3 * POLL_SECONDS or bool(receiver.get("last_error"))
            else:
                view["updated_at"] = max(checked, view["updated_at"] or 0)
        if state == "ready":
            receipt = _bound_record(root, order, "return-ready.json")
            if not _ready_receipt(receipt) or (progress and status != "completed"):
                return view
            note = ("请回到原对话发送“查看成品”。"
                    if receiver.get("wake_state") in ("uncertain", "unavailable")
                    else "请回到原对话查看成品。")
            return dict(view, status="completed", label="PPT 和 Word 已核验并保存", percent=100,
                        terminal=True, updating=False, note=note)
        if status in ("failed", "expired", "cancelled"):
            return dict(view, status=status, label=LABELS[status], terminal=True, updating=False)
        if state == "attention":
            return view
        if "progress_percent" in progress and status in ("processing","completed"):
            value = progress["progress_percent"]
            known = type(value) is int and 0 <= value <= 99
            view.update(reported=True, percent=value if known else 0, has_percent=known)
            if status == "processing":
                return dict(view, status=status, label="制作中", note="")
            view.update(percent=99, has_percent=True)
        if status == "completed":
            return dict(view, status="receiving", label="正在接收成品",
                        note="PPT 和 Word 核验并保存后会在这里显示。")
        if status == "queued":
            queue = progress.get("queue")
            ahead = queue.get("ahead") if isinstance(queue, dict) else None
            return dict(view, status=status, label="排队中",
                        queue_text=f"前面还有 {ahead} 单" if type(ahead) is int and ahead >= 0 else "",
                        note="开始制作后才计时，排队时间不计入预计用时。")
        if status == "processing":
            view.update(status=status, label="制作中", note="等待制作进度更新。")
            start = progress.get("processing_started_at_unix")
            if (type(checked) in (int, float) and type(start) in (int, float)
                    and 0 < start <= checked <= now):
                # A suspended computer or interrupted receiver must not advance an old estimate.
                elapsed = (checked if view["updating"] else now) - start
                view.update(counting=True, elapsed_seconds=int(elapsed),
                            percent=min(99, elapsed / estimate * 100), remaining_seconds=max(0, estimate - elapsed),
                            overdue=elapsed >= estimate, note="暂时保留上次进度。" if view["updating"] else "")
    except (OSError, ValueError, RecursionError):
        # An incomplete or mismatched observation is never proof of delivery.
        view.update(updating=not view["terminal"])
    return view


def snapshot(order, remote=None, now=None, *, output=None):
    now = time.time() if now is None else now
    estimate = order["credits"] * SECONDS_PER_CREDIT
    status = remote["status"] if remote else order["status"]
    started = remote.get("processing_started_at_unix") if remote else None
    end = remote.get("finished_at_unix", remote["checked_at"]) if remote else now
    elapsed = max(0, (end if status in TERMINAL else now) - started) if started is not None else 0
    counting = status == "processing" and started is not None
    queue = remote.get("queue") if remote and status in {"queued", "processing"} else None
    queue_text = ""
    if status == "queued":
        if queue and queue.get("position", 0) >= 1:
            queue_text = f"当前排第 {queue['position']} 位"
            if queue.get("ahead") is not None:
                queue_text += f"，前面还有 {queue['ahead']} 单"
            if queue.get("waiting") is not None:
                queue_text += f"，共 {queue['waiting']} 单等待"
        else:
            queue_text = "正在排队，等待排位信息"
    label = remote.get("playback_label", LABELS[status]) if remote else LABELS[status]
    receiving = bool(remote and remote.get("receiving"))
    if receiving:
        output = None
    elif output == "completed":
        label = "PPT 输出完成"
    elif output == "failed":
        label = "成品已保存 · 预览中断，可重试"
    return {"credits": order["credits"], "estimate_seconds": round(estimate, 1),
            "percent": 100 if status == "completed" else min(99, elapsed / estimate * 100) if counting else 0,
            "elapsed_seconds": int(elapsed), "remaining_seconds": max(0, estimate - elapsed) if counting else None,
            "status": status, "queue": queue, "queue_text": queue_text, "counting": counting,
            "updating": bool(remote and (remote.get("update_error") or
                              status not in TERMINAL and now - remote["checked_at"] > 15)),
            "label": label, "terminal": status in TERMINAL and output != "running" and not receiving,
            "receiving": receiving, "output_state": output,
            "overdue": counting and elapsed >= estimate,
            "source": "服务端状态" if remote else "本地订单回执"}


def refresh(server, root, order, token):
    if order.get("format") == "zip":
        return
    with requests.Session() as session:
        client = Client(session, token)
        while True:
            try:
                reply = client.call("GET", f"/jobs/{order['job_id']}")
                if (reply.get("job_id") == order["job_id"] and reply.get("mode") == MODE
                        and reply.get("page_count") == order["credits"] and reply.get("status") in LABELS):
                    server.remote = observe(root, order, reply)
                    if reply["status"] == "completed":
                        server.remote.update(receiving=True, playback_label="制作完成 · 正在接收成品")
                        try:
                            from return_watch import receive_ready
                            receive_ready(client, root, order, reply)
                        except requests.RequestException:
                            server.remote["playback_label"] = "制作完成 · 正在重新接收成品"
                        except (OSError, ValueError, KeyError, TypeError, BadZipFile, PythonPptxError) as error:
                            with (root / "element-playback.log").open("a", encoding="utf-8") as log:
                                log.write(f"Delivery or preview needs attention ({type(error).__name__}): {error}\n")
                            server.remote.update(receiving=False, playback_label="制作完成 · 成品接收或预览需要处理")
                            return
                        else:
                            server.remote.update(receiving=False, playback_label="成品已返回 · 等待原对话接续输出")
                            return
                    if reply["status"] in TERMINAL - {"completed"}:
                        return
                else:
                    raise ValueError("订单状态响应不匹配")
            except (OSError, ValueError, requests.RequestException):
                server.remote = {**(server.remote or {"status": order["status"],
                                  "checked_at": time.time()}), "update_error": True}
            time.sleep(POLL_SECONDS)


def live_zip_status(root, order, now=None):
    """Public step 6. Never present elapsed-time estimates as server progress."""
    view = zip_snapshot(root, order, now)
    status = view["status"]
    known = view.get("reported") and view.get("has_percent")
    percent = view["percent"] if known else None
    action = {
        "queued": "正在排队",
        "processing": "服务器正在制作 PPT",
        "receiving": "正在接收并核对成品",
        "completed": "PPT 和讲稿已保存",
        "failed": "制作失败",
        "cancelled": "订单已取消",
        "expired": "订单已过期",
        "stopped": "已停止等待",
        "attention": "需要核对订单",
    }.get(status, "正在查询服务器进度")
    if status == "completed":
        percent = 100
    elif status == "receiving" and known:
        percent = 99
    if view["updating"] and not view["terminal"]:
        if view.get("updated_at") or view.get("retrying"):
            action = "正在重新连接服务器" if view.get("retrying") else "正在等待服务器更新"
        else:
            action = "正在查询服务器进度"
    elif status == "queued" and view["queue_text"]:
        action += "，" + view["queue_text"]
    note = view["note"] if status in {"completed", "stopped", "attention"} else ""
    if status in {"failed", "cancelled", "expired"}:
        note = "请回到原对话查看订单。"
    return dict(step=6, status=status, label="第 6 步 · " + action, terminal=view["terminal"],
                updating=view["updating"], has_percent=percent is not None,
                percent=percent, note=note)


def panel_status(server, root, order):
    if order.get("format") == "zip":
        return live_zip_status(root, order)
    state = server.output
    try:
        current = read(root / "element-playback-state.json")
        if current.get("job_id") == order["job_id"]:
            state = current
    except (OSError, ValueError):
        pass
    output = None
    if state:
        output = result_for(root, state)
        if output is None:
            output = "running" if worker_alive(state.get("worker_pid")) else (result_for(root, state) or "failed")
    return snapshot(order, server.remote, output=output)


def make_server(order, token, root):
    prefix = "/" + token + "/"
    page = Path(__file__).with_name("progress_panel.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            if self.path == prefix:
                body, kind = page, "text/html; charset=utf-8"
            elif self.path == prefix + "status":
                body = json.dumps(panel_status(self.server, root, order), ensure_ascii=False).encode()
                kind = "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.server.last_access = time.monotonic()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.remote = None if order.get("format") == "zip" else load_progress(root, order) or None
    server.output = None
    server.last_access = time.monotonic()
    server.timeout = 1
    return server


def _panel_identity(order):
    local = order.get("format") == "zip"
    identity = dict(job_id=order["job_id"], remote_polling=not local, panel_version=PANEL_VERSION)
    if local:
        identity.update(thread_id=order["thread_id"], material_sha256=order["sha256"]["material"])
    return identity


def _matches_panel(meta, order):
    return (isinstance(meta, dict)
            and all(meta.get(key) == value for key, value in _panel_identity(order).items())
            and isinstance(meta.get("token"), str) and re.fullmatch(r"[0-9a-f]{48}", meta["token"]) is not None)


def _live_url(meta):
    url = meta.get("url")
    match = PANEL_URL.fullmatch(url) if isinstance(url, str) else None
    if match and match[2] == meta["token"] and alive(url):
        return url
    return None


def serve(root):
    order = load_order(root)
    path = root / "progress-panel.json"
    meta = read(path)
    check(_matches_panel(meta, order), "等待面板与原订单不符")
    if order.get("format") != "zip":
        key = load_credential()
    order["queued_at_unix"] = meta["queued_at_unix"]
    with make_server(order, meta["token"], root) as server:
        url = f"http://127.0.0.1:{server.server_port}/{meta['token']}/"
        write(path, {**meta, "url": url})
        if order.get("format") != "zip":
            threading.Thread(target=refresh, args=(server, root, order, key), daemon=True).start()
        while time.monotonic() - server.last_access < 3600:
            before = time.monotonic()
            server.handle_request()
            # Some monotonic clocks include system sleep. Give the resumed tab time to reconnect.
            if time.monotonic() - before > 30:
                server.last_access = time.monotonic()


def alive(url):
    match = PANEL_URL.fullmatch(url) if isinstance(url, str) else None
    if not match or not 1 <= int(match[1]) <= 65535:
        return False
    # Connect directly to loopback. Never forward the local panel token via a proxy or redirect.
    connection = HTTPConnection("127.0.0.1", int(match[1]), timeout=0.5)
    try:
        connection.request("GET", f"/{match[2]}/status")
        with connection.getresponse() as response:
            if response.status != 200:
                return False
            state = json.loads(response.read(16384))
            return isinstance(state, dict) and (
                type(state.get("estimate_seconds")) in (int, float)
                or (state.get("step") == 6 and isinstance(state.get("label"), str)
                    and isinstance(state.get("status"), str)))
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        connection.close()


def start(root, thread_id=None):
    root = Path(root).resolve()
    order = load_order(root)
    if order.get("format") == "zip":
        caller = thread_id if thread_id is not None else os.environ.get("CODEX_THREAD_ID")
        check(caller == order["thread_id"], "请在原对话查看进度")
    else:
        load_credential()
    path = root / "progress-panel.json"
    with order_lock(root / "progress-panel.lock"):
        meta = read(path) if path.is_file() else {}
        if _matches_panel(meta, order) and (cached := _live_url(meta)):
            return cached
        token = secrets.token_hex(24)
        write(path, {**_panel_identity(order), "queued_at_unix": order["queued_at_unix"], "token": token})
        exe = Path(sys.executable)
        options = {"start_new_session": True}
        if os.name == "nt":
            if exe.with_name("pythonw.exe").is_file():
                exe = exe.with_name("pythonw.exe")
            options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        with (root / "progress-panel.log").open("ab") as log:
            process = subprocess.Popen([str(exe), "-X", "utf8", str(Path(__file__).resolve()), str(root)],
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and process.poll() is None:
            current = read(path)
            check(_matches_panel(current, order) and current["token"] == token, "等待面板与原订单不符")
            if url := _live_url(current):
                return url
            time.sleep(0.15)
        raise ValueError("等待面板未启动，请在原对话重试")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    serve(parser.parse_args().root)
