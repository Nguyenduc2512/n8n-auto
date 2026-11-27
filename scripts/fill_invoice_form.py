"""
Tra cứu hoá đơn trên https://hoadondientu.gdt.gov.vn và chụp màn hình kết quả.

Input : danh sách hoá đơn dạng JSON, truyền qua `--b64 <base64>` hoặc stdin
        [{"invoiceNumber": "59", "amount": 17474000, "invoiceCode": "C25THP", "taxId": "0202156257"}, ...]
Output: đúng 1 dòng JSON trên stdout (mọi log khác ghi ra stderr)
        {"status": "done"|"error", "folder": "<timestamp>", "folderPath": "...", "message": ..., "results": [...]}
        results[i].status: "ok" | "not_found" | "error"

Cấu hình qua biến môi trường:
  CAPTCHA_PROVIDER        "svg" (mặc định, tự giải - miễn phí) | "openai"
  CAPTCHA_FALLBACK        dự phòng khi tự giải SVG thất bại: "none" (mặc định) | "openai"
  OPENAI_API_KEY          API key OpenAI (bắt buộc khi CAPTCHA_PROVIDER=openai)
  OPENAI_MODEL            mặc định "gpt-6.1-sol"
  OPENAI_REASONING_EFFORT mặc định "low" (low|medium|high...) - đọc captcha không cần suy luận sâu
  MAX_RETRIES             (mặc định 5) số lần thử cho mỗi hoá đơn
"""
import base64
import io
import json
import os
import re
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import requests
from PIL import Image
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

sys.path.insert(0, str(Path(__file__).resolve().parent))
from captcha_svg_solver import CaptchaUnsolvable, solve_svg, _load as load_svg_templates  # noqa: E402
import jobs  # noqa: E402

# ===== CONFIG =====
PORTAL_URL = "https://hoadondientu.gdt.gov.vn"
CHROME_BIN = os.environ.get("CHROME_BIN", "/usr/bin/chromium-browser")
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH", "/usr/lib/chromium/chromedriver")
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/outputs"))
WINDOW_SIZE = (1920, 1000)

CAPTCHA_PROVIDER = os.environ.get("CAPTCHA_PROVIDER", "svg").strip().lower()
CAPTCHA_FALLBACK = os.environ.get("CAPTCHA_FALLBACK", "none").strip().lower()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6.1-sol").strip()
OPENAI_REASONING_EFFORT = os.environ.get("OPENAI_REASONING_EFFORT", "low").strip()
OPENAI_BASE = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
OPENAI_PROMPT = (
    "This image is a CAPTCHA from a web form. Read the characters shown in it, left to right. "
    "Ignore background noise, lines and dots. The characters are uppercase Latin letters and digits only. "
    "Reply with ONLY those characters, no spaces, no punctuation, no explanation."
)

MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "5"))
RESULT_TIMEOUT = 30  # giây chờ cổng trả kết quả sau khi bấm Tìm kiếm
# Giới hạn thời gian 1 lượt (không tính lúc chờ hàng đợi): mặc định 60s/hoá đơn + 10 phút
JOB_SECONDS_PER_INVOICE = int(os.environ.get("JOB_SECONDS_PER_INVOICE", "60"))
JOB_EXTRA_SECONDS = int(os.environ.get("JOB_EXTRA_SECONDS", "600"))

TEXT_NOT_FOUND = "Không tồn tại hóa đơn"
TEXT_FOUND = "Tồn tại hóa đơn"  # chữ T hoa -> không khớp với "Không tồn tại"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class FatalError(Exception):
    """Lỗi làm cho việc tra cứu các hoá đơn tiếp theo là vô nghĩa."""


class JobAborted(BaseException):
    """Lượt bị dừng từ bên ngoài (Stop trên n8n, restart, kill) hoặc quá thời gian.
    Kế thừa BaseException để không bị các khối `except Exception` nuốt mất -> luôn chạy tới `finally`."""


_ABORTING = {"reason": None}


def _install_abort_handlers():
    """SIGTERM/SIGINT/SIGHUP mặc định giết Python ngay, bỏ qua `finally` -> Chromium mồ côi.
    Chuyển thành exception để dọn dẹp (đóng trình duyệt, nhả hàng đợi, ghi trạng thái) rồi mới thoát."""
    def handler(signum, _frame):
        if _ABORTING["reason"]:
            return  # đang dọn dẹp, bỏ qua tín hiệu lặp lại
        _ABORTING["reason"] = ("Quá thời gian cho phép" if signum == signal.SIGALRM
                               else f"Bị dừng từ bên ngoài ({signal.Signals(signum).name})")
        raise JobAborted(_ABORTING["reason"])
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
        signal.signal(sig, handler)


