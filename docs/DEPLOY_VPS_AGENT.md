# Playbook Đẩy Code Lên VPS (dành cho Agent)

Tài liệu này mô tả **quy trình chuẩn để agent đẩy code từ máy local lên VPS** đang chạy dashboard Discord Voice. Mục tiêu: không mất code, không đụng dữ liệu nhạy cảm/service khác, có thể rollback ngay.

> **Quy tắc cứng:** Không đụng VPS khi chưa được user duyệt. Trước mỗi lần thay đổi, trình bày rõ: file nào sẽ thay, ảnh hưởng (bot ngắt vài giây, link tunnel đổi), đường dẫn backup, cách rollback — rồi **chờ user xác nhận** mới chạy lệnh ghi. Nếu user chỉ duyệt "upload, chưa restart" thì dừng ngay sau bước 4.

## 1. Thông tin môi trường

| Mục | Giá trị |
|---|---|
| Repo local | `/home/ktmjn/Documents/Discord_Voice` |
| VPS (Tailscale) | `root@100.83.198.83` |
| SSH key | `~/.ssh/mgl_vps_deploy` (luôn thêm `-o BatchMode=yes -o ConnectTimeout=15`) |
| Thư mục app trên VPS | `~/Discord_Voice` (= `/root/Discord_Voice`) |
| Virtualenv | `./.venv` (`./.venv/bin/python`, `./.venv/bin/pip`) |
| Screen chạy dashboard | `257265.discord_voice` (tên có thể đổi → kiểm tra bằng `screen -ls`) |
| Launcher | `./run.sh` (chạy `dashboard.py` + `cloudflared tunnel`) |
| Port dashboard | `8080` |
| Log | `logs/dashboard.log` |
| API auth | Mọi `/api/*` yêu cầu JWT; `GET /api/status` **trả 401 là đúng** khi chưa đăng nhập |

**Tuyệt đối không đụng:** `.env`, `tokens.txt`, `dead_tokens.txt`, `dashboard_state.json`, `logs/`, `Token Tools/`, `.gitignore` (các file tự chỉnh của user), `mongod`, `discord_bot1.service`, `discord_bot2.service`, nginx, rule ufw. Không in token, mật khẩu, `account_key` hay dữ liệu avatar vào log/text hiển thị.

## 2. Kiểm tra local trước khi deploy

Chỉ đẩy file đã thay đổi, thường là một số trong: `requirements.txt`, `core/api.py`, `core/engine.py`, `core/web.py`, `dashboard.py`, `config.py`.

```bash
.venv/bin/python -m py_compile core/api.py core/engine.py core/web.py
```

Nếu đổi `core/web.py`, kiểm tra thêm JS/i18n (không được lệch EN/VI, không cache id động):

```bash
.venv/bin/python - <<'EOF'
import re, collections
from core.web import get_dashboard_html
h = get_dashboard_html()
js = "\n".join(re.findall(r"<script>(.*?)</script>", h, re.S))
open("/tmp/opencode/deploy_inline.js", "w").write(js)
ids = [i for i in re.findall(r'id="([^"]+)"', h) if "'" not in i and '+' not in i]
cached = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", js))
print("cached:", len(cached), "missing:", sorted(cached - set(ids)),
      "dup:", [k for k, v in collections.Counter(ids).items() if v > 1])
def keys(lang):
    m = re.search(r"\b" + lang + r":\s*\{(.*?)\n\s*\}", h, re.S)
    return set(re.findall(r"^\s*([A-Za-z0-9_]+):", m.group(1), re.M)) if m else set()
en, vi = keys("en"), keys("vi")
print("EN/VI:", len(en), len(vi), "diff:", sorted(en ^ vi))
EOF
node --check /tmp/opencode/deploy_inline.js
```

Kết quả mong đợi: `missing: []`, `dup: []`, `diff: []`, `NODE_OK`.

## 3. Audit VPS (chỉ đọc, 1 kết nối SSH)

So sánh hash để biết chính xác file nào khác bản local, và xác nhận screen/dashboard đang sống:

```bash
LOCAL=core/engine.py
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 '
screen -ls
ps -eo pid,etime,args | grep -E "dashboard.py|run.sh|cloudflared" | grep -v grep | cut -c1-150
ss -lntp "( sport = :8080 )" 2>/dev/null
curl -s -o /dev/null -w "GET / -> %{http_code}\n" http://127.0.0.1:8080/
curl -s -o /dev/null -w "GET /api/status -> %{http_code}\n" http://127.0.0.1:8080/api/status
cd ~/Discord_Voice && sha256sum requirements.txt core/api.py core/engine.py core/web.py
'
sha256sum requirements.txt core/api.py core/engine.py core/web.py
```

`GET /` phải là `200`; `GET /api/status` là `401` (JWT guard). Nếu `screen -ls` hiện tên khác, cập nhật biến `SCREEN` ở bước 6 cho đúng.

## 4. Backup có timestamp + upload (sau khi user duyệt)

Backup **tất cả file sẽ thay** (kể cả `requirements.txt`) vào thư mục có timestamp, rồi stage file mới vào chính thư mục đó trước khi copy sang app:

