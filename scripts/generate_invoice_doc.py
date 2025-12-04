import sys, json, base64, unicodedata, re
from pathlib import Path
from docx import Document
from docx.shared import Inches
from datetime import datetime

# ===================
# Helpers
# ===================
def to_camel_ascii(s: str) -> str:
    if not s:
        return ''
    s = s.replace('đ', 'd').replace('Đ', 'D')
    s = unicodedata.normalize('NFD', s)
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r'[^a-zA-Z0-9]+', ' ', s)
    parts = s.strip().split()
    if not parts:
        return ''
    camel = parts[0].lower() + ''.join(p.capitalize() for p in parts[1:])
    if camel[0].isdigit():
        camel = '_' + camel
    return camel


def read_data():
    raw = sys.stdin.read().strip()
    return json.loads(base64.b64decode(raw).decode("utf-8"))


# ===================
# MAIN
# ===================
data = read_data()

folder_path = data.get("folder")
if not folder_path:
    print(json.dumps({"error": "folder not provided"}))
    sys.exit(1)

folder = Path(folder_path)
new_name = data.get("newName", "screenshots")

safe_name = to_camel_ascii(new_name) or "screenshots"
output_file = folder / f"{safe_name}_{datetime.now().strftime("%Y%m%d_%H%M%S")}.docx"

# ===================
# Collect image files
# ===================
files = [
    f for f in folder.iterdir()
    if f.suffix.lower() in [".png", ".jpg", ".jpeg"]
    and "_captcha" not in f.name
]

files.sort(key=lambda f: f.stat().st_mtime)

# ===================
# Create DOCX
# ===================
doc = Document()

for f in files:
    doc.add_picture(str(f), width=Inches(5))
    if ".error" in f.stem.lower():
        doc.add_paragraph(f"⚠️ ERROR: File {f.name} returned an error.")
    doc.add_paragraph("")  # spacing

doc.save(output_file)

# ===================
# Output result
# ===================
print(json.dumps({
    "filename": output_file.name,
    "path": str(output_file)
}))

# ===================
# Cleanup images
# ===================
for f in files:
    try:
        f.unlink()
    except:
        pass
