"""
Đọc bảng kê hoá đơn từ file Excel (.xlsx/.xlsm) một cách linh hoạt.

- Quét MỌI sheet (ưu tiên sheet đang hiện), tự tìm sheet chứa bảng hoá đơn.
- Tự tìm dòng tiêu đề ở bất kỳ vị trí nào (kể cả tiêu đề 2 dòng / ô gộp), không phụ thuộc thứ tự cột.
- Nhận diện cột theo tên tiêu đề, và kiểm tra lại bằng nội dung; nếu không có tiêu đề thì đoán cột theo dữ liệu.
- Chuẩn hoá: "1C23TSC" -> mẫu số 1 + ký hiệu C23TSC; 59.0 -> "59"; MST mất số 0 đầu; "17.474.000 đ" -> 17474000.
- Ô gộp (merge) được điền giá trị cho mọi ô trong vùng gộp.

Dùng:  python3 parse_invoice_excel.py <file.xlsx> [tên hiển thị] [--delete]
       --delete: xoá file sau khi đọc (file tạm do n8n ghi ra)
Output (stdout, 1 dòng JSON):
  {"status": "ok"|"error", "fileName", "newName", "invoices": [{invoiceNumber, amount, invoiceCode, taxId, invoiceForm, sheet, row}],
   "skipped": [{sheet,row,reason,...}], "sheets": [...], "warnings": [...], "message"}
"""
import json
import re
import sys
import unicodedata
from datetime import date, datetime
from pathlib import Path

import openpyxl

HEADER_SCAN_ROWS = 40
CODE_RE = re.compile(r"^([1-9])?([CK]\d{2}[A-Z]{3})$")  # [mẫu số] + C/K + 2 số năm + 3 chữ
TAX_RE = re.compile(r"^\d{10}(-\d{3})?$")
NUMBER_RE = re.compile(r"^\d{1,8}$")


# ---------- chuẩn hoá ----------
def norm(s):
    s = str(s or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9()/%. ]+", " ", s)).strip()


def cell_text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (datetime, date)):
        return v.strftime("%d/%m/%Y")
    return str(v).strip()


def parse_code(v):
    """Trả về (ký hiệu, mẫu số) hoặc (None, None)."""
    s = re.sub(r"[\s\-_./]", "", cell_text(v)).upper()
    m = CODE_RE.match(s)
    return (m.group(2), m.group(1)) if m else (None, None)


