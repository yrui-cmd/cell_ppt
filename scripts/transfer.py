"""Submit an approved ZIP or process an existing single-PDF handoff."""
import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import NamedTemporaryFile
import time
import uuid

import requests

# Keep a single Client / HTTPFailure identity when this file is the CLI entry.
if __name__ == "__main__":
    sys.modules.setdefault("transfer", sys.modules[__name__])

from handoff import MATERIAL, PLAN, TEMPLATE, check, inspect, json_text, sha, slide_count
from ppt_credentials import API, load as load_credential

MODE = "planned_deck"
FINAL_PPTX = "成品ppt.pptx"
NAMES = {"pptx": PLAN, "pptx2": TEMPLATE, "material": MATERIAL}
FILE_TYPES = {"pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
              "pdf": "application/pdf"}


_LIVE_FILES = {"job-progress.json", "receive-state.json", "return-ready.json", "progress-panel.json"}


@contextmanager
def _snapshot_lock(path):
    # Windows can reject os.replace while the panel still has the destination open.
    # Serialize only the short read/replace, never a server request or file download.
    if os.name != "nt" or path.name not in _LIVE_FILES:
        yield
        return
    from hashlib import sha256
    import win32event
    key = sha256(os.path.normcase(str(path.absolute())).encode("utf-8")).hexdigest()
    mutex = win32event.CreateMutex(None, False, "Local\\cell_ppt_snapshot_" + key)
    try:
        if win32event.WaitForSingleObject(mutex, 1500) not in (0, 128):
            raise TimeoutError("正在更新进度，请稍后再试")
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def write(path, data):
    check(not path.is_symlink(), "本地记录路径无效")
    with NamedTemporaryFile(dir=path.parent, prefix=".state-", suffix=".tmp",
                            delete=False, mode="w", encoding="utf-8") as output:
        tmp = Path(output.name)
        try:
            output.write(json_text(data))
        except Exception:
            output.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        with _snapshot_lock(path):
            tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read(path):
    with _snapshot_lock(path):
        data = path.read_text(encoding="utf-8-sig")
    return json.loads(data)


@contextmanager
def order_lock(path):
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class HTTPFailure(ValueError):
    def __init__(self, route, code):
        self.status_code = code
        super().__init__(f"PPT 接口 {route} 返回 HTTP {code}")


