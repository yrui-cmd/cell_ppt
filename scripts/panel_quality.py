"""Local checks of actual panel pixels. No online OCR, no edits to originals."""

from functools import lru_cache
from io import BytesIO
import hashlib
import math

import pymupdf as pdf


class Reject(ValueError):
    """A candidate needs a different crop or a different source."""


class Decoration(Reject):
    """A rule or a progress card cannot serve as a standalone figure."""


@lru_cache(maxsize=1)
def libs():
    try:
        import cv2
        import numpy as np
        from PIL import Image
        from rapidocr_onnxruntime import RapidOCR

        return cv2, np, Image, RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    except Exception as exc:
        raise ValueError("本机图表检查未就绪，请按 requirements.txt 安装依赖后重试。") from exc


def bitmap(data):
    cv, np, Image, _ = libs()
    try:
        with Image.open(BytesIO(data)) as im:
            if im.width * im.height > 60_000_000:
                raise Reject("原图过大，请从原件单独导出清晰子图。")
            if im.mode in ("RGBA", "LA", "P") or "transparency" in im.info:
                a = im.convert("RGBA")
                im = Image.new("RGB", a.size, "white")
                im.paste(a, mask=a.getchannel("A"))
            return np.asarray(im.convert("RGB"))
    except Reject:
        raise
    except Exception:
        raise Reject("图像无法解码，请重新提取。") from None


def _aligned(boxes):
    # Text in a table must occupy recurring columns on different rows.
    for x, y, w, h in boxes:
        row = [(u, v) for u, v, a, b in boxes if u > x + w and abs(v - y) <= max(h, b) * 0.6]
        for u, _ in row:
            for i, j, a, b in boxes:
                if j > y + h and abs(i - x) < max(h, b):
                    if any(
                        k > i + a and abs(k - u) < max(h, b) and abs(l - j) < max(h, b) * 0.6
                        for k, l, _, _ in boxes
                    ):
                        return True
    return False