# ===== INPUT / OUTPUT =====
def read_invoices():
    if "--file" in sys.argv:  # danh sách hoá đơn trong file JSON (không giới hạn độ dài như tham số lệnh)
        f = Path(sys.argv[sys.argv.index("--file") + 1])
        data = json.loads(f.read_text(encoding="utf-8"))
        if f.name.startswith("_excel_"):
            f.unlink(missing_ok=True)  # file tạm do bước đọc Excel tạo ra
        return data.get("invoices", []) if isinstance(data, dict) else data
    if "--b64" in sys.argv:
        raw = sys.argv[sys.argv.index("--b64") + 1]
    else:
        raw = sys.stdin.read().strip()
    if not raw:
        return []
    try:
        data = json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception:
        data = json.loads(raw)  # cho phép truyền JSON thường qua stdin
    if isinstance(data, dict):
        data = data.get("invoices", [])
    return data or []


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def safe_filename(s):
    return re.sub(r'[\\/:*?"<>|\s]+', "_", str(s)).strip("_") or "unknown"


def normalize_amount(v):
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s.replace(",", "").replace(" ", "")


# ===== OPENAI (GPT) =====
def _openai_error(r):
    try:
        err = r.json().get("error") or {}
    except ValueError:
        err = {}
    return err.get("code") or err.get("type") or "", err.get("message") or r.text[:300]


def openai_request(method, path, payload=None, timeout=90):
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    for attempt in range(4):
        try:
            r = requests.request(method, f"{OPENAI_BASE}{path}", json=payload, headers=headers, timeout=timeout)
        except requests.RequestException as e:
            if attempt == 3:
                raise RuntimeError(f"Lỗi mạng khi gọi OpenAI: {e}")
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 200:
            return r.json()
        code, msg = _openai_error(r)
        if r.status_code in (401, 403):
            raise FatalError(f"OpenAI: API key không hợp lệ hoặc không có quyền ({r.status_code}) - {msg}")
        if r.status_code == 404:
            raise FatalError(f"OpenAI: không dùng được model '{OPENAI_MODEL}' - {msg}")
        if r.status_code == 429 and code == "insufficient_quota":
            raise FatalError(f"OpenAI: tài khoản hết hạn mức/credit - {msg}")
        if r.status_code == 400:
            raise FatalError(f"OpenAI: request không hợp lệ (400) - {msg}")
        if r.status_code == 429 or r.status_code >= 500:
            wait = float(r.headers.get("retry-after", 0) or 0) or 3 * (attempt + 1)
            log(f"⏳ OpenAI {r.status_code} ({code}), chờ {wait:.0f}s rồi thử lại")
            time.sleep(min(wait, 30))
            continue
        raise RuntimeError(f"OpenAI lỗi {r.status_code}: {msg}")
    raise RuntimeError("OpenAI liên tục báo quá tải/giới hạn tốc độ")


def check_openai_account():
    if not OPENAI_API_KEY:
        raise FatalError("Chưa cấu hình biến môi trường OPENAI_API_KEY")
    openai_request("GET", f"/models/{OPENAI_MODEL}", timeout=20)
    log(f"🤖 Đọc captcha bằng OpenAI model {OPENAI_MODEL} (reasoning: {OPENAI_REASONING_EFFORT})")


def _response_text(data):
    if data.get("output_text"):
        return data["output_text"]
    parts = []
    for item in data.get("output", []):
        if item.get("type") == "message":
            for c in item.get("content", []):
                if c.get("type") == "output_text":
                    parts.append(c.get("text", ""))
    return "".join(parts)


def solve_captcha_openai(pil_img):
    # Model vision đọc tốt ảnh màu gốc; chỉ phóng to để nét hơn
    img = pil_img.convert("RGB")
    img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("utf-8")

    payload = {
        "model": OPENAI_MODEL,
        "input": [{
            "role": "user",
            "content": [
                {"type": "input_text", "text": OPENAI_PROMPT},
                {"type": "input_image", "image_url": data_url, "detail": "high"},
            ],
        }],
        "max_output_tokens": 2000,
        "store": False,
    }
    if OPENAI_REASONING_EFFORT:
        payload["reasoning"] = {"effort": OPENAI_REASONING_EFFORT}

    data = openai_request("POST", "/responses", payload)
    raw = _response_text(data).strip()
    text = "".join(c for c in raw if c.isascii() and c.isalnum()).upper()
    if not 4 <= len(text) <= 8:
        raise RuntimeError(f"OpenAI trả về captcha không hợp lệ: {raw[:50]!r}")
    return text, data.get("id")


