"""
Tool tạo tài khoản Discord thủ công - Lấy Token & User Info
Tự tạo email ảo (temp-mail.io) -> điền sẵn vào form đăng ký
-> Anh tự tạo tài khoản (mật khẩu/username/captcha), script tự đọc link xác minh
-> Tự trích xuất token, gọi API user info, lưu tokens.txt + evs.txt + user_info.txt
"""

import sys
import time
from pathlib import Path
from typing import Any, Optional

import undetected_chromedriver as uc
from colorama import Fore, Style

# Dùng lại bộ hàm của Token_Tools/get_token.py (cùng thư mục Token_Tools)
TOKEN_TOOLS_DIR = Path(__file__).resolve().parent.parent
for extra_dir in (TOKEN_TOOLS_DIR, Path(__file__).resolve().parent):
    if str(extra_dir) not in sys.path:
        sys.path.insert(0, str(extra_dir))

import get_token as gt  # noqa: E402  (phải thêm sys.path trước)
import temp_mail as tm  # noqa: E402  (module cùng thư mục với script này)

REGISTER_URL = "https://discord.com/register"
REGISTER_TIMEOUT = 600  # 10 phút cho thao tác tạo tài khoản + captcha
MAIL_POLL_INTERVAL = 5.0
MAIL_ERROR_LOG_INTERVAL = 30.0


def fill_register_email(
    driver: Any,
    email_addr: str,
    attempts: int = 30,
    delay: float = 0.5,
) -> bool:
    """Tự điền ô Email trên trang đăng ký (React controlled input)."""
    js = """
    var input = document.querySelector('input[name="email"]');
    if (!input) { return false; }
    var setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    setter.call(input, arguments[0]);
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.dispatchEvent(new Event('change', {bubbles: true}));
    return input.value === arguments[0];
    """
    for attempt in range(max(1, attempts)):
        try:
            if driver.execute_script(js, email_addr):
                return True
        except Exception:
            return False
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False


def open_verification_link(driver: Any, url: str) -> bool:
    """Mở link xác minh trong tab mới rồi quay lại tab đăng ký ban đầu."""
    original = None
    ok = False
    try:
        original = driver.current_window_handle
        driver.switch_to.new_window("tab")
        driver.get(url)
        ok = True
    except Exception:
        ok = False
    finally:
        if original is not None:
            try:
                driver.switch_to.window(original)
            except Exception:
                pass
    return ok


class MailWatcher:
    """Đọc hộp thư ảo, log link/mã xác minh Discord, tự mở link ở tab mới."""

    def __init__(
        self,
        driver: Any,
        email_addr: str,
        poll_interval: float = MAIL_POLL_INTERVAL,
        list_fn: Any = None,
        read_fn: Any = None,
    ) -> None:
        self.driver = driver
        self.email_addr = email_addr
        self.poll_interval = poll_interval
        self._list = list_fn or tm.list_messages
        self._read = read_fn or tm.read_message
        self.seen_ids: set[str] = set()
        self.opened_links: set[str] = set()
        self.last_poll = 0.0
        self.last_error_log = 0.0

    def poll(self, now: Optional[float] = None, force: bool = False) -> list[dict]:
        now = time.time() if now is None else now
        if not force and self.last_poll and now - self.last_poll < self.poll_interval:
            return []
        self.last_poll = now
        try:
            messages = self._list(self.email_addr)
        except Exception as exc:
            if now - self.last_error_log >= MAIL_ERROR_LOG_INTERVAL:
                self.last_error_log = now
                gt.logger.warning(
                    f"{gt.timestamp()} {Fore.YELLOW}Khong doc duoc hop thu ao: "
                    f"{str(exc).splitlines()[0]}{Style.RESET_ALL}"
                )
            return []
        processed: list[dict] = []
        for message in messages or []:
            if not isinstance(message, dict):
                continue
            msg_id = message.get("id")
            if not msg_id or msg_id in self.seen_ids:
                continue
            self.seen_ids.add(msg_id)
            detail = message
            if not (message.get("preview") or message.get("body_html")):
                try:
                    detail = self._read(str(msg_id))
                except Exception:
                    detail = message
            self._handle(detail)
            processed.append(detail)
        return processed

    def _handle(self, message: dict) -> None:
        sender = str(message.get("from") or "?")
        subject = str(message.get("subject") or "(khong chu de)")
        gt.logger.info(
            f"{gt.timestamp()} {Fore.CYAN}Thu moi trong hop thu ao: "
            f"{sender} | {subject}{Style.RESET_ALL}"
        )
        if not tm.is_discord_message(message):
            gt.logger.info(
                f"{gt.timestamp()} {Fore.YELLOW}Thu khong phai tu Discord, bo qua.{Style.RESET_ALL}"
            )
            return
        info = tm.extract_verification(message)
        codes = info.get("codes") or []
        links = info.get("links") or []
        if codes:
            gt.logger.info(
                f"{gt.timestamp()} {Fore.GREEN}Ma xac minh Discord: "
                f"{', '.join(codes)}{Style.RESET_ALL}"
            )
        if not links:
            if not codes:
                gt.logger.warning(
                    f"{gt.timestamp()} {Fore.YELLOW}Thu Discord khong co link/ma xac minh; "
                    f"ban xem chi tiet trong hop thu ao.{Style.RESET_ALL}"
                )
            return
        link = links[0]
        gt.logger.info(
            f"{gt.timestamp()} {Fore.GREEN}Link xac minh Discord: {link}{Style.RESET_ALL}"
        )
        if link in self.opened_links or self.driver is None:
            return
        if open_verification_link(self.driver, link):
            self.opened_links.add(link)
            gt.logger.info(
                f"{gt.timestamp()} {Fore.CYAN}Da mo link xac minh o tab moi — bam xac nhan "
                f"trong tab do roi quay lai tab dang ky (co the can dang nhap lai).{Style.RESET_ALL}"
            )
        else:
            gt.logger.warning(
                f"{gt.timestamp()} {Fore.YELLOW}Khong tu mo duoc link; ban copy link tren "
                f"de mo bang trinh duyet.{Style.RESET_ALL}"
            )


