"""Prepare a ZIP or legacy PDF locally and record explicit approval for that version."""
import argparse
import json
import os
import re
import tempfile
from pathlib import Path
import fitz
from handoff import MATERIAL, TRANSPORT_INDEX, check, inspect, sha
from transfer import write, read, order_lock


def prepare(args):
    root = args.root
    check(not (root/'order.json').exists(), '已有订单，请沿用原订单或使用独立目录。')
    with fitz.open(args.pages) as pages, fitz.open() as doc:
        n = len(pages)
        cover = doc.new_page()
        cover.insert_text((32,54), f'PPT 总页数：{n} 页', fontname='china-s', fontsize=24)
        cover.insert_text((32,97), '模板：' + ('指定模板' if args.template else '未指定'), fontname='china-s')
        cover.insert_textbox(fitz.Rect(32,130,550,790),args.brief,fontname='china-s',fontsize=14)
        sections = []
        def section(name, start):
            sections.append(dict(name=name,first=start,last=len(doc)))
        section('问答',1)
        if args.template:
            with fitz.open(args.template) as t:
                doc.insert_pdf(t)
        else:
            doc.new_page()
        section('模板',2)
        start = len(doc)+1
        sources = []
        for src in args.sources:
            first = len(doc)+1
            with fitz.open(src) as part:
                doc.insert_pdf(part)
            sources.append(dict(name=src.name,first=first,last=len(doc),sha256=sha(src)))
        section('资料',start)
        content_start = len(doc)+1
        records = []
        for i,p in enumerate(pages,1):
            title = p.get_textbox(fitz.Rect(0,0,840,68)).strip().replace('\n','')
            check(re.sub(r'\s+','',p.get_textbox(fitz.Rect(840,0,960,68)))==f'{i}/{n}' and title,'逐页材料页码或标题错误')
            p.insert_text((32,15),f'#第{i}页：',fontname='china-s',fontsize=9,overlay=False)
            records.append(dict(number=i,title=title,first=len(doc)+i,last=len(doc)+i))
        doc.insert_pdf(pages)
        section('PPT内容',content_start)
        doc.set_toc([[1,x['name'],x['first']] for x in sections])
        index=dict(schema=2,page_count=n,material_start=start,content_start=content_start,
                   sections=sections,sources=sources,content_pages=records)
        doc.embfile_add(TRANSPORT_INDEX,json.dumps(index,ensure_ascii=False).encode())
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            doc.save(Path(tmp)/MATERIAL,garbage=3,deflate=True)
            bundle=inspect(tmp)
            (root/'approval.json').unlink(missing_ok=True)
            os.replace(Path(tmp)/MATERIAL,root/MATERIAL)
        write(root/'pending.json',dict(sha256=bundle['sha256'],credits=n))
        print(f'## PPT 共 {n} 页\n\n| 页码 | 页面安排 |\n|---|---|')
        for item in records:
            title = item["title"].replace("|", "｜")
            print(f"| {item['number']:02d} | {title} |")
        print("\n**是否同意按这版安排上传？**")


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    commands=parser.add_subparsers(dest='action',required=True)
    pre=commands.add_parser('prepare')
    pre.add_argument('root',type=Path)
    pre.add_argument('pages',type=Path)
    pre.add_argument('--sources',type=Path,nargs='+',required=True)
    pre.add_argument('--template',type=Path)
    pre.add_argument('--brief',required=True)
    confirm=commands.add_parser('approve')
    confirm.add_argument('root',type=Path)
    confirm.add_argument('--reply',required=True)
    confirm.add_argument('--thread-id',default=os.getenv('CODEX_THREAD_ID'))
    review=commands.add_parser('prepare-zip')
    review.add_argument('root',type=Path)
    review.add_argument('archive',type=Path)
    approve=commands.add_parser('approve-zip')
    approve.add_argument('root',type=Path)
    approve.add_argument('--charge-pages',required=True,type=int)
    approve.add_argument('--reply',required=True)
    for command in (review, approve):
        command.add_argument('--thread-id',default=os.getenv('CODEX_THREAD_ID'))
    args=parser.parse_args()
    args.root.mkdir(parents=True,exist_ok=True)
    with order_lock(args.root/'order.lock'):
        if args.action in ('prepare-zip', 'approve-zip'):
            import zip_submit
            try:
                if args.action=='prepare-zip':
                    print(zip_submit.prepare(args.root,args.archive,args.thread_id))
                else:
                    zip_submit.approve(args.root,args.thread_id,args.reply,args.charge_pages)
            except (ValueError,OSError,KeyError,TypeError) as exc:
                parser.exit(1, (str(exc) if type(exc) is ValueError else '本地核对失败，请检查原目录和材料。')+'\n')
            raise SystemExit(0)
        check(not (args.root/'zip-attempt.json').exists(), '已有 ZIP 提交记录，请核对原单。')
        if args.action=='prepare':
            prepare(args)
        else:
            pending=read(args.root/'pending.json')
            bundle=inspect(args.root)
            check(args.thread_id and args.reply.strip() and pending['sha256']==bundle['sha256']
                  and pending['credits']==bundle['credits'],'无法核对当前确认版本')
            write(args.root/'approval.json',dict(**pending,approved=True,thread_id=args.thread_id,
                                                customer_confirmation=args.reply))