# ===== CAPTCHA (chọn nhà cung cấp) =====
def _check_api_provider(name):
    if name == "openai":
        check_openai_account()
    else:
        raise FatalError(f"Nhà cung cấp captcha không hợp lệ: '{name}' (dùng 'svg' hoặc 'openai')")


def check_captcha_provider():
    if CAPTCHA_PROVIDER == "svg":
        try:
            load_svg_templates()
        except Exception as e:
            raise FatalError(f"Không đọc được file mẫu captcha_templates.json: {e}")
        log("🧩 Tự giải captcha SVG (không dùng dịch vụ ngoài)")
        if CAPTCHA_FALLBACK not in ("", "none"):
            try:
                _check_api_provider(CAPTCHA_FALLBACK)
                log(f"   dự phòng: {CAPTCHA_FALLBACK}")
            except FatalError as e:
                log(f"⚠️ Bỏ dự phòng {CAPTCHA_FALLBACK}: {e}")
                globals()["CAPTCHA_FALLBACK"] = "none"
    else:
        _check_api_provider(CAPTCHA_PROVIDER)


def _solve_with(name, raw_img):
    if name == "openai":
        return solve_captcha_openai(raw_img)
    raise RuntimeError(f"Không có nhà cung cấp captcha '{name}'")


def solve_captcha(raw_img, svg):
    """Trả về (text, ref) với ref = (provider, id) dùng để báo captcha sai."""
    if CAPTCHA_PROVIDER == "svg":
        try:
            if not svg:
                raise CaptchaUnsolvable("trang không trả captcha dạng SVG")
            return solve_svg(svg), ("svg", None)
        except CaptchaUnsolvable as e:
            if CAPTCHA_FALLBACK in ("", "none"):
                raise RuntimeError(f"Không tự giải được captcha: {e}")
            log(f"⚠️ Không tự giải được captcha ({e}) → dùng {CAPTCHA_FALLBACK}")
            text, ref = _solve_with(CAPTCHA_FALLBACK, raw_img)
            return text, (CAPTCHA_FALLBACK, ref)
    text, ref = _solve_with(CAPTCHA_PROVIDER, raw_img)
    return text, (CAPTCHA_PROVIDER, ref)


def report_incorrect_captcha(ref):
    """Chỉ để ghi log; svg/openai không có cơ chế báo sai."""
    log(f"   (captcha sai, nguồn: {ref[0]})")


# ===== BROWSER =====
def new_driver():
    options = Options()
    if Path(CHROME_BIN).exists():
        options.binary_location = CHROME_BIN
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument(f"--window-size={WINDOW_SIZE[0]},{WINDOW_SIZE[1]}")
    options.add_argument("--lang=vi-VN")
    if Path(CHROMEDRIVER_PATH).exists():
        driver = webdriver.Chrome(service=Service(CHROMEDRIVER_PATH), options=options)
    else:  # chạy thử ngoài container
        driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(60)
    driver.set_window_size(*WINDOW_SIZE)
    return driver


def open_portal(driver):
    """Mở lại trang tra cứu -> form sạch, captcha mới, không còn kết quả/thông báo cũ."""
    driver.get(PORTAL_URL)
    WebDriverWait(driver, 30).until(EC.element_to_be_clickable((By.ID, "shdon")))
    time.sleep(0.5)
    # Đóng popup thông báo (nếu có)
    for btn in driver.find_elements(By.CSS_SELECTOR, ".ant-modal-close"):
        try:
            if btn.is_displayed():
                btn.click()
                time.sleep(0.3)
        except Exception:
            pass


def clear_and_type(driver, element_id, text):
    el = driver.find_element(By.ID, element_id)
    el.click()
    el.send_keys(Keys.CONTROL + "a")
    el.send_keys(Keys.BACKSPACE)
    el.send_keys(str(text))


