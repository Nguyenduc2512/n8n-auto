"""
Quản lý lượt tra cứu (job): trạng thái/tiến độ, hàng đợi, dọn dẹp.

Thư mục:
  /data/outputs/jobs/<id>/            dữ liệu của lượt (ảnh, PDF, results.json) – xoá sau khi gửi mail
  /data/outputs/jobs/_status/<id>.json trạng thái để trang tiến độ đọc – giữ STATUS_KEEP_DAYS ngày
  /data/outputs/jobs/_slots/           file khoá cho hàng đợi (tối đa LOOKUP_CONCURRENCY lượt chạy cùng lúc)

CLI (gọi từ n8n):
  python3 jobs.py init   <id> <tên file> [email]   tạo job, trạng thái "received", dọn file cũ
  python3 jobs.py set    <id> <state> [message]    đổi trạng thái (pdf, sending, failed...)
  python3 jobs.py finish <id> <done|failed> [msg]  kết thúc + xoá dữ liệu của job
  python3 jobs.py show   <id>                      in trạng thái (JSON)
  python3 jobs.py sweep                            dọn file cũ
  python3 jobs.py queue                            tình trạng hệ thống: số lượt đang chạy / đang chờ
"""
import fcntl
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/outputs"))
JOBS_DIR = OUTPUT_DIR / "jobs"
STATUS_DIR = JOBS_DIR / "_status"
SLOTS_DIR = JOBS_DIR / "_slots"
CONCURRENCY = max(1, int(os.environ.get("LOOKUP_CONCURRENCY", "2")))
JOB_KEEP_HOURS = float(os.environ.get("JOB_KEEP_HOURS", "24"))      # dữ liệu job bị bỏ dở
STATUS_KEEP_DAYS = float(os.environ.get("STATUS_KEEP_DAYS", "7"))  # file trạng thái

ACTIVE_STATES = {"received", "queued", "running", "pdf", "sending"}


def safe_id(job_id):
    jid = re.sub(r"[^A-Za-z0-9_-]", "", str(job_id))[:64]
    if not jid:
        raise ValueError("job id không hợp lệ")
    return jid


def job_dir(job_id):
    return JOBS_DIR / safe_id(job_id)


def _status_path(job_id):
    return STATUS_DIR / f"{safe_id(job_id)}.json"


def read_status(job_id):
    try:
        return json.loads(_status_path(job_id).read_text(encoding="utf-8"))
    except Exception:
        return None


def write_status(job_id, **fields):
    """Cập nhật (merge) trạng thái, ghi nguyên tử để trang tiến độ không đọc phải file dở."""
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    st = read_status(job_id) or {"id": safe_id(job_id), "created": time.time()}
    st.update(fields)
    st["updated"] = time.time()
    p = _status_path(job_id)
    tmp = p.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return st


def mask_email(email):
    if not email or "@" not in email:
        return ""
    name, dom = email.split("@", 1)
    return (name[:2] + "***" if len(name) > 2 else name[:1] + "***") + "@" + dom


# ---------- hàng đợi ----------
class Slot:
    """Giữ 1 trong CONCURRENCY chỗ chạy. Khoá tự nhả khi process kết thúc (kể cả bị crash)."""

    def __init__(self, fh, n):
        self.fh, self.n = fh, n

    def release(self):
        try:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()
        except Exception:
            pass