def token_already_saved(token: str) -> bool:
    """Trả True nếu token đã có trong tokens.txt (tránh ghi trùng khi chạy lại)."""
    try:
        lines = Path("tokens.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any(line.strip() == token for line in lines)


def save_token_only(token: str) -> None:
    """Ghi token vào tokens.txt khi không lấy được user info."""
    with open("tokens.txt", "a", encoding="utf-8") as f:
        f.write(f"{token}\n")


def export_account(token: str) -> None:
    """Lấy user info, hiển thị, lưu file và in combo để copy."""
    user_info = gt.fetch_user_info(token)
    if not user_info:
        gt.logger.error(
            f"{gt.timestamp()} {Fore.RED}Khong lay duoc user info. Chi luu token thoi nha.{Style.RESET_ALL}"
        )
        if token_already_saved(token):
            gt.logger.info(
                f"{gt.timestamp()} {Fore.YELLOW}Token da co trong tokens.txt, khong ghi trung.{Style.RESET_ALL}"
            )
        else:
            save_token_only(token)
            gt.logger.info(f"{gt.timestamp()} {Fore.GREEN}Da luu token vao tokens.txt{Style.RESET_ALL}")
        return

    gt.display_user_info(user_info)
    if token_already_saved(token):
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Token da co trong tokens.txt, khong ghi trung.{Style.RESET_ALL}"
        )
    else:
        gt.save_results(token, user_info)

    email = user_info.get("email", "N/A")
    username = user_info.get("username", "unknown")
    user_id = user_info.get("id", "unknown")
    print()
    print(f"{Fore.CYAN}Combo tai khoan (email:username:user_id:token):{Style.RESET_ALL}")
    print(f"{email}:{username}:{user_id}:{token}")