def parse_number(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(int(v)) if float(v).is_integer() and 0 < v < 10 ** 8 else None
    s = cell_text(v)
    s = re.sub(r"^(so|số|no\.?|#)\s*[:.]?\s*", "", s, flags=re.I).strip()
    return s if NUMBER_RE.match(s) and int(s) > 0 else None


def parse_tax(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        s = str(int(v))
    else:
        s = re.sub(r"[\s.]", "", cell_text(v))
    if re.match(r"^\d{9}(-\d{3})?$", s):  # Excel làm mất số 0 đầu
        s = "0" + s
    if re.match(r"^\d{13}$", s):
        s = f"{s[:10]}-{s[10:]}"
    return s if TAX_RE.match(s) else None


def parse_amount(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if v <= 0:
            return None
        return str(int(v)) if float(v).is_integer() else str(round(v, 2))
    s = re.sub(r"(vnd|vnđ|đ|d|usd|\$)\s*$", "", cell_text(v).lower()).strip().replace(" ", "")
    if re.match(r"^\d{1,3}([.,]\d{3})+$", s):  # 17.474.000 hoặc 17,474,000
        s = re.sub(r"[.,]", "", s)
    elif re.match(r"^\d{1,3}(\.\d{3})+,\d{1,2}$", s):  # 1.234.567,89
        s = s.replace(".", "").replace(",", ".")
    elif re.match(r"^\d{1,3}(,\d{3})+\.\d{1,2}$", s):  # 1,234,567.89
        s = s.replace(",", "")
    try:
        f = float(s)
    except ValueError:
        return None
    if f <= 0:
        return None
    return str(int(f)) if f.is_integer() else str(round(f, 2))


# ---------- nhận diện cột ----------
# (mẫu regex trên tiêu đề đã norm, điểm). Điểm âm = loại trừ.
HEADER_RULES = {
    "number": [(r"\bso (hoa don|hd|h d)\b", 100), (r"^so hd", 100), (r"\binvoice (no|number)\b", 90),
               (r"^so$", 40), (r"\bso\b.*\bhoa don\b", 70),
               (r"mau so|so tien|so tai khoan|ky hieu|so luong|ma so", -200)],
    "code": [(r"\bky hieu\b", 100), (r"\bserial\b", 80), (r"ky hieu mau", -30)],
    "tax": [(r"\bma so thue\b", 100), (r"\bmst\b", 100), (r"\btax (code|id)\b", 90),
            (r"nguoi ban|ben ban|phat hanh|nha cung cap|ncc", 20), (r"nguoi mua|ben mua", -150)],
    "amount": [(r"tong (cong )?tien thanh toan", 120), (r"gia tri hoa don", 110), (r"tong gia tri", 100),
               (r"tong cong", 80), (r"thanh tien", 60), (r"\bgia tri\b", 50), (r"\bso tien\b", 40),
               (r"\btotal\b|\bamount\b", 40),
               (r"giai ngan", -45), (r"tien hang|chua (co )?thue|truoc thue", -60),
               (r"\b(thue|vat|gtgt)\b(?!.*thanh toan)", -90), (r"ty gia|loai tien|don gia", -200)],
    "form": [(r"\bmau so\b", 100), (r"\bloai (hd|hoa don)\b", 60)],
}
FIELDS = ("number", "code", "tax", "amount", "form")
REQUIRED = ("number", "code", "tax", "amount")
VALUE_PARSERS = {"number": parse_number, "code": lambda v: parse_code(v)[0], "tax": parse_tax, "amount": parse_amount}


def header_score(field, text):
    t = norm(text)
    if not t:
        return 0
    best, penalty = 0, 0
    for pat, pts in HEADER_RULES[field]:
        if re.search(pat, t):
            if pts < 0:
                penalty += pts
            else:
                best = max(best, pts)
    return best + penalty if best else penalty


def load_grid(ws):
    """Ma trận giá trị, ô gộp được điền đủ."""
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    for rng in ws.merged_cells.ranges:
        v = ws.cell(rng.min_row, rng.min_col).value
        for r in range(rng.min_row, min(rng.max_row, len(rows)) + 1):
            row = rows[r - 1]
            for c in range(rng.min_col, rng.max_col + 1):
                if c - 1 < len(row):
                    row[c - 1] = v
    # cắt dòng/cột trống ở cuối
    while rows and all(v in (None, "") for v in rows[-1]):
        rows.pop()
    width = max((max((i + 1 for i, v in enumerate(r) if v not in (None, "")), default=0) for r in rows), default=0)
    return [r[:width] + [None] * (width - len(r)) for r in rows]


def content_ratio(grid, start, col, field, limit=300):
    vals = [grid[r][col] for r in range(start, min(len(grid), start + limit)) if col < len(grid[r])]
    vals = [v for v in vals if cell_text(v)]
    if not vals:
        return 0.0
    return sum(1 for v in vals if VALUE_PARSERS[field](v)) / len(vals)


def detect_columns(grid):
    """Trả về (header_row_index | -1, {field: col}, {field: header_text})."""
    best = (-1, 0, {}, {}, 0, [])  # (header_row, so_dong_tieu_de, cols, labels, score, texts)
    width = max((len(r) for r in grid), default=0)

    def row_texts(r):
        return [cell_text(grid[r][c]) if c < len(grid[r]) else "" for c in range(width)]

    def looks_like_data(texts):
        return sum(1 for t in texts if t and any(VALUE_PARSERS[f](t) for f in ("code", "tax", "amount"))) >= 2

    def score_texts(texts):
        cols, labels, total = {}, {}, 0
        for field in FIELDS:
            # hoà điểm -> lấy cột bên trái (vd "Số HĐ" đứng trước "Số HĐ xác thực")
            scored = sorted(((-header_score(field, t), c) for c, t in enumerate(texts) if c not in cols.values()))
            scored = [(-s, c) for s, c in scored]
            if scored and scored[0][0] >= 40:
                cols[field], labels[field] = scored[0][1], texts[scored[0][1]]
                total += scored[0][0]
        return cols, labels, total

    for h in range(min(HEADER_SCAN_ROWS, len(grid))):
        single = row_texts(h)
        if looks_like_data(single):
            continue
        options = [(1, single)]
        # tiêu đề 2 dòng (vd "Số tiền" / "(VNĐ)"), chỉ khi dòng dưới không phải dữ liệu
        if h + 1 < len(grid):
            below = row_texts(h + 1)
            if not looks_like_data(below):
                options.append((2, [a if (not b or b == a or re.match(r"^\(?\d+\)?$", b)) else (f"{a} {b}" if a else b)
                                    for a, b in zip(single, below)]))
        for span, texts in options:
            cols, labels, total = score_texts(texts)
            found = sum(1 for f in REQUIRED if f in cols)
            adj = total - (10 if span == 2 else 0)  # hoà điểm -> ưu tiên tiêu đề 1 dòng
            if found >= 2 and adj > best[4]:
                best = (h, span, cols, labels, adj, texts)
    header, span, cols, labels, _, header_texts = best
    start = header + span if header >= 0 else 0

    # bỏ dòng đánh số cột: (1) (2) (3)... hoặc 1 2 3 ...
    while start < len(grid):
        cells = [cell_text(v) for v in grid[start] if cell_text(v)]
        if cells and all(re.match(r"^\(?\d{1,2}\)?$", x) for x in cells) and len(cells) >= 3 and \
                [int(re.sub(r"\D", "", x)) for x in cells] == sorted(int(re.sub(r"\D", "", x)) for x in cells):
            start += 1
        else:
            break

    # kiểm tra cột theo nội dung; cột thiếu/sai thì đoán theo dữ liệu
    for field in REQUIRED:
        if field in cols and content_ratio(grid, start, cols[field], field) >= 0.5:
            continue
        candidates = []
        for c in range(width):
            if c in [cols.get(f) for f in REQUIRED if f != field]:
                continue
            ratio = content_ratio(grid, start, c, field)
            if ratio >= 0.6:
                own = header_texts[c] if c < len(header_texts) else ""
                candidates.append((ratio + max(0, header_score(field, own)) / 1000, c))
        if field == "number":  # loại cột STT (1,2,3,... liên tiếp)
            candidates = [x for x in candidates if not _looks_like_index(grid, start, x[1])]
        if field == "amount":  # tiền thường là số lớn nhất, nhiều giá trị khác nhau
            candidates = [(r + _magnitude(grid, start, c) / 100, c) for r, c in candidates
                          if c != cols.get("tax") and not _looks_like_index(grid, start, c)]
        if candidates:
            cols[field] = max(candidates)[1]
            own = header_texts[cols[field]] if cols[field] < len(header_texts) else ""
            labels[field] = own if header_score(field, own) > 0 else \
                f"(đoán theo dữ liệu, cột {openpyxl.utils.get_column_letter(cols[field] + 1)})"
        else:
            cols.pop(field, None)
    return header, start, cols, labels


def _looks_like_index(grid, start, col):
    nums = [parse_number(grid[r][col]) for r in range(start, min(len(grid), start + 50))]
    nums = [int(n) for n in nums if n]
    return len(nums) >= 3 and nums[:len(nums)] == list(range(nums[0], nums[0] + len(nums)))


def _magnitude(grid, start, col):
    vals = [parse_amount(grid[r][col]) for r in range(start, min(len(grid), start + 100))]
    vals = [float(v) for v in vals if v]
    return min(5.0, len(str(int(sorted(vals)[len(vals) // 2])))) if vals else 0


# ---------- đọc sheet ----------
def parse_sheet(ws):
    grid = load_grid(ws)
    info = {"sheet": ws.title, "hidden": ws.sheet_state != "visible", "invoices": 0}
    if not grid:
        return info, [], []
    header, start, cols, labels = detect_columns(grid)
    info.update(headerRow=header + 1 if header >= 0 else None,
                columns={f: {"col": openpyxl.utils.get_column_letter(c + 1), "header": labels.get(f, "")}
                         for f, c in cols.items()})
    missing = [f for f in REQUIRED if f not in cols]
    if missing:
        info["missing"] = missing
        return info, [], []

    invoices, skipped = [], []
    last_code, last_tax, last_form = None, None, None
    for r in range(start, len(grid)):
        row = grid[r]
        get = lambda f: row[cols[f]] if f in cols and cols[f] < len(row) else None
        raw_number = cell_text(get("number"))
        if not raw_number:
            continue  # dòng trống, dòng tổng cộng, chữ ký...
        number = parse_number(get("number"))
        if not number:
            if re.search(r"\d", raw_number) and len(raw_number) <= 20 and not re.match(r"^\(\d{1,2}\)$", raw_number):
                skipped.append({"sheet": ws.title, "row": r + 1, "reason": "Số hoá đơn không hợp lệ", "value": raw_number})
            continue
        code, form = parse_code(get("code"))
        raw_code = cell_text(get("code"))
        if not code and not raw_code:
            code, form = last_code, last_form  # ô trống: lấy theo dòng trên (bảng kê nhóm theo người bán)
        tax = parse_tax(get("tax")) or (last_tax if not cell_text(get("tax")) else None)
        amount = parse_amount(get("amount"))
        if "form" in cols and not form:
            m = re.match(r"^0*([1-9])", cell_text(get("form")))
            form = m.group(1) if m else None

        problems = []
        if not code:
            problems.append(f'ký hiệu "{raw_code}"')
        if not tax:
            problems.append(f'MST "{cell_text(get("tax"))}"')
        if not amount:
            problems.append(f'số tiền "{cell_text(get("amount"))}"')
        if problems:
            skipped.append({"sheet": ws.title, "row": r + 1, "invoice": number, "reason": "Sai/thiếu " + ", ".join(problems)})
            continue
        last_code, last_tax, last_form = code, tax, form
        invoices.append({"invoiceNumber": number, "amount": amount, "invoiceCode": code, "taxId": tax,
                         "invoiceForm": form, "sheet": ws.title, "row": r + 1})
    info["invoices"] = len(invoices)
    return info, invoices, skipped


def parse_workbook(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    sheets, results = [], []
    for ws in wb.worksheets:
        if ws.sheet_state == "veryHidden":
            continue
        info, inv, sk = parse_sheet(ws)
        sheets.append(info)
        results.append((info, inv, sk))

    # Ưu tiên sheet đang hiện; chỉ dùng sheet ẩn khi không sheet hiện nào có hoá đơn
    visible = [x for x in results if not x[0]["hidden"] and x[1]]
    chosen = visible or sorted([x for x in results if x[1]], key=lambda x: -len(x[1]))[:1]

    invoices, skipped, seen, warnings = [], [], set(), []
    for info, inv, sk in chosen:
        info["used"] = True
        skipped.extend(sk)
        for i in inv:
            key = (i["invoiceCode"], i["invoiceNumber"], i["taxId"])
            if key in seen:
                skipped.append({"sheet": i["sheet"], "row": i["row"], "invoice": i["invoiceNumber"], "reason": "Trùng hoá đơn đã có"})
                continue
            seen.add(key)
            invoices.append(i)
    if chosen and chosen[0][0]["hidden"]:
        warnings.append(f"Không có sheet đang hiện nào chứa hoá đơn, đã dùng sheet ẩn '{chosen[0][0]['sheet']}'")
    if len(chosen) > 1:
        warnings.append("Gộp hoá đơn từ các sheet: " + ", ".join(c[0]["sheet"] for c in chosen))
    return invoices, skipped, sheets, warnings


def main():
    save_to = None
    argv = sys.argv[1:]
    if "--save-invoices" in argv:
        i = argv.index("--save-invoices")
        save_to = Path(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    args = [a for a in argv if a != "--delete"]
    if not args:
        print(__doc__)
        sys.exit(1)
    path = Path(args[0])
    display = args[1] if len(args) > 1 else path.name
    out = {"status": "ok", "fileName": display, "newName": re.sub(r"\.(xlsx|xlsm|xls)$", "", display, flags=re.I),
           "invoices": [], "skipped": [], "sheets": [], "warnings": [], "message": None}
    try:
        inv, sk, sheets, warns = parse_workbook(path)
        out.update(invoices=inv, skipped=sk, sheets=sheets, warnings=warns)
        if not inv:
            out["status"] = "error"
            out["message"] = "Không tìm thấy bảng hoá đơn hợp lệ (cần các cột: Ký hiệu, Số hoá đơn, MST người bán, Giá trị hoá đơn)"
    except Exception as e:
        out.update(status="error", message=f"Không đọc được file Excel: {type(e).__name__}: {e}")
    if save_to and out["invoices"]:
        save_to.write_text(json.dumps(out["invoices"], ensure_ascii=False), encoding="utf-8")
        out["invoicesFile"] = str(save_to)
    print(json.dumps(out, ensure_ascii=False))
    if "--delete" in sys.argv:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