```bash
TS=$(date +%Y%m%d-%H%M%S)
BK="/root/Discord_Voice/.deploy-backup-$TS"
echo "BACKUP_DIR=$BK"   # nhớ báo đường dẫn này cho user
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 \
  "mkdir -p '$BK' && cp -p ~/Discord_Voice/requirements.txt ~/Discord_Voice/core/api.py ~/Discord_Voice/core/engine.py ~/Discord_Voice/core/web.py '$BK/' && echo BACKUP_OK"
scp -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 \
  requirements.txt core/api.py core/engine.py core/web.py "root@100.83.198.83:$BK/"
```

Chỉ copy sang thư mục app **những file thực sự đổi**:

```bash
scp -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 core/api.py "root@100.83.198.83:~/Discord_Voice/core/api.py"
scp -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 core/engine.py "root@100.83.198.83:~/Discord_Voice/core/engine.py"
scp -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 core/web.py "root@100.83.198.83:~/Discord_Voice/core/web.py"
```

Xác nhận hash VPS khớp hệt local:

```bash
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 \
  'cd ~/Discord_Voice && sha256sum requirements.txt core/api.py core/engine.py core/web.py'
sha256sum requirements.txt core/api.py core/engine.py core/web.py
```

Ví dụ backup trước đó: `/root/Discord_Voice/.deploy-backup-20261222-235219`, `/root/Discord_Voice/.deploy-backup-20261223-001821`.

## 5. Dependency + biên dịch

```bash
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 '
set -e
cd ~/Discord_Voice
./.venv/bin/pip install -q -r requirements.txt
./.venv/bin/python -m py_compile core/api.py core/engine.py core/web.py
./.venv/bin/python -c "import discord; print(\"dpy-self\", discord.__version__)"
'
```

Phiên bản hiện tại: `discord.py-self==2.1.0` (đã pin trong `requirements.txt`). Nếu `py_compile` lỗi: **dừng, chưa restart**, fix local rồi làm lại từ bước 2.

Nếu user chỉ duyệt upload, dừng ở đây và báo họ tự `Ctrl+C` → `./run.sh` trong screen.

## 6. Restart dashboard trong screen hiện tại

```bash
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 'bash -s' <<'EOF'
SCREEN=257265.discord_voice
screen -S "$SCREEN" -X stuff $'\003'
for i in $(seq 1 25); do pgrep -f '/[d]ashboard.py' >/dev/null || break; sleep 1; done
pgrep -f '/[d]ashboard.py' >/dev/null && echo OLD_PROCESS_STILL_ALIVE || echo OLD_PROCESS_STOPPED
screen -S "$SCREEN" -X stuff $'./run.sh\n'
for i in $(seq 1 60); do
  curl -fsS --max-time 3 http://127.0.0.1:8080/ >/dev/null 2>&1 && break
  sleep 1
done
EOF
```

Không tạo screen mới, không kill tiến trình ngoài dashboard trong screen này. Nếu cần thoát nền: `Ctrl+A` rồi `D` (screen sang `Detached`, bot vẫn chạy).

**Ảnh hưởng cần báo trước:** bot ngắt kết nối vài giây rồi vào lại; `run.sh` khởi động lại `cloudflared` → link tunnel đổi và tự gửi webhook/DM nếu đã bật.

## 7. Kiểm chứng sau restart

```bash
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 '
screen -ls
ps -eo pid,etime,args | grep -E "dashboard.py|run.sh|cloudflared" | grep -v grep | cut -c1-150
ss -lntp "( sport = :8080 )" 2>/dev/null
curl -s -o /dev/null -w "GET / -> %{http_code}\n" http://127.0.0.1:8080/
curl -s -o /dev/null -w "GET /api/status -> %{http_code}\n" http://127.0.0.1:8080/api/status
cd ~/Discord_Voice
grep -c "<marker có trong bản mới>" core/engine.py core/api.py core/web.py
tail -6 logs/dashboard.log | cut -c1-150
'
```

Checklist: screen tồn tại, `run.sh` + `dashboard.py` + `cloudflared` còn sống, port 8080 lắng nghe, `GET /` = 200, `GET /api/status` = 401, marker của bản mới xuất hiện, log có dòng `Khởi động cloudflared`. Không đăng log chứa token/secret ra ngoài; khi báo cáo chỉ nói "link tunnel đã đổi" nếu đã bật webhook/DM.

## 8. Rollback

Copy lại các file từ thư mục backup rồi restart dashboard như bước 6:

```bash
ssh -i ~/.ssh/mgl_vps_deploy -o BatchMode=yes -o ConnectTimeout=15 root@100.83.198.83 '
set -e
BK=/root/Discord_Voice/.deploy-backup-YYYYMMDD-HHMM   # thay bằng đường dẫn đã báo
cd ~/Discord_Voice
cp "$BK/requirements.txt" requirements.txt
cp "$BK/api.py" core/api.py
cp "$BK/engine.py" core/engine.py
cp "$BK/web.py" core/web.py
./.venv/bin/python -m py_compile core/api.py core/engine.py core/web.py
sha256sum requirements.txt core/api.py core/engine.py core/web.py
'
# Sau đó chạy lại bước 6 + bước 7
```

## 9. Báo cáo cho user

Luôn nêu rõ:
- Đường dẫn backup + danh sách file đã upload (hash khớp local).
- Kết quả `py_compile` / phiên bản thư viện.
- Đã restart hay chưa, trạng thái screen (`Attached`/`Detached`), PID/tiến trình, port, `GET /` và `/api/status`.
- Link tunnel đổi (không kèm mật khẩu dashboard), và các service **không đụng**.
- Cách rollback bằng thư mục backup tương ứng.
