"""
Kiểm tra định dạng captcha của hoadondientu.gdt.gov.vn (SVG hay ảnh thường).

Chạy trong container n8n:
  docker compose exec n8n python3 /data/scripts/probe_captcha.py [số_mẫu]

Kết quả lưu ở /data/outputs/captcha_probe/<timestamp>/ :
  NN.svg / NN.bin   dữ liệu gốc của captcha
  NN.png            ảnh chụp captcha trên trang (để gán nhãn bằng mắt)
  api_NN.json       response của API captcha (nếu bắt được)
  summary.json      tóm tắt; cũng in ra stdout
"""
import base64
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

PORTAL_URL = "https://hoadondientu.gdt.gov.vn"
CHROME_BIN = os.environ.get("CHROME_BIN", "/usr/bin/chromium-browser")
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH", "/usr/lib/chromium/chromedriver")
OUT = Path(os.environ.get("OUTPUT_DIR", "/data/outputs")) / "captcha_probe" / datetime.now().strftime("%Y%m%d_%H%M%S")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 20


def log(m):
    print(m, file=sys.stderr, flush=True)


def new_driver():
    o = Options()
    if Path(CHROME_BIN).exists():
        o.binary_location = CHROME_BIN
    for a in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1000"):
        o.add_argument(a)
    o.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    if Path(CHROMEDRIVER_PATH).exists():
        return webdriver.Chrome(service=Service(CHROMEDRIVER_PATH), options=o)
    return webdriver.Chrome(options=o)  # chạy thử ngoài container


def captcha_responses(driver):
    """Bắt các response mạng có chữ 'captcha' trong URL."""
    found = []
    for entry in driver.get_log("performance"):
        msg = json.loads(entry["message"])["message"]
        if msg.get("method") != "Network.responseReceived":
            continue
        resp = msg["params"]["response"]
        if "captcha" not in resp["url"].lower():
            continue
        try:
            body = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": msg["params"]["requestId"]})
        except Exception:
            body = None
        found.append({"url": resp["url"], "mime": resp.get("mimeType"), "status": resp.get("status"), "body": body})
    return found


def decode_src(src):
    """Trả về (kind, bytes) từ src của thẻ img."""
    if src.startswith("data:"):
        header, _, data = src.partition(",")
        raw = base64.b64decode(data) if ";base64" in header else unquote(data).encode()
        return ("svg" if "svg" in header else header[5:].split(";")[0]), raw
    return "url", src.encode()


def svg_stats(svg):
    paths = re.findall(r"<path\b[^>]*>", svg)
    filled = [p for p in paths if re.search(r'fill="(?!none)[^"]+"', p)]
    stroked = [p for p in paths if 'fill="none"' in p]
    return {"paths": len(paths), "filled_paths": len(filled), "stroke_only_paths": len(stroked),
            "has_text_tag": "<text" in svg, "has_image_tag": "<image" in svg, "length": len(svg)}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    driver = new_driver()
    samples = []
    try:
        for i in range(1, N + 1):
            driver.get(PORTAL_URL)
            img = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'img[alt="captcha"]')))
            WebDriverWait(driver, 15).until(lambda d: d.execute_script(
                "return arguments[0].complete && arguments[0].naturalWidth > 0", img))
            time.sleep(0.5)
            src = img.get_attribute("src") or ""
            kind, raw = decode_src(src)
            s = {"n": i, "src_kind": kind, "src_prefix": src[:60]}
            if kind == "svg":
                (OUT / f"{i:02d}.svg").write_bytes(raw)
                s["svg"] = svg_stats(raw.decode("utf-8", "replace"))
            else:
                (OUT / f"{i:02d}.bin").write_bytes(raw)
            img.screenshot(str(OUT / f"{i:02d}.png"))

            apis = captcha_responses(driver)
            for j, a in enumerate(apis):
                (OUT / f"api_{i:02d}_{j}.json").write_text(json.dumps(a, ensure_ascii=False, indent=1))
            s["api"] = [{"url": a["url"], "mime": a["mime"], "status": a["status"],
                         "body_prefix": (a["body"] or {}).get("body", "")[:120]} for a in apis]
            samples.append(s)
            log(f"[{i}/{N}] {kind} {s.get('svg', '')}")
    finally:
        driver.quit()

    summary = {"folder": str(OUT), "count": len(samples),
               "kinds": sorted({s["src_kind"] for s in samples}),
               "first": samples[0] if samples else None}
    (OUT / "summary.json").write_text(json.dumps({"summary": summary, "samples": samples}, ensure_ascii=False, indent=1))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
