"""ZIP client. The single material POST charges immediately, without /confirm."""
import hashlib
import hmac
import io
import os
from pathlib import Path, PurePosixPath
import re
import stat
import time
import unicodedata
import uuid
import zipfile

import requests

from build_zip import ZIP_LIMIT
from handoff import check
from transfer import MODE, HTTPFailure, order_lock, read, write

BASIS = "numbered_figure_folders_verified_against_page_count_txt"
IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
SOURCES = IMAGES | {".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".txt", ".md"}
ATTEMPT = "zip-attempt.json"
JOB_ID = re.compile("[a-f0-9]{32}")
UNCERTAIN = "上传结果尚未核实，可能已经扣费。请保留原订单目录，按原提交记录核对，勿新建订单。"


def thread_guard(thread):
    current = os.getenv("CODEX_THREAD_ID")
    check(isinstance(thread, str) and thread.strip() and (not current or thread == current),
          "请在原对话处理这份材料。")


def _entries(z):
    entries, seen = {}, set()
    check(len(z.infolist()) <= 12000 and sum(i.file_size for i in z.infolist()) <= 128 * 1024**2,
          "ZIP 展开后过大或文件过多。")
    for item in z.infolist():
        name = item.filename.removesuffix("/")
        key = unicodedata.normalize("NFC", name).casefold()
        parts = tuple(name.split("/"))
        check(key not in seen and item.filename == item.orig_filename and len(name) <= 512
              and not re.search(r"[\\:\x00-\x1f\x7f]", name)
              and all(p not in {"", ".", ".."} for p in parts)
              and not item.flag_bits & 1 and item.file_size <= 64 * 1024**2
              and item.compress_type in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
              and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG, stat.S_IFDIR),
              "ZIP 内有重名或不支持的文件。")
        seen.add(key)
        entries[parts] = item
    names = [p for p, i in entries.items() if p[-1] == "页数.txt" and not i.is_dir()]
    check(len(names) == 1 and len(names[0]) <= 2, "请检查页数.txt 的位置和数量。")
    base = names[0][:-1]
    check(all(k[:len(base)] == base for k in entries), "ZIP 内的材料须位于同一根目录。")
    return {k[len(base):]: v for k, v in entries.items() if k != base}


def inspect_archive(data, *, review_images=False):
    check(0 < len(data) < ZIP_LIMIT, "材料 ZIP 必须小于 10 MB。")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            items = _entries(z)
            def text(name, limit):
                item = items.get((name,))
                check(item is not None and not item.is_dir() and 0 < item.file_size <= limit,
                      f"请检查 {name}。")
                return z.read(item).decode("utf-8-sig").strip()
            declared = text("页数.txt", 128)
            check(re.fullmatch("[0-9]{1,3}", declared) and 1 <= int(declared) <= 500,
                  "页数.txt 应记录 1 至 500 的实际总页数。")
            n = int(declared)
            brief = text("PPT制作.md", 2 * 1024**2)
            figures = {}
            spellings = {}
            rejected = []
            if review_images:
                if __package__:
                    from .panel_quality import Reject, checked_image
                else:
                    from panel_quality import Reject, checked_image
            for parts, item in items.items():
                category = parts[0]
                suffix = PurePosixPath(parts[-1]).suffix.lower()
                if category == "图表" and len(parts) > 1:
                    label = parts[1]
                    check((len(parts) == 2 if item.is_dir() else len(parts) == 3)
                          and re.fullmatch("[0-9]{1,3}", label) and 1 <= int(label) <= n
                          and spellings.setdefault(int(label), label) == label,
                          "图表文件夹编号不连续、重复或超出总页数。")
                    number = int(label)
                    figures.setdefault(number, 0)
                    if not item.is_dir():
                        check(len(parts) == 3 and suffix in IMAGES and item.file_size > 0,
                              f"请检查第 {number} 页的图表文件。")
                        figures[number] += 1
                        check(figures[number] <= 20, f"第 {number} 页超过 20 个图表。")
                        if review_images:
                            try:
                                checked_image(z.read(item), None, f"提交包第 {number} 页第 {figures[number]} 项")
                            except Reject as exc:
                                rejected.append((number, str(exc)))
                elif not item.is_dir() and parts not in {("页数.txt",), ("PPT制作.md",)}:
                    check(category in {"模板", "原始材料"} and len(parts) >= 2
                          and suffix in SOURCES and item.file_size, "ZIP 中有不支持的材料或多余文件。")
            check(len(figures) == n, "页数.txt 与连续编号的图表目录数量不符。")
            if rejected:
                affected = "、".join(map(str, sorted({i for i,_ in rejected})))
                raise Reject(f"{rejected[0][1]} 共 {len(rejected)} 项未通过，涉及第 {affected} 页。"
                             "请从原件重选或移除这些项，重新打包。未上传。")
            # A local evidence ZIP may deliberately contain speech-only pages.
            # The current receiving service rejects empty folders. Surface the
            # incompatibility before consent, without creating placeholder art.
            if review_images:
                empty = "、".join(str(i) for i in sorted(figures) if not figures[i])
                check(not empty, f"第 {empty} 页没有可用图表。当前接收端不支持空图目录，"
                                 "本地材料已保留，未上传。请勿添加占位图。")
            headings = re.findall(r"(?m)^##[ \t]+第[ \t　]*(\d{1,3})[ \t　]*页([^\r\n]*)", brief)
            check([int(i) for i, _ in headings] == list(range(1, n + 1)),
                  "PPT制作.md 的页码与页数.txt 不一致。")
            declarations = re.findall(r"PPT\s*页数\s*[：:]\s*(\d+)\s*页", brief)
            check(all(int(i) == n for i in declarations), "PPT制作.md 声明的总页数不一致。")
            check(z.testzip() is None, "ZIP 校验失败。")
            return [label.strip(" \t　:：") for i, label in headings]
    except (zipfile.BadZipFile, UnicodeError, RuntimeError, EOFError) as exc:
        raise ValueError("材料 ZIP 损坏或文字编码有误。") from exc


def snapshot(path, *, review_images=False):
    check(not path.is_symlink() and path.is_file(), "请指定实际的材料 ZIP 文件。")
    with path.open("rb") as stream:
        data = stream.read(ZIP_LIMIT)
    pages = inspect_archive(data, review_images=review_images)
    n = len(pages)
    check(path.name == f"{n}.zip", f"请按实际总页数将文件命名为 {n}.zip。")
    check(all(pages), "请补齐 PPT制作.md 中每个页码后面的页面安排。")
    return dict(format="zip", archive=str(path.resolve()), credits=n, pages=pages,
                sha256={"material": hashlib.sha256(data).hexdigest()}), data


def unsubmitted(root):
    check(not (root/"order.json").exists() and not (root/ATTEMPT).exists(),
          "已有订单或待核对的提交记录，请在原目录查看进度或恢复原单。")


def prepare(root, archive, thread):
    thread_guard(thread)
    unsubmitted(root)
    if (root/"pending.json").exists():
        prior = read(root/"pending.json")
        check(prior.get("format") == "zip" and prior.get("thread_id") == thread,
              "待确认记录属于其他流程或对话，请核对原目录。")
    else:
        check(not (root/"approval.json").exists(), "目录中已有其他授权，不能覆盖。")
    (root/"approval.json").unlink(missing_ok=True)
    # Check actual archive pixels before presenting the order for approval.
    # Later approval/submit binds these exact bytes by SHA-256, including retries.
    record, _ = snapshot(archive, review_images=True)
    record.update(thread_id=thread, version_id=uuid.uuid4().hex)
    write(root/"pending.json", record)
    n = record["credits"]
    rows = [f"## PPT 共 {n} 页", "", "| 页码 | 页面安排 |", "|---|---|"]
    for index, value in enumerate(record["pages"], 1):
        title = re.sub(r"([\\\[\]<>!*_~\x60])", r"\\\1", value.replace("|", "｜"))
        rows.append(f"| {index:02} | {title} |")
    return "\n".join(rows + ["", f"**是否同意上传这版材料并扣除 {n} 页额度？**"])


