"""Tạo email ảo temp-mail.io + đọc thư xác minh (chỉ dùng thư viện chuẩn).

Dùng API v3/v4 của temp-mail.io (cùng endpoint với re_apk/instant_mail_api.py).
Lưu ý: hộp thư temp-mail.io đọc được chỉ bằng địa chỉ email (công khai), nên
chỉ dùng cho tài khoản phụ/không quan trọng.
"""

from __future__ import annotations

import gzip
import html as html_lib
import json
import random
import re
import string
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

API_BASE = "https://api.internal.temp-mail.io/api"
HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9,vi;q=0.8",
    "application-name": "web",
    "application-version": "2.2.29",
    "origin": "https://temp-mail.io",
    "referer": "https://temp-mail.io/",
    "user-agent": (
        "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/118.0.5993.80 Mobile Safari/537.36"
    ),
}
SESSION_FILE = Path(__file__).resolve().parent / "mail_sessions.json"

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_DISCORD_HOSTS = ("discord.com", "discordapp.com", "discord.gg", "discord.media")


class TempMailError(RuntimeError):
    """Lỗi khi gọi API temp-mail.io hoặc dữ liệu trả về không hợp lệ."""


def _http_json(
    method: str,
    url: str,
    payload: Optional[dict] = None,
    timeout: float = 20,
) -> Any:
    data = None
    headers = dict(HEADERS)
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers["content-type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        if (exc.headers.get("Content-Encoding") or "").lower() == "gzip":
            try:
                body = gzip.decompress(body)
            except Exception:
                pass
        raise TempMailError(
            f"HTTP {exc.code}: {body.decode('utf-8', 'replace')[:200]}"
        ) from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise TempMailError(f"Lỗi kết nối temp-mail.io: {exc}") from None
    if not body.strip():
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TempMailError(f"Phản hồi không phải JSON: {exc}") from None


def get_domains(timeout: float = 20) -> list[str]:
    """Lấy danh sách domain temp-mail.io đang cho phép tạo mailbox."""
    obj = _http_json("GET", API_BASE + "/v4/domains", timeout=timeout)
    raw_domains = (obj or {}).get("domains") if isinstance(obj, dict) else None
    names = [
        d.get("name")
        for d in (raw_domains or [])
        if isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"]
    ]
    if not names:
        raise TempMailError("temp-mail.io không trả về domain khả dụng")
    return names


def create_mailbox(
    name: Optional[str] = None,
    domain: Optional[str] = None,
    timeout: float = 20,
) -> dict[str, Any]:
    """Tạo mailbox mới (name/domain tùy chọn; mặc định random)."""
    if not domain:
        domain = random.choice(get_domains(timeout=timeout))
    if not name:
        name = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    obj = _http_json(
        "POST",
        API_BASE + "/v3/email/new",
        {"domain": domain, "name": name},
        timeout=timeout,
    )
    email = obj.get("email") if isinstance(obj, dict) else None
    token = obj.get("token") if isinstance(obj, dict) else None
    if not isinstance(email, str) or not email or not token:
        raise TempMailError("temp-mail.io không trả về email/token hợp lệ")
    return {
        "service": "temp-mail-io",
        "email": email,
        "token": token,
        "name": name,
        "domain": domain,
    }


def _normalize_message(message: dict) -> dict[str, Any]:
    return {
        "id": message.get("id"),
        "from": message.get("from"),
        "to": message.get("to"),
        "subject": message.get("subject"),
        "preview": message.get("body_text") or "",
        "body_html": message.get("body_html") or "",
        "date": message.get("created_at"),
        "attachments": message.get("attachments"),
    }


def list_messages(email: str, timeout: float = 20) -> list[dict[str, Any]]:
    """Danh sách thư trong hộp thư (mới nhất trước), đã chuẩn hóa."""
    url = (
        API_BASE
        + "/v3/email/"
        + urllib.parse.quote(email, safe="@")
        + "/messages"
    )
    obj = _http_json("GET", url, timeout=timeout)
    if isinstance(obj, dict):
        obj = obj.get("messages") or []
    if not isinstance(obj, list):
        return []
    return [_normalize_message(m) for m in obj if isinstance(m, dict)]


def read_message(message_id: str, timeout: float = 20) -> dict[str, Any]:
    """Đọc toàn bộ nội dung một thư."""
    url = API_BASE + "/v3/message/" + urllib.parse.quote(str(message_id), safe="")
    obj = _http_json("GET", url, timeout=timeout)
    return _normalize_message(obj if isinstance(obj, dict) else {})


def is_discord_message(message: dict[str, Any]) -> bool:
    """True nếu người gửi/chủ đề thư có dấu hiệu đến từ Discord.

    Chỉ xét ``from`` và ``subject`` (không xét nội dung) để tránh nhầm thư
    rác có nhắc chữ "discord" trong body rồi tự mở link lạ.
    """
    haystack = " ".join(
        str(message.get(key) or "") for key in ("from", "subject")
    ).lower()
    return "discord" in haystack


def extract_verification(message: dict[str, Any]) -> dict[str, list[str]]:
    """Trích link xác minh Discord và mã 6 số từ nội dung thư.

    Trả ``{"links": [...], "codes": [...]}``; link ưu tiên link xác minh
    Discord (``verify``/``confirm``/``email``/``click.discord.com``) lên đầu.
    """
    preview = message.get("preview") or ""
    body_html = message.get("body_html") or ""
    plain = "\n".join(
        part
        for part in (
            preview,
            html_lib.unescape(_HTML_TAG_RE.sub(" ", body_html)),
        )
        if part
    )
    raw = html_lib.unescape("\n".join(part for part in (preview, body_html) if part))

    links: list[str] = []
    for match in _URL_RE.finditer(raw):
        url = match.group(0).rstrip(".,;:!?)]}>\"'")
        if url and url not in links:
            links.append(url)

    discord_links = [
        url
        for url in links
        if any(host in url.lower() for host in _DISCORD_HOSTS)
    ]
    verify_links = [
        url
        for url in discord_links
        if any(
            marker in url.lower()
            for marker in ("verify", "confirm", "email", "click.discord.com")
        )
    ]
    ordered_links = verify_links + [u for u in discord_links if u not in verify_links]

    codes: list[str] = []
    for match in _CODE_RE.finditer(plain):
        code = match.group(1)
        if code not in codes:
            codes.append(code)

    return {"links": ordered_links, "codes": codes}


def save_session(mailbox: dict[str, Any], path: Path = SESSION_FILE) -> None:
    """Ghi lại mailbox mới nhất vào ``mail_sessions.json`` (không chứa mật khẩu).

    Lỗi ghi file không được làm hỏng luồng tạo tài khoản.
    """
    try:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        except (OSError, ValueError):
            existing = {}
        existing.setdefault("mailboxes", {})["temp-mail-io"] = {
            "service": "temp-mail-io",
            "email": mailbox.get("email"),
            "name": mailbox.get("name"),
            "domain": mailbox.get("domain"),
        }
        existing["last"] = "temp-mail-io"
        path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass
