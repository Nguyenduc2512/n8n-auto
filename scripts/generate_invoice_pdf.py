"""
Xuất kết quả tra cứu ra 2 file PDF (khổ A4):
  - <tên>_AnhTraCuu_<thời gian>.pdf   : ảnh chụp màn hình, 3 ảnh / trang, theo thứ tự trong file Excel
  - <tên>_KetQuaTraCuu_<thời gian>.pdf: bảng tổng hợp kết quả + ghi chú các dòng Excel bị bỏ qua

Input (base64 JSON qua stdin hoặc `--b64 <base64>`):
  {"folder": "/data/outputs/20251230_032459", "newName": "tra cuu HD 29.12",
   "results": [ ...results của fill_invoice_form.py... ]}   # results không bắt buộc
Output: 1 dòng JSON trên stdout:
  {"files": [{"kind": "screenshots"|"summary", "filename", "path", "pages"}, ...],
   "filename", "path"}   # filename/path = file ảnh (giữ tương thích)
        hoặc {"error": "..."} kèm exit code 1.
"""
import base64
import glob
import json
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# A4 @ 150 DPI
DPI = 150
PAGE_W, PAGE_H = 1240, 1754
MARGIN = 50
IMAGES_PER_PAGE = 3
IMAGE_GAP = 30

STATUS_LABEL = {"ok": "TỒN TẠI", "not_found": "KHÔNG TỒN TẠI", "error": "LỖI"}
STATUS_COLOR = {"ok": (22, 128, 61), "not_found": (180, 83, 9), "error": (185, 28, 28)}


def fail(msg):
    print(json.dumps({"error": msg}, ensure_ascii=False), flush=True)
    sys.exit(1)


def to_camel_ascii(s):
    if not s:
        return ""
    s = s.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    parts = re.sub(r"[^a-zA-Z0-9]+", " ", s).split()
    if not parts:
        return ""
    return parts[0].lower() + "".join(p.capitalize() for p in parts[1:])


def read_data():
    if "--b64" in sys.argv:
        raw = sys.argv[sys.argv.index("--b64") + 1]
    else:
        raw = sys.stdin.read().strip()
    if not raw:
        fail("Không nhận được dữ liệu đầu vào")
    try:
        return json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception:
        return json.loads(raw)


def load_font(size, bold=False):
    # DejaVu (apk font-dejavu) hỗ trợ đầy đủ tiếng Việt; Arial chỉ để chạy thử trên macOS
    names = ["DejaVuSans-Bold", "FreeSansBold", "Arial Bold"] if bold else ["DejaVuSans", "FreeSans", "Arial"]
    dirs = ["/usr/share/fonts/**", "/System/Library/Fonts/Supplemental", "/Library/Fonts"]
    for name in names:
        for path in [p for d in dirs for p in glob.glob(f"{d}/{name}.tt*", recursive=True)
                     + glob.glob(f"{d}/{name}.otf", recursive=True)]:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


FONT = load_font(24)
FONT_BOLD = load_font(26, bold=True)
FONT_TITLE = load_font(40, bold=True)
FONT_SMALL = load_font(20)


def blank_page():
    return Image.new("RGB", (PAGE_W, PAGE_H), "white")


def truncate(draw, text, font, max_w):
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


class PdfWriter:
    """Ghi từng trang vào PDF để không giữ toàn bộ ảnh trong RAM."""

    def __init__(self, path):
        self.path = path
        self.pages = 0

    def add(self, page):
        page.save(self.path, "PDF", resolution=DPI, append=self.pages > 0)
        self.pages += 1


def write_parts(pages, base, max_bytes):
    """Ghi các trang vào 1 hoặc nhiều file <= max_bytes (0 = không giới hạn).
    Trước khi thêm trang, ước lượng dung lượng trang tới bằng trang lớn nhất đã gặp để không vượt giới hạn."""
    parts = [PdfWriter(str(base))]
    size, biggest = 0, 0
    for page in pages:
        cur = parts[-1]
        if max_bytes and cur.pages and size + biggest * 1.1 > max_bytes:
            cur = PdfWriter(str(base.with_name(f"{base.stem}_p{len(parts) + 1}.pdf")))
            parts.append(cur)
            size = 0
        cur.add(page)
        new_size = Path(cur.path).stat().st_size
        biggest = max(biggest, new_size - size)
        size = new_size
    if len(parts) > 1:  # đổi tên phần 1 cho đồng bộ: _p1, _p2, ...
        first = base.with_name(f"{base.stem}_p1.pdf")
        base.rename(first)
        parts[0].path = str(first)
    return [{"part": i, "parts": len(parts), "filename": Path(w.path).name, "path": w.path,
             "pages": w.pages, "bytes": Path(w.path).stat().st_size} for i, w in enumerate(parts, 1)]