def _try_slot():
    SLOTS_DIR.mkdir(parents=True, exist_ok=True)
    for n in range(CONCURRENCY):
        fh = open(SLOTS_DIR / f"slot{n}.lock", "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return Slot(fh, n)
        except OSError:
            fh.close()
    return None


def queue_position(job_id):
    """Số lượt đang chờ trước job này (theo thời điểm tạo)."""
    me = read_status(job_id) or {}
    created = me.get("created", time.time())
    ahead = 0
    for p in STATUS_DIR.glob("*.json"):
        if p.stem == safe_id(job_id):
            continue
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if st.get("state") == "queued" and st.get("created", 0) < created:
            ahead += 1
    return ahead + 1


def acquire_slot(job_id, log=lambda m: None, poll=3):
    """Chờ tới lượt; trong lúc chờ cập nhật vị trí hàng đợi cho trang tiến độ."""
    slot = _try_slot()
    if slot:
        return slot
    write_status(job_id, state="queued")
    last = None
    while True:
        pos = queue_position(job_id)
        if pos != last:
            write_status(job_id, state="queued", position=pos)
            log(f"⏳ Đang chờ trong hàng đợi, vị trí {pos}")
            last = pos
        time.sleep(poll)
        slot = _try_slot()
        if slot:
            return slot


# ---------- dọn dẹp ----------
def sweep():
    """Xoá dữ liệu cũ: job bị bỏ dở, file trạng thái cũ, file tạm Excel, thư mục kiểu cũ."""
    now = time.time()
    removed = 0
    if JOBS_DIR.exists():
        for d in JOBS_DIR.iterdir():
            if d.is_dir() and not d.name.startswith("_") and now - d.stat().st_mtime > JOB_KEEP_HOURS * 3600:
                st = read_status(d.name) or {}
                if st.get("state") in ACTIVE_STATES and now - st.get("updated", 0) < 3600:
                    continue  # job vẫn đang chạy
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    if STATUS_DIR.exists():
        for p in STATUS_DIR.glob("*.json"):
            if now - p.stat().st_mtime > STATUS_KEEP_DAYS * 86400:
                p.unlink(missing_ok=True)
                removed += 1
    if OUTPUT_DIR.exists():
        for p in OUTPUT_DIR.iterdir():
            old = now - p.stat().st_mtime > JOB_KEEP_HOURS * 3600
            if p.is_file() and p.name.startswith("_excel_") and old:
                p.unlink(missing_ok=True)
                removed += 1
            elif p.is_dir() and re.match(r"^\d{8}_\d{6}", p.name) and old:  # thư mục kiểu cũ (theo thời gian)
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
    return removed


def queue_summary():
    """Số lượt đang tra cứu / đang chờ (chỉ đếm, không lộ thông tin từng lượt)."""
    now = time.time()
    running = queued = processing = 0
    if STATUS_DIR.exists():
        for p in STATUS_DIR.glob("*.json"):
            try:
                st = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if now - st.get("updated", 0) > 3600:  # lượt treo/bỏ dở không tính
                continue
            state = st.get("state")
            if state == "running":
                running += 1
            elif state == "queued":
                queued += 1
            elif state in ("received", "looked_up", "pdf", "sending"):
                processing += 1
    return {"concurrency": CONCURRENCY, "running": running, "queued": queued, "processing": processing}


def finish(job_id, state, message=None):
    st = write_status(job_id, state=state, message=message, finished=time.time())
    shutil.rmtree(job_dir(job_id), ignore_errors=True)
    for p in OUTPUT_DIR.glob(f"_excel_{safe_id(job_id)}_*"):
        p.unlink(missing_ok=True)
    return st


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    cmd, args = argv[0], argv[1:]
    if cmd == "init":
        removed = sweep()
        st = write_status(args[0], state="received", fileName=args[1] if len(args) > 1 else "",
                          email=mask_email(args[2] if len(args) > 2 else ""), total=0, done=0,
                          ok=0, not_found=0, error=0, message=None)
        job_dir(args[0]).mkdir(parents=True, exist_ok=True)
        st["sweptFiles"] = removed
    elif cmd == "set":
        st = write_status(args[0], state=args[1], message=args[2] if len(args) > 2 else None)
    elif cmd == "finish":
        st = finish(args[0], args[1], args[2] if len(args) > 2 else None)
    elif cmd == "show":
        st = read_status(args[0]) or {"id": safe_id(args[0]), "state": "unknown"}
        if st.get("state") == "queued":
            st["position"] = queue_position(args[0])
    elif cmd == "queue":
        st = queue_summary()
    elif cmd == "sweep":
        st = {"removed": sweep()}
    else:
        print(__doc__)
        return 1
    print(json.dumps(st, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
