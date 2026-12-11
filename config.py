"""Application configuration and first-run setup."""

from __future__ import annotations

import getpass
import json
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


logger = logging.getLogger(__name__)
PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"
START_STATE_FILE = PROJECT_DIR / "dashboard_state.json"
# OWNER_ID khi biến môi trường chưa được đặt chút nào (giá trị cũ hardcode
# trong engine/self-bot). Đặt OWNER_ID="" trong .env nghĩa là tắt echo/DM.
LEGACY_OWNER_ID = "1119601947683590145"


def _env_int(name: str, default: int) -> int:
    """Read an integer environment variable, falling back when invalid."""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default

    try:
        return int(value)
    except ValueError:
        logger.warning("Giá trị %s không hợp lệ; dùng mặc định %d", name, default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean environment variable, falling back when invalid."""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default

    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False

    logger.warning("Giá trị %s không hợp lệ; dùng mặc định %s", name, default)
    return default


def first_run_setup() -> None:
    """Create the local environment file when the application runs initially."""
    if ENV_FILE.exists():
        return

    password = getpass.getpass("Đặt mật khẩu dashboard: ")
    jwt_secret = secrets.token_hex(32)
    ENV_FILE.write_text(
        f"DASHBOARD_PASSWORD={password}\nJWT_SECRET={jwt_secret}\n",
        encoding="utf-8",
    )
    try:
        os.chmod(ENV_FILE, 0o600)
    except OSError as exc:
        logger.warning("Không đặt được quyền 0o600 cho %s: %s", ENV_FILE, exc)
    logger.info("Đã tạo file cấu hình môi trường lần đầu tại %s", ENV_FILE)


@dataclass
class AppConfig:
    """Typed application settings loaded from the project environment file."""

    host: str = "0.0.0.0"
    port: int = 8080
    password: str = ""
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 72
    tokens_file: str = "tokens.txt"
    enable_tunnel: bool = True
    cloudflared_path: str = "/usr/local/bin/cloudflared"
    owner_id: str = ""
    webhook_url: str = ""
    notify_dm: bool = True
    auto_filter_tokens: bool = True
    auto_start_bots: bool = False

    def __post_init__(self) -> None:
        """Load environment values after constructing the configuration."""
        self.reload()

    def reload(self) -> None:
        """Re-read ``.env`` and update all configuration attributes."""
        load_dotenv(dotenv_path=ENV_FILE, override=True)

        self.host = os.getenv("HOST", "0.0.0.0")
        self.port = _env_int("PORT", 8080)
        self.password = os.getenv("DASHBOARD_PASSWORD", "")
        self.jwt_secret = os.getenv("JWT_SECRET", "")
        self.jwt_algorithm = os.getenv("JWT_ALGORITHM", "HS256")
        self.jwt_expire_hours = _env_int("JWT_EXPIRE_HOURS", 72)
        self.tokens_file = os.getenv("TOKENS_FILE", "tokens.txt")
        self.enable_tunnel = _env_bool("ENABLE_TUNNEL", True)
        self.cloudflared_path = os.getenv(
            "CLOUDFLARED_PATH", "/usr/local/bin/cloudflared"
        )
        # Chưa đặt OWNER_ID chút nào -> dùng ID legacy; đặt "" -> tắt tính năng.
        raw_owner_id = os.getenv("OWNER_ID")
        if raw_owner_id is None:
            self.owner_id = LEGACY_OWNER_ID
        else:
            self.owner_id = raw_owner_id.strip()
        self.webhook_url = (os.getenv("WEBHOOK_URL", "") or "").strip()
        self.notify_dm = _env_bool("NOTIFY_DM", True)
        self.auto_filter_tokens = _env_bool("AUTO_FILTER_TOKENS", True)
        self.auto_start_bots = _env_bool("AUTO_START_BOTS", False)


def load_start_state() -> dict | None:
    """Đọc payload START đã lưu (``dashboard_state.json``); lỗi/thiếu = None."""
    try:
        if not START_STATE_FILE.exists():
            return None
        data = json.loads(START_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Không đọc được %s: %s", START_STATE_FILE, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("Định dạng %s không hợp lệ; bỏ qua.", START_STATE_FILE)
        return None
    return data


def save_start_state(payload: dict) -> None:
    """Lưu payload START thành công để auto-start sau restart (best-effort)."""
    try:
        START_STATE_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        logger.info("Đã lưu trạng thái START vào %s", START_STATE_FILE)
    except OSError as exc:
        logger.warning("Không lưu được %s: %s", START_STATE_FILE, exc)


first_run_setup()
config = AppConfig()


def configured_owner_id() -> int | None:
    """OWNER_ID hiệu lực dạng int để inject vào BotManager; rỗng/sai = None (tắt)."""
    raw = (getattr(config, "owner_id", "") or "").strip()
    if not raw.isdigit():
        return None
    try:
        return int(raw)
    except ValueError:
        return None