def _strip_card(rgb, *, padded=True):
    """Detect a frame or a progress display, independent of color and label text.

    Work before OCR. A repeated row of labels on this type of card otherwise
    looks like a table, and a decorative bar can look like a chart component.
    """
    cv, np, _, _ = libs()
    h, w = rgb.shape[:2]
    if min(h, w) < 22:
        return False
    if padded:
        # Some PDFs export a dark card on a white page. Measure the inside
        # of a solid rectangular surround without changing the source file.
        outer = np.median(np.concatenate((rgb[0],rgb[-1],rgb[:,0],rgb[:,-1])), axis=0)
        margin = cv.inRange(rgb, tuple(np.maximum(0, outer - 24)), tuple(np.minimum(255, outer + 24)))
        x,y,a,b = cv.boundingRect(255-margin)
        if (x>2 and y>2 and w-x-a>2 and h-y-b>2 and a>=w*.4 and b>=h*.35
                and cv.countNonZero(margin[y:y+b,x:x+a]) < .15*a*b):
            return _strip_card(rgb[y+2:y+b-2,x+2:x+a-2], padded=False)
    bg = np.median(rgb[::4, ::4], axis=(0, 1))
    flat = cv.inRange(rgb, tuple(np.maximum(0, bg - 20)), tuple(np.minimum(255, bg + 20)))
    if cv.countNonZero(flat) < 0.67 * w * h:
        return False
    ink = 255 - flat

    def runs(rows, cols):
        kernel = np.ones((rows, cols), np.uint8)
        opened = cv.morphologyEx(ink, cv.MORPH_OPEN, kernel)
        return [tuple(int(v) for v in s[:4]) for s in cv.connectedComponentsWithStats(opened)[2][1:]
                if s[2] >= cols and s[3] >= rows]

    across = runs(1, max(12, round(0.075 * w)))
    if not across:
        return False
    upright = runs(max(10, round(0.19 * h)), 1)
    # Preserve axes, grid lines, vertical columns and structural connectors.
    # Two sides of an enclosing frame are not a chart axis.
    frames = []
    for x, y, a, b in upright:
        if not (x < 0.18 * w or x + a > 0.82 * w) or a > 0.095 * w:
            return False
        if not any(abs(u-x) > 0.62*w and abs(v-y) < 0.05*h and abs(d-b) < 0.08*h
                   for u, v, c, d in upright):
            return False
        frames.append((y, y+b))
    bands = []
    edge_rule = False
    rest = ink.copy()
    pad = max(2, round(0.009 * h))
    for x, y, a, b in upright:
        rest[max(0,y-pad):y+b+pad, max(0,x-pad):x+a+pad] = 0
    for x, y, a, b in across:
        if b > 0.17*h or a < 2.4*b:
            return False
        centre = y + 0.5*b
        at_edge = (centre < 0.13*h or centre > 0.92*h or
                   any(min(abs(centre-top),abs(centre-bottom)) <= max(3,0.03*h) for top,bottom in frames))
        if at_edge and a > 0.58*w:
            edge_rule = True
        elif a >= 0.14*w or b >= 0.025*h:
            bands.append((x,y,a,b))
        rest[max(0,y-pad):y+b+pad, max(0,x-pad):x+a+pad] = 0
    if not bands and not (frames or edge_rule):
        return False
    # A scale bar on a photograph, a curve crossing a line or a multi-node
    # process diagram must not be mistaken for a progress indicator.
    if cv.countNonZero(rest) > 0.135*w*h:
        return False
    for x,y,a,b,area in cv.connectedComponentsWithStats(rest)[2][1:]:
        if b >= 0.13*h or (a >= 0.105*w and b >= 0.045*h):
            return False
    if not bands:
        return bool(frames or edge_rule)
    centres = [y + b/2 for x,y,a,b in bands]
    if max(centres)-min(centres) < 0.14*h:
        # A timeline or an annotated axis has separated ticks emerging
        # from the same baseline. Do not count the surrounding frame.
        x,y,a,b = max(bands, key=lambda r:r[2])
        if b < 0.035*h:
            ticks = [u for u,v,c,d in runs(max(8,round(0.075*h)),1)
                     if x-pad <= u <= x+a+pad and v <= y+b+pad and v+d >= y-pad
                     and d < 0.5*h and c < 0.07*w]
            if len(ticks)>=2 and max(ticks)-min(ticks) > 0.2*a:
                return False
        return max(a for x,y,a,b in bands) >= 0.12*w
    bars = [(x,y,a,b) for x,y,a,b in bands if b >= max(3,0.018*h)]
    if not bars or len(bars)>6:
        return False
    # Distinguish repeated progress tracks from bars on one shared scale.
    def resting_on_rule(bar):
        x,y,a,b=bar
        return any(d < b*0.45 and c >= a*0.94 and abs(x-u) <= 0.075*w
                   and -pad <= v-(y+b) <= 0.05*h for u,v,c,d in bands)
    if all(resting_on_rule(bar) for bar in bars):
        return True
    if edge_rule and len(bars)>=2 and any(resting_on_rule(bar) for bar in bars):
        # On a small thumbnail the antialiased track can touch its fill.
        return max(x for x,y,a,b in bars)-min(x for x,y,a,b in bars) < 0.04*w
    # Range cards use equally long thick tracks with tiny colored markers.
    return (edge_rule and len(bars)<=3 and all(b>=0.055*h for x,y,a,b in bars)
            and max(a for x,y,a,b in bars)-min(a for x,y,a,b in bars)<0.055*w
            and max(x for x,y,a,b in bars)-min(x for x,y,a,b in bars)<0.04*w)