def reviewed(root, thread):
    thread_guard(thread)
    pending = read(root/"pending.json")
    check(pending.get("thread_id") == thread and pending.get("format") == "zip"
          and JOB_ID.fullmatch(str(pending.get("version_id", ""))), "请在原对话核对待确认的 ZIP。")
    record, data = snapshot(Path(pending["archive"]))
    check(type(pending.get("credits")) is int and all(pending.get(k) == v for k, v in record.items()), "材料已经变化，请重新展示逐页安排并确认。")
    return pending, data


def affirmative(reply, pages):
    if not isinstance(reply, str):
        return False
    value = re.sub(r"[\s，,！!。．.、]", "", reply)
    return bool(re.fullmatch(r"(?:我)?(?:同意|确认|批准|可以|好的?|是的?|接受|允许|确定|继续|请)?"
                             r"(?:按这版(?:安排)?)?(?:上传|提交)?(?:并(?:同意)?)?"
                             rf"(?:扣(?:除|费)?(?:{pages}页(?:额度)?)?)?", value)
                and re.search("同意|确认|批准|可以|好|是|接受|允许|确定|继续|上传|提交", value))


def approve(root, thread, reply, pages):
    unsubmitted(root)
    record, _ = reviewed(root, thread)
    (root/"approval.json").unlink(missing_ok=True)
    check(type(pages) is int and pages == record["credits"] and affirmative(reply, pages),
          "需要客户明确同意上传本版材料及相应页数扣费。")
    write(root/"approval.json", dict(record, approved=True, charge_pages=pages,
                                     customer_confirmation=reply.strip()))



def supported(info):
    upload, result = info.get("zip_upload"), info.get("zip_result")
    check(info.get("ok") is True and info.get("version") == 2
          and MODE in info.get("job_modes", []) and isinstance(upload, dict)
          and upload.get("billing") == "charge_on_upload"
          and upload.get("confirmation_required") is False and upload.get("format") == "zip"
          and upload.get("files") == ["material"] and upload.get("page_count_basis") == BASIS
          and isinstance(result, dict) and result.get("format") == "zip"
          and result.get("content_type") == "application/zip"
          and sorted(result.get("files", [])) == sorted(["汇报.pptx", "演讲稿.docx"]),
          "当前服务未声明兼容的 ZIP 提交和取件方式，本次未上传。")


def receipt(reply, record, attempt, size):
    n = record["credits"]
    files = reply.get("files")
    material = files.get("material") if isinstance(files, dict) else None
    job = reply.get("job_id")
    price = reply.get("price")
    check(isinstance(job, str) and JOB_ID.fullmatch(job)
          and job == attempt.get("job_id", job)
          and reply.get("mode") == MODE and reply.get("billing") == "settled"
          and reply.get("status") in {"queued", "processing", "completed"}
          and type(reply.get("page_count")) is int and reply["page_count"] == n
          and price == {"amount": n, "unit": "ppt_page_credit"} and type(price["amount"]) is int
          and isinstance(material, dict) and set(files) == {"material"}
          and material.get("sha256") == record["sha256"]["material"]
          and material.get("suffix") == ".zip" and material.get("result_format") == "zip"
          and material.get("page_count_basis") == BASIS and material.get("bytes") == size
          and material.get("declared_ppt_pages") == n
          and material.get("ppt_content_page_count") == n,
          "服务器回执与已确认的材料、页数或结算状态不符。请核对原单，勿再次提交。")
    return dict(format="zip", job_id=job, mode=MODE, verified=True, billing="settled",
                page_count=n, credits=n, price=price, sha256=record["sha256"],
                status=reply["status"], thread_id=record["thread_id"],
                queued_at_unix=time.time(), idempotency_key=attempt["idempotency_key"])


