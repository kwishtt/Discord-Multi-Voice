import sys
import time
import threading
import tempfile
import shutil

# Check dependencies
try:
    from selenium import webdriver
except ImportError:
    print("[-] Missing library! Please install: pip install selenium")
    print("[-] Also ensure you have Chrome/Chromium and 'chromedriver' installed.")
    sys.exit(1)


DEFAULT_BATCH_SIZE = 5


def build_login_script(token):
    """Script inject vào trang Discord để ghi token vào localStorage."""
    return f"""
        (function() {{
            let token = "{token}";
            setInterval(() => {{
                document.body.appendChild(document.createElement `iframe`).contentWindow.localStorage.token = `"{token}"`
            }}, 50);
            setTimeout(() => {{
                location.reload();
            }}, 2500);
        }})();
    """


def login_worker(token, index, stop_event):
    """Đăng nhập 1 token trong 1 browser riêng (profile riêng)."""
    prefix = token[:6]

    # localStorage dùng chung giữa các tab trong CÙNG profile.
    # Muốn nhiều account cùng online => mỗi token phải có 1 profile riêng.
    profile_dir = tempfile.mkdtemp(prefix=f"discord_login_{index}_")

    options = webdriver.ChromeOptions()
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_experimental_option('excludeSwitches', ['enable-logging'])

    print(f"[{index}] [*] Đang mở browser cho token: {prefix}...")

    try:
        driver = webdriver.Chrome(options=options)
    except Exception as e:
        print(f"[{index}] [!] Không thể khởi động Chrome Driver: {e}")
        print(f"[{index}] [*] Hãy cài chromedriver: sudo apt install chromium-chromedriver")
        shutil.rmtree(profile_dir, ignore_errors=True)
        return

    try:
        print(f"[{index}] [*] Đang mở trang Discord Login...")
        driver.get("https://discord.com/login")
        time.sleep(3)

        print(f"[{index}] [*] Đang inject script đăng nhập...")
        driver.execute_script(build_login_script(token))
        time.sleep(5)

        if "login" not in driver.current_url:
            print(f"[{index}] [+] Đăng nhập thành công!")
        else:
            print(f"[{index}] [?] Vẫn ở trang login - token có thể sai hoặc cần 2FA.")

        # Giữ browser mở cho đến khi luồng chính báo đóng lô
        stop_event.wait()

    except Exception as e:
        print(f"[{index}] [!] Lỗi trong quá trình tự động hóa: {e}")
    finally:
        print(f"[{index}] [*] Đang đóng browser...")
        try:
            driver.quit()
        except Exception:
            pass
        shutil.rmtree(profile_dir, ignore_errors=True)


def read_tokens():
    """Lấy danh sách token và kích thước lô từ argv / file / nhập tay."""
    args = sys.argv[1:]
    batch_size = DEFAULT_BATCH_SIZE
    tokens = []

    # argv: --file tokens.txt --batch 5 token1 token2 ...
    if args:
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in ("--batch", "-b") and i + 1 < len(args):
                try:
                    batch_size = max(1, int(args[i + 1]))
                except ValueError:
                    print(f"[-] --batch phải là số, dùng mặc định {DEFAULT_BATCH_SIZE}.")
                i += 2
            elif arg in ("--file", "-f") and i + 1 < len(args):
                try:
                    with open(args[i + 1], "r", encoding="utf-8") as f:
                        tokens.extend(line.strip().strip('"') for line in f if line.strip())
                except OSError as e:
                    print(f"[-] Không đọc được file: {e}")
                i += 2
            else:
                tokens.append(arg.strip().strip('"'))
                i += 1
        return tokens, batch_size

    # Nhập tay: mỗi dòng 1 token, dòng trống để bắt đầu chạy
    print("--- DISCORD TOKEN BROWSER LOGIN (batch) ---")
    print("Nhập từng token, mỗi dòng một token. Nhấn ENTER trên dòng trống để chạy:")
    tokens = []
    while True:
        try:
            line = input(f"Token #{len(tokens) + 1}: ").strip().strip('"')
        except EOFError:
            break
        if not line:
            break
        tokens.append(line)
    return tokens, batch_size


def main():
    tokens, batch_size = read_tokens()
    tokens = [t for t in tokens if t]
    if not tokens:
        print("[-] Không có token nào để đăng nhập.")
        return

    total = len(tokens)
    num_batches = (total + batch_size - 1) // batch_size
    print(f"[*] Tổng cộng {total} token, mỗi lô {batch_size} tk -> {num_batches} lô.")

    for batch_index in range(num_batches):
        chunk = tokens[batch_index * batch_size:(batch_index + 1) * batch_size]
        first = batch_index * batch_size + 1
        last = batch_index * batch_size + len(chunk)

        print(f"\n=== Lô {batch_index + 1}/{num_batches}: account {first}-{last} ===")
        stop_event = threading.Event()
        threads = []

        for offset, token in enumerate(chunk):
            index = batch_index * batch_size + offset + 1
            t = threading.Thread(target=login_worker, args=(token, index, stop_event), daemon=True)
            t.start()
            threads.append(t)
            time.sleep(0.5)  # tránh khởi động quá nhiều browser cùng lúc

        print(f"[!] Đã mở {len(chunk)} browser. Nhấn ENTER để đóng lô này và mở lô tiếp (gõ 'q' để thoát).")
        try:
            answer = input().strip().lower()
        except EOFError:
            answer = ""
        except KeyboardInterrupt:
            answer = "q"

        stop_event.set()
        for t in threads:
            t.join()

        if answer == "q":
            print("[*] Đã dừng theo yêu cầu.")
            return

        print(f"[*] Đã đóng lô {batch_index + 1}.")
        time.sleep(1)  # nghỉ ngắn để Chrome giải phóng tài nguyên

    print("[*] Đã chạy xong tất cả các lô.")


if __name__ == "__main__":
    main()
