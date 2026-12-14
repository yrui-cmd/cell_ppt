"""Synthetic numbered manuscripts and local evidence only."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

import pymupdf as pdf
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import page_roles as roles
import build_evidence as evidence
import build_zip as pack


def manuscript(types):
    count = len(types)
    return f"总页数：{count} 页\n" + "".join(
        f"第 {n} 页 / 共 {count} 页　{kind}｜示例主题\n这是第{n}页的示例口播。\n"
        for n, kind in enumerate(types, 1))


class PageRoles(unittest.TestCase):
    def test_default_13_and_explicit_totals(self):
        self.assertEqual(roles.plan(), ["封面", "目录"] + ["正文"] * 10 + ["致谢"])
        self.assertEqual(roles.plan(10), ["封面", "目录"] + ["正文"] * 7 + ["致谢"])
        self.assertEqual(roles.plan(4, ["目录"]), ["封面","正文","正文","致谢"])
        with self.assertRaises(ValueError):
            roles.plan(3)

    def test_explicit_10_includes_seven_content_pages(self):
        _, result = roles.speech_outline(manuscript(["首页", "目录页"] + ["正文"] * 6 + ["结论", "感谢页"]))
        self.assertEqual(result, ["封面", "目录"] + [None] * 7 + ["致谢"])

    def test_no_missing_duplicate_or_misplaced_pages(self):
        for seq, reason in [
            (["正文", "目录", "结论", "致谢"], "封面"),
            (["封面", "正文", "结论", "致谢"], "目录"),
            (["封面", "目录", "正文", "结论"], "致谢"),
            (["封面", "目录", "正文", "目录", "致谢"], "目录"),
            (["封面", "结果", "目录", "致谢"], "目录"),
            (["封面", "目录", "致谢", "结论"], "致谢"),
            (["封面", "目录", "结果", "致谢基因的检测"], "致谢")]:
            with self.subTest(seq=seq), self.assertRaisesRegex(ValueError, reason):
                roles.speech_outline(manuscript(seq))

    def test_only_named_exceptions_and_total(self):
        text = manuscript(["封面", "结论", "致谢"])
        roles.speech_outline(text, ["目录"])
        roles.speech_outline(manuscript(["正文"]), ["封面","目录","致谢"])
        with self.assertRaisesRegex(ValueError, "致谢"):
            roles.speech_outline(manuscript(["封面", "正文"]), ["目录"])
        with self.assertRaisesRegex(ValueError, "总页数"):
            roles.speech_outline(text.replace("总页数：3","总页数：4"), ["目录"])
        with self.assertRaisesRegex(ValueError, "页码"):
            roles.speech_outline(text.replace("第 2 页", "第 1 页"), ["目录"])

    def test_full_workflow(self):
        for kinds, omitted in [
            (roles.plan(), ()),
            (["封面","目录"]+["正文"]*7+["致谢"], ()),
            (["封面","正文","致谢"], ("目录",))]:
            with self.subTest(kinds=kinds), TemporaryDirectory() as tmp:
                root=Path(tmp)
                n=len(kinds)
                text=root/"完整演讲稿.txt"
                text.write_text(manuscript(kinds),encoding="utf-8")
                data=root/"配材.json"
                pages=[]
                for i in range(1,n+1):
                    assets=[]
                    for j in range(6):
                        src=root/f"{i}-{j}.png"
                        pix=pdf.Pixmap(pdf.csRGB,pdf.IRect(0,0,80,50),False)
                        # Actual synthetic bar charts, not blank image placeholders.
                        pix.clear_with(255)
                        for left,height in ((8,12+i),(31,21+j),(54,36-j)):
                            pix.set_rect(pdf.IRect(left,44-height,left+14,44),(24,98,154))
                        pix.save(src)
                        assets.append(dict(kind="figure",file=src.name,label=f"示例 {i}-{j}"))
                    pages.append(dict(page=i,title="示例主题",assets=assets))
                data.write_text(json.dumps(dict(pages=pages)),encoding="utf-8")
                sheets=root/"逐页材料.pdf"
                evidence.build(text,data,sheets,omit_pages=omitted)
                with pdf.open(sheets) as book:
                    self.assertEqual(len(book),n)
                    self.assertIn("封面", book[0].get_text())
                    self.assertIn("致谢", book[-1].get_text())
                if omitted:
                    with self.assertRaisesRegex(ValueError, "目录"):
                        pack.build(sheets,root,[])
                dest, counts = pack.build(sheets,root,[],omit_pages=omitted)
                self.assertEqual(dest.name, f"{n}.zip")
                self.assertEqual(counts,[6]*n)
                with ZipFile(dest) as z:
                    self.assertEqual(z.read(f"{n}/页数.txt").decode(), str(n))
                    md=z.read(f"{n}/PPT制作.md").decode()
                    self.assertIn("第 01 页　封面",md)
                    self.assertIn(f"第 {n:02} 页　致谢",md)
                    self.assertEqual("第 02 页　目录" in md, not omitted)
                    self.assertEqual(md.count("### 演讲稿"), n)
                    for i in range(1,n+1):
                        self.assertEqual(sum(x.startswith(f"{n}/图表/{i:02}/") and not x.endswith("/") for x in z.namelist()),6)