class Client:
    def __init__(self, session, token):
        self.session, self.token = session, token

    def call(self, method, route, *, public=False, headers=None, **payload):
        headers = dict(headers or {})
        if not public:
            headers["Authorization"] = f"Bearer {self.token}"
        response = self.session.request(method, API + route, headers=headers,
                                        timeout=(10, 120), allow_redirects=False, **payload)
        if not 200 <= response.status_code < 300:
            raise HTTPFailure(route, response.status_code)
        return response.json()

    def verify_quote(self, quote, bundle):
        price = quote["price"]
        check(quote.get("mode") == MODE and quote["page_count"] == bundle["credits"]
              and price == {"amount": bundle["credits"], "unit": "ppt_page_credit"},
              "服务器订单模式、页数或报价与已确认版本不符，未扣费")
        check({role: item["sha256"] for role, item in quote["files"].items()} == bundle["sha256"],
              "服务器文件摘要与已确认版本不符，未扣费")
        if "pptx" in bundle["sha256"]:
            check(quote["files"]["pptx"]["page_count"] == bundle["plan_pages"]
                  and quote["files"].get("pptx2", {}).get("page_count", 0) == bundle["template_pages"],
                  "服务器单文件页数不符，未扣费")

    def submit(self, root, approval, *, upload_only=False, thread_id=None, recover=False):
        root = Path(root)
        if approval.get("format") == "zip":
            from zip_submit import submit_zip
            check(not upload_only, "ZIP 上传即扣费，需确认页数和扣费后使用 submit。")
            check(approval == read(root/"approval.json"), "本次授权与原记录不符。")
            return submit_zip(self, root, thread_id or os.environ.get("CODEX_THREAD_ID"), recover=recover)
        check(not recover and not (root/"zip-attempt.json").exists(), "请核对原 ZIP 提交记录。")
        state_path = root / "order.json"
        existing = read(state_path) if state_path.exists() else {}
        legacy_order = bool(existing.get("job_id") and "pptx" in existing.get("sha256", {}))
        bundle = inspect(root, legacy=True) if legacy_order else inspect(root)
        check(existing.get("job_id") or bundle.get("upload_format") == "single_pdf",
              "旧版单 PDF 需含交接索引。ZIP 请使用 prepare-zip 和 approve-zip。")
        check(approval.get("approved") is True and approval.get("sha256") == bundle["sha256"]
              and approval.get("credits") == bundle["credits"] and approval.get("thread_id")
              and approval.get("customer_confirmation"), "需要当前文件和额度的客户确认")
        state_path = root / "order.json"
        with order_lock(root / "order.lock"):
            state = read(state_path) if state_path.exists() else {
                "idempotency_key": uuid.uuid4().hex, "sha256": bundle["sha256"],
                "credits": bundle["credits"], "thread_id": approval["thread_id"]}
            check(state["sha256"] == bundle["sha256"] and state["credits"] == bundle["credits"]
                  and state["thread_id"] == approval["thread_id"], "已存在不同版本订单，请使用新交接目录")
            if state.get("billing") == "settled" and "queued_at_unix" not in state:
                state["queued_at_unix"] = state_path.stat().st_mtime
            write(state_path, state)
            if not state.get("job_id"):
                health = self.call("GET", "/health", public=True)
                check(health.get("ok") is True and MODE in health.get("job_modes", []),
                      "现网尚未公布 planned_deck，保留交接包，未上传")
                contract = health.get("planned_upload", {})
                check(health.get("version") == 2 and contract.get("files") == ["material"]
                      and contract.get("format") == "pdf" and contract.get("billing") == "declared_ppt_content_pages",
                      "服务未声明受支持的单 PDF 契约，未上传")
                check(set(bundle["sha256"]) == {"material"}, "新订单仅允许上传交接 PDF")
                balance = self.call("GET", "/balance")
                check(balance["available_pages"] >= bundle["credits"], "PPT 页额度不足")
                with ExitStack() as stack:
                    parts = {}
                    for role in bundle["sha256"]:
                        path = root / NAMES[role]
                        stream = stack.enter_context(path.open("rb"))
                        parts[role] = (path.name, stream, FILE_TYPES[path.suffix[1:]])
                    quote = self.call("POST", "/uploads", files=parts,
                                      headers={"Idempotency-Key": state["idempotency_key"], "X-PPT-Job-Mode": MODE})
                self.verify_quote(quote, bundle)
                job = quote["job_id"]
                check(isinstance(job, str) and len(job) == 32
                      and all(ch in "0123456789abcdef" for ch in job), "订单号格式异常")
                state["job_id"] = job
                write(state_path, state)
            route = f"/jobs/{state['job_id']}"
            status = self.call("GET", route)
            self.verify_quote(status, bundle)
            if status["status"] == "quoted" and not upload_only:
                status = self.call("POST", route + "/confirm",
                                   json={"expected_page_credits": bundle["credits"]})
            state["status"] = status["status"]
            state["billing"] = status["billing"]
            if state["billing"] == "settled":
                state.setdefault("queued_at_unix", time.time())
            write(state_path, state)
            return state


    def receive(self, root, order, reply, bundle):
        self.verify_quote(reply, bundle)
        check(reply["job_id"] == order["job_id"] and reply["status"] == "completed"
              and reply["billing"] == "settled", "等待原订单成品回传")
        result = reply["result"]
        digest, size = result["sha256"], result["bytes"]
        result_pages = result.get("page_count")
        check(type(result_pages) is int and 1 <= result_pages <= 500
              and ("pptx" not in bundle["sha256"] or result_pages == bundle["plan_pages"])
              and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
              and type(size) is int and 0 < size <= 512 * 1024**2, "回传成品的页数或文件信息不符")
        destination = root / "交付" / FINAL_PPTX
        destination.parent.mkdir(exist_ok=True)
        if destination.exists():
            check(destination.stat().st_size == size and sha(destination) == digest
                  and slide_count(destination) == result_pages, "已保存的回传原件与服务端成品不符")
            return destination

        legacy = next((path for path in (root / "交付" / "成品.pptx",
                                        root / "成品_回传原件.pptx") if path.is_file()), None)
        with NamedTemporaryFile(dir=destination.parent, suffix=".pptx", delete=False) as stream:
            staged = Path(stream.name)
        try:
            if legacy is not None:
                check(legacy.stat().st_size == size, "已保存的回传原件与服务端成品不符")
                shutil.copyfile(legacy, staged)
            else:
                url = f"{API}/jobs/{order['job_id']}/result"
                received = 0
                with self.session.get(url, headers={"Authorization": f"Bearer {self.token}"},
                                      stream=True, timeout=(10, 120), allow_redirects=False) as response:
                    if response.status_code in {408, 425, 429} or 500 <= response.status_code < 600:
                        raise requests.HTTPError(f"成品下载暂不可用（HTTP {response.status_code}）", response=response)
                    check(response.status_code == 200, f"成品下载返回 HTTP {response.status_code}")
                    with staged.open("wb") as stream:
                        for chunk in response.iter_content(1024 * 1024):
                            received += len(chunk)
                            check(received <= size, "回传成品超出回执大小")
                            stream.write(chunk)
            check(staged.stat().st_size == size and sha(staged) == digest
                  and slide_count(staged) == result_pages, "回传成品的摘要或页数验证失败")
            staged.rename(destination)
        finally:
            staged.unlink(missing_ok=True)
        return destination