def _classify(rgb, kind):
    cv, np, _, detector = libs()
    h, w = rgb.shape[:2]
    f = min(720 / max(h, w), max(1, (480 if max(h, w) < 128 else 300) / max(h, w)))
    if f != 1:
        rgb = cv.resize(
            rgb,
            (max(1, round(w * f)), max(1, round(h * f))),
            interpolation=cv.INTER_AREA if f < 1 else cv.INTER_LINEAR,
        )
    h, w = rgb.shape[:2]
    if min(h, w) < 4:
        raise Reject("画面过窄，可能只截到边线。")
    if _strip_card(rgb):
        raise Decoration("画面只有边框、横条或进度卡。请保留讲稿里的数字，换用原图或原表。")
    edges = cv.Canny(cv.GaussianBlur(rgb, (3, 3), 0), 25, 75)
    if cv.countNonZero(edges) < 12:
        raise Reject("未检测到有效图形，请换用清晰原图。")
    try:
        found, _ = detector(
            cv.cvtColor(rgb, cv.COLOR_RGB2BGR),
            use_cls=False,
            use_rec=False,
            box_thresh=0.42,
            unclip_ratio=1.65,
        )
    except Exception as exc:
        raise ValueError("本机图中文字检测失败，请检查图表依赖。") from exc
    text = np.zeros_like(edges)
    boxes = []
    symbols = 0
    for poly in found or []:
        pts = np.rint(poly).astype("int32")
        x, y, a, b = cv.boundingRect(pts)
        region = edges[max(y, 0) : y + b, max(x, 0) : x + a]
        # Text detection sometimes encloses a whole disk or a filled square.
        # Require a large, nearly solid component before ignoring that box.
        if (
            0.7 < a / b < 1.4
            and a * b > h * w * 0.018
            and region.size
            and np.mean(region > 0) < 0.05
        ):
            patch = rgb[max(y, 0) : y + b, max(x, 0) : x + a]
            centre = np.median(patch[b // 3 : 2 * b // 3, a // 3 : 2 * a // 3], axis=(0, 1))
            same = np.max(abs(patch - centre), axis=2) < 12
            if 0.4 < same.mean() < 0.96 and np.max(np.ptp(patch, axis=(0, 1))) > 50:
                symbols += 1
                continue
        boxes.append((x, y, a, b))
        cv.fillConvexPoly(text, pts, 255)
    text = cv.dilate(text, np.ones((5, 5), np.uint8))
    raw = cv.countNonZero(edges)
    edges[text > 0] = 0
    # Mask simple rules, frames and square brackets for analysis only.
    kx, ky = max(12, w // 24), max(12, h // 24)
    horizontal = cv.morphologyEx(edges, cv.MORPH_OPEN, np.ones((1, kx), np.uint8))
    vertical = cv.morphologyEx(edges, cv.MORPH_OPEN, np.ones((ky, 1), np.uint8))
    grid = cv.countNonZero(horizontal) > 1.8 * w and cv.countNonZero(vertical) > 1.8 * h
    structured = len(boxes) >= 4 and (_aligned(boxes) or grid)
    if kind == "table":
        if not structured:
            raise Reject("未识别到表格的行列关系，请核查表头和数据，不能把文字卡改标为表。")
        return
    if kind == "native_text":
        if not structured:
            raise Reject("该区域只有正文或图注，须改用图表。")
        return
    if kind is None and structured:
        return
    residual = edges.copy()
    residual[cv.dilate(horizontal | vertical, np.ones((5, 5), np.uint8)) > 0] = 0
    count = cv.countNonZero(residual)
    # Retain bar charts even when masking the straight sides leaves no contours.
    # Likewise preserve connected diagram nodes with real directional links.
    if symbols and not boxes:
        return
    if count < max(20, 0.013 * raw) or (boxes and count < 0.10 * raw):
        bg = np.median(np.concatenate((rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1])), axis=0)
        fill = cv.inRange(rgb, tuple(np.maximum(0, bg - 32)), tuple(np.minimum(255, bg + 32)))
        fill = cv.morphologyEx(255 - fill, cv.MORPH_OPEN, np.ones((5, 5), np.uint8))
        blocks = []
        for x, y, a, b, area in cv.connectedComponentsWithStats(fill)[2][1:]:
            if not 0.001 * w * h <= area < 0.75 * w * h or area < a * b * 0.72:
                continue
            if np.mean(text[y : y + b, x : x + a] > 0) < 0.23:
                blocks.append((x, y, a, b))
        # Connected boxes with arrowheads carry layout information; a bracket does not.
        frames = set()
        if count >= 12:
            for contour in cv.findContours(edges, cv.RETR_LIST, cv.CHAIN_APPROX_SIMPLE)[0]:
                x, y, a, b = cv.boundingRect(contour)
                if a > 0.06 * w and b > 0.06 * h and cv.contourArea(contour) > 0.80 * a * b:
                    frames.add((round((x + a / 2) / 8), round((y + b / 2) / 8)))
        if len(frames) >= 2 and not grid and count >= 0.009 * raw:
            return
        if len(blocks) < 2 and not (blocks and cv.countNonZero(vertical) > h * 0.4):
            if structured:
                raise Reject("疑似表格，请按真实表格归类核对。")
            raise Reject("疑似纯文字、文字卡或装饰线，须换成支持本句的真实图表。")


_checked = set()


def check_image(data, kind=None):
    key = (hashlib.sha256(data).digest(), kind)
    if key not in _checked:
        _classify(bitmap(data), kind)
        _checked.add(key)


def checked_image(data, kind, where):
    try:
        check_image(data, kind)
    except Reject as exc:
        raise type(exc)(f"{where}：{exc}") from None


def _gutter(line, i, size):
    """Snap a cut through a visible object to an adjacent clear gutter."""
    if i <= 0 or i >= len(line) or not (line[i - 1] and line[i]):
        return i
    radius = max(6, round(size * 0.15))
    gap = max(2, min(6, round(size * 0.008)))

    def distance(part):
        for j in range(1, min(radius, len(part) - gap) + 1):
            if not part[j : j + gap].any():
                return j
        return math.inf

    outside, inside = distance(line[:i][::-1]), distance(line[i:])
    # A narrow sliver continuing far beyond the crop is usually the next panel.
    # Require a clear internal gap before dropping it.
    if inside <= size * 0.045 and outside >= 3 * inside:
        if not line[i + int(inside) : i + int(inside) + 2 * gap].any():
            return i + int(inside) + gap
    if outside <= radius and outside <= 1.5 * inside:
        return max(0, i - int(outside) - 1)
    raise Reject("裁剪穿过内容，边界不明确。请对照原件重选整幅子图，检查四边及邻图。")


def repair(rgb, box):
    """Return new coordinates only. No erasing, inpainting or editing evidence."""
    cv, np, _, _ = libs()
    h, w = rgb.shape[:2]
    x, y, r, b = box
    if not (0 <= x < r <= w and 0 <= y < b <= h):
        raise Reject("裁剪框越界，请核对原件尺寸。")
    # Estimate locally uniform page background from the margin outside the selection.
    region = rgb[
        max(0, y - (b - y) // 5) : min(h, b + (b - y) // 5),
        max(0, x - (r - x) // 5) : min(w, r + (r - x) // 5),
    ]
    edge = np.concatenate((region[0], region[-1], region[:, 0], region[:, -1]))
    bg = np.median(edge, axis=0)
    if np.mean(np.max(np.abs(edge - bg), axis=1) < 18) < 0.45:
        raise Reject("原图没有清晰分隔，需回看原件并明确子图边界。")
    mask = cv.inRange(rgb, tuple(np.maximum(0, bg - 22)), tuple(np.minimum(255, bg + 22))) == 0
    for axis in range(2):
        line = mask[y:b].any(axis=0)
        left = _gutter(line, x, r - x)
        right = w - _gutter(line[::-1], w - r, r - x)
        x, y, r, b = y, left, b, right
        mask = mask.T
        w, h = h, w
    return x, y, r, b


def inspect_asset(asset, base):
    path = base / asset["file"]
    kind = asset["kind"]
    if path.suffix.lower() == ".pdf":
        if "clip_px" in asset:
            raise Reject("PDF 请使用以点为单位的 clip。")
        with pdf.open(path) as doc:
            idx = asset["page"] - 1
            if not 0 <= idx < len(doc):
                raise Reject("请核对来源页码。")
            p = doc[idx]
            if p.rotation:
                raise Reject("请先规范工作副本的页面旋转。")
            rect = pdf.Rect(asset.get("clip", p.rect))
            if rect.is_empty or not p.rect.contains(rect):
                raise Reject("裁剪超出原图。")
            if rect != p.rect:
                scale = min(3, 2400 / max(p.rect.width, p.rect.height))
                pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False)
                rgb = (
                    libs()[1]
                    .frombuffer(pix.samples, dtype="uint8")
                    .reshape(pix.height, pix.width, 3)
                )
                coords = tuple(round(v * scale) for v in rect)
                new = repair(rgb, coords)
                if new != coords:
                    rect = (
                        pdf.Rect([a if c == d else d / scale for a, c, d in zip(rect, coords, new)])
                        & p.rect
                    )
                    asset["clip"] = list(rect)
            if (
                kind == "figure"
                and not p.get_image_info()
                and not p.get_drawings()
                and p.get_textbox(rect).strip()
            ):
                raise Reject("原件只有文字，须按讲稿找真实配图。")
            scale = min(3, 960 / max(rect.width, rect.height))
            data = p.get_pixmap(matrix=pdf.Matrix(scale, scale), clip=rect, alpha=False).tobytes(
                "png"
            )
    else:
        if "clip" in asset:
            raise Reject("图片请在原图上使用以像素为单位的 clip_px。")
        data = path.read_bytes()
        if "clip_px" in asset:
            box = asset["clip_px"]
            if len(box) != 4 or not all(type(v) is int for v in box):
                raise Reject("图片 clip_px 需要四个整数像素坐标。")
            fixed = repair(bitmap(data), tuple(box))
            asset["clip_px"] = list(fixed)
            _, _, Image, _ = libs()
            with Image.open(BytesIO(data)) as im, BytesIO() as buf:
                crop = im.crop(fixed)
                if crop.mode not in ("RGB", "RGBA", "L", "LA", "P", "1", "I;16"):
                    crop = crop.convert("RGB")
                crop.save(buf, format="PNG")
                data = buf.getvalue()
    check_image(data, kind)
    return data if "clip_px" in asset and path.suffix.lower() != ".pdf" else None
