"""Validate a returned pair of Office documents in memory, without opening Office."""
from __future__ import annotations

from copy import copy
import hashlib
import io
from pathlib import Path
import stat
import struct
import unicodedata
from urllib.parse import unquote
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


ZIP_LIMIT = 192 * 1024**2
_PAIR_LIMIT = 256 * 1024**2
_OFFICE_LIMIT = 768 * 1024**2
_XML_LIMIT = 32 * 1024**2
_NAMES = {"汇报.pptx", "演讲稿.docx"}
_PKG = "http://schemas.openxmlformats.org/package/2006/"
_CT = "{" + _PKG + "content-types}"
_REL = "{" + _PKG + "relationships}"
_BASE = "http://schemas.openxmlformats.org/"
_STRICT = "http://purl.oclc.org/ooxml/"
_P = ("{" + _BASE + "presentationml/2006/main}", "{" + _STRICT + "presentationml/main}")
_W = ("{" + _BASE + "wordprocessingml/2006/main}", "{" + _STRICT + "wordprocessingml/main}")
_A = ("{" + _BASE + "drawingml/2006/main}", "{" + _STRICT + "drawingml/main}")
_R = (_BASE + "officeDocument/2006/relationships", _STRICT + "officeDocument/relationships")
_PPT = "application/vnd.openxmlformats-officedocument.presentationml."
_DOC = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"


def _require(condition):
    if not condition:
        raise ValueError


def _part(name):
    name = unicodedata.normalize("NFC", unquote(name, errors="strict"))
    _require("\\" not in name and ":" not in name and not any(ord(c) < 32 for c in name))
    _require(all(p and not p.endswith((".", " ")) for p in name.split("/")))
    return name


def _members(stream, *, outer=False):
    """Bound the central directory before ZipFile allocates one object per entry."""
    size = stream.seek(0, 2)
    _require(22 <= size <= (ZIP_LIMIT if outer else _PAIR_LIMIT))
    stream.seek(-min(size, 65557), 2)
    tail = stream.read()
    end = tail.rfind(b"PK\x05\x06")
    _require(end >= 0)
    disk, start, local, count, length, offset, comment = struct.unpack_from("<4H2IH", tail, end + 4)
    _require(disk == start == 0 and 0 < local == count <= 16384 and length <= 8 * 1024**2)
    _require(offset + length + 22 + comment == size and len(tail) - end == 22 + comment)
    remaining = _PAIR_LIMIT if outer else _OFFICE_LIMIT
    with ZipFile(stream) as archive:
        entries = archive.infolist()
        _require(len(entries) == count and (not outer or count == 2))
        seen = set()
        for entry in entries:
            raw = entry.orig_filename
            _require(raw == entry.filename and (not outer or raw in _NAMES))
            directory = entry.is_dir()
            name = _part(raw[:-1] if directory else raw)
            key = name.casefold()
            _require(key not in seen)
            seen.add(key)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            _require(mode in (0, stat.S_IFDIR if directory else stat.S_IFREG))
            _require(not entry.external_attr & 0x400 and (directory or not entry.external_attr & 0x10))
            _require(not entry.flag_bits & 0x2041 and entry.compress_type in (ZIP_STORED, ZIP_DEFLATED))
            stream.seek(entry.header_offset)
            flags, method = struct.unpack("<6xHH", stream.read(10))
            _require(flags == entry.flag_bits and method == entry.compress_type)
            xml = key.endswith((".xml", ".rels"))
            limit = min(remaining, _XML_LIMIT) if xml else remaining
            _require(entry.file_size <= limit and (not directory or entry.file_size == 0))
            # Drain media too, so corrupt CRCs and truncated streams cannot pass.
            buf = io.BytesIO() if outer or xml else None
            total = 0
            # ZipExtFile normally truncates at the declared size before CRC checking.
            # Probe one byte past it to catch an understated size with a prefix CRC.
            probe = copy(entry)
            probe.file_size += 1
            with archive.open(probe) as src:
                while block := src.read(min(1024**2, limit - total + 1)):
                    total += len(block)
                    _require(total <= limit)
                    if buf is not None:
                        buf.write(block)
            _require(total == entry.file_size)
            remaining -= total
            if buf is not None and not directory:
                yield name, buf.getvalue()


class _Tree(ET.TreeBuilder):
    """Reject DTDs before parsing their declarations, including in UTF-16 XML."""

    def doctype(self, name, pubid, system):
        raise ValueError

    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.nodes += 1
        self.depth += 1
        _require(self.depth <= 256 and self.nodes <= 500_000)
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _types(root):
    _require(root.tag == _CT + "Types")
    types = {}
    for item in root.findall(_CT + "Override"):
        raw = item.attrib["PartName"]
        _require(raw.startswith("/"))
        name = _part(raw[1:])
        _require(name not in types)
        types[name] = item.attrib["ContentType"]
    return types


