"""Package fourth-step evidence pages into a portable Markdown and asset archive."""
import argparse
import json
import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

import pymupdf as pdf

if __package__:
    from . import page_roles, panel_quality as quality
else:
    import page_roles
    import panel_quality as quality


def section_ranges(book):
    cover = book[0].get_text()
    count = re.search(r"PPT\s*页数\s*[：:]\s*(\d+)\s*页", cover)
    spans = re.findall(r"第\s*(\d+)\s*(?:[–—－-]\s*(\d+)\s*)?页\s*(整理后的演讲稿与配图|模板|原始材料)", cover)
    if not count or [v[2] for v in spans] != ["整理后的演讲稿与配图","模板","原始材料"]:
        raise ValueError("首页目录与第五步总册格式不匹配。")
    ranges = [(int(a)-1,int(b or a)) for a,b,_ in spans]
    a,b,c = ranges
    if (a[0]!=1 or a[1]-a[0]!=int(count[1]) or a[1]!=b[0] or b[1]!=c[0]
            or c[1]!=len(book) or any(start>=end for start,end in ranges)):
        raise ValueError("首页页数与实际分段不一致。")
    return ranges


def section_pdf(book, span, path):
    start,end = span
    with pdf.open() as dst:
        dst.insert_pdf(book,from_page=start,to_page=end-1)
        dst.save(path,garbage=3,deflate=True)
    with pdf.open(path) as check:
        if len(check)!=end-start:
            raise ValueError(f"{path.name} 页数核对失败。")


def _extract_cell(book,page,rect,images):
    matches = [i for i in images if rect.contains(pdf.Rect(i["bbox"]).tl + (0.1,0.1))
               and rect.contains(pdf.Rect(i["bbox"]).br - (0.1,0.1))]
    drawings = [d for d in page.get_drawings() if rect.intersects(d["rect"] + (-.1, -.1, .1, .1))]
    # A raster under a text/vector overlay is not the complete panel.
    overlapping = [i for i in images if rect.intersects(pdf.Rect(i["bbox"]))]
    if (len(matches)==len(overlapping)==1 and matches[0]["xref"] and not drawings
            and not page.get_textbox(rect).strip() and matches[0]["transform"][0] > 0
            and matches[0]["transform"][3] > 0 and not any(matches[0]["transform"][1:3])):
        item = book.extract_image(matches[0]["xref"])
        if not item.get("smask"):
            return item["ext"],item["image"]
        base = pdf.Pixmap(book,matches[0]["xref"])
        if base.alpha:
            base = pdf.Pixmap(base,0)
        mask = pdf.Pixmap(book,item["smask"])
        return "png",pdf.Pixmap(base,mask).tobytes("png")
    pix = page.get_pixmap(matrix=pdf.Matrix(2.5,2.5),clip=rect,alpha=False)
    if pix.is_unicolor:
        raise ValueError(f"PDF 第 {page.number+1} 页有图注但对应区域为空。")
    return "png",pix.tobytes("png")


def cell_image(book,page,rect,images,kind=None,number=1):
    ext,blob = _extract_cell(book,page,rect,images)
    if (kind is None and page.get_textbox(rect).strip()
            and not any(rect.intersects(pdf.Rect(i["bbox"])) for i in images)
            and not any(rect.intersects(d["rect"] + (-.1, -.1, .1, .1)) for d in page.get_drawings())):
        kind="native_text"
    quality.checked_image(blob,kind,f"PDF 第 {page.number+1} 页第 {number} 项")
    return ext,blob