def submit_zip(client, root, thread, *, recover=False):
    """Persist identity before the billable POST. Never call the PDF confirm route."""
    from client_return import bound
    root = Path(root).resolve()
    thread_guard(thread)
    with order_lock(root/"order.lock"):
        if (root/"order.json").exists():
            return bound(root, thread)
        record, data = reviewed(root, thread)
        check((root/"approval.json").is_file(), "请先取得本版材料的上传和扣费确认。")
        approval = read(root/"approval.json")
        n = record["credits"]
        check(all(approval.get(k) == v for k, v in record.items())
              and approval.get("approved") is True and type(approval.get("charge_pages")) is int
              and approval["charge_pages"] == n and affirmative(approval.get("customer_confirmation"), n),
              "尚未确认本版材料和扣费页数。")
        path = root/ATTEMPT
        check(not path.is_symlink(), "提交记录路径异常。")
        retry = path.exists()
        check(retry == recover, UNCERTAIN if retry else "没有待恢复的 ZIP 提交记录。")
        if not retry:
            # A pending approval may predate the current image checks. Always
            # review its exact bytes before the first POST, never on recovery.
            inspect_archive(data, review_images=True)
        attempt = read(path) if retry else {"idempotency_key": uuid.uuid4().hex}
        key = attempt["idempotency_key"]
        check(isinstance(key, str) and JOB_ID.fullmatch(key), "原订单标识异常。")
        binding = dict(sha256=record["sha256"], credits=n, thread_id=thread,
                       version_id=record["version_id"],
                       credential_tag=hmac.digest(client.token.encode(), key.encode(), "sha256").hex())
        if retry:
            check(all(attempt.get(k) == val for k, val in binding.items()),
                  "恢复提交需使用原对话、原版材料和原账户。")
        else:
            attempt.update(binding)
        client.session.trust_env = False
        client.session.cookies.clear()
        supported(client.call("GET", "/health", public=True))
        if not retry:
            balance = client.call("GET", "/balance")
            value = balance.get("available_pages")
            check(balance.get("unit") == "ppt_page_credit" and type(value) is int and value >= n,
                  "可用页额度不足或无法核对余额，未上传。")
        # A dropped response can mean the balance already changed. Recover using the
        # same account and key, even when the remaining balance is now below n.
        if not retry:
            write(path, attempt)
        job = attempt.get("job_id")
        try:
            if job is not None:
                check(isinstance(job, str) and JOB_ID.fullmatch(job), "原回执编号异常。")
                reply = client.call("GET", "/jobs/" + job)
            else:
                reply = client.call("POST", "/uploads",
                                    headers={"Idempotency-Key": key, "X-PPT-Job-Mode": MODE},
                                    files={"material": (f"{n}.zip", data, "application/zip")})
                if isinstance(reply, dict) and isinstance(reply.get("job_id"), str) and JOB_ID.fullmatch(reply["job_id"]):
                    attempt["job_id"] = reply["job_id"]
                    write(path, attempt)
        except HTTPFailure as exc:
            if not job and not retry and exc.status_code in (400, 401, 402, 403, 413, 415, 422):
                path.unlink()
                if exc.status_code == 402:
                    raise ValueError("可用页额度不足，服务器未受理本单。") from None
                raise ValueError(f"服务器拒绝本次 ZIP 提交（HTTP {exc.status_code}），请核对文件或凭据。") from None
            raise ValueError(UNCERTAIN) from None
        except (requests.RequestException, OSError, ValueError):
            raise ValueError(UNCERTAIN) from None
        check(isinstance(reply, dict), UNCERTAIN)
        order = receipt(reply, record, attempt, len(data))
        write(root/"order.json", order)
        return order