def play_elements(client, root, order, reply):
    from playback import launch, prepare, worker_alive
    from output_worker import result_for

    with order_lock(root / "playback.lock"):
        state_path = root / "element-playback-state.json"
        state = read(state_path) if state_path.is_file() else {}
        if state:
            check(state.get("job_id") == order["job_id"], "已有预览属于其他订单")
            outcome = result_for(root, state)
            if outcome == "completed" or (outcome is None and worker_alive(state.get("worker_pid"))):
                return state
            # A failed or exited worker is retryable. Preserve the old preview and rebuild.
            state = {}
        if not state:
            with order_lock(root / "result-receive.lock"):
                source = client.receive(root, order, reply,
                                        inspect(root, legacy=True) if "pptx" in order.get("sha256", {}) else inspect(root))
            copy = root / FINAL_PPTX
            macos = sys.platform == "darwin"
            if macos or copy.exists():
                copy = root / f"成品_输出预览_{uuid.uuid4().hex[:8]}.pptx"
            targets = prepare(source, copy, macos=macos)
            state = {"job_id": order["job_id"], "copy_sha256": sha(copy),
                     "source": str(source.resolve()), "copy": str(copy.resolve()), "targets": targets}
        copy = Path(state["copy"])
        check(state["job_id"] == order["job_id"] and copy.parent == root.resolve()
              and state["copy_sha256"] == sha(copy), "已有输出预览副本与原订单不一致")
        state["run_id"] = uuid.uuid4().hex
        write(state_path, state)
        state["worker_pid"] = launch(state_path)
        write(state_path, state)
        return state


