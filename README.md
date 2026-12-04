# Tra cứu hoá đơn điện tử (n8n + Selenium)

Tải bảng kê hoá đơn (.xlsx) lên trang web → xem **% tiến độ** ngay trên trang → hệ thống tra cứu từng hoá đơn trên
[hoadondientu.gdt.gov.vn](https://hoadondientu.gdt.gov.vn) → gửi kết quả về email dưới dạng 2 file PDF:

- `<tên file>_KetQuaTraCuu_<thời gian>.pdf` – bảng tổng hợp (Tồn tại / Không tồn tại / Lỗi) + các dòng Excel bị bỏ qua
- `<tên file>_AnhTraCuu_<thời gian>.pdf` – ảnh chụp kết quả, 3 ảnh / trang

Mỗi file PDF luôn **dưới 10 MB** (file lớn được tách thành `_p1`, `_p2`, …) và tất cả được gửi
**trong 1 email**. Chỉ khi tổng dung lượng vượt `MAIL_MAX_MB` (mặc định 18 MB, phù hợp Gmail) mới chia thêm email.

Tốc độ khoảng 3–4 giây / hoá đơn. Captcha được tự giải (không cần dịch vụ ngoài, không tốn phí).

**Hàng đợi:** mỗi lượt tra cứu dùng khoảng 1 CPU + 300–400 MB RAM (n8n nền ~600 MB). Tối đa `LOOKUP_CONCURRENCY`
lượt (mặc định 2) chạy cùng lúc, lượt sau tự chờ và hiện vị trí hàng đợi trên trang tiến độ.

**Dọn dẹp:** gửi mail xong (hoặc lỗi) là xoá toàn bộ ảnh/PDF/file tạm của lượt đó; chỉ giữ file trạng thái nhỏ
7 ngày cho trang tiến độ. Lượt bỏ dở > 24 giờ tự xoá. n8n không lưu lượt chạy thành công, lượt lỗi giữ 72 giờ.

## Cấu trúc

| Đường dẫn | Vai trò |
|---|---|
| `N8N-Form-Email.json` | Workflow n8n duy nhất: trang upload + tiến độ → tra cứu → PDF → email |
| `scripts/jobs.py` | Trạng thái/tiến độ từng lượt, hàng đợi, dọn dẹp |
| `scripts/parse_invoice_excel.py` | Đọc Excel linh hoạt: mọi sheet, tự tìm dòng tiêu đề và cột, ô gộp, lọc dòng rác |
| `scripts/fill_invoice_form.py` | Tra cứu bằng Chromium headless, tự giải captcha, chụp màn hình |
| `scripts/captcha_svg_solver.py` + `captcha_templates.json` | Bộ giải captcha SVG của cổng thuế |
| `scripts/generate_invoice_pdf.py` | Tạo 2 file PDF kết quả |
| `scripts/probe_captcha.py` | Thu mẫu captcha (dùng khi cổng thuế đổi font captcha) |
| `Dockerfile`, `docker-compose.yaml` | n8n 1.123.5 + Python, Chromium, font tiếng Việt |

## Deploy

```bash
git clone git@github.com:Nguyenduc2512/n8n-auto.git && cd n8n-auto
cp .env.example .env          # điền N8N_ENCRYPTION_KEY, MAIL_FROM
docker compose up -d --build
```

Sau đó mở `http://<server>:5678`:

1. Tạo tài khoản owner (lần đầu).
2. **Workflows → Import from File** → chọn `N8N-Form-Email.json`.
   (Import trong giao diện, không dùng `n8n import:workflow` – bản 1.123 sẽ không bật được workflow import bằng CLI.)
3. **Credentials → Add credential → SMTP**. Với Gmail:
   Host `smtp.gmail.com`, Port `465`, SSL/TLS bật, User = địa chỉ Gmail,
   Password = [App Password](https://myaccount.google.com/apppasswords) (cần bật xác minh 2 bước).
4. Mở 2 node **Send result email** và **Send error email** → chọn credential SMTP vừa tạo → **Save**.
5. Bật **Active** cho workflow.

Trang tra cứu: `http://<server>:5678/webhook/tra-cuu-hoa-don`

**Mã truy cập:** đặt `ACCESS_KEY=<mã>` trong `.env` rồi `docker compose up -d`. Người dùng phải nhập đúng mã mới
tải file lên / xem tiến độ được (kiểm tra ở phía server). Đổi mã = sửa `.env` + `docker compose up -d`.
Để trống `ACCESS_KEY` thì ai có link cũng dùng được.
Nhập đúng mã một lần thì trình duyệt giữ phiên đăng nhập `SESSION_HOURS` giờ (mặc định 12, cookie HttpOnly) –
F5 hay mở lại trang không phải nhập lại. Đổi `ACCESS_KEY` thì mọi phiên cũ hết hiệu lực.

## Cloudflare Tunnel (đưa trang tra cứu ra internet)

`docker-compose.yaml` có sẵn service `cloudflared`, chỉ chạy khi `.env` có `COMPOSE_PROFILES=tunnel`.

1. Cloudflare Zero Trust → **Networks → Tunnels** → tạo/mở tunnel → copy token (phần sau `cloudflared service install`).
2. Trong `.env` trên server:
   ```
   COMPOSE_PROFILES=tunnel
   CLOUDFLARE_TUNNEL_TOKEN=<token>
   WEBHOOK_URL=https://hoadon.tenmien.com/
   N8N_PROXY_HOPS=1
   ```
3. `docker compose up -d` → tunnel chạy cùng n8n, tự bật lại khi server khởi động lại.
4. Tab **Public Hostname** của tunnel: Subdomain `hoadon`, Path `webhook/tra-cuu.*`, Type `HTTP`, URL `localhost:5678`
   (chỉ mở trang tra cứu; trang quản trị n8n nên dùng hostname riêng có Cloudflare Access).
5. (Tuỳ chọn) Redirect Rule: `hoadon.tenmien.com/` → `https://hoadon.tenmien.com/webhook/tra-cuu-hoa-don`.

Không cần `cloudflared service install` trên server. Nếu server đã có service cloudflared cho tunnel khác,
cứ để nguyên – container này chạy độc lập.

## Lưu ý

- Không xoá/di chuyển thư mục `outputs/jobs/` khi đang có lượt tra cứu chạy.
- Không mở `.n8n/database.sqlite` bằng công cụ bên ngoài khi n8n đang chạy (có thể làm hỏng database).
- File Excel cần có các cột: Ký hiệu hoá đơn, Số hoá đơn, MST người bán, Giá trị hoá đơn (tên cột linh hoạt).
- Nếu captcha bị giải sai nhiều (cổng thuế đổi font): chạy
  `docker compose exec n8n python3 /data/scripts/probe_captcha.py 40` để thu mẫu mới và dựng lại `captcha_templates.json`.