def capture_captcha(driver, path):
    img_el = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located((By.CSS_SELECTOR, 'img[alt="captcha"]'))
    )
    WebDriverWait(driver, 15).until(
        lambda d: d.execute_script("return arguments[0].complete && arguments[0].naturalWidth > 0", img_el)
    )
    img_el.screenshot(str(path))
    svg = None
    src = img_el.get_attribute("src") or ""
    if src.startswith("data:image/svg+xml"):
        header, _, data = src.partition(",")
        svg = base64.b64decode(data).decode("utf-8", "replace") if ";base64" in header else unquote(data)
    return Image.open(path), svg


def wait_spinner_gone(driver, timeout=RESULT_TIMEOUT):
    try:
        WebDriverWait(driver, timeout).until_not(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".ant-spin-spinning"))
        )
    except TimeoutException:
        log("⚠️ Loader vẫn chưa tắt")


def notification_text(driver):
    texts = []
    for el in driver.find_elements(By.CSS_SELECTOR, ".ant-notification-notice, .ant-message-notice"):
        try:
            if el.is_displayed() and el.text.strip():
                texts.append(el.text.strip())
        except Exception:
            pass
    return " | ".join(texts)


def form_errors(driver):
    texts = []
    for el in driver.find_elements(By.CSS_SELECTOR, ".ant-form-item-explain-error, .ant-form-explain"):
        try:
            if el.is_displayed() and el.text.strip():
                texts.append(el.text.strip())
        except Exception:
            pass
    return " | ".join(texts)


def find_text(driver, text):
    els = driver.find_elements(By.XPATH, f"//*[contains(text(), '{text}')]")
    for el in els:
        try:
            if el.is_displayed():
                return el.text.strip()
        except Exception:
            pass
    return None


RE_NOT_FOUND = re.compile(r"Không tồn tại hóa đơn[^\n]*", re.I)
RE_FOUND = re.compile(r"(?<!Không )(?<!không )Tồn tại hóa đơn[^\n]*")


def classify_page(driver):
    """Đọc toàn bộ chữ đang hiển thị trong 1 lần (không bị lệch khi trang đang render lại)."""
    note = notification_text(driver)
    if note and "captcha" in note.lower():
        return "captcha_wrong", note
    text = driver.execute_script("return document.body ? document.body.innerText : ''") or ""
    m = RE_NOT_FOUND.search(text)
    if m:
        return "not_found", m.group(0).strip()
    m = RE_FOUND.search(text)
    if m:
        return "found", m.group(0).strip()
    if note:
        return "portal_error", note
    errs = form_errors(driver)
    if errs:
        return "portal_error", errs
    return None, None


def wait_for_result(driver):
    """Chờ cổng trả kết quả. Trả về (kind, message)."""
    deadline = time.time() + RESULT_TIMEOUT
    while time.time() < deadline:
        kind, msg = classify_page(driver)
        if kind:
            return kind, msg
        time.sleep(0.5)
    return "timeout", f"Cổng không trả kết quả sau {RESULT_TIMEOUT}s"


def confirm_result(driver, kind, msg, timeout=8):
    """Trang có thể đổi nội dung ngay sau lần đọc đầu (vd thoáng hiện 'Không tồn tại' rồi đổi thành 'Tồn tại').
    Chờ loader tắt rồi đọc lại tới khi 2 lần liên tiếp giống nhau."""
    wait_spinner_gone(driver)
    deadline = time.time() + timeout
    last = (kind, msg)
    while time.time() < deadline:
        time.sleep(0.7)
        cur = classify_page(driver)
        if cur[0] is None:
            continue
        if cur[0] == last[0]:
            return cur
        log(f"↺ Kết quả đổi từ {last[0]} sang {cur[0]}, đọc lại")
        last = cur
    return last


def fullpage_screenshot(driver, file_path):
    shot = driver.execute_cdp_cmd(
        "Page.captureScreenshot", {"fromSurface": True, "captureBeyondViewport": True}
    )
    with open(file_path, "wb") as f:
        f.write(base64.b64decode(shot["data"]))