def submit_zip_cli(args):
    try:
        check(not (args.root/"order.json").exists(), "已有订单，请直接查询原订单进度和成品。")
        check(args.action != "upload", "ZIP 上传即扣费，请先确认本版材料和页数，再使用 submit。")
        check((args.root/"approval.json").is_file(), "请先确认本版 ZIP 和扣费页数。")
        approval = read(args.root/"approval.json")
        check(approval.get("format") == "zip", "请核对原 ZIP 订单的确认记录。")
        with requests.Session() as session:
            session.trust_env = False
            order = Client(session, load_credential()).submit(
                args.root, approval, thread_id=args.thread_id, recover=args.action == "recover-zip")
        print(json_text({key: order[key] for key in ("format", "verified", "page_count", "billing", "status")}))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, requests.RequestException) as exc:
        if type(exc) is ValueError:
            message = str(exc)
        elif (args.root/"zip-attempt.json").exists() or (args.root/"order.json").exists():
            message = "请核对原订单，勿新建订单或重复上传。"
        else:
            message = "请检查客户凭据、材料和服务器连接，本次未提交。"
        print(json_text({"error": message}))
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["upload", "submit", "recover-zip", "status", "progress", "play-elements", "wait"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--thread-id", default=os.environ.get("CODEX_THREAD_ID"))
    # Legacy flag remains accepted; only an explicit play-elements action starts output.
    parser.add_argument("--play-elements-on-return", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        path = args.root / "order.json"
        if args.action in {"submit", "upload", "recover-zip"}:
            zip_flow = (args.action == "recover-zip" or (args.root/"zip-attempt.json").exists()
                        or any(f.is_file() and read(f).get("format") == "zip"
                               for f in (path, args.root/"pending.json", args.root/"approval.json")))
            if zip_flow:
                return submit_zip_cli(args)
        if path.is_file() and read(path).get("format") == "zip":
            from client_return import dispatch, execute
            if args.action in ("wait", "status"):
                return execute("start" if args.action == "wait" else "status", args.root, args.thread_id)
            if args.action != "progress":
                print(json_text({"error": "已有 ZIP 订单，请查看进度或接收成品。"}))
                return 1
            try:
                from progress_panel import live_zip_status, load_order, start
                # Only the receiver contacts the service. Reuse its lock and pause rules.
                dispatch("start", args.root, args.thread_id)
                url = start(args.root, thread_id=args.thread_id)
                # Take one local snapshot after the panel starts. The receiver may
                # have finished in the meantime. Never poll here or wait for a job.
                view = live_zip_status(args.root, load_order(args.root))
                state = dispatch("status", args.root, args.thread_id)
                action = "report"
                if state["status"] == "ready":
                    action = "deliver"
                elif (state["active"] and not view["terminal"]
                      and state["status"] in {"idle", "waiting"}):
                    action = "end_turn"
                print(json_text({**view, "progress_url": url, "remote_polling": False,
                                 "receiver_active": state["active"], "next_action": action}))
                return 0
            except Exception:
                print(json_text({"error": "请在原对话核对订单并重新打开进度页。"}))
                return 1
        check(args.action != "wait", "需要已确认的 ZIP 订单")
        if args.action == "progress":
            from progress_panel import start
            print(json_text({"progress_url": start(args.root),
                             "remote_polling": True}))
            return 0
        token = load_credential()
        with requests.Session() as session:
            client = Client(session, token)
            if args.action in ("upload","submit"):
                state = client.submit(args.root, read(args.root / "approval.json"), upload_only=args.action=="upload")
            elif args.action == "play-elements":
                from progress_panel import load_order
                order = load_order(args.root)
                if (args.root / "return-watch.json").is_file():
                    from return_watch import require_output_choice
                    require_output_choice(args.root, args.thread_id)
                reply = client.call("GET", f"/jobs/{order['job_id']}")
                state = play_elements(client, args.root, order, reply)
            else:
                order = read(args.root / "order.json")
                state = client.call("GET", f"/jobs/{order['job_id']}")
        print(json_text(state))
        return 0
    except (OSError, ValueError, KeyError, requests.RequestException) as error:
        print(json_text({"error": str(error)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
