"""
Tool tạo tài khoản Discord thủ công - Lấy Token & User Info
Mở trình duyệt -> Anh tự tạo tài khoản (email/mật khẩu/username/captcha)
-> Tự trích xuất token, gọi API user info, lưu tokens.txt + evs.txt + user_info.txt
"""

import sys
from pathlib import Path
from typing import Optional

import undetected_chromedriver as uc
from colorama import Fore, Style

# Dùng lại bộ hàm của Token_Tools/get_token.py (cùng thư mục Token_Tools)
TOKEN_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOKEN_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOKEN_TOOLS_DIR))

import get_token as gt  # noqa: E402  (phải thêm sys.path trước)

REGISTER_URL = "https://discord.com/register"
REGISTER_TIMEOUT = 600  # 10 phút cho thao tác tạo tài khoản + captcha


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

    driver: Optional[uc.Chrome] = None
    try:
        gt.logger.info(f"{gt.timestamp()} {Fore.YELLOW}Dang mo trinh duyet...{Style.RESET_ALL}")
        driver = gt.open_browser(None, REGISTER_URL)
        gt.logger.info(
            f"{gt.timestamp()} {Fore.CYAN}Da mo trang dang ky Discord.{Style.RESET_ALL}"
        )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Anh tu dien email / mat khau / username / ngay sinh, "
            f"giai captcha roi bam dang ky nha.{Style.RESET_ALL}"
        )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Neu Discord hien buoc xac minh email thi lam xong "
            f"trong browser de dang nhap, script se tu lay token.{Style.RESET_ALL}"
        )
        gt.logger.info(
            f"{gt.timestamp()} {Fore.YELLOW}Dang cho token sau khi tao tai khoan (toi da 10 phut)...{Style.RESET_ALL}"
        )

        token, browser_dead = gt.wait_for_token(
            driver,
            timeout=REGISTER_TIMEOUT,
            hint="Chua co token | Hoan tat dang ky/captcha de script tiep tuc...",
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