# ===== MAIN =====
def process_invoice(driver, inv, out_dir):
    invoice_number = str(inv.get("invoiceNumber", "")).strip()
    invoice_code = str(inv.get("invoiceCode", "")).strip()
    tax_id = str(inv.get("taxId", "")).strip()
    amount = normalize_amount(inv.get("amount", ""))

    base = f"{safe_filename(invoice_number)}-{safe_filename(invoice_code)}"
    captcha_path = out_dir / f"{base}_captcha.png"
    result = {
        "invoice": invoice_number,
        "invoiceCode": invoice_code,
        "taxId": tax_id,
        "amount": amount,
        "captcha": None,
        "status": "error",
        "message": None,
        "screenshot": None,
        "path": None,
        "attempts": 0,
    }

    last_error = "Không rõ lỗi"
    for attempt in range(1, MAX_RETRIES + 1):
        result["attempts"] = attempt
        try:
            open_portal(driver)
            clear_and_type(driver, "shdon", invoice_number)
            clear_and_type(driver, "tgtttbso", amount)
            clear_and_type(driver, "khhdon", invoice_code)
            clear_and_type(driver, "nbmst", tax_id)

            captcha_text, task_id = solve_captcha(*capture_captcha(driver, captcha_path))
            result["captcha"] = captcha_text
            log(f"🔐 [{invoice_number}] attempt {attempt}: captcha {captcha_text}")

            clear_and_type(driver, "cvalue", captcha_text)
            WebDriverWait(driver, 10).until(
                EC.element_to_be_clickable((By.XPATH, "//button[@type='submit'][.//span[normalize-space()='Tìm kiếm']]"))
            ).click()

            kind, msg = wait_for_result(driver)

            if kind == "captcha_wrong":
                log(f"❌ [{invoice_number}] captcha sai → thử lại")
                report_incorrect_captcha(task_id)
                last_error = "Captcha sai"
                continue

            if kind in ("timeout", "portal_error") and attempt < MAX_RETRIES:
                log(f"⚠️ [{invoice_number}] {msg} → thử lại")
                last_error = msg
                continue

            if kind in ("found", "not_found"):
                kind, msg = confirm_result(driver, kind, msg)
            else:
                wait_spinner_gone(driver)
            suffix = ".png" if kind == "found" else ".error.png"
            shot = out_dir / f"{base}{suffix}"
            fullpage_screenshot(driver, str(shot))

            result["status"] = {"found": "ok", "not_found": "not_found"}.get(kind, "error")
            result["message"] = msg
            result["screenshot"] = result["path"] = str(shot)
            return result

        except FatalError:
            raise
        except Exception as e:
            last_error = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
            log(f"❌ [{invoice_number}] attempt {attempt}: {last_error}")
            if isinstance(e, WebDriverException) and _session_dead(driver):
                raise  # để main() khởi tạo lại trình duyệt
        finally:
            captcha_path.unlink(missing_ok=True)

    # Hết số lần thử
    shot = out_dir / f"{base}.error.png"
    try:
        fullpage_screenshot(driver, str(shot))
        result["screenshot"] = result["path"] = str(shot)
    except Exception:
        pass
    result["status"] = "error"
    result["message"] = last_error
    return result


def _session_dead(driver):
    try:
        driver.execute_script("return 1")
        return False
    except Exception:
        return True


