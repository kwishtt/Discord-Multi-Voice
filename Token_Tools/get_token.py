"""
Tool đăng nhập Discord - Lấy Token & User Info
Mở trình duyệt -> Anh đăng nhập thủ công -> Lấy token + user info tự động
"""

import undetected_chromedriver as uc
from colorama import Fore, Style, init
import requests
import time
import json
import re
import subprocess
import logging
from pathlib import Path
from datetime import datetime
from typing import Any, Callable, Optional

# Cấu hình logging
logging.basicConfig(
    level=logging.INFO,
    format="%(message)s"
)
logger = logging.getLogger(__name__)

init(autoreset=True)


def timestamp() -> str:
    """Trả về chuỗi timestamp đẹp cho log."""
    return f"{Fore.LIGHTBLACK_EX}[{datetime.now().strftime('%H:%M:%S %d-%m-%Y')}]"


CHROME_PATH = "/usr/bin/google-chrome"
# Profile cố định: giữ cookie/uy tín sau khi giải captcha lần đầu, tránh bị hỏi
# captcha lại mỗi lần chạy script (uc mặc định dùng profile tạm mới tinh).
CHROME_PROFILE = Path(__file__).resolve().parent / ".chrome_profile"


def chrome_major_version(path: str = CHROME_PATH) -> Optional[int]:
    """Đọc major version của đúng file Chrome sẽ dùng, tránh uc tự detect nhầm
    sang chromium-browser khác version đang có trong PATH."""
    try:
        out = subprocess.check_output([path, "--version"], text=True, timeout=10)
        match = re.search(r"(\d+)\.\d+", out)
        return int(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


_last_js_error_log = 0.0
_last_api_log = ""


def open_browser(
    profile_dir: Optional[Path] = None,
    start_url: str = "https://discord.com/login",
) -> uc.Chrome:
    """Mở Chrome (undetected) rồi điều hướng tới ``start_url``.

    ``profile_dir`` = None dùng profile tạm mới tinh của uc (phù hợp cho
    đăng ký tài khoản, không dính session đăng nhập sẵn).
    """
    options = uc.ChromeOptions()
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--lang=en-US,en")
    if profile_dir is not None:
        options.add_argument(f"--user-data-dir={profile_dir}")

    # Truyền đúng major version của Chrome thực tế (157) thay vì hardcode 148.
    # uc tự detect có thể chọn nhầm chromium-browser 159 trong PATH -> lỗi mismatch.
    driver = uc.Chrome(
        options=options,
        version_main=chrome_major_version(),
        browser_executable_path=CHROME_PATH
    )
    driver.maximize_window()
    driver.get(start_url)
    return driver


def wait_for_token(
    driver: uc.Chrome,
    timeout: float = 300,
    log_interval: float = 15.0,
    hint: str = "Chua co token | Neu dang hien captcha, giai xong va cho them giay...",
    on_tick: Optional[Callable[[], Any]] = None,
) -> tuple[Optional[str], bool]:
    """Poll tới khi đọc được token trong browser.

    Trả ``(token, browser_dead)``; ``token=None`` nếu quá hạn hoặc browser bị đóng.
    ``on_tick`` (nếu truyền) được gọi mỗi vòng poll để làm việc phụ (vd đọc
    hộp thư ảo); lỗi trong callback chỉ log cảnh báo, không dừng vòng chờ.
    """
    deadline = time.time() + timeout
    last_log = 0.0
    last_tick_error = 0.0
    token = None
    browser_dead = False
    global _last_api_log
    while time.time() < deadline:
        token = extract_token_from_browser(driver, quiet=True)
        if token:
            break
        now = time.time()
        if now - last_log >= log_interval:
            last_log = now
            try:
                url = driver.current_url
            except Exception:
                browser_dead = True
                break
            api_errors = recent_failed_api(driver)
            api_sig = repr(api_errors)
            api_note = ""
            if api_errors and api_sig != _last_api_log:
                _last_api_log = api_sig
                api_note = " | API LOI: " + ", ".join(
                    f"{x['status']} {x['path']}" for x in api_errors
                )
            logger.info(
                f"{timestamp()} {Fore.YELLOW}{hint} | URL: {url}{api_note}{Style.RESET_ALL}"
            )
        if on_tick is not None:
            try:
                on_tick()
            except Exception as exc:
                if now - last_tick_error >= 15.0:
                    last_tick_error = now
                    logger.warning(
                        f"{timestamp()} {Fore.YELLOW}Loi xu ly phu (on_tick): "
                        f"{str(exc).splitlines()[0]}{Style.RESET_ALL}"
                    )
        time.sleep(2)
    return token, browser_dead


def recent_failed_api(driver: uc.Chrome) -> list:
    """Đọc các request Discord API bị lỗi (HTTP >= 400) qua Performance API.

    Giúp biết chính xác vì sao sau khi giải captcha vẫn không đăng nhập được:
    400/403 captcha_invalid, 429 rate limit, 401 QR hết hạn, ...
    """
    try:
        return driver.execute_script("""
        return performance.getEntriesByType('resource')
            .filter(e => e.name.includes('discord.com/api') && e.responseStatus >= 400)
            .slice(-5)
            .map(e => ({status: e.responseStatus,
                        path: e.name.replace(/^.*discord\\.com/, '').slice(0, 110)}));
        """) or []
    except Exception:
        return []


def extract_token_from_browser(driver: uc.Chrome, quiet: bool = False) -> Optional[str]:
    """Inject JS vào browser để trích xuất token Discord.

    Chrome 157 có thể trả `iframe.contentWindow.localStorage === undefined`
    trên about:blank iframe, nên mỗi cách đều được bọc try/catch riêng và
    ưu tiên webpackChunkdiscord_app (ổn định nhất trên Discord hiện đại).
    """
    js_script = """
    return (function() {
        function clean(v) { return v ? String(v).replace(/"/g, '') : null; }

        // Cách 1: webpackChunkdiscord_app.getToken()
        try {
            var wpRequire;
            if (window.webpackChunkdiscord_app) {
                window.webpackChunkdiscord_app.push([
                    [Math.random()], {}, function(req) { wpRequire = req; }
                ]);
                var mod = Object.values(wpRequire.c).find(
                    m => m && m.exports && m.exports.default &&
                         typeof m.exports.default.getToken === 'function'
                );
                if (mod) {
                    var t = clean(mod.exports.default.getToken());
                    if (t) return t;
                }
            }
        } catch(e) {}

        // Cách 2: localStorage trực tiếp
        try {
            var t2 = clean(window.localStorage && window.localStorage.getItem('token'));
            if (t2) return t2;
        } catch(e) {}

        // Cách 3: iframe trick (có thể bị chặn trên Chrome mới)
        try {
            var iframe = document.createElement('iframe');
            iframe.style.display = 'none';
            document.body.appendChild(iframe);
            var cw = iframe.contentWindow;
            var t3 = cw && cw.localStorage ? clean(cw.localStorage.getItem('token')) : null;
            iframe.remove();
            if (t3) return t3;
        } catch(e) {}

        return null;
    })();
    """
    global _last_js_error_log
    try:
        return driver.execute_script(js_script)
    except Exception as e:
        if not quiet and time.time() - _last_js_error_log >= 10:
            _last_js_error_log = time.time()
            first_line = str(e).splitlines()[0]
            logger.warning(f"{timestamp()} {Fore.YELLOW}Chưa đọc được token: {first_line}{Style.RESET_ALL}")
        return None


def fetch_user_info(token: str) -> Optional[dict]:
    """Gọi Discord API /users/@me để lấy thông tin user."""
    headers = {
        "Authorization": token,
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    try:
        resp = requests.get("https://discord.com/api/v9/users/@me", headers=headers, timeout=15)
        if resp.status_code == 200:
            return resp.json()
        else:
            logger.error(
                f"{timestamp()} {Fore.RED}API trả về status {resp.status_code}: {resp.text}{Style.RESET_ALL}"
            )
            return None
    except requests.exceptions.RequestException as e:
        logger.error(f"{timestamp()} {Fore.RED}Lỗi kết nối API: {e}{Style.RESET_ALL}")
        return None


def save_results(token: str, user_info: dict) -> None:
    """Lưu token và thông tin user vào file."""
    username = user_info.get("username", "unknown")
    user_id = user_info.get("id", "unknown")
    email = user_info.get("email", "N/A")
    phone = user_info.get("phone", "N/A")
    discriminator = user_info.get("discriminator", "0")
    global_name = user_info.get("global_name", "N/A")
    mfa_enabled = user_info.get("mfa_enabled", False)
    verified = user_info.get("verified", False)
    nitro_type = user_info.get("premium_type", 0)

    # Lưu token
    with open("tokens.txt", "a", encoding="utf-8") as f:
        f.write(f"{token}\n")

    # Lưu chi tiết vào evs.txt
    info_line = f"{email}:{username}:{user_id}:{token}"
    with open("evs.txt", "a", encoding="utf-8") as f:
        f.write(f"{info_line}\n")

    # Lưu user info đầy đủ vào user_info.txt
    with open("user_info.txt", "a", encoding="utf-8") as f:
        f.write("=" * 60 + "\n")
        f.write(f"Thoi gian   : {datetime.now().strftime('%H:%M:%S %d-%m-%Y')}\n")
        f.write(f"User ID     : {user_id}\n")
        f.write(f"Username    : {username}\n")
        f.write(f"Global Name : {global_name}\n")
        f.write(f"Discrimin.  : {discriminator}\n")
        f.write(f"Email       : {email}\n")
        f.write(f"Phone       : {phone}\n")
        f.write(f"MFA         : {mfa_enabled}\n")
        f.write(f"Verified    : {verified}\n")
        f.write(f"Nitro Type  : {nitro_type}\n")
        f.write(f"Token       : {token}\n")
        f.write("=" * 60 + "\n\n")

    logger.info(f"{timestamp()} {Fore.GREEN}Da luu token vao tokens.txt{Style.RESET_ALL}")
    logger.info(f"{timestamp()} {Fore.GREEN}Da luu info vao evs.txt & user_info.txt{Style.RESET_ALL}")


def display_user_info(user_info: dict) -> None:
    """In thông tin user ra terminal đẹp."""
    logger.info(f"\n{Fore.CYAN}{'=' * 50}")
    logger.info(f"  THONG TIN TAI KHOAN DISCORD")
    logger.info(f"{'=' * 50}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}User ID     : {Fore.GREEN}{user_info.get('id', 'N/A')}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Username    : {Fore.GREEN}{user_info.get('username', 'N/A')}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Global Name : {Fore.GREEN}{user_info.get('global_name', 'N/A')}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Email       : {Fore.GREEN}{user_info.get('email', 'N/A')}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Phone       : {Fore.GREEN}{user_info.get('phone', 'N/A')}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}MFA         : {Fore.GREEN}{user_info.get('mfa_enabled', False)}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Verified    : {Fore.GREEN}{user_info.get('verified', False)}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Nitro       : {Fore.GREEN}{user_info.get('premium_type', 0)}{Style.RESET_ALL}")
    logger.info(f"  {Fore.WHITE}Locale      : {Fore.GREEN}{user_info.get('locale', 'N/A')}{Style.RESET_ALL}")

    avatar = user_info.get("avatar")
    if avatar:
        avatar_url = f"https://cdn.discordapp.com/avatars/{user_info['id']}/{avatar}.png"
        logger.info(f"  {Fore.WHITE}Avatar      : {Fore.BLUE}{avatar_url}{Style.RESET_ALL}")

    logger.info(f"{Fore.CYAN}{'=' * 50}{Style.RESET_ALL}\n")


def main() -> None:
    """Flow chính: mở browser -> đăng nhập -> lấy token -> lấy user info."""
    banner = f"""
{Fore.CYAN}
  ____  _                       _   _                _       
 |  _ \\(_)___  ___ ___  _ __ __| | | |    ___   __ _(_)_ __  
 | | | | / __|/ __/ _ \\| '__/ _` | | |   / _ \\ / _` | | '_ \\ 
 | |_| | \\__ \\ (_| (_) | | | (_| | | |__| (_) | (_| | | | | |
 |____/|_|___/\\___\\___/|_|  \\__,_| |_____\\___/ \\__, |_|_| |_|
                                                |___/         
  Token Grabber - by kwishtt
{Style.RESET_ALL}"""
    logger.info(banner)

    driver: Optional[uc.Chrome] = None
    try:
        logger.info(f"{timestamp()} {Fore.YELLOW}Dang mo trinh duyet...{Style.RESET_ALL}")

        driver = open_browser(CHROME_PROFILE, "https://discord.com/login")
        logger.info(f"{timestamp()} {Fore.CYAN}Da mo trang dang nhap Discord.{Style.RESET_ALL}")
        logger.info(f"{timestamp()} {Fore.YELLOW}Anh dang nhap thu cong di nha (nhap email/pass hoac quet QR).{Style.RESET_ALL}")

        # Chờ đăng nhập bằng cách poll trực tiếp token, không chỉ chờ URL /channels:
        # sau captcha Discord có thể chuyển sang /app, /verify rồi mới về /channels,
        # hoặc kẹt ở vòng lặp captcha -> url_contains("discord.com/channels") sẽ超时.
        logger.info(f"{timestamp()} {Fore.YELLOW}Dang cho token sau khi dang nhap (toi da 5 phut)...{Style.RESET_ALL}")
        token, browser_dead = wait_for_token(driver, timeout=300)

        if not token:
            reason = ("Browser da bi dong" if browser_dead else "Khong lay duoc token sau 5 phut")
            logger.error(
                f"{timestamp()} {Fore.RED}{reason}. "
                f"Discord co the dang kẹt captcha/verify hoac chan login tu browser tu dong.{Style.RESET_ALL}"
            )
            # Giữ browser mở, fallback paste token thủ công từ F12 Console
            token = input(f"{timestamp()} {Fore.CYAN}Paste token thu cong vao day (F12 > Console > copy token): {Style.RESET_ALL}").strip()
            if not token:
                logger.error(f"{timestamp()} {Fore.RED}Khong co token. Ket thuc.{Style.RESET_ALL}")
                return

        logger.info(f"{timestamp()} {Fore.GREEN}Dang nhap thanh cong roi anh!{Style.RESET_ALL}")

        logger.info(f"{timestamp()} {Fore.GREEN}Lay duoc token: {token[:30]}...{Style.RESET_ALL}")

        # Đóng browser - không cần nữa
        try:
            driver.quit()
            driver = None
        except Exception:
            pass

        # Gọi API lấy user info
        logger.info(f"{timestamp()} {Fore.YELLOW}Dang lay thong tin user tu API...{Style.RESET_ALL}")
        user_info = fetch_user_info(token)

        if user_info:
            # Hiển thị info
            display_user_info(user_info)
            # Lưu file
            save_results(token, user_info)
            logger.info(f"{timestamp()} {Fore.GREEN}Hoan tat! Token va user info da duoc luu.{Style.RESET_ALL}")
        else:
            logger.error(f"{timestamp()} {Fore.RED}Khong lay duoc user info. Chi luu token thoi nha.{Style.RESET_ALL}")
            with open("tokens.txt", "a", encoding="utf-8") as f:
                f.write(f"{token}\n")
            logger.info(f"{timestamp()} {Fore.GREEN}Da luu token vao tokens.txt{Style.RESET_ALL}")

    except KeyboardInterrupt:
        logger.info(f"\n{timestamp()} {Fore.YELLOW}Anh huy roi. Bye bye~{Style.RESET_ALL}")

    except Exception as e:
        logger.error(f"{timestamp()} {Fore.RED}Loi khong mong muon: {str(e).splitlines()[0]}{Style.RESET_ALL}")

    finally:
        if driver:
            try:
                driver.quit()
                logger.info(f"{timestamp()} {Fore.GREEN}Da dong trinh duyet.{Style.RESET_ALL}")
            except Exception:
                pass


if __name__ == "__main__":
    main()