def summary_pages(title, results, skipped=(), warnings=()):
    """Trang tổng hợp: tiêu đề, thống kê và bảng danh sách hoá đơn."""
    counts = {k: sum(1 for r in results if r.get("status") == k) for k in STATUS_LABEL}
    row_h = 40
    cols = [("STT", 70), ("Số HĐ", 170), ("Ký hiệu", 150), ("MST", 190), ("Kết quả", 560)]

    pages, page, draw, y = [], None, None, 0

    def new_page(first):
        nonlocal page, draw, y
        page = blank_page()
        draw = ImageDraw.Draw(page)
        y = MARGIN
        if first:
            draw.text((MARGIN, y), "KẾT QUẢ TRA CỨU HOÁ ĐƠN ĐIỆN TỬ", font=FONT_TITLE, fill="black")
            y += 60
            draw.text((MARGIN, y), title, font=FONT_BOLD, fill=(60, 60, 60))
            y += 40
            draw.text((MARGIN, y), f"Thời gian: {datetime.now():%d/%m/%Y %H:%M}  ·  Nguồn: hoadondientu.gdt.gov.vn",
                      font=FONT_SMALL, fill=(90, 90, 90))
            y += 45
            stats = (f"Tổng: {len(results)}   ·   Tồn tại: {counts['ok']}   ·   "
                     f"Không tồn tại: {counts['not_found']}   ·   Lỗi: {counts['error']}")
            draw.text((MARGIN, y), stats, font=FONT_BOLD, fill="black")
            y += 60
        x = MARGIN
        draw.rectangle([MARGIN, y, PAGE_W - MARGIN, y + row_h], fill=(235, 238, 242))
        for name, w in cols:
            draw.text((x + 8, y + 8), name, font=FONT_BOLD, fill="black")
            x += w
        y += row_h
        pages.append(page)

    new_page(True)
    for i, r in enumerate(results, 1):
        if y + row_h > PAGE_H - MARGIN:
            new_page(False)
        status = r.get("status", "error")
        label = STATUS_LABEL.get(status, status)
        if status == "error" and r.get("message"):
            label = f"{label}: {r['message']}"
        cells = [str(i), str(r.get("invoice", "")), str(r.get("invoiceCode", "")), str(r.get("taxId", "")), label]
        x = MARGIN
        for (name, w), text in zip(cols, cells):
            color = STATUS_COLOR.get(status, "black") if name == "Kết quả" else "black"
            draw.text((x + 8, y + 8), truncate(draw, text, FONT, w - 16), font=FONT, fill=color)
            x += w
        draw.line([MARGIN, y + row_h, PAGE_W - MARGIN, y + row_h], fill=(220, 220, 220))
        y += row_h

    # Ghi chú khi đọc Excel: cảnh báo + các dòng bị bỏ qua
    notes = [f"• {w}" for w in warnings]
    for sk in skipped:
        line = f"• Sheet '{sk.get('sheet', '')}' dòng {sk.get('row', '?')}: {sk.get('reason', '')}"
        if sk.get("invoice"):
            line += f" (HĐ {sk['invoice']})"
        if sk.get("value"):
            line += f' – "{sk["value"]}"'
        notes.append(line)
    if notes:
        y += 30
        heading = f"Ghi chú khi đọc file Excel ({len(skipped)} dòng bị bỏ qua)"
        for idx, line in enumerate([None] + notes):
            if y + row_h > PAGE_H - MARGIN:
                page = blank_page()
                draw = ImageDraw.Draw(page)
                pages.append(page)
                y = MARGIN
            if line is None:
                draw.text((MARGIN, y), heading, font=FONT_BOLD, fill=(180, 83, 9))
            else:
                draw.text((MARGIN, y), truncate(draw, line, FONT_SMALL, PAGE_W - 2 * MARGIN), font=FONT_SMALL,
                          fill=(60, 60, 60))
            y += row_h if line is None else 32
    return pages


