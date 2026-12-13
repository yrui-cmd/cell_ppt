"""One post-verification handoff to the original Codex conversation, with local opt-in."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import time

import client_return as receiver
from transfer import order_lock, read, write
from zip_result import validate_zip

CONFIG = Path(__file__).resolve().parents[1] / "config"
OPT_IN = "zip-wake.enabled"
OFF = "receiver.no-wake"
CODE = re.compile(r"[0-9a-f]{24}")
IDLE = {"idle", "notloaded"}
BUSY = {"active", "inprogress", "running"}


def enabled(root, *, resuming=False):
    try:
        flag = CONFIG / OPT_IN
        return (flag.is_file() and not flag.is_symlink()
                and flag.read_text("utf8").strip() == "verified-original-thread-once"
                and not (root / OFF).exists() and (resuming or not (root / receiver.STOP).exists()))
    except (OSError, ValueError):
        return False


def ticket(code):
    receiver.require(isinstance(code, str) and CODE.fullmatch(code))
    folder = CONFIG / "zip-returns"
    receiver.require(folder.resolve() == folder)
    path = folder / (code + ".json")
    receiver.require(not path.is_symlink())
    return path


def forget(code, root):
    if isinstance(code, str) and CODE.fullmatch(code):
        try:
            path = ticket(code)
            if path.exists() and read(path).get("root") == str(root):
                path.unlink(missing_ok=True)
        except (OSError, ValueError, AttributeError):
            pass


def verified(root, order):
    current = receiver.bound(root, order["thread_id"])
    receiver.require(receiver.identity(current) == receiver.identity(order))
    state = receiver.local(root, order, receiver.STATE)
    receiver.require(state.get("status") == "ready")
    receipt = receiver.local(root, order, receiver.READY)
    receiver.intact(root, receipt)
    receiver.require(validate_zip(root / "交付" / receiver.ARCHIVE,
                                  order["credits"]) == receipt["files"], "result")
    return state


def change(root, order, expected, target, **values):
    # Short local compare-and-set, never hold a receiver lock across desktop I/O.
    with order_lock(root / "receiver.lock"):
        state = receiver.local(root, order, receiver.STATE)
        if state.get("status") != "ready" or state.get("wake_state") != expected:
            return False
        if target == "sending" and not enabled(root):
            return False
        state.update(wake_state=target, **values)
        write(root / receiver.STATE, state)
        return True


def send_once(root, order, bridge):
    state = verified(root, order)
    _deliver_verified(root, order, bridge, state)


def _deliver_verified(root, order, bridge, state):
    tid = order["thread_id"]
    if state.get("wake_state") != "pending" or not enabled(root):
        return
    code = secrets.token_hex(12)
    path = ticket(code)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep paths and source-controlled strings out of the message entirely.
    write(path, dict(receiver.identity(order), root=str(root)))
    try:
        armed = change(root, order, "pending", "sending", wake_code=code)
    except Exception:
        forget(code, root)
        raise
    if not armed:
        forget(code, root)
        return
    if not enabled(root) or receiver.local(root, order, receiver.STATE).get("wake_state") != "sending":
        forget(code, root)
        change(root, order, "sending", "unavailable")
        return
    prompt = f"$cell_ppt 成品已返回，请核验并交付。取件码 {code}"
    # Persist before dispatch. A crash, timeout or missing acknowledgement is
    # never grounds for sending the same message a second time.
    result = "uncertain"
    try:
        reply = bridge.submit(tid, prompt)
        if reply.get("queued") is True and reply.get("thread_id") == tid:
            result = "sent"
    finally:
        change(root, order, "sending", result)


def notify(root, order, *, factory=None, timeout=1800, interval=5):
    """Runs in the detached receiver only, after releasing the download lock."""
    from receive_and_wake import bridge_for, origin
    tid = order["thread_id"]
    if tid != os.environ.get("CODEX_THREAD_ID") or not enabled(root):
        return
    deadline = time.monotonic() + timeout
    bridge = None
    delay = interval
    try:
        while time.monotonic() < deadline:
            state = receiver.local(root, order, receiver.STATE)
            if state.get("status") != "ready" or state.get("wake_state") != "pending":
                return
            if not enabled(root):
                return
            try:
                if bridge is None:
                    bridge = (factory or bridge_for)(tid)
                if "send_message_to_thread" not in bridge._available_tools:
                    return
                thread = origin(bridge, tid)
            except (ConnectionError, OSError, RuntimeError, TimeoutError):
                if bridge:
                    bridge.close()
                    bridge = None
                time.sleep(min(delay, max(0, deadline - time.monotonic())))
                delay = min(60, delay * 2)
                continue
            status = thread.get("status")
            kind = status.get("type") if isinstance(status, dict) else status
            kind = str(kind).lower()
            if thread.get("archived") or thread.get("isArchived"):
                return
            if kind in IDLE:
                send_once(root, order, bridge)
                return
            if kind not in BUSY:
                return
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
    except Exception:
        # The completed order stays ready even if the desktop is unavailable.
        pass
    finally:
        if bridge:
            try:
                bridge.close()
            except Exception:
                pass
        try:
            change(root, order, "pending", "unavailable")
        except (OSError, ValueError, AttributeError):
            pass


def collect(code):
    """Only the recipient can claim a ticket. No server or desktop calls."""
    thread = os.environ.get("CODEX_THREAD_ID")
    path = ticket(code)
    data = read(path)
    receiver.require(thread and data.get("thread_id") == thread)
    root = Path(data["root"])
    receiver.require(root.is_absolute() and root.resolve() == root)
    order = receiver.bound(root, thread)
    receiver.require(all(data.get(k) == v for k, v in receiver.identity(order).items()))
    with order_lock(root / "receiver.lock"):
        state = verified(root, order)
        receiver.require(state.get("wake_code") == code and enabled(root)
                         and state.get("wake_state") in {"sending", "sent", "uncertain"})
        state["wake_state"] = "acknowledged"
        receiver.save(root, state, "ready")
    forget(code, root)
    return dict(status="ready", files=[str(root / "交付" / name)
                                      for name in (receiver.ARCHIVE, *receiver.PAIR)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["collect"])
    parser.add_argument("code")
    args = parser.parse_args()
    try:
        print(json.dumps(collect(args.code), ensure_ascii=False))
    except Exception:
        print(json.dumps({"status": "unavailable", "message": "本次取件已处理或未通过原单核验。"},
                         ensure_ascii=False))
        raise SystemExit(1)
