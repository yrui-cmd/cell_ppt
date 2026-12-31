"""Synthetic client tests. No client credentials, service access or real orders."""
from pathlib import Path
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pymupdf as pdf
from PIL import Image, ImageDraw, ImageOps
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_quality import panel, quality, pack, ev, zip_submit
from test_zip_submit import Service, transfer

OMIT = ("封面", "目录", "致谢")


def graph(kind, *, dark=True, jpeg=False, framed=False):
    bg, fg = ("#101E2B", "white") if dark else ("white", "#122332")
    canvas = Image.new("RGB", (600, 336), bg)
    draw = ImageDraw.Draw(canvas)
    color = "#00956F"
    if framed:
        draw.rectangle((10, 10, 590, 325), outline=fg, width=4)
    if kind in {"one", "pair", "progress", "caption"}:
        draw.text((26, 21), "One observation", fill=fg)
        if kind == "pair":
            draw.rectangle((0, 0, 599, 5), fill=color)
        for i, y in enumerate([163] if kind != "pair" else [126, 220]):
            draw.text((35, y), "Count", fill=fg)
            if kind == "progress":
                draw.rounded_rectangle((140, y, 511, y+21), radius=10, fill="#506885")
            if kind != "caption":
                draw.rounded_rectangle((140, y, 411-81*i, y+15), radius=6, fill=color)
            draw.line((135, y+21, 530, y+21), fill=fg, width=2)
            draw.text((463, y), "60%", fill=fg)
    elif kind == "timeline":
        draw.line((50, 145, 550, 145), fill=fg, width=3)
        for i, x in enumerate([70, 220, 370, 520]):
            draw.line((x, 145, x, 100), fill=fg, width=2)
            draw.ellipse((x-8, 137, x+8, 153), fill=color)
            draw.text((x-14, 76), str(2020+i), fill=fg)
    elif kind == "horizontal":
        draw.line([(120, 45), (120, 285), (549, 285)], fill=fg, width=3)
        for i, end in enumerate([345, 448, 299]):
            y = 74+i*67
            draw.rectangle((123, y, end, y+23), fill=color)
            draw.text((52, y), "ABC"[i], fill=fg)
        draw.text((231, 304), "Distance (mm)", fill=fg)
    elif kind == "texture":
        # A local scale bar on a non-uniform image must not veto the image.
        canvas = Image.fromarray(np.random.default_rng(6).integers(0, 141, (336, 600, 3), dtype=np.uint8))
        ImageDraw.Draw(canvas).rectangle((380, 270, 550, 281), fill="white")
    data = io.BytesIO()
    canvas.save(data, format="JPEG" if jpeg else "PNG", quality=76)
    return data.getvalue()


def external_zip(images):
    stream = io.BytesIO()
    with ZipFile(stream, "w") as z:
        z.writestr("1/页数.txt", "1")
        z.writestr("1/PPT制作.md", "## 第 01 页　实验\n### 演讲稿\n观察记录。")
        z.writestr("1/图表/01/", b"")
        for i, data in enumerate(images):
            z.writestr(f"1/图表/01/{i+1}.png", data)
    return stream.getvalue()