def image_pages(paths):
    """Xếp ảnh theo chiều dọc, IMAGES_PER_PAGE ảnh / trang, mỗi ảnh co vừa ô của nó (giữ tỉ lệ)."""
    slot_w = PAGE_W - 2 * MARGIN
    slot_h = (PAGE_H - 2 * MARGIN - IMAGE_GAP * (IMAGES_PER_PAGE - 1)) // IMAGES_PER_PAGE
    for i in range(0, len(paths), IMAGES_PER_PAGE):
        page = blank_page()
        draw = ImageDraw.Draw(page)
        for j, path in enumerate(paths[i:i + IMAGES_PER_PAGE]):
            top = MARGIN + j * (slot_h + IMAGE_GAP)
            with Image.open(path) as im:
                im = im.convert("RGB")
                scale = min(slot_w / im.width, slot_h / im.height)
                im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
            x = MARGIN + (slot_w - im.width) // 2
            page.paste(im, (x, top))
            draw.rectangle([x - 1, top - 1, x + im.width, top + im.height], outline=(200, 200, 200))
        yield page


def main():
    data = read_data()
    if isinstance(data, list):  # tương thích kiểu cũ: mảng item n8n
        merged = {}
        for d in data:
            merged.update(d)
        data = merged

    folder = Path(str(data.get("folder") or ""))
    if not str(folder) or not folder.is_absolute():
        folder = Path("/data/outputs") / folder
    if not folder.is_dir():
        fail(f"Không tìm thấy thư mục ảnh: {folder}")

    new_name = data.get("newName") or "ket qua tra cuu"
    safe_name = to_camel_ascii(new_name) or "traCuu"
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    images_file = folder / f"{safe_name}_AnhTraCuu_{stamp}.pdf"
    summary_file = folder / f"{safe_name}_KetQuaTraCuu_{stamp}.pdf"

    results = data.get("results") or []
    if not results and (folder / "results.json").is_file():
        results = json.loads((folder / "results.json").read_text(encoding="utf-8")).get("results") or []
    # Thứ tự ảnh theo đúng thứ tự trong file Excel; ảnh lạ (nếu có) thêm vào cuối
    entries, seen = [], set()
    for r in results:
        p = r.get("path") or r.get("screenshot")
        if p and Path(p).is_file():
            entries.append((Path(p), r))
            seen.add(Path(p).resolve())
    for f in sorted(folder.iterdir(), key=lambda f: f.stat().st_mtime):
        if f.suffix.lower() in (".png", ".jpg", ".jpeg") and "_captcha" not in f.name and f.resolve() not in seen:
            status = "error" if ".error" in f.name.lower() else "ok"
            entries.append((f, {"invoice": f.stem.replace(".error", ""), "status": status}))

    if not entries and not results:
        fail(f"Không có ảnh nào trong {folder}")

    files = []
    # maxPartMB: mỗi file PDF không vượt quá dung lượng này (để gửi kèm email)
    max_bytes = float(data.get("maxPartMB") or 0) * 1024 * 1024
    try:
        summary_iter = summary_pages(new_name, results or [r for _, r in entries],
                                     data.get("skipped") or [], data.get("warnings") or [])
        files += [{"kind": "summary", **f} for f in write_parts(summary_iter, summary_file, max_bytes)]
        if entries:
            files += [{"kind": "screenshots", **f}
                      for f in write_parts(image_pages([p for p, _ in entries]), images_file, max_bytes)]
    except Exception as e:
        for f in list(folder.glob(f"{images_file.stem}*.pdf")) + list(folder.glob(f"{summary_file.stem}*.pdf")):
            f.unlink(missing_ok=True)
        fail(f"Lỗi tạo PDF: {type(e).__name__}: {e}")

    print(json.dumps({"files": files, "filename": files[0]["filename"], "path": files[0]["path"]},
                     ensure_ascii=False), flush=True)

    # Ảnh đã nằm trong PDF -> dọn ảnh và captcha còn sót
    for f in folder.iterdir():
        if f.suffix.lower() in (".png", ".jpg", ".jpeg"):
            try:
                f.unlink()
            except Exception:
                pass


if __name__ == "__main__":
    main()