def _targets(root, kind, base):
    _require(root.tag == _REL + "Relationships")
    targets = {}
    ids = set()
    for item in root.findall(_REL + "Relationship"):
        rid = item.attrib["Id"]
        _require(rid and rid not in ids)
        ids.add(rid)
        if item.attrib["Type"] not in {ns + "/" + kind for ns in _R}:
            continue
        _require(item.get("TargetMode", "Internal") == "Internal")
        path = item.attrib["Target"]
        parts = [] if path.startswith("/") else list(base)
        for piece in path.removeprefix("/").split("/"):
            if piece == "..":
                parts.pop()
            elif piece != ".":
                parts.append(piece)
        targets[rid] = _part("/".join(parts))
    return targets


def _text(value):
    return "".join(c for c in value.casefold() if not c.isspace() and unicodedata.category(c) != "Cf")


_PROMPTS = {
    "clicktoaddnotes", "clicktoeditmastertextstyles", "secondlevel", "thirdlevel",
    "fourthlevel", "fifthlevel", "单击此处添加备注", "单击添加备注", "点击此处添加备注",
    "点击添加备注", "单击此处编辑母版文本样式", "第二级", "第三级", "第四级", "第五级",
}


def _empty_notes(root, version, pages):
    p, a = _P[version], _A[version]
    ignored = set()
    for shape in root.iter(p + "sp"):
        placeholder = shape.find(f"{p}nvSpPr/{p}nvPr/{p}ph")
        if placeholder is not None and placeholder.get("type") in {"dt", "hdr", "ftr", "sldNum", "sldImg"}:
            ignored.update(shape.iter(a + "t"))
    for field in root.iter(a + "fld"):
        if field.get("type", "").casefold() in {"slidenum", "sldnum"}:
            ignored.update(field.iter(a + "t"))
    for paragraph in root.iter(a + "p"):
        runs = list(paragraph.iter(a + "t"))
        value = _text("".join(t.text or "" for t in runs if t not in ignored))
        page_number = len(value) <= 5 and value.isdecimal() and 1 <= int(value) <= pages
        _require(not value or page_number or value in _PROMPTS)
        ignored.update(runs)
    # Also check malformed or non-standard text outside DrawingML paragraphs.
    for node in root.iter():
        if node.tag in {ns + "t" for ns in _A} and node not in ignored:
            _require(not _text(node.text or ""))


def _office(data, pages):
    ppt = pages is not None
    main = "ppt/presentation.xml" if ppt else "word/document.xml"
    types, documents, targets = {}, {}, {}
    slides, notes, linked_notes = set(), set(), set()
    ids = []
    found = False
    for name, xml in _members(io.BytesIO(data)):
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_Tree()))
        if name == "[Content_Types].xml":
            types = _types(root)
        elif name == "_rels/.rels":
            documents = _targets(root, "officeDocument", ())
        elif name == main:
            found = True
            if ppt:
                v = [ns + "presentation" for ns in _P].index(root.tag)
                items = root.findall(f"{_P[v]}sldIdLst/{_P[v]}sldId")
                _require(len({s.attrib["id"] for s in items}) == len(items) == pages)
                ids = [s.attrib["{" + _R[v] + "}id"] for s in items]
            else:
                w = _W[[ns + "document" for ns in _W].index(root.tag)]
                body = root.find(w + "body")
                _require(body is not None and any(_text(t.text or "") for t in body.iter(w + "t")))
        elif ppt and name == "ppt/_rels/presentation.xml.rels":
            targets = _targets(root, "slide", ("ppt",))
        elif ppt and name.endswith(".rels") and name.startswith("ppt/slides/_rels/"):
            linked_notes.update(_targets(root, "notesSlide", ("ppt", "slides")).values())
        elif ppt and (name.startswith("ppt/notesSlides/") or root.tag in {p + "notes" for p in _P}):
            if not name.endswith(".rels"):
                _empty_notes(root, [ns + "notes" for ns in _P].index(root.tag), pages)
                notes.add(name)
        elif ppt and (name.startswith("ppt/slides/") or root.tag in {p + "sld" for p in _P}):
            _require(root.tag in {p + "sld" for p in _P})
            slides.add(name)
    _require(found and list(documents.values()) == [main])
    _require(types.get(main) == (_PPT + "presentation.main+xml" if ppt else _DOC))
    if ppt:
        _require(len(slides) == pages and set(ids) == set(targets))
        _require({targets[rid] for rid in ids} == slides and linked_notes <= notes)
        _require(all(types.get(name) == _PPT + "slide+xml" for name in slides))
        _require(all(types.get(name) == _PPT + "notesSlide+xml" for name in notes))


def validate_zip(path: Path, pages: int) -> dict[str, str]:
    """Return lowercase SHA-256 digests only after validating both complete files."""
    try:
        _require(type(pages) is int and pages > 0 and not path.is_symlink())
        digests = {}
        with path.open("rb") as stream:
            for name, data in _members(stream, outer=True):
                _office(data, pages if name == "汇报.pptx" else None)
                digests[name] = hashlib.sha256(data).hexdigest()
                del data
        _require(digests.keys() == _NAMES)
        return digests
    except Exception:
        # Suppress parser and filesystem diagnostics, which may include customer data.
        pass
    raise ValueError("回传 ZIP 校验失败。")