class Selection(unittest.TestCase):
    def setUp(self):
        self.d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID="local-test"))

    def test_card_has_no_privileged_label_or_color(self):
        for kind in ["one", "pair", "progress", "caption"]:
            for dark, jpeg, framed in [(True, False, False), (False, True, True)]:
                data = graph(kind, dark=dark, jpeg=jpeg, framed=framed)
                for label in ("figure", "table", None):
                    with self.subTest(kind=kind, dark=dark, label=label):
                        with self.assertRaises(quality.Decoration):
                            quality.check_image(data, label)

    def test_frame_and_rule_without_text(self):
        pic = Image.new("RGB", (530, 300), "white")
        canvas = ImageDraw.Draw(pic)
        canvas.rectangle((13, 11, 517, 289), outline="black", width=5)
        canvas.line((100, 137, 458, 137), fill="black", width=10)
        data = io.BytesIO()
        pic.save(data, "PNG")
        with self.assertRaises(quality.Decoration):
            quality.check_image(data.getvalue())

    def test_padding_recompression_and_thumbnails_do_not_turn_bars_into_graphs(self):
        for kind in ("one", "pair", "progress", "caption"):
            for dark in (False, True):
                with self.subTest(kind=kind, dark=dark):
                    with Image.open(io.BytesIO(graph(kind, dark=dark, jpeg=True))) as original:
                        picture = ImageOps.expand(original, border=48, fill="white")
                        picture.thumbnail((340, 230))
                        content = io.BytesIO()
                        picture.save(content, "JPEG", quality=81)
                    with self.assertRaises(quality.Decoration):
                        quality.check_image(content.getvalue())

    def test_preserve_real_charts_and_scale_bars(self):
        for kind in ("timeline", "horizontal", "texture"):
            for dark in (False, True):
                with self.subTest(kind=kind, dark=dark):
                    quality.check_image(graph(kind, dark=dark), "figure")
        for kind in ("line", "bars", "flow"):
            quality.check_image(panel(kind), "figure")
        quality.check_image(panel("table"), "table")

    def build(self, groups):
        n = len(groups)
        text = self.d / "speech.txt"
        text.write_text(f"总页数：{n} 页\n" + "".join(
            f"第 {i} 页 / 共 {n} 页　实验{i}\n请看本页的观察记录。\n" for i in range(1, n+1)), "utf8")
        manifest = self.d / "manifest.json"
        rows = [dict(page=i, title=f"实验{i}", assets=group) for i, group in enumerate(groups, 1)]
        manifest.write_text(json.dumps(dict(pages=rows)), "utf8")
        book = self.d / "steps.pdf"
        actions = ev.build(text, manifest, book, omit_pages=OMIT)
        path, counts = pack.build(book, self.d, [], omit_pages=OMIT)
        return actions, path, counts

    def item(self, content, name, kind="figure"):
        (self.d / (name+".png")).write_bytes(content)
        return dict(file=name+".png", source_id=name, label=name, kind=kind, supports="请看本页的观察记录。")

    def test_zero_to_five_panels_preserve_exact_images_links_and_page_numbers(self):
        groups = []
        for i in range(6):
            group = []
            for k in range(i):
                image = panel("line", i*(i-1)//2+k)
                obj = self.item(image, f"p{i}chart{k}")
                obj["source_url"] = f"https://example.org/figure/{i}/{k}"
                group.append(obj)
            groups.append(group)
        changes, archive, counts = self.build(groups)
        self.assertFalse(changes)
        self.assertEqual(counts, list(range(6)))
        self.assertEqual(archive.name, "6.zip")
        with ZipFile(archive) as z:
            self.assertIn("6/图表/01/", z.namelist())
            self.assertEqual(z.read("6/页数.txt"), b"6")
            brief = z.read("6/PPT制作.md").decode()
            self.assertEqual(brief.count("### 演讲稿"), 6)
            self.assertEqual(brief.count("观察记录"), 6)
            self.assertEqual(brief.count("原始出处"), 15)
            for i, items in enumerate(groups, 1):
                for k, obj in enumerate(items, 1):
                    filename = f"图表/{i:02}/{k:02}.png"
                    self.assertIn(f"[{obj['label']}](<{filename}>)", brief)
                    self.assertIn(obj["source_url"], brief)
                    a = quality.bitmap(z.read("6/"+filename))
                    b = quality.bitmap((self.d/obj["file"]).read_bytes())
                    self.assertTrue(np.array_equal(a, b))
        self.assertEqual(len(zip_submit.inspect_archive(archive.read_bytes())), 6)
        with self.assertRaisesRegex(ValueError, "第 1 页没有可用图表"):
            zip_submit.prepare(self.d, archive, "local-test")
        self.assertFalse((self.d/"pending.json").exists())

    def test_table_alone_and_no_compulsory_companions(self):
        _, archive, counts = self.build([[self.item(panel("table"), "results", "table")]])
        self.assertEqual(counts, [1])
        self.assertIn("扣除 1 页", zip_submit.prepare(self.d, archive, "local-test"))
        with ZipFile(archive) as z:
            self.assertIn("results", z.read("1/PPT制作.md").decode())

    def test_drop_bar_and_select_a_matching_alternative_without_new_art(self):
        bad = self.item(graph("one"), "bar")
        keep = self.item(panel("bars"), "real")
        changes, archive, counts = self.build([[bad, keep]])
        self.assertEqual(counts, [1])
        self.assertIn("excluded", changes[0])
        self.assertEqual((self.d / "bar.png").read_bytes(), graph("one"))
        self.assertIn("扣除 1 页", zip_submit.prepare(self.d, archive, "local-test"))
        bad["alternatives"] = [keep]
        changes, archive, counts = self.build([[bad]])
        self.assertEqual((counts, changes[0]["alternative"]), ([1], 1))
        with ZipFile(archive) as z:
            self.assertNotIn("[bar]", z.read("1/PPT制作.md").decode())

    def test_local_card_only_page_stays_numbered_without_dummy_images(self):
        changes, path, counts = self.build([[self.item(graph("pair"), "fake")]])
        self.assertEqual(counts, [0])
        self.assertIn("excluded", changes[0])
        with ZipFile(path) as z:
            self.assertIn("1/图表/01/", z.namelist())
            self.assertFalse(any(n.endswith(".png") for n in z.namelist()))
            self.assertIn("观察记录", z.read("1/PPT制作.md").decode())

    def test_no_bypass_via_external_zip_or_previous_approval(self):
        src = self.d/"1.zip"
        raw = external_zip([graph("one"), panel("line")])
        src.write_bytes(raw)
        with self.assertRaisesRegex(quality.Reject, "提交包第 1 页"):
            zip_submit.prepare(self.d, src, "local-test")
        self.assertFalse((self.d/"pending.json").exists())
        # Recreate the state of a ZIP approved before the new validator existed.
        with patch.object(quality, "checked_image"):
            zip_submit.prepare(self.d, src, "local-test")
            zip_submit.approve(self.d, "local-test", "同意上传并扣除 1 页额度", 1)
        client = Service(raw)
        with patch.object(client, "call", side_effect=AssertionError("no network")):
            with self.assertRaises(quality.Reject):
                client.submit(self.d, transfer.read(self.d/"approval.json"))
        self.assertFalse((self.d/zip_submit.ATTEMPT).exists())

    def test_keep_upper_limit_and_one_table(self):
        ev.check_assets(1, [{"kind":"figure"}]*20)
        ev.check_assets(1, [])
        with self.assertRaises(ValueError):
            ev.check_assets(1, [{"kind":"figure"}]*21)
        with self.assertRaises(ValueError):
            ev.check_assets(1, [{"kind":"table"}]*2)
        with self.assertRaisesRegex(ValueError, "超过 20"):
            zip_submit.inspect_archive(external_zip([panel("line")]*21))