def export_page(book,page,num,total,root):
    blocks = page.get_text("blocks")
    type_name, count = book.xref_get_key(page.xref, "CellPptPanelCount")
    if type_name != "null" and (type_name != "int" or not count.isdecimal() or int(count)>20):
        raise ValueError(f"PDF 第 {num} 页的配图数量标记有误。")
    expected = None if type_name == "null" else int(count)
    # Older PDFs always used three columns. New pages can contain one
    # wide panel, two columns (including a 2 x 2 grid) or no panel at all.
    cols = 3 if expected is None else 2 if expected == 4 else min(3,expected) or 1
    rules = [d["rect"].y0 for d in page.get_drawings()
             if d["rect"].height<1 and d["rect"].width>page.rect.width*.8]
    if expected is not None:
        divider = page.rect.height - 56 - ((expected + cols - 1)//cols)*245
        rules = [y for y in rules if abs(y-divider)<0.5]
    if len(rules)!=1:
        raise ValueError(f"PDF 第 {page.number+1} 页无法定位口播和图表的分界。")
    top = rules[0]
    header = page.get_textbox(pdf.Rect(0,0,840,68)).strip().replace("\n","")
    folio = page.get_textbox(pdf.Rect(840,0,960,68))
    speech = [b[4].strip().replace("\n","") for b in blocks if 65<b[1]<top and b[6]==0]
    if not speech or not header or re.sub(r"\s+","",folio)!=f"{num}/{total}":
        raise ValueError(f"PDF 第 {page.number+1} 页的讲稿或页码异常。")
    bands = round((page.rect.height-top-56)/245)
    folder = root/'图表'/f'{num:02d}'
    folder.mkdir(parents=True)
    md = [f"## 第 {num:02d} 页　{header}","","### 演讲稿","",*["%s\n"%s for s in speech],"### 本页图表",""]
    images = page.get_image_info(xrefs=True)
    links = [l for l in page.get_links() if l.get("uri")]
    used = 0
    units = 0
    tables = 0
    for band in range(bands):
        y = top+14+band*245
        for col in range(cols):
            x = 32+906*col/cols
            right = x+906/cols-12
            label = page.get_textbox(pdf.Rect(x,y+196,right,y+245)).strip()
            if not label:
                continue
            rect = pdf.Rect(x-.1,y-.1,right+.1,y+195.1)
            kind="table" if label.startswith("表格｜") else None
            tables += int(kind=="table")
            ext,blob = cell_image(book,page,rect,images,kind,units+1)
            units+=1
            path=folder/f'{units:02d}.{ext}'
            path.write_bytes(blob)
            text=' '.join(label.splitlines()).replace('[','\\[').replace(']','\\]')
            line=f'- [{text}](<{path.relative_to(root).as_posix()}>)'
            for link in links:
                if link["from"].contains(pdf.Point((x+right)/2,y+100)):
                    line+=f' · [原始出处](<{link["uri"]}>)'
                    used+=1
            md.append(line)
    if (units>20 or tables>1 or used!=len(links) or
            (expected is not None and units!=expected) or
            (expected is None and not units and (bands>0 or images))):
        raise ValueError(f"第 {num} 页图表数量或外部链接核对失败。")
    citation=page.get_textbox(pdf.Rect(28,page.rect.height-44,940,page.rect.height)).strip()
    if citation:
        citation=citation.replace('外部示意图可点击查看原始出处。','').strip()
        if citation: md+=['',citation]
    return md+[''],units


def count_page_folders(root, expected):
    folders = {p.name: p for p in (root / "图表").iterdir() if p.is_dir()}
    wanted = {f"{i:02d}" for i in range(1, expected + 1)}
    missing = sorted(wanted - folders.keys())
    extra = sorted(folders.keys() - wanted)
    problems = []
    for label, names in [("缺少", missing), ("多出", extra)]:
        if names:
            problems.append(f"{label}：{', '.join(names)}")
    if problems:
        raise ValueError("图表分页目录与讲稿不一致。" + "；".join(problems))
    return len(folders)


# Hard limit for the complete client ZIP, in decimal bytes.
ZIP_LIMIT = 10_000_000
# Long edge, JPEG quality, PDF embedded-image dpi, PDF JPEG quality.
# Each trial reads the original staging files, never a previous lossy encoding.
ZIP_PROFILES = (
    (1600, 91, 200, 85),
    (1152, 87, 150, 79),
    (960, 84, 120, 74),
    (830, 82, 108, 68),
    (800, 81, 100, 64),
    (730, 78, 100, 65),
    (680, 76, 96, 63),
    (600, 73, 90, 62),
    (540, 70, 86, 60),
)


def _pdf_copy(path, dpi, quality):
    """Recompress only embedded images. Preserve PDF text, vector content and pages."""
    with pdf.open(path) as src:
        if src.needs_pass or src.get_sigflags() > 0:
            return None
        if not hasattr(src, 'rewrite_images'):
            raise RuntimeError("压缩 PDF 需要带有 Document.rewrite_images 的 PyMuPDF，请安装 requirements.txt。")
        before = [(tuple(p.rect), p.get_text()) for p in src]
        src.rewrite_images(dpi_threshold=dpi+3, dpi_target=dpi, quality=quality, bitonal=False)
        data = src.tobytes(garbage=4, deflate=True, use_objstms=1)
    if len(data) >= path.stat().st_size:
        return None
    with pdf.open(stream=data, filetype='pdf') as check:
        if before != [(tuple(p.rect), p.get_text()) for p in check]:
            return None
    return data


def _panel_copy(path, edge, quality):
    """Keep original proportions, opacity and every panel. Never enlarge a panel."""
    data = path.read_bytes()
    image = pdf.Pixmap(data)
    if image.colorspace is None or image.colorspace.n not in (1, 3):
        return None
    alpha = image.alpha
    factor = min(1, edge / max(image.width, image.height))
    if factor < 1:
        dims = [float(max(1, round(dim*factor))) for dim in (image.width, image.height)]
        image = pdf.Pixmap(image, *dims)
        if image.alpha and not alpha:
            image = pdf.Pixmap(image, 0)
    # Never drop a transparent background or transcode a smaller source needlessly.
    if alpha:
        encoded, ext = image.tobytes('png'), '.png'
    else:
        encoded, ext = image.tobytes('jpeg', jpg_quality=quality), '.jpg'
    if len(encoded) >= len(data):
        return None
    return encoded, ext


def _write_archive(root, archive, profile=None):
    md = root / 'PPT制作.md'
    text = md.read_bytes()
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for path in sorted(root.rglob('*')):
            if path == md:
                continue
            target = path
            blob = None
            rel = path.relative_to(root)
            if profile and path.is_file():
                edge, quality, dpi, pdf_quality = profile
                ext = path.suffix.lower()
                if rel.parts[0] == '原始材料' and ext == '.pdf':
                    blob = _pdf_copy(path, dpi, pdf_quality)
                elif rel.parts[0] == '图表' and ext in ('.png', '.jpg', '.jpeg'):
                    candidate = _panel_copy(path, edge, quality)
                    if candidate:
                        blob, suffix = candidate
                        target = path.with_suffix(suffix)
                        if target != path:
                            old = ('(<'+rel.as_posix()+'>)').encode()
                            new = ('(<'+rel.with_suffix(suffix).as_posix()+'>)').encode()
                            if text.count(old) != 1 or target.exists():
                                raise ValueError("分图与文稿链接不是一一对应，停止打包。")
                            text = text.replace(old, new)
            name = target.relative_to(root.parent).as_posix()
            if blob is None:
                z.write(path, name)
            else:
                z.writestr(name, blob)
        z.writestr(md.relative_to(root.parent).as_posix(), text)


def check_zip_size(path):
    size = Path(path).stat().st_size
    if not 0 < size < ZIP_LIMIT:
        raise ValueError(f"ZIP 为 {size:,} 字节，须小于 10 MB。请从完整原件中进一步摘选必要材料并重新打包。")
    return size


def _compact_sources(root, plan, stage):
    """Select only from a task's temporary staging tree, never edit source paths."""
    raw = root/'原始材料'
    names = {f.name for f in raw.iterdir() if f.is_file()}
    if not isinstance(plan, dict) or set(plan)-names:
        raise ValueError("精简清单只能引用这次已打包的材料。")
    lines = []
    if not plan:
        return
    md = root/'PPT制作.md'
    text = md.read_text('utf-8')
    for path in sorted(raw.iterdir()):
        if not path.is_file() or path.name not in plan:
            continue
        spec = plan[path.name]
        if not isinstance(spec,dict) or not spec.get('sha256'):
            raise ValueError('每一项精简计划都要与原始文件摘要对应。')
        with path.open('rb') as f:
            if hashlib.file_digest(f,'sha256').hexdigest()!=spec['sha256']:
                raise ValueError("精简清单中的原始材料已变化，请重新核对引用。")
        if spec.get('unused') is True or (stage=='index' and spec.get('index_only') is True):
            # Only entries explicitly marked as redundant by the agent are eligible.
            note = spec.get('source_note','').strip()
            if not note or '\n' in note or '\r' in note:
                raise ValueError("须为省略的材料保留出处和用途。")
            ref = quote('原始材料/'+path.name,safe='/')
            old = f'- [{path.name}](<{ref}>)'
            if old not in text:
                old = f'- [{path.name}](<原始材料/{path.name}>)'
            if old not in text and path.name=='原始材料.pdf':
                old = '[完整原始材料](原始材料/原始材料.pdf)'
            if old not in text:
                raise ValueError("未找到需要更新的原始材料链接。")
            text = text.replace(old,f'- {path.name}（仅保留出处）　{note}',1)
            path.unlink()
            continue
        keep = spec.get('keep_pages')
        if keep is None:
            continue
        if path.suffix.lower()!='.pdf':
            raise ValueError("只有原始 PDF 可以按页摘录。")
        with pdf.open(path) as src:
            full = len(src)
            core = spec.get('key_pages',keep)
            for seq in (keep,core):
                if not isinstance(seq,list) or not seq or any(type(i) is not int or not 1<=i<=full for i in seq) or seq!=sorted(set(seq)):
                    raise ValueError("原始 PDF 页码须从 1 起，递增、不重复且不越界。")
            if not set(core).issubset(keep):
                raise ValueError("必须保留所有关键页。")
            selected = keep if stage=='selected' else core
            if len(selected)==full:
                continue
            if src.needs_pass or src.get_sigflags()>0:
                raise ValueError("加密或签名 PDF 请保留完整文件或另备摘录。")
            before = [(tuple(src[i-1].rect),src[i-1].get_text()) for i in selected]
            src.select([i-1 for i in selected])
            data = src.tobytes(garbage=4,deflate=True,use_objstms=1)
        with pdf.open(stream=data,filetype='pdf') as result:
            if before != [(tuple(p.rect),p.get_text()) for p in result]:
                raise ValueError("保留页的文字或尺寸不一致。")
        path.write_bytes(data)
        if path.name=='原始材料.pdf':
            text=text.replace('[完整原始材料](原始材料/原始材料.pdf)','[原始材料摘录](原始材料/原始材料.pdf)')
        lines.append(f"- {path.name} 摘录自原 PDF 第 "+'、'.join(map(str,selected))+f" 页（原共 {full} 页）。")
    if lines:
        marker = '## 第 01 页'
        note = '\n'.join(lines)+'\n\n'
        text = text.replace(marker,note+marker,1) if marker in text else note+text
    md.write_text(text,encoding='utf-8')


def _build_limited_archive(root, archive, source_plan=None):
    _write_archive(root, archive)
    initial = archive.stat().st_size
    if initial >= ZIP_LIMIT:
        start = 0 if initial < 30_000_000 else (1 if initial < 70_000_000 else 3)
        # Keep the staging tree intact. Every smaller selection starts from the same inputs.
        stages = ['full']
        if source_plan:
            stages = ['selected']
            if any(p.get('key_pages') and p.get('key_pages')!=p.get('keep_pages') for p in source_plan.values()):
                stages.append('key')
            if any(p.get('index_only') is True for p in source_plan.values()):
                stages.append('index')
        for stage in stages:
            active = root
            if stage!='full':
                raw = root/'原始材料'
                active = archive.parent/('sources-'+stage)/root.name
                active.mkdir(parents=True, exist_ok=False)
                shutil.copytree(raw,active/'原始材料')
                for item in root.iterdir():
                    if item==raw:
                        continue
                    if item.is_dir():
                        shutil.copytree(item,active/item.name)
                    else:
                        shutil.copyfile(item,active/item.name)
                _compact_sources(active,source_plan,stage)
                _write_archive(active,archive)
                if archive.stat().st_size<ZIP_LIMIT:
                    root=active
                    break
            # Try leaner sources before reducing evidence below 730 px.
            profiles = ZIP_PROFILES[start:] if stage==stages[-1] else ZIP_PROFILES[start:6]
            for profile in profiles:
                _write_archive(active, archive, profile)
                if archive.stat().st_size < ZIP_LIMIT:
                    break
            if archive.stat().st_size < ZIP_LIMIT:
                root=active
                break
    check_zip_size(archive)

    with zipfile.ZipFile(archive) as z:
        if z.testzip() is not None:
            raise ValueError("压缩包完整性核对失败。")
        names = set(z.namelist())
        if len(names) != len(z.infolist()):
            raise ValueError("压缩包内含重名文件。")
        md = z.read(root.name+'/PPT制作.md').decode('utf-8')
        refs = re.findall(r'\]\(<(图表/[^>]+)>\)', md)
        panels = {n for n in names if n.startswith(root.name+'/图表/') and not n.endswith('/')}
        if len(refs) != len(panels) or {root.name+'/'+ref for ref in refs} != panels:
            raise ValueError("压缩后的分图链接与文件不一致。")
        if len(panels) != sum(p.is_file() for p in (root/'图表').rglob('*')):
            raise ValueError("压缩过程中图表数量发生变化。")
        if any(folder.relative_to(root.parent).as_posix()+'/' not in names
               for folder in (root/'图表').iterdir() if folder.is_dir()):
            raise ValueError("压缩后缺少分页图表目录。")
        for subdir in ('原始材料', '模板'):
            for entry in (root/subdir).rglob('*'):
                if entry.is_file() and entry.relative_to(root.parent).as_posix() not in names:
                    raise ValueError("压缩后缺少原始材料或模板。")



def build(source,out,originals,template_files=(),source_plan=None,*,omit_pages=()):
    out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp, pdf.open(source) as book:
        if re.search(r"PPT\s*页数\s*[：:]", book[0].get_textbox(pdf.Rect(0,0,1100,160))):
            pages,tpl,raw=section_ranges(book)
        else:
            pages,tpl,raw=(0,len(book)),None,None
        n=pages[1]-pages[0]
        roles = [page_roles.role(book[i].get_textbox(pdf.Rect(0, 0, 840, 68)).replace("\n", ""))
                 for i in range(*pages)]
        page_roles.check_roles(roles, omit_pages)
        root=Path(tmp)/'staging'
        templates=root/'模板'
        templates.mkdir(parents=True)
        sources=root/'原始材料'
        sources.mkdir()
        md=['# PPT制作','',f'**PPT页数：{n}页**','','每一节对应一页 PPT。按编号逐页制作，标出的封面、目录、致谢各自占一页，已计入总页数。先读讲稿，按需打开同页图表。','']
        if not template_files:
            if tpl and (tpl[1]-tpl[0]>1 or book[tpl[0]].get_contents()):
                section_pdf(book,tpl,templates/'模板.pdf')
                md+=['[模板](模板/模板.pdf)','']
            else:
                md+=['本次未指定模板。','']
        if raw:
            section_pdf(book,raw,sources/'原始材料.pdf')
            md+=['[完整原始材料](原始材料/原始材料.pdf)','']
        for directory, files in [(templates,template_files),(sources,originals)]:
            for path in files:
                target=directory/path.name
                if target.exists():
                    raise ValueError(f"附件重名：{path.name}")
                shutil.copyfile(path,target)
                md.append(f'- [{path.name}](<{quote(target.relative_to(root).as_posix(),safe="/")}>)')
        md.append('')
        counts=[]
        for i,index in enumerate(range(*pages),1):
            lines,count=export_page(book,book[index],i,n,root)
            md.extend(lines)
            counts.append(count)
        actual = count_page_folders(root, n)
        dest = out / f"{actual}.zip"
        if dest.resolve() in [p.resolve() for p in [source, *originals, *template_files]]:
            raise ValueError("输出路径与输入冲突。")
        root = root.rename(Path(tmp) / str(actual))
        (root / "页数.txt").write_text(str(actual), encoding="utf-8")
        (root/'PPT制作.md').write_text('\n'.join(md)+'\n','utf-8')
        archive=Path(tmp)/'output.zip'
        _build_limited_archive(root,archive,source_plan)
        os.replace(archive,dest)
    return dest,counts


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('--out-dir',type=Path,required=True)
    parser.add_argument('--original',type=Path,nargs='+',default=[])
    parser.add_argument('--template',type=Path,nargs='+',default=[])
    parser.add_argument('--source-plan',type=Path,help='超限时按清单保留原始 PDF 的相关页，完整原件留在本地')
    page_roles.add_page_options(parser)
    args = parser.parse_args()
    plan=json.loads(args.source_plan.read_text('utf-8-sig')) if args.source_plan else None
    target,counts=build(args.source,args.out_dir,args.original,args.template,plan,omit_pages=args.omit_page)
    print(f"{target}（{len(counts)} 页，{sum(counts)} 个图表，{check_zip_size(target):,} 字节）")