def main() -> None:
    """Mở browser -> anh tạo tài khoản thủ công -> lấy token -> lưu info."""
    banner = f"""
{Fore.CYAN}
  ____                 _   _   _             _     _             _             
 |  _ \\ ___  __ _  __| | | | | |_ __   __ _| |   (_) ___  _ __ | |_           
 | | | / _ \\/ _` |/ _` | | | | | '_ \\ / _` | |   | |/ _ \\| '_ \\| __|          
 | |_| |  __/ (_| | (_| | | |_| | | | | (_| | |___| | (_) | | | | |_           
 |____/ \\___|\\__, |\\__,_|  \\___/|_| |_|\\__, |_____|_|\\___/|_| |_|\\__|          
              |___/                    |___/                                   
  Tao tai khoan Discord thu cong -> xuat token - by kwishtt
{Style.RESET_ALL}"""
    gt.logger.info(banner)

    email_addr: Optional[str] = None
    try:
        mailbox = tm.create_mailbox()
        email_addr = mailbox["email"]
        tm.save_session(mailbox)
        gt.logger.info(
            f"{gt.timestamp()} {Fore.GREEN}Email ao (temp-mail.io): "
            f"{Fore.CYAN}{email_addr}{Style.RESET_ALL}"
        )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Hop thu ao doc cong khai theo dia chi — "
            f"chi dung cho tai khoan phu, khong dung cho tai khoan chinh.{Style.RESET_ALL}"
        )
    except Exception as exc:
        gt.logger.warning(
            f"{gt.timestamp()} {Fore.YELLOW}Khong tao duoc email ao: "
            f"{str(exc).splitlines()[0]}{Style.RESET_ALL}"
        )
        gt.logger.warning(
            f"{gt.timestamp()} {Fore.YELLOW}Ban tu nhap email trong browser; "
            f"script khong doc duoc hop thu ao lan nay.{Style.RESET_ALL}"
        )

    driver: Optional[uc.Chrome] = None
    try:
        gt.logger.info(f"{gt.timestamp()} {Fore.YELLOW}Dang mo trinh duyet...{Style.RESET_ALL}")
        driver = gt.open_browser(None, REGISTER_URL)
        gt.logger.info(
            f"{gt.timestamp()} {Fore.CYAN}Da mo trang dang ky Discord.{Style.RESET_ALL}"
        )
        if email_addr:
            if fill_register_email(driver, email_addr):
                gt.logger.info(
                    f"{gt.timestamp()} {Fore.GREEN}Da dien san email ao vao o Email.{Style.RESET_ALL}"
                )
            else:
                gt.logger.warning(
                    f"{gt.timestamp()} {Fore.YELLOW}Khong tu dien duoc o Email — "
                    f"ban go {email_addr} vao form nha.{Style.RESET_ALL}"
                )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Anh tu dien mat khau / username / ngay sinh, "
            f"giai captcha roi bam dang ky nha.{Style.RESET_ALL}"
        )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Neu Discord bat xac minh email, script se tu doc "
            f"hop thu ao, in link/ma va tu mo link xac minh o tab moi.{Style.RESET_ALL}"
        )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Dang cho token sau khi tao tai khoan (toi da 10 phut)...{Style.RESET_ALL}"
        )

        watcher = MailWatcher(driver, email_addr) if email_addr else None
        token, browser_dead = gt.wait_for_token(
            driver,
            timeout=REGISTER_TIMEOUT,
            hint="Chua co token | Hoan tat dang ky/captcha de script tiep tuc...",
            on_tick=watcher.poll if watcher else None,
        )

        if not token:
            reason = (
                "Browser da bi dong"
                if browser_dead
                else "Khong lay duoc token sau 10 phut"
            )
            gt.logger.error(
                f"{gt.timestamp()} {Fore.RED}{reason}. "
                f"Co the Discord dang kẹt captcha/verify email hoac chan dang ky tu browser tu dong.{Style.RESET_ALL}"
            )
            token = input(
                f"{gt.timestamp()} {Fore.CYAN}Paste token thu cong vao day (F12 > Console > copy token): {Style.RESET_ALL}"
            ).strip()
            if not token:
                gt.logger.error(f"{gt.timestamp()} {Fore.RED}Khong co token. Ket thuc.{Style.RESET_ALL}")
                return

        gt.logger.info(
            f"{gt.timestamp()} {Fore.GREEN}Da lay duoc token sau khi tao tai khoan!{Style.RESET_ALL}"
        )
        gt.logger.info(f"{gt.timestamp()} {Fore.GREEN}Token: {token[:30]}...{Style.RESET_ALL}")

        # Đóng browser - không cần nữa
        try:
            driver.quit()
            driver = None
        except Exception:
            pass

        export_account(token)
        gt.logger.info(
            f"{gt.timestamp()} {Fore.GREEN}Hoan tat! Token va user info da duoc xu ly.{Style.RESET_ALL}"
        )

    except KeyboardInterrupt:
        gt.logger.info(f"\n{gt.timestamp()} {Fore.YELLOW}Anh huy roi. Bye bye~{Style.RESET_ALL}")

    except Exception as e:
        gt.logger.error(
            f"{gt.timestamp()} {Fore.RED}Loi khong mong muon: {str(e).splitlines()[0]}{Style.RESET_ALL}"
        )

    finally:
        if driver:
            try:
                driver.quit()
                gt.logger.info(f"{gt.timestamp()} {Fore.GREEN}Da dong trinh duyet.{Style.RESET_ALL}")
            except Exception:
                pass


if __name__ == "__main__":
    main()
