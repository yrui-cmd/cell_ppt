"""Shared page-role checks for speech, evidence and the portable slide package."""
import argparse
from pathlib import Path
import re

DEFAULT_TOTAL = 13
HEADER = re.compile(r"(?m)^[ \t]*第[ \t　]*(\d+)[ \t　]*页[ \t　]*[/／][ \t　]*共[ \t　]*(\d+)[ \t　]*页([^\r\n]*)")
ALIASES = {
    "封面": ("封面", "首页", "封面页", "标题页", "扉页", "cover", "title slide"),
    "目录": ("目录", "目录页", "汇报目录", "汇报提纲", "提纲", "大纲", "contents", "agenda", "outline"),
    "致谢": ("致谢", "感谢", "感谢页", "致谢页", "结束页", "谢谢", "谢谢大家", "感谢聆听",
           "谢谢聆听", "感谢各位聆听", "致谢与问答", "感谢与答疑", "thank you", "thanks", "acknowledgements", "acknowledgments"),
}


def role(label):
    # Only a page role or an exact heading counts. Never match a word in body text.
    first = re.split(r"[｜|：:—·]", label.strip(" \t　:：|｜—"), maxsplit=1)[0]
    key = re.sub(r"\s+", "", first.rstrip(" ！!。")).casefold()
    return next((k for k, aliases in ALIASES.items()
                 if any(key == name.replace(" ", "") for name in aliases)), None)


def check_roles(roles, omit_pages=()):
    if not isinstance(omit_pages, (list, tuple)) or any(k not in ALIASES for k in omit_pages):
        raise ValueError("只可按明确要求省略封面、目录或致谢。")
    if not roles:
        raise ValueError("缺少 PPT 页面。")
    expected = {k: len(roles) if k == "致谢" else 1 for k in ALIASES if k not in omit_pages}
    if "目录" in expected and "封面" in expected:
        expected["目录"] = 2
    for k in ALIASES:
        positions = [i for i, actual in enumerate(roles, 1) if actual == k]
        if k in omit_pages:
            if positions:
                raise ValueError(f"已指定省略{k}，但第 {positions[0]} 页仍标为{k}。")
            continue
        if len(positions) != 1:
            raise ValueError(f"{k}须独立占 1 页，当前有 {len(positions)} 页。请核对页头和总页数。")
        if positions[0] != expected[k]:
            raise ValueError(f"{k}应在第 {expected[k]} 页，当前在第 {positions[0]} 页。")


def plan(total=DEFAULT_TOTAL, omit_pages=()):
    first = [kind for kind in ("封面", "目录") if kind not in omit_pages]
    last = [] if "致谢" in omit_pages else ["致谢"]
    count = total - len(first) - len(last)
    if count < 1:
        raise ValueError("指定总数无法容纳辅助页和正文，请确认总数或要合并的辅助页。")
    pages = first + ["正文"] * count + last
    check_roles(pages, omit_pages)
    return pages


def speech_outline(body, omit_pages=()):
    headers = list(HEADER.finditer(body))
    total = len(headers)
    if not total or any(int(h[1]) != i or int(h[2]) != total for i, h in enumerate(headers, 1)):
        raise ValueError("请从第 1 页起连续标注讲稿页码，分母须等于实际总页数。")
    declared = re.search(r"(?m)^\s*(?:PPT\s*)?总页数\s*[：:]\s*(\d+)", body[:headers[0].start()])
    if declared and int(declared[1]) != total:
        raise ValueError("讲稿首页声明的总页数与实际页数不一致。")
    roles = [role(h[3]) for h in headers]
    check_roles(roles, omit_pages)
    return headers, roles


def marked_title(title, kind, page):
    current = role(title)
    if current and current != kind:
        raise ValueError(f"第 {page} 页的标题与讲稿用途不一致。")
    if kind and not current:
        return f"{kind}｜{title}"
    return title


def add_page_options(parser):
    parser.add_argument("--omit-page", action="append", choices=tuple(ALIASES), default=[],
                        help="仅用于客户明确省略或合并的辅助页，每项单独传一次。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("speech", type=Path, nargs="?")
    mode.add_argument("--plan", action="store_true", help="按默认 13 页或指定的总数安排页序")
    parser.add_argument("--total", type=int, help="客户指定或已确认的实际总页数")
    add_page_options(parser)
    args = parser.parse_args()
    try:
        if args.plan:
            pages = plan(DEFAULT_TOTAL if args.total is None else args.total, args.omit_page)
            for number, kind in enumerate(pages, 1):
                print(f"第 {number} 页 / 共 {len(pages)} 页　{kind}")
            raise SystemExit(0)
        headers, roles = speech_outline(args.speech.read_text("utf-8-sig"), args.omit_page)
        if args.total is not None and len(headers) != args.total:
            raise ValueError("讲稿与已确认的总页数不一致。")
        print(f"共 {len(roles)} 页，其中封面、目录和致谢合计 {sum(bool(r) for r in roles)} 页。")
    except ValueError as exc:
        parser.error(str(exc))
