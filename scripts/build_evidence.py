"""Build one evidence page per numbered speech page. Requires PyMuPDF."""
import argparse
import json
import html
import hashlib
import math
import os
import re
import tempfile
from pathlib import Path

import pymupdf as pdf

if __package__:
    from . import page_roles, panel_quality as quality
else:
    import page_roles
    import panel_quality as quality


def draw_text(page, rect, value, size):
    for points in range(size, 11, -1):
        shape = page.new_shape()
        left = shape.insert_textbox(rect, value, fontsize=points, fontname="china-s",
                                    color=(0.10, 0.17, 0.19))
        if left >= 0:
            shape.commit()
            return
    raise ValueError(f"第 {page.number + 1} 页文字超出区域，请精简或调整。")


def place_asset(page, area, item, base):
    path = base / item["file"]
    if path.suffix.lower() != ".pdf":
        if item.get("_crop") is not None:
            page.insert_image(area, stream=item["_crop"], keep_proportion=True)
        else:
            page.insert_image(area, filename=str(path), keep_proportion=True)
        return
    with pdf.open(path) as src:
        idx = item["page"] - 1
        if not 0 <= idx < len(src):
            raise ValueError(f"来源页码越界：{path.name}")
        source_page = src[idx]
        if source_page.rotation:
            raise ValueError(f"请先在工作副本中规范页面旋转：{path.name}")
        clip = pdf.Rect(item.get("clip", source_page.rect))
        if clip.is_empty or not source_page.rect.contains(clip):
            raise ValueError(f"裁剪超出原图：{path.name}")
        page.show_pdf_page(area, src, idx, clip=clip, keep_proportion=True)


def check_assets(page_number, assets):
    if not isinstance(assets, list):
        raise ValueError(f"第 {page_number} 页的图表须为列表。没有图表时请写 []。")
    if len(assets) > 20:
        raise ValueError(f"第 {page_number} 页有 {len(assets)} 个图表，每页最多 20 个。")
    kinds = [a.get("kind") for a in assets]
    if any(kind not in ("figure", "table") for kind in kinds):
        raise ValueError(f"请标明第 {page_number} 页每个图表的 kind：figure 或 table。")
    if kinds.count("table") > 1:
        raise ValueError(f"第 {page_number} 页有 {kinds.count('table')} 张表，最多 1 张。")
    for asset in assets:
        if asset.get("source_url") and not asset.get("supports", "").strip():
            raise ValueError(f"第 {page_number} 页的网络素材缺少对应的讲稿句子。")


def choose(row, number, item, base):
    # Alternatives are independent, pre-matched assets, never inherited labels or sources.
    reasons = []
    only_decoration = True
    where = f"第 {row['page']} 页第 {number} 项"
    for k,candidate in enumerate([item, *item.get("alternatives", [])]):
        original = (candidate.get("clip") or candidate.get("clip_px") or [])
        if candidate.get("kind") != item["kind"]:
            raise ValueError(f"{where}的备选项类别需与原项一致。")
        if candidate is not item:
            if not all(str(candidate.get(k) or "").strip() for k in ("file","source_id","supports","label")):
                raise ValueError(f"{where}的备选项须独立标出原件、出处、对应句子和图注。")
            if (candidate["supports"].strip() not in row["spoken"]
                    or (item.get("supports") and candidate["supports"].strip()!=item["supports"].strip())):
                raise ValueError(f"{where}的备选图与原讲稿句子不一致。")
        try:
            candidate["_crop"] = quality.inspect_asset(candidate, base)
            new = candidate.get("clip") or candidate.get("clip_px") or []
            if k or new != original:
                row.setdefault("_repairs",[]).append(dict(page=row["page"],item=number,
                    alternative=k, source_id=candidate.get("source_id",""), original=original, final=new))
            return candidate
        except quality.Reject as exc:
            only_decoration &= isinstance(exc, quality.Decoration)
            reasons.append(str(exc))
    if only_decoration:
        row.setdefault("_repairs", []).append(dict(page=row["page"], item=number,
            source_id=item.get("source_id",""), excluded="装饰框或进度条，已保留讲稿"))
        return None
    raise quality.Reject(where + "：" + "；".join(dict.fromkeys(reasons)) +
                         " 请从原件重裁或更换与讲稿匹配的图表，再重新核对。")


