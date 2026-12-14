"""Synthetic evidence: text, clipped originals, annotated figures and table structure."""

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import json
import sys
import os
import unittest
from unittest.mock import patch

import pymupdf as pdf
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import panel_quality as quality
import build_evidence as ev
import build_zip as pack
import zip_submit


def panel(kind, n=0):
    with pdf.open() as book:
        p = book.new_page(width=460, height=280)
        if kind == "card":
            p.insert_text((174, 36), "观察项目", fontname="china-s", fontsize=26)
            p.draw_line((15, 47), (445, 47))
            p.draw_polyline([(40, 78), (8, 78), (8, 258), (42, 258)])
            p.draw_line((8, 160), (123, 160))
            for y, t in [(92, "读数一组"), (166, "指标类别"), (258, "样本数量及平均测量值")]:
                p.insert_text((200 - 10 * len(t), y), t, fontname="china-s", fontsize=20)
        elif kind == "body":
            for line in range(8):
                p.insert_text(
                    (40, 40 + line * 27),
                    "Figure caption without image or experimental data",
                    fontsize=15,
                )
        elif kind == "table":
            for i in range(3):
                for j in range(3):
                    p.insert_text(
                        (30 + i * 128, 44 + 68 * j), str(i + 1 + 10 * j) + ".25", fontsize=16
                    )
        else:
            p.insert_text((86, 34), "Example: two independent groups", fontsize=17)
            if kind == "flow":
                for x in [25, 265]:
                    p.draw_rect((x, 90, x + 145, 154))
                    p.insert_text((x + 20, 125), "Sample", fontsize=17)
                p.draw_line((170, 122), (265, 122))
                p.draw_polyline([(245, 111), (265, 122), (245, 133)], width=2)
            else:
                p.draw_line((50, 60), (50, 220))
                p.draw_line((50, 220), (408, 220))
                p.insert_text((110, 252), "Distance (mm)", fontsize=16)
                if kind == "bars":
                    for x in [90, 184, 272]:
                        p.draw_rect((x, 148 - x / 4, x + 33, 218), fill=(0, 0.4, 0.8))
                else:
                    p.draw_polyline([(55, 180), (144, 92 + n * 10), (220, 158), (360, 74)], width=3)
        return p.get_pixmap().tobytes("png")


class PanelTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)

    def test_words_and_brackets_are_not_a_figure_or_table(self):
        for kind in ["figure", "table", None]:
            with self.subTest(kind=kind), self.assertRaises(quality.Reject):
                quality.check_image(panel("card"), kind)

    def test_raster_caption_rejected(self):
        with self.assertRaises(quality.Reject):
            quality.check_image(panel("body"), "figure")

    def test_text_on_science_figures_kept(self):
        for kind in ["flow", "bars", "line"]:
            with self.subTest(kind=kind):
                quality.check_image(panel(kind), "figure")
        quality.check_image(panel("table"), "table")

    def test_plain_pdf_not_exported_as_six_figures(self):
        with pdf.open() as doc:
            p = doc.new_page(width=960, height=846)
            p.insert_text((32, 45), "Presentation")
            p.insert_text((856, 45), "1/1")
            p.insert_text((32, 110), "Spoken text.")
            p.draw_line((32, 300), (928, 300))
            for k in range(6):
                x = 32 + (k % 3) * 302
                y = 314 + (k // 3) * 245
                p.insert_text((x + 10, y + 50), f"Only paragraph text {k+1}.")
                p.insert_text((x + 10, y + 215), f"Caption {k+1}")
            with self.assertRaisesRegex(quality.Reject, "第 1 页第 1 项"):
                pack.export_page(doc, p, 1, 1, self.base)
        self.assertFalse(list(self.base.rglob("*.png")))

    def test_original_annotation_rendered_with_image(self):
        with pdf.open() as doc:
            p = doc.new_page(width=460, height=280)
            p.insert_image(p.rect, stream=panel("line"))
            p.insert_text((8, 16), "A", fontsize=14)
            _, data = pack.cell_image(doc, p, p.rect, p.get_image_info(xrefs=True))
            self.assertEqual(data, p.get_pixmap(matrix=pdf.Matrix(2.5, 2.5)).tobytes("png"))

    def test_straight_vector_annotation_kept(self):
        with pdf.open() as doc:
            p = doc.new_page(width=460, height=280)
            p.insert_image(p.rect, stream=panel("line"))
            p.draw_line((250, 260), (330, 260), width=3)
            _, data = pack.cell_image(doc, p, p.rect, p.get_image_info(xrefs=True))
            self.assertEqual(data, p.get_pixmap(matrix=pdf.Matrix(2.5, 2.5)).tobytes("png"))

    def source(self):
        rgb = np.full((400, 600, 3), 255, np.uint8)
        rgb[70:320, 80:380] = [50, 120, 200]
        rgb[110:195, 170:250] = [244, 212, 45]
        rgb[50:313, 414:590] = [192, 18, 51]
        rgb[360:394, 85:288] = 0
        return rgb

    def test_extend_cropped_sides_from_source(self):
        rgb = self.source()
        box = quality.repair(rgb, (86, 77, 372, 312))
        self.assertEqual(box, (79, 69, 381, 321))

    def test_remove_partial_neighbours_and_preserve_source(self):
        rgb = self.source()
        src = self.base / "source.png"
        Image.fromarray(rgb).save(src)
        old = src.read_bytes()
        asset = dict(file=src.name, kind="figure", clip_px=[75, 64, 420, 362])
        data = quality.inspect_asset(asset, self.base)
        cropped = quality.bitmap(data)
        self.assertTrue(np.array_equal(cropped[6:256, 5:305], rgb[70:320, 80:380]))
        self.assertFalse((cropped == [192, 18, 51]).all(axis=2).any())
        self.assertFalse((cropped == 0).all(axis=2).any())
        self.assertEqual(src.read_bytes(), old)

    def test_pdf_repair_updates_actual_clip(self):
        src = self.base / "source.pdf"
        with pdf.open() as d:
            p = d.new_page(width=600, height=400)
            p.draw_rect((80, 70, 380, 320), fill=(0.25, 0.41, 0.9))
            p.draw_circle((210, 129), 32, fill=(0.8, 0.3, 0.4))
            p.draw_rect((414, 50, 590, 313), fill=(0.6, 0.2, 0.4))
            d.save(src)
        asset = dict(file=src.name, page=1, kind="figure", clip=[86, 77, 421, 312])
        quality.inspect_asset(asset, self.base)
        x, y, r, b = asset["clip"]
        self.assertTrue(x < 80 and y < 70 and 380 <= r < 414 and b > 320)

    def test_ambiguous_cut_needs_recrop(self):
        with self.assertRaisesRegex(quality.Reject, "边界"):
            quality.repair(self.source(), (90, 111, 365, 291))

    def test_replacement_is_bound_to_speech_not_old_caption(self):
        folder = self.base
        speech = folder / "speech.txt"
        speech.write_text("总页数：1 页\n第 1 页 / 共 1 页　结果\n请看两组差异。", encoding="utf8")
        data = folder / "manifest.json"
        out = folder / "items.pdf"
        (folder / "card.png").write_bytes(panel("card"))
        assets = []
        for i in range(6):
            (folder / f"{i}.png").write_bytes(panel("line", i))
            assets.append(
                dict(
                    file=f"{i}.png",
                    label=f"Chart {i}",
                    kind="figure",
                    supports="请看两组差异。",
                    source_id=f"src{i}",
                )
            )
        alt = assets[0]
        assets[0] = dict(
            file="card.png", kind="figure", label="bad card", supports="请看两组差异。"
        )

        def build():
            data.write_text(
                json.dumps(dict(pages=[dict(page=1, title="结果", assets=assets)])), encoding="utf8"
            )
            return ev.build(speech, data, out, omit_pages=["封面", "目录", "致谢"])

        with self.assertRaisesRegex(quality.Reject, "第 1 页第 1 项"):
            build()
        self.assertFalse(out.exists())
        assets[0]["alternatives"] = [dict(alt, supports="无关的句子")]
        with self.assertRaisesRegex(ValueError, "不一致"):
            build()
        assets[0]["alternatives"] = [alt]
        changes = build()
        self.assertEqual(changes[0]["alternative"], 1)
        self.assertEqual(changes[0]["source_id"], "src0")
        result, counts = pack.build(out, folder, [], omit_pages=["封面", "目录", "致谢"])
        self.assertEqual(counts, [6])
        with ZipFile(result) as z:
            md = z.read("1/PPT制作.md").decode("utf8")
            self.assertIn("Chart 0", md)
            self.assertNotIn("bad card", md)
            self.assertTrue(
                np.array_equal(
                    quality.bitmap(z.read("1/图表/01/01.png")), quality.bitmap(panel("line", 0))
                )
            )
        assets[0]["alternatives"] = [assets[1]]
        with self.assertRaisesRegex(ValueError, "已在"):
            build()

    def test_external_zip_card_blocked_before_pending(self):
        src = self.base / "1.zip"
        with ZipFile(src, "w") as z:
            z.writestr("1/页数.txt", "1")
            z.writestr("1/PPT制作.md", "## 第 1 页　实验\n")
            for i in range(6):
                z.writestr(f"1/图表/01/{i}.png", panel("card" if i == 0 else "line", i))
        with (
            patch.dict(os.environ, CODEX_THREAD_ID="demo"),
            self.assertRaisesRegex(quality.Reject, "提交包第 1 页"),
        ):
            zip_submit.prepare(self.base, src, "demo")
        self.assertFalse((self.base / "pending.json").exists())