def arg_value(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def main():
    job_id = arg_value("--job")
    if job_id:  # mỗi lượt 1 thư mục riêng -> các lượt chạy song song không lẫn ảnh của nhau
        out_dir = jobs.job_dir(job_id)
        folder = f"jobs/{jobs.safe_id(job_id)}"
    else:
        folder = f"{datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}"
        out_dir = OUTPUT_DIR / folder
    out = {"status": "done", "folder": folder, "folderPath": str(out_dir), "message": None, "results": []}

    def progress(**kw):
        if job_id:
            try:
                jobs.write_status(job_id, **kw)
            except Exception as e:
                log(f"⚠️ Không ghi được tiến độ: {e}")

    try:
        invoices = read_invoices()
    except Exception as e:
        out.update(status="error", message=f"Input không hợp lệ: {e}")
        emit(out)
        return
    if not invoices:
        out.update(status="error", message="Không có hoá đơn hợp lệ để tra cứu")
        emit(out)
        return

    out_dir.mkdir(parents=True, exist_ok=True)

    _install_abort_handlers()
    # Hàng đợi: tối đa LOOKUP_CONCURRENCY lượt tra cứu chạy cùng lúc, lượt sau chờ tới lượt
    try:
        slot = jobs.acquire_slot(job_id, log) if job_id else None
    except JobAborted as e:
        progress(state="failed", message=f"{e} khi đang chờ trong hàng đợi")
        out.update(status="error", message=str(e))
        emit(out)
        sys.exit(1)
    counts = {"ok": 0, "not_found": 0, "error": 0}
    progress(state="running", total=len(invoices), done=0, startedAt=time.time(), position=None, **counts)
    limit = JOB_SECONDS_PER_INVOICE * len(invoices) + JOB_EXTRA_SECONDS
    signal.alarm(limit)  # hết giờ -> JobAborted -> dừng gọn, vẫn trả kết quả các hoá đơn đã tra
    log(f"⏱️ Giới hạn thời gian lượt này: {limit // 60} phút {limit % 60} giây")
    try:
        jobs.reap_orphan_browsers()  # dọn trình duyệt mồ côi của các lượt chết trước đó (không đụng lượt đang chạy)
    except Exception as e:
        log(f"⚠️ Không dọn được trình duyệt mồ côi: {e}")

    try:
        check_captcha_provider()
    except FatalError as e:
        out.update(status="error", message=str(e))
        if slot:
            slot.release()
        emit(out)
        return

    driver = None
    fatal = None
    try:
        driver = new_driver()
        for idx, inv in enumerate(invoices, 1):
            if fatal:
                out["results"].append({
                    "invoice": str(inv.get("invoiceNumber", "")), "invoiceCode": str(inv.get("invoiceCode", "")),
                    "status": "error", "message": f"Bỏ qua do lỗi trước đó: {fatal}", "path": None, "screenshot": None,
                })
                continue

            log(f"➡️ ({idx}/{len(invoices)}) Hoá đơn {inv.get('invoiceNumber')} - {inv.get('invoiceCode')}")
            progress(current=f"{inv.get('invoiceNumber')} - {inv.get('invoiceCode')}")
            try:
                res = process_invoice(driver, inv, out_dir)
            except FatalError as e:
                fatal = str(e)
                log(f"🛑 {fatal}")
                out["results"].append({
                    "invoice": str(inv.get("invoiceNumber", "")), "invoiceCode": str(inv.get("invoiceCode", "")),
                    "status": "error", "message": fatal, "path": None, "screenshot": None,
                })
                continue
            except WebDriverException as e:
                log(f"♻️ Trình duyệt bị lỗi, khởi động lại: {e}")
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = new_driver()
                res = process_invoice(driver, inv, out_dir)
            out["results"].append(res)
            log(f"   → {res['status']}: {res.get('message')}")
            counts[res["status"]] = counts.get(res["status"], 0) + 1
            progress(done=idx, **counts)
    except FatalError as e:
        fatal = str(e)
    except JobAborted as e:
        fatal = str(e)
        log(f"🛑 {fatal} -> dừng, đóng trình duyệt")
    except Exception as e:
        fatal = f"{type(e).__name__}: {e}"
        log(f"🛑 {fatal}")
    finally:
        signal.alarm(0)
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        if slot:
            slot.release()  # nhả chỗ cho lượt kế tiếp trong hàng đợi

    # Hoá đơn chưa kịp tra (quá giờ / bị dừng) vẫn ghi vào kết quả để bảng tổng hợp đủ dòng
    for inv in invoices[len(out["results"]):]:
        out["results"].append({
            "invoice": str(inv.get("invoiceNumber", "")), "invoiceCode": str(inv.get("invoiceCode", "")),
            "taxId": str(inv.get("taxId", "")), "status": "error",
            "message": f"Chưa tra cứu: {fatal or 'lượt bị dừng'}", "path": None, "screenshot": None,
        })
    if fatal:
        out["message"] = fatal
    # Chỉ coi là lỗi toàn cục khi không có ảnh nào để đưa vào PDF
    if not any(r.get("path") for r in out["results"]):
        out["status"] = "error"
        out["message"] = out["message"] or "Không tra cứu được hoá đơn nào"
    try:  # để bước tạo PDF đọc kết quả từ file thay vì qua tham số lệnh
        (out_dir / "results.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log(f"⚠️ Không ghi được results.json: {e}")
    done_counts = {k: sum(1 for r in out["results"] if r.get("status") == k) for k in ("ok", "not_found", "error")}
    stopped = _ABORTING["reason"] and _ABORTING["reason"].startswith("Bị dừng")
    if stopped:  # n8n đang dừng lượt này -> sẽ không có bước PDF/email nữa
        progress(state="failed", current=None, message=f"{_ABORTING['reason']} sau {len(out['results'])} hoá đơn",
                 **done_counts)
    else:  # bình thường hoặc quá giờ -> vẫn tạo PDF với các hoá đơn đã tra
        progress(state="looked_up", done=len(out["results"]), current=None, **done_counts)
    emit(out)
    if stopped:
        sys.exit(1)


if __name__ == "__main__":
    main()