def build(speech, manifest, output, *, omit_pages=()):
    body = speech.read_text("utf-8-sig")
    headers, roles = page_roles.speech_outline(body, omit_pages)
    rows = json.loads(manifest.read_text("utf-8-sig"))["pages"]
    n = len(rows)
    if n != len(headers) or [r["page"] for r in rows] != list(range(1, n + 1)):
        raise ValueError("讲稿和配材清单的页码或总页数不一致。")
    inputs = {speech.resolve(), manifest.resolve()}
    inputs.update((manifest.parent / a["file"]).resolve()
                  for r in rows for item in r["assets"]
                  for a in [item, *item.get("alternatives", [])] if a.get("file"))
    if output.resolve() in inputs:
        raise ValueError("输出不能覆盖输入。")
    problems = []
    for i, (header, row) in enumerate(zip(headers, rows)):
        end = headers[i+1].start() if i+1 < n else len(body)
        row["title"] = page_roles.marked_title(row["title"], roles[i], i + 1)
        text = body[header.end():end]
        text = re.sub(r"(?m)^\s*\[原文，不朗读\].*$", "", text)
        # Bracketed directions are not part of the spoken script.
        row["spoken"] = re.sub(r"\[[^\]\n]*\]", "", text).strip()
        if not row["spoken"]:
            raise ValueError(f"第 {i+1} 页缺演讲稿。")
        check_assets(i+1, row["assets"])
        chosen = []
        row["_repairs"] = []
        for j,a in enumerate(row["assets"],1):
            try:
                candidate = choose(row,j,a,manifest.parent)
                if candidate is not None:
                    chosen.append(candidate)
            except quality.Reject as exc:
                problems.append(str(exc))
        row["assets"]=chosen
    if problems:
        raise quality.Reject("\n".join(problems))
    seen_sources = {}
    seen_files = {}
    for row in rows:
        for asset in row["assets"]:
            path = manifest.parent / asset["file"]
            source = asset.get("source_id", "").strip()
            digest = hashlib.sha256(path.read_bytes()).digest()
            clip = (asset.get("page"), tuple(asset.get("clip", []))) if path.suffix.lower() == ".pdf" else ()
            if asset.get("_crop") is not None:
                digest = hashlib.sha256(asset["_crop"]).digest()
            key = (digest, clip)
            previous = seen_sources.get(source) or seen_files.get(key)
            if previous:
                raise ValueError(f"第 {row['page']} 页的图表已在第 {previous} 页使用。")
            if source:
                seen_sources[source] = row["page"]
            seen_files[key] = row["page"]
    with pdf.open() as doc:
        for row in rows:
            assets = row["assets"]
            cols = min(3, len(assets)) or 1
            if len(assets) == 4:
                cols = 2
            bands = math.ceil(len(assets) / cols)
            # Grow the sheet for longer speeches or larger evidence collections.
            top = max(300, 115 + math.ceil(len(row["spoken"]) / 45) * 25 + 12 * row["spoken"].count("\n"))
            width, height = 960, top + 56 + bands * 245
            page = doc.new_page(width=width, height=height)
            # The ZIP reader needs to distinguish one wide panel from two or
            # three adjacent panels. Store no source paths or customer text.
            doc.xref_set_key(page.xref, "CellPptPanelCount", str(len(assets)))
            page.draw_rect(pdf.Rect(0, 0, width, 6), fill=(0.08, .36, .36), overlay=False)
            draw_text(page, pdf.Rect(32,20,840,67), row["title"], 27)
            draw_text(page, pdf.Rect(844,25,950,68), f"{row['page']} / {n}", 15)
            paragraphs = [html.escape(line.strip()) for line in row["spoken"].splitlines() if line.strip()]
            content = "".join(f"<p>{line}</p>" for line in paragraphs)
            remaining, scale = page.insert_htmlbox(pdf.Rect(32,72,928,top-8), content,
                css="* {font-family: sans-serif; color: #182c32} p {font-size: 17pt; line-height: 1.45; margin: 0 0 6pt}",
                scale_low=.75)
            if remaining < 0:
                raise ValueError(f"第 {row['page']} 页演讲稿超出区域。")
            page.draw_line((32,top),(928,top), color=(.67,.76,.76))
            for j, item in enumerate(assets):
                y = top + 14 + (j // cols) * 245
                left = 32 + (j % cols) * 906 / cols
                right = left + 906 / cols - 12
                place_asset(page, pdf.Rect(left,y,right,y+195), item, manifest.parent)
                prefix = "表格｜" if item["kind"] == "table" else ""
                caption = html.escape(prefix + item["label"]).replace("\n", "<br>")
                remaining, _ = page.insert_htmlbox(
                    pdf.Rect(left, y+198, right, y+243), caption,
                    css="* {font-family:sans-serif; font-size:12pt; line-height:1.12;color:#234142}",
                    scale_low=.68)
                if remaining < 0:
                    raise ValueError(f"第 {page.number + 1} 页图注过长。")
                if item.get("source_url"):
                    page.insert_link({"kind": pdf.LINK_URI, "uri": item["source_url"],
                                      "from": pdf.Rect(left, y, right, y+243)})
            if row.get("citation"):
                draw_text(page,pdf.Rect(32,height-39,928,height-4),row["citation"],13)
        output.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output.parent,suffix=".pdf",delete=False) as handle:
            tmp = Path(handle.name)
        try:
            doc.subset_fonts()
            doc.save(tmp,garbage=4,deflate=True)
            with pdf.open(tmp) as result:
                if len(result)!=n:
                    raise ValueError("生成的 PDF 页数有误。")
            os.replace(tmp,output)
            return [entry for row in rows for entry in row["_repairs"]]
        finally:
            tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("speech","manifest","output"):
        parser.add_argument(arg,type=Path)
    page_roles.add_page_options(parser)
    args = parser.parse_args()
    changes=build(args.speech,args.manifest,args.output,omit_pages=args.omit_page)
    if changes:
        print(json.dumps({"选图检查记录": changes},ensure_ascii=False))
