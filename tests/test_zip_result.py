"""In-memory synthetic OOXML fixtures. No customer files, Office, or network."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import stat
import struct
import sys
import unittest
from unittest.mock import patch
import warnings
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
from zlib import crc32

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import zip_result as check


BASE = "http://schemas.openxmlformats.org/"
R = BASE + "officeDocument/2006/relationships"
P = BASE + "presentationml/2006/main"
A = BASE + "drawingml/2006/main"
W = BASE + "wordprocessingml/2006/main"
MIME = "application/vnd.openxmlformats-officedocument."
PPT = "汇报.pptx"
WORD = "演讲稿.docx"


def archive(entries, compression=ZIP_DEFLATED):
    data = BytesIO()
    with ZipFile(data, "w", compression=compression) as z:
        for name, value in entries:
            z.writestr(name, value)
    return data.getvalue()


def types(overrides):
    return (
        f'<Types xmlns="{BASE}package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        + "".join(f'<Override PartName="/{name}" ContentType="{MIME}{kind}+xml"/>'
                  for name, kind in overrides.items())
        + "</Types>"
    )


def rels(*links):
    return (
        f'<Relationships xmlns="{BASE}package/2006/relationships">'
        + "".join(f'<Relationship Id="rId{i}" Target="{target}" Type="{R}/{kind}"/>'
                  for i, (kind, target) in enumerate(links, 1))
        + "</Relationships>"
    )


def presentation():
    result = {
        "_rels/.rels": rels(("officeDocument", "/ppt/presentation.xml")),
        "ppt/presentation.xml": (
            f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst>'
            '<p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/>'
            '</p:sldIdLst></p:presentation>'
        ),
        "ppt/_rels/presentation.xml.rels": rels(
            ("slide", "slides/slide5.xml"), ("slide", "slides/slide1.xml")
        ),
    }
    overrides = {"ppt/presentation.xml": "presentationml.presentation.main"}
    for index in (1, 5):
        name = f"ppt/slides/slide{index}.xml"
        result[name] = f'<p:sld xmlns:p="{P}"><p:cSld><p:spTree/></p:cSld></p:sld>'
        overrides[name] = "presentationml.slide"
    result["[Content_Types].xml"] = types(overrides)
    return result


def document(text="第一句。"):
    return {
        "[Content_Types].xml": types({"word/document.xml": "wordprocessingml.document.main"}),
        "_rels/.rels": rels(("officeDocument", "word/document.xml")),
        "word/document.xml": (
            f'<w:document xmlns:w="{W}"><w:body><w:tbl><w:tr><w:tc><w:p><w:r>'
            f'<w:t>{text}</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'
        ),
    }


def add_notes(doc, body):
    doc["[Content_Types].xml"] = doc["[Content_Types].xml"].replace(
        "</Types>", f'<Override PartName="/ppt/notesSlides/notesSlide1.xml" '
        f'ContentType="{MIME}presentationml.notesSlide+xml"/></Types>'
    )
    doc["ppt/slides/_rels/slide1.xml.rels"] = rels(("notesSlide", "../notesSlides/notesSlide1.xml"))
    doc["ppt/notesSlides/notesSlide1.xml"] = (
        f'<p:notes xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>'
        '<p:txBody><a:p><a:r><a:t>1</a:t></a:r></a:p></p:txBody></p:sp>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
        '<p:txBody><a:p><a:fld type="slidenum"><a:t>1</a:t></a:fld></a:p>'
        f'<a:p>{body}</a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>'
    )


class ZipResultTests(unittest.TestCase):
    def setUp(self):
        self.ppt, self.word = presentation(), document()

    def pair(self):
        return [(PPT, archive(self.ppt.items())), (WORD, archive(self.word.items()))]

    def validate(self, raw, pages=2):
        with patch.object(Path, "open", return_value=BytesIO(raw)), patch.object(Path, "is_symlink", return_value=False):
            return check.validate_zip(Path("不可泄露的目录/订单.zip"), pages)

    def reject(self, raw=None, pages=2):
        if raw is None:
            raw = archive(self.pair())
        with self.assertRaisesRegex(ValueError, "^回传 ZIP 校验失败。$") as exc:
            self.validate(raw, pages)
        self.assertIsNone(exc.exception.__context__)

    def test_digests_noncontiguous_slides_and_unstructured_word(self):
        pair = self.pair()
        expected = {k: sha256(v).hexdigest() for k, v in pair}
        self.assertEqual(self.validate(archive(reversed(pair))), expected)
        self.assertEqual(self.validate(archive(pair, ZIP_STORED)), expected)

    def test_empty_notes_and_prompts(self):
        for body in ("", "<a:r><a:t>  </a:t></a:r>", "<a:r><a:t>1</a:t></a:r>",
                     "<a:r><a:t>单击此处添加备注</a:t></a:r>",
                     "<a:r><a:t>Click to edit </a:t></a:r><a:r><a:t>Master text styles</a:t></a:r>"):
            with self.subTest(body=body):
                self.ppt = presentation()
                add_notes(self.ppt, body)
                self.validate(archive(self.pair()))

    def test_reject_speech_or_broken_notes_link(self):
        add_notes(self.ppt, "<a:r><a:t>单击此处添加备注</a:t></a:r><a:r><a:t>实际演讲内容</a:t></a:r>")
        self.reject()
        del self.ppt["ppt/notesSlides/notesSlide1.xml"]
        self.reject()

    def test_reject_empty_or_header_only_word(self):
        for value in ("", "  \n\t", "\u200b\ufeff"):
            self.word = document(value)
            self.word["word/header1.xml"] = f'<w:hdr xmlns:w="{W}"><w:t>页眉</w:t></w:hdr>'
            self.reject()

    def test_reject_incorrect_pages_and_references(self):
        for pages in (0, -1, 1, 3, 2.0, True):
            self.reject(pages=pages)
        for name, old, new in (
            ("ppt/presentation.xml", "rId1", "rId2"),
            ("ppt/_rels/presentation.xml.rels", "slide1.xml", "slide5.xml"),
            ("ppt/_rels/presentation.xml.rels", "slide1.xml", "slide4.xml"),
            ("ppt/slides/slide5.xml", "p:sld", "p:wrong"),
            ("_rels/.rels", "/ppt/presentation.xml", "elsewhere.xml"),
            ("[Content_Types].xml", "presentation.main", "template.main"),
        ):
            with self.subTest(name=name):
                self.ppt = presentation()
                self.ppt[name] = self.ppt[name].replace(old, new)
                self.reject()

    def test_missing_required_parts_and_fakes(self):
        for parts in (self.ppt, self.word):
            for name in list(parts):
                with self.subTest(name=name):
                    value = parts.pop(name)
                    self.reject()
                    parts[name] = value
        self.reject(b"not a zip")
        self.reject(archive([(PPT, b"fake"), self.pair()[1]]))
        self.reject(archive([self.pair()[0], (WORD, b"fake")]))

    def test_wrong_members_duplicates_and_paths(self):
        p, w = self.pair()
        for entries in ([p], [p, w, ("extra", b"")], [p, w, ("dir/", b"")],
                        [("../" + PPT, p[1]), w], [("dir/" + PPT, p[1]), w], [("汇报.PPTX", p[1]), w]):
            self.reject(archive(entries))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.reject(archive([p, p]))
            duplicate = archive([*self.word.items(), ("word/document.xml", "<extra/>")])
            self.reject(archive([p, (WORD, duplicate)]))
        # ZipFile.writestr normalizes backslashes on Windows. Put one into both headers.
        bad = archive([*self.word.items(), ("word/file", "data")]).replace(b"word/file", b"word\\file")
        self.reject(archive([p, (WORD, bad)]))
        for name in ("../payload", "%2e%2e/payload", "word/../file", "C:/file", "/file", "WORD/document.xml"):
            with self.subTest(name=name):
                self.word = document()
                self.word[name] = "<root/>"
                self.reject()

    def test_symlinks_and_encryption(self):
        link = ZipInfo(PPT)
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        p, w = self.pair()
        self.reject(archive([(link, p[1]), w]))
        self.word[link] = "target"
        self.reject()
        data = bytearray(archive([p, w]))
        data[data.index(b"PK\x01\x02") + 8] |= 1
        self.reject(bytes(data))
        data = bytearray(archive([p, w]))
        data[6] |= 1
        self.reject(bytes(data))

    def test_reject_understated_size_and_matching_prefix_crc(self):
        prefix = b"prefix"
        blob = bytearray(archive([("word/media/sample.bin", prefix + b"x" * 65536), *self.word.items()]))
        central = blob.index(b"PK\x01\x02")
        for pos in (14, central + 16):
            struct.pack_into("<I", blob, pos, crc32(prefix))
            struct.pack_into("<I", blob, pos + 8, len(prefix))
        self.reject(archive([self.pair()[0], (WORD, bytes(blob))]))

    def test_reject_unsafe_xml_even_in_unused_parts(self):
        dtd = '<!DOCTYPE test [<!ENTITY x "secret">]><test>&x;</test>'
        for value in (dtd, dtd.encode("utf-16"), "<test>", "<a>" * 260 + "</a>" * 260):
            self.word["word/settings.xml"] = value
            self.reject()

    def test_size_and_integrity_limits(self):
        self.assertEqual(check.ZIP_LIMIT, 192 * 1024**2)
        data = archive(self.pair())
        with patch.object(check, "ZIP_LIMIT", len(data)):
            self.validate(data)
        for key, size in (("ZIP_LIMIT", len(data) - 1), ("_PAIR_LIMIT", 100),
                          ("_OFFICE_LIMIT", 100), ("_XML_LIMIT", 100)):
            with self.subTest(key=key), patch.object(check, key, size):
                self.reject(data)
        self.ppt["ppt/media/image1.png"] = b"media-unique-content"
        damaged = archive(self.ppt.items(), ZIP_STORED).replace(b"media-unique-content", b"media-change-content")
        self.reject(archive([(PPT, damaged), self.pair()[1]]))


if __name__ == "__main__":
    unittest.main()
