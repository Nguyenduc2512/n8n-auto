"""
Giải captcha SVG của hoadondientu.gdt.gov.vn mà không cần AI/dịch vụ ngoài.

Captcha được sinh bởi thư viện svg-captcha: mỗi ký tự là 1 <path fill="..."> riêng,
đường nhiễu là <path fill="none" stroke="...">. Cách giải:
  1. Bỏ các path nhiễu, sắp các path ký tự theo toạ độ x.
  2. Mỗi ký tự -> "chữ ký" (số subpath Z, số đường cong Q) + bitmap 20x20 đã chuẩn hoá.
  3. So với mẫu đã gán nhãn trong captcha_templates.json (khoảng cách Hamming nhỏ nhất).

Dùng:
  from captcha_svg_solver import solve_svg
  text = solve_svg(svg_string)          # ném CaptchaUnsolvable nếu không chắc chắn

Tạo lại file mẫu (khi trang đổi font):
  python3 captcha_svg_solver.py build <labels.json>
  với labels.json = [{"svg": "<svg...>", "text": "ABC123"}, ...]
"""
import json
import re
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

TEMPLATES_FILE = Path(__file__).with_name("captcha_templates.json")
BITMAP = 20
MAX_DISTANCE = 45  # /400 điểm ảnh. Đo trên 516 ký tự: cùng ký tự <= 26, khác ký tự cùng chữ ký >= 65

_TOK = re.compile(r"([MLQCZ])|(-?\d*\.?\d+)")
_PATH = re.compile(r"<path\b[^>]*>")
_D = re.compile(r'\bd="([^"]*)"')


class CaptchaUnsolvable(Exception):
    pass


def _subpaths(d):
    toks = [a or float(b) for a, b in _TOK.findall(d)]
    polys, cur, i, cmd, pos = [], [], 0, None, (0.0, 0.0)
    while i < len(toks):
        t = toks[i]
        if isinstance(t, str):
            cmd = t
            i += 1
            if cmd == "Z":
                if cur:
                    polys.append(cur)
                cur = []
                continue
        if cmd == "M":
            if cur:
                polys.append(cur)
            pos = (toks[i], toks[i + 1])
            cur = [pos]
            i += 2
        elif cmd == "L":
            pos = (toks[i], toks[i + 1])
            cur.append(pos)
            i += 2
        elif cmd == "Q":
            c, e, p0 = (toks[i], toks[i + 1]), (toks[i + 2], toks[i + 3]), pos
            for k in range(1, 7):
                u = k / 6
                cur.append(((1 - u) ** 2 * p0[0] + 2 * (1 - u) * u * c[0] + u * u * e[0],
                            (1 - u) ** 2 * p0[1] + 2 * (1 - u) * u * c[1] + u * u * e[1]))
            pos = e
            i += 4
        else:  # lệnh không hỗ trợ -> bỏ qua 1 token để không lặp vô hạn
            i += 1
    if cur:
        polys.append(cur)
    return polys


def _bitmap(d, scale=3):
    polys = _subpaths(d)
    xs = [p[0] for q in polys for p in q]
    ys = [p[1] for q in polys for p in q]
    x0, y0 = min(xs), min(ys)
    w, h = int((max(xs) - x0) * scale) + 4, int((max(ys) - y0) * scale) + 4
    img = Image.new("1", (w, h), 0)
    for q in polys:  # XOR từng subpath -> giữ đúng các lỗ (even-odd)
        m = Image.new("1", (w, h), 0)
        ImageDraw.Draw(m).polygon([((x - x0) * scale + 2, (y - y0) * scale + 2) for x, y in q], fill=1)
        img = ImageChops.logical_xor(img, m)
    small = img.convert("L").resize((BITMAP, BITMAP))
    return "".join("1" if v > 100 else "0" for v in small.getdata()), min(xs)


def glyphs(svg):
    """Trả về list (signature, bitmap) theo thứ tự trái -> phải."""
    out = []
    for tag in _PATH.findall(svg):
        if 'fill="none"' in tag:
            continue
        m = _D.search(tag)
        if not m:
            continue
        d = m.group(1)
        cmds = re.findall(r"[A-Za-z]", d)
        bits, x = _bitmap(d)
        out.append((x, f"{cmds.count('Z')},{cmds.count('Q')}", bits))
    out.sort(key=lambda g: g[0])
    return [(sig, bits) for _, sig, bits in out]


_templates = None


def _load():
    global _templates
    if _templates is None:
        _templates = json.loads(TEMPLATES_FILE.read_text())["templates"]
    return _templates


def _dist(a, b):
    return sum(x != y for x, y in zip(a, b))


def solve_svg(svg, expected_len=6):
    gl = glyphs(svg)
    if expected_len and len(gl) != expected_len:
        raise CaptchaUnsolvable(f"SVG có {len(gl)} ký tự, mong đợi {expected_len}")
    templates = _load()
    text = []
    for sig, bits in gl:
        cands = [t for t in templates if t["sig"] == sig]
        if not cands:
            raise CaptchaUnsolvable(f"Ký tự lạ: chữ ký {sig} chưa có trong mẫu")
        best = min(((_dist(bits, b), t["char"]) for t in cands for b in t["bitmaps"]), key=lambda x: x[0])
        if best[0] > MAX_DISTANCE:
            raise CaptchaUnsolvable(f"Ký tự lạ (sig {sig}, khoảng cách {best[0]})")
        text.append(best[1])
    return "".join(text)


def build_templates(labeled, per_char=5):
    """labeled: [{"svg": ..., "text": ...}] -> ghi captcha_templates.json"""
    by = {}
    for item in labeled:
        gl = glyphs(item["svg"])
        if len(gl) != len(item["text"]):
            continue
        for ch, (sig, bits) in zip(item["text"], gl):
            by.setdefault((ch, sig), []).append(bits)
    templates = [{"char": ch, "sig": sig, "bitmaps": bms[:per_char]} for (ch, sig), bms in sorted(by.items())]
    TEMPLATES_FILE.write_text(json.dumps({"bitmap": BITMAP, "templates": templates}, indent=1))
    return templates


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "build":
        t = build_templates(json.loads(Path(sys.argv[2]).read_text()))
        print(f"Đã ghi {len(t)} mẫu, {len({x['char'] for x in t})} ký tự -> {TEMPLATES_FILE}")
    elif len(sys.argv) == 2:
        print(solve_svg(Path(sys.argv[1]).read_text()))
    else:
        print(__doc__)
