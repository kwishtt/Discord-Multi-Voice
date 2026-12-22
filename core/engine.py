"""Quản lý bot cho dashboard: class Bot và BotManager.

Module này là phiên bản tái cấu trúc của ``self-bot.py`` dành cho web
dashboard. Mọi thao tác I/O đều dùng ``app_logger`` từ ``core.logger``.

Ghi chú: ``self-bot.py`` vẫn được giữ nguyên; module này thay thế lớp điều
khiển bằng terminal (control_loop) bằng API cho dashboard.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import inspect
import math
import os
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp
import discord

from core.logger import app_logger

BotState = dict[str, Any]
StateListener = Callable[[BotState], Any]

# Gốc project (thư mục chứa core/) để đường dẫn tương đối luôn ổn định
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

TOKEN_CHECK_URL = "https://discord.com/api/v9/users/@me"
TOKEN_CHECK_CONCURRENCY = 10
TOKEN_CHECK_TIMEOUT_SECONDS = 10.0
# Timeout giai đoạn login (HTTP static_login).
LOGIN_TIMEOUT_SECONDS = 30.0
# Timeout chờ bot ready sau khi login+connect; quá hạn thì bỏ bot này
# (đánh dấu error) để một token treo không giữ fleet vô hạn. Sau khi
# ready, vòng connect chạy dài hạn như cũ.
READY_TIMEOUT_SECONDS = 120.0
# Thời gian chờ leader được move sang room mới trong auto-room.
AUTO_ROOM_LEADER_TIMEOUT_SECONDS = 180.0


# Mặc định khi BotManager chưa được inject owner từ dashboard/config
# (OWNER_ID chưa đặt trong env): giữ hành vi cũ của bản hardcode.
LEGACY_OWNER_ID = 1119601947683590145


def _unchecked_health_entry() -> dict[str, Any]:
    """Trạng thái sức khỏe token chưa từng được kiểm tra."""
    return {"status": "unchecked", "last_checked_at": None}


def _resolve_tokens_path(filepath: str) -> Path:
    """Đổi đường dẫn file token thành tuyệt đối, neo theo thư mục project."""
    path = Path(filepath)
    if path.is_absolute():
        return path
    return _PROJECT_ROOT / path


# -----------------------------------------------------------------------------
# Emoji extraction (pure, stdlib only): emoji đầu tiên trong nội dung tin nhắn
# -----------------------------------------------------------------------------
_CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_]{2,32}):(\d+)>")

# Các khoảng codepoint coi là emoji base (pragmatic, stdlib-only thay cho \p{Emoji}).
_EMOJI_BASE_RANGES: tuple[tuple[int, int], ...] = (
    (0x1F000, 0x1FAFF),  # pictographs, emoticons, transport, flags (RI), skin tones...
    (0x2600, 0x27BF),  # misc symbols + dingbats (☀-➿)
    (0x2300, 0x23FF),  # misc technical (⌚ ⏰ ⏩...)
    (0x2194, 0x2199),  # ↔ ↕ ↖ ↗ ↘ ↙
    (0x21A9, 0x21AA),  # ↩ ↪
    (0x25AA, 0x25AB),  # ▪ ▫
    (0x25FB, 0x25FE),  # ◻ ◼ ◽ ◾
    (0x2934, 0x2935),  # ⤴ ⤵
    (0x2B05, 0x2B07),  # ⬅ ⬆ ⬇
    (0x2B1B, 0x2B1C),  # ⬛ ⬜
)
_EMOJI_BASE_SINGLES: frozenset[int] = frozenset(
    {
        0x00A9,  # ©
        0x00AE,  # ®
        0x203C,  # ‼
        0x2049,  # ⁉
        0x2122,  # ™
        0x2139,  # ℹ
        0x24C2,  # Ⓜ
        0x25B6,  # ▶
        0x25C0,  # ◀
        0x2B50,  # ⭐
        0x2B55,  # ⭕
        0x3030,  # 〰
        0x303D,  # 〽
        0x3297,  # ㊗
        0x3299,  # ㊙
    }
)
_RI_FIRST, _RI_LAST = 0x1F1E6, 0x1F1FF
_SKIN_TONE_FIRST, _SKIN_TONE_LAST = 0x1F3FB, 0x1F3FF
_VS16 = 0xFE0F
_ZWJ = 0x200D
_KEYCAP = 0x20E3
_TAG_FIRST, _TAG_LAST = 0xE0020, 0xE007F
_KEYCAP_BASES = frozenset("#*0123456789")


def _is_emoji_base_codepoint(cp: int) -> bool:
    """True nếu codepoint là emoji base theo các khoảng pragmatic ở trên."""
    if cp in _EMOJI_BASE_SINGLES:
        return True
    return any(lo <= cp <= hi for lo, hi in _EMOJI_BASE_RANGES)


def _keycap_end(content: str, start: int, limit: int) -> int | None:
    """End index của keycap sequence tại ``start`` (#/* /0-9 [FE0F] 20E3), hoặc None."""
    if start >= limit or content[start] not in _KEYCAP_BASES:
        return None
    j = start + 1
    if j < limit and ord(content[j]) == _VS16:
        j += 1
    if j < limit and ord(content[j]) == _KEYCAP:
        return j + 1
    return None


def _is_emoji_unit_start(content: str, index: int, limit: int) -> bool:
    """True nếu vị trí ``index`` bắt đầu một emoji unit (base / RI / keycap)."""
    if index >= limit:
        return False
    cp = ord(content[index])
    if _is_emoji_base_codepoint(cp) or _RI_FIRST <= cp <= _RI_LAST:
        return True
    return _keycap_end(content, index, limit) is not None


def _consume_emoji_unit(content: str, start: int, limit: int) -> int:
    """Ăn hết một emoji unit tại ``start``; trả end index (start nếu không phải emoji)."""
    cp = ord(content[start])

    # Cờ quốc gia: hai regional indicator liên tiếp = một emoji.
    if _RI_FIRST <= cp <= _RI_LAST:
        end = start + 1
        if end < limit and _RI_FIRST <= ord(content[end]) <= _RI_LAST:
            end += 1
        return end

    # Keycap: #/* /0-9 [FE0F] 20E3
    keycap_end = _keycap_end(content, start, limit)
    if keycap_end is not None:
        return keycap_end

    if not _is_emoji_base_codepoint(cp):
        return start

    end = start + 1

    # Cờ phân vùng (🏴 + tag chars ... + E007F), ví dụ England/Scotland/Wales.
    if cp == 0x1F3F4:
        j = end
        while j < limit and _TAG_FIRST <= ord(content[j]) <= _TAG_LAST:
            j += 1
            if ord(content[j - 1]) == _TAG_LAST:
                break
        end = j

    # Modifier nối ngay sau base: VS16 FE0F và skin tone, theo bất kỳ thứ tự nào
    # (ví dụ ☝️🏽 = 261D FE0F 1F3FD).
    while end < limit:
        next_cp = ord(content[end])
        if next_cp == _VS16 or _SKIN_TONE_FIRST <= next_cp <= _SKIN_TONE_LAST:
            end += 1
        else:
            break
    return end


def _consume_unicode_emoji(content: str, start: int, limit: int) -> int:
    """Ăn hết emoji unicode tại ``start`` gồm modifier và chuỗi ZWJ (200D)."""
    end = _consume_emoji_unit(content, start, limit)
    if end == start:  # pragma: no cover - caller đã kiểm tra unit start
        return end
    while end < limit and ord(content[end]) == _ZWJ:
        next_start = end + 1
        if not _is_emoji_unit_start(content, next_start, limit):
            break
        next_end = _consume_emoji_unit(content, next_start, limit)
        if next_end <= next_start:  # pragma: no cover - đã kiểm tra ở trên
            break
        end = next_end
    return end


def _find_first_unicode_emoji(content: str, limit: int) -> str | None:
    """Tìm emoji unicode đầu tiên trong ``content[:limit]``; trả chuỗi hoặc None."""
    index = 0
    while index < limit:
        if _is_emoji_unit_start(content, index, limit):
            end = _consume_unicode_emoji(content, index, limit)
            if end > index:
                return content[index:end]
        index += 1
    return None


def extract_first_emoji(content: str) -> str | None:
    """Trả emoji đầu tiên trong ``content`` theo thứ tự văn bản, hoặc None.

    Ưu tiên theo vị trí xuất hiện (custom và unicode tranh nhau theo index):
    custom emoji ``<a?:name:id>`` trả ``"name:id"`` (bỏ tiền tố animated);
    unicode trả nguyên chuỗi gốc (gồm skin tone/VS16, cặp cờ regional
    indicator, keycap, và toàn bộ chuỗi ZWJ nếu có). Hàm thuần stdlib,
    không I/O.
    """
    if not content:
        return None

    custom_match = _CUSTOM_EMOJI_RE.search(content)
    # Unicode chỉ được thắng nếu xuất hiện trước custom emoji đầu tiên.
    limit = custom_match.start() if custom_match else len(content)
    unicode_emoji = _find_first_unicode_emoji(content, limit)
    if unicode_emoji is not None:
        return unicode_emoji
    if custom_match is not None:
        return f"{custom_match.group(1)}:{custom_match.group(2)}"
    return None


def _emoji_from_reaction(reaction: Any) -> str | None:
    """Trả chuỗi emoji từ một reaction (dict thô hoặc Reaction object).

    - dict thô: ``{'emoji': {'id': None, 'name': '💗'}, ...}`` -> ``'💗'``;
      custom có ``id`` là chuỗi số -> ``'name:id'``.
    - Reaction object: ``emoji`` là ``str`` (unicode) hoặc object có
      ``.id``/``.name`` (custom).

    Trả ``None`` cho reaction rỗng/malformed. Hàm thuần, không I/O.
    """
    if isinstance(reaction, dict):
        emoji = reaction.get("emoji")
        if not isinstance(emoji, dict):
            return None
        name = emoji.get("name")
        if not isinstance(name, str) or not name:
            return None
        emoji_id = emoji.get("id")
        return name if emoji_id is None else f"{name}:{emoji_id}"

    emoji = getattr(reaction, "emoji", None)
    if emoji is None:
        return None
    if isinstance(emoji, str):
        return emoji or None
    name = getattr(emoji, "name", None)
    if isinstance(name, str) and name:
        emoji_id = getattr(emoji, "id", None)
        return name if emoji_id is None else f"{name}:{emoji_id}"
    try:
        text = str(emoji)
    except Exception:
        return None
    return text or None


def _extract_reaction_emojis(message: Any) -> list[str]:
    """Emoji từ các reaction có sẵn của message, giữ thứ tự, bỏ trùng.

    Hỗ trợ cả message dict thô (``message['reactions']``) lẫn Message object
    (``message.reactions``). Hàm thuần, không I/O.
    """
    if isinstance(message, dict):
        reactions = message.get("reactions") or []
    else:
        reactions = getattr(message, "reactions", None) or []
    try:
        iterator = iter(reactions)
    except TypeError:
        return []

    candidates: list[str] = []
    seen: set[str] = set()
    for reaction in iterator:
        emoji = _emoji_from_reaction(reaction)
        if emoji and emoji not in seen:
            seen.add(emoji)
            candidates.append(emoji)
    return candidates


# -----------------------------------------------------------------------------
# MONKEY PATCH: Fix discord.py-self compatibility with new Discord API
# (giữ nguyên từ self-bot.py, chỉ thay print bằng logging)
# -----------------------------------------------------------------------------
def _apply_discord_hotfix() -> None:
    """Patch FriendFlags để tránh crash khởi động với discord.py-self."""

    def _patched_friend_flags_from_dict(cls: type, data: dict[str, Any] | None) -> Any:
        if data is None:
            return cls.all()
        try:
            return cls(
                all=data.get("all", True),
                mutual_guilds=data.get("mutual_guilds", True),
                mutual_friends=data.get("mutual_friends", True),
            )
        except Exception:
            return cls.all()

    try:
        target_flags = getattr(discord.enums, "FriendFlags", None)
        if target_flags is None:
            target_flags = getattr(discord.flags, "FriendFlags", None)

        if target_flags is None:
            app_logger.warning("Không tìm thấy FriendFlags để hotfix; bot có thể crash khi start.")
            return

        target_flags._from_dict = classmethod(_patched_friend_flags_from_dict)
        app_logger.info("Đã áp dụng hotfix FriendFlags cho discord.py-self.")
    except Exception as exc:
        app_logger.warning("Không thể áp dụng hotfix discord.py-self: %s", exc)


_apply_discord_hotfix()


def _invoke_callback(callback: Callable[..., Any], *args: Any) -> None:
    """Gọi callback đồng bộ/async an toàn, không làm hỏng luồng gọi."""
    try:
        result = callback(*args)
    except Exception:
        app_logger.exception(
            "Callback %s gặp lỗi", getattr(callback, "__qualname__", callback)
        )
        return

    if not inspect.isawaitable(result):
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        if inspect.iscoroutine(result):
            result.close()
        app_logger.warning("Không có event loop đang chạy để thực thi callback async.")
        return

    task = loop.create_task(result)  # type: ignore[arg-type]
    task.add_done_callback(_on_async_callback_done)


def _on_async_callback_done(task: "asyncio.Task[Any]") -> None:
    """Ghi nhận lỗi từ callback async mà không gây warning 'never retrieved'."""
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        app_logger.error("Callback async gặp lỗi: %s", exc)


def _plain_profile_value(value: Any) -> str | dict[str, Any] | None:
    """Chỉ giữ lại giá trị đơn giản (str hoặc dict phẳng) cho snapshot profile."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        simple_types = (str, int, float, bool, type(None))
        if all(
            isinstance(k, str) and isinstance(v, simple_types)
            for k, v in value.items()
        ):
            return dict(value)
        return None
    for attr in ("name", "text"):
        name = getattr(value, attr, None)
        if isinstance(name, str):
            return name
    return None


# -----------------------------------------------------------------------------
# Account profile editing (single account, validated before any Discord call)
# -----------------------------------------------------------------------------
_AVATAR_DATA_URI_RE = re.compile(
    r"^data:image/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/]+={0,2})$",
    re.IGNORECASE,
)
_AVATAR_MAX_BYTES = 8 * 1024 * 1024
_AVATAR_MAX_B64_LEN = ((_AVATAR_MAX_BYTES + 2) // 3) * 4
_BIO_MAX_LEN = 190
_CUSTOM_STATUS_MAX_LEN = 128
_PROFILE_STATUSES = frozenset({"online", "idle", "dnd", "invisible"})
_PROFILE_STATUS_ENUM: dict[str, discord.Status] = {
    "online": discord.Status.online,
    "idle": discord.Status.idle,
    "dnd": discord.Status.dnd,
    "invisible": discord.Status.invisible,
}


class AccountProfileError(Exception):
    """Lỗi cập nhật profile tài khoản, mang status/chi tiết cho lớp API."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


def _format_retry_after(value: Any) -> str:
    """Chuyển ``retry_after`` về chuỗi giây an toàn, mặc định 5 giây."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return "5"
    if not (seconds == seconds) or seconds in (float("inf"), float("-inf")):
        return "5"
    return f"{max(0.0, seconds):g}"


def _extract_retry_after(exc: Any) -> str:
    """Lấy ``retry_after`` từ RateLimited/HTTPException của discord.py-self."""
    direct = getattr(exc, "retry_after", None)
    if direct is not None:
        return _format_retry_after(direct)

    payload = getattr(exc, "json", None)
    if isinstance(payload, dict):
        for key in ("retry_after", "retry_after_ms"):
            raw = payload.get(key)
            if raw is not None:
                seconds = _format_retry_after(raw)
                if key == "retry_after_ms":
                    try:
                        seconds = _format_retry_after(float(raw) / 1000.0)
                    except (TypeError, ValueError):
                        pass
                return seconds

    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            raw = headers.get("Retry-After") or headers.get("retry-after")
        except (AttributeError, TypeError):
            raw = None
        if raw is not None:
            return _format_retry_after(raw)
    return "5"


def _discord_error_to_profile_error(
    exc: discord.HTTPException | discord.RateLimited,
) -> AccountProfileError:
    """Đổi lỗi Discord thành lỗi profile không lộ secret/token."""
    if isinstance(exc, discord.RateLimited) or getattr(exc, "status", None) == 429:
        retry_after = _extract_retry_after(exc)
        return AccountProfileError(
            429,
            f"Discord đang giới hạn tốc độ, thử lại sau {retry_after}s",
            headers={"Retry-After": retry_after},
        )

    status = getattr(exc, "status", None)
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = 0

    raw_text = getattr(exc, "text", "") or ""
    if not isinstance(raw_text, str):
        raw_text = str(raw_text)
    message = " ".join(raw_text.split())[:160]
    detail = f"Discord trả lỗi {status_code}: {message}" if message else f"Discord trả lỗi {status_code}"
    return AccountProfileError(
        400 if 400 <= status_code < 500 else 502, detail
    )


def _validate_profile_value(field: str, value: Any) -> Any:
    """Kiểm tra giá trị cho một trường profile; trả giá trị đã chuẩn hóa."""
    if field == "avatar":
        if not isinstance(value, str):
            raise AccountProfileError(
                400, "Ảnh đại diện phải là chuỗi data URI (data:image/...;base64,...)"
            )
        match = _AVATAR_DATA_URI_RE.fullmatch(value)
        if match is None:
            raise AccountProfileError(
                400,
                "Ảnh đại diện phải là data URI hợp lệ: "
                "data:image/(png|jpeg|gif|webp);base64,<payload>",
            )
        encoded = match.group(2)
        # Chặn sớm payload quá lớn trước khi giải mã (tránh tốn RAM).
        if len(encoded) > _AVATAR_MAX_B64_LEN:
            raise AccountProfileError(
                400, "Ảnh đại diện vượt quá dung lượng tối đa 8MB"
            )
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise AccountProfileError(
                400, "Ảnh đại diện không hợp lệ: dữ liệu base64 sai định dạng"
            ) from None
        if not decoded:
            raise AccountProfileError(400, "Ảnh đại diện không được rỗng")
        if len(decoded) > _AVATAR_MAX_BYTES:
            raise AccountProfileError(
                400, "Ảnh đại diện vượt quá dung lượng tối đa 8MB"
            )
        return value

    if field == "bio":
        if not isinstance(value, str):
            raise AccountProfileError(400, "Bio phải là chuỗi")
        if len(value) > _BIO_MAX_LEN:
            raise AccountProfileError(
                400, f"Bio không được vượt quá {_BIO_MAX_LEN} ký tự"
            )
        return value

    if field == "status":
        if not isinstance(value, dict):
            raise AccountProfileError(400, "Trạng thái phải là một đối tượng")
        status_name = value.get("status")
        if not isinstance(status_name, str) or status_name not in _PROFILE_STATUSES:
            raise AccountProfileError(
                400, "Trạng thái phải là online, idle, dnd hoặc invisible"
            )
        custom_status = value.get("custom_status")
        if custom_status is not None:
            if not isinstance(custom_status, str):
                raise AccountProfileError(400, "Custom status phải là chuỗi")
            if len(custom_status) > _CUSTOM_STATUS_MAX_LEN:
                raise AccountProfileError(
                    400,
                    f"Custom status không được vượt quá {_CUSTOM_STATUS_MAX_LEN} ký tự",
                )
            if not custom_status.strip():
                custom_status = None
        return status_name, custom_status

    raise AccountProfileError(
        400, "Trường profile không hợp lệ (chỉ hỗ trợ avatar, bio, status)"
    )


class Bot(discord.Client):
    """Client riêng cho từng token, quản lý kết nối voice và state cho API."""

    def __init__(
        self,
        token: str,
        channel_id: int,
        owner_id_provider: Callable[[], int | None] | None = None,
    ) -> None:
        super().__init__()
        self.token_str: str = token
        self.target_channel_id: int = channel_id
        # Đọc owner tại thời điểm xử lý tin nhắn qua provider do
        # BotManager gắn (đọc BotManager.owner_id trực tiếp), nên thay
        # đổi từ UI có hiệu lực ngay; không có provider = legacy default.
        self._owner_id_provider: Callable[[], int | None] | None = owner_id_provider
        self.vc: discord.VoiceClient | None = None
        self.is_connected: bool = False
        self.is_streaming: bool = False
        self.moved_to_channel: int | None = None
        self.is_leader: bool = False
        self.error: str | None = None
        self.ready_at: float | None = None
        self.on_state_change: Callable[[BotState], Any] | None = None

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------
    @property
    def owner_id(self) -> int | None:
        """Owner ID hiệu lực hiện tại (None = echo/DM owner tắt)."""
        if self._owner_id_provider is not None:
            return self._owner_id_provider()
        return LEGACY_OWNER_ID

    @property
    def token_masked(self) -> str:
        """Trả token đã che, dùng để hiển thị trên dashboard."""
        return f"{self.token_str[:6]}..."

    @property
    def bot_id(self) -> str:
        """ID duy nhất cho dashboard: Discord user ID, hoặc hash token khi chưa login."""
        if self.user is not None:
            return str(self.user.id)
        digest = hashlib.sha256(self.token_str.encode("utf-8")).hexdigest()[:16]
        return f"tok-{digest}"

    @property
    def account_key(self) -> str:
        """Định danh ổn định của tài khoản theo token (không đổi sau khi login).

        Khác với ``bot_id`` (đổi từ ``tok-...`` sang Discord user ID sau login),
        ``account_key`` luôn là ``acct-`` + 16 ký tự đầu của SHA-256(token);
        không bao giờ trả token thô.
        """
        token = getattr(self, "token_str", "") or ""
        if not isinstance(token, str):
            token = str(token)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        return f"acct-{digest}"

    @property
    def is_in_voice(self) -> bool:
        """Bot có đang ở trong một voice channel hay không."""
        return self._current_voice_channel() is not None

    @property
    def latency_ms(self) -> int:
        """Độ trễ gateway (ms), trả -1 khi chưa có số đo hợp lệ."""
        latency = self.latency
        if latency is None or not math.isfinite(latency):
            return -1
        return int(round(latency * 1000))

    @property
    def uptime_seconds(self) -> float:
        """Thời gian bot đã ready (giây), 0.0 nếu chưa từng ready."""
        if self.ready_at is None:
            return 0.0
        return round(time.time() - self.ready_at, 1)

    def _current_voice_channel(self) -> discord.abc.GuildChannel | None:
        """Tìm voice channel hiện tại của bot trong các guild đã tham gia."""
        for guild in self.guilds:
            me = guild.me
            if me is None:
                continue
            voice = me.voice
            if voice is not None and voice.channel is not None:
                return voice.channel
        return None

    def _profile_snapshot(self, guild: Any = None) -> dict[str, Any]:
        """Snapshot profile chỉ đọc từ object Discord đã cache (KHÔNG gọi mạng).

        Mọi truy cập đều dùng ``getattr`` phòng thủ để stub/mock hoặc object
        chưa đầy đủ không bao giờ làm crash ``to_dict()``. Không thực hiện HTTP,
        không thay đổi gateway/presence/profile.
        """
        snapshot: dict[str, Any] = {
            "username": None,
            "display_name": None,
            "global_name": None,
            "avatar_url": None,
            "bio": None,
            "status": None,
            "custom_status": None,
            "nickname": None,
        }
        user = getattr(self, "user", None)
        if user is None:
            return snapshot

        snapshot["username"] = getattr(user, "name", None)
        snapshot["global_name"] = getattr(user, "global_name", None)
        snapshot["bio"] = getattr(user, "bio", None)

        display_avatar = getattr(user, "display_avatar", None)
        avatar_url = getattr(display_avatar, "url", None)
        snapshot["avatar_url"] = str(avatar_url) if avatar_url is not None else None

        raw_status = getattr(user, "status", None)
        if raw_status is not None:
            name = getattr(raw_status, "name", None)
            snapshot["status"] = str(name) if isinstance(name, str) else str(raw_status)

        snapshot["custom_status"] = _plain_profile_value(
            getattr(user, "custom_status", None)
        )

        # Guild/Display name: ưu tiên guild đã biết, sau đó đọc cache trong bộ nhớ.
        if guild is None:
            voice_channel = None
            current_voice = getattr(self, "_current_voice_channel", None)
            if callable(current_voice):
                try:
                    voice_channel = current_voice()
                except Exception:
                    voice_channel = None
            if voice_channel is not None:
                guild = getattr(voice_channel, "guild", None)
            if guild is None:
                get_channel = getattr(self, "get_channel", None)
                target_id = getattr(self, "target_channel_id", None)
                if callable(get_channel) and target_id is not None:
                    try:
                        guild = getattr(get_channel(target_id), "guild", None)
                    except Exception:
                        guild = None
            if guild is None:
                try:
                    for cached_guild in getattr(self, "guilds", ()) or ():
                        if getattr(cached_guild, "me", None) is not None:
                            guild = cached_guild
                            break
                except TypeError:
                    guild = None

        if guild is not None:
            me = getattr(guild, "me", None)
            if me is not None:
                nick = getattr(me, "nick", None)
                if isinstance(nick, str):
                    snapshot["nickname"] = nick
                guild_display_name = getattr(me, "display_name", None)
                if isinstance(guild_display_name, str):
                    snapshot["display_name"] = guild_display_name

        if snapshot["display_name"] is None:
            display_name = getattr(user, "display_name", None)
            if display_name is None:
                display_name = snapshot["global_name"] or snapshot["username"]
            snapshot["display_name"] = display_name

        return snapshot

    def to_dict(self) -> BotState:
        """Trả toàn bộ state của bot theo schema dùng cho dashboard/API."""
        voice_channel = self._current_voice_channel()

        is_mute = False
        is_deaf = False
        is_video = False
        if voice_channel is not None:
            me = voice_channel.guild.me
            state = me.voice if me is not None else None
            if state is not None:
                is_mute = bool(state.self_mute)
                is_deaf = bool(state.self_deaf)
                is_video = bool(state.self_video)

        info_channel = voice_channel or self.get_channel(self.target_channel_id)
        guild = getattr(info_channel, "guild", None)

        user = self.user
        if user is None:
            user_info: dict[str, Any] = {
                "id": None,
                "username": None,
                "display_name": None,
                "avatar_url": None,
            }
        else:
            display_avatar = getattr(user, "display_avatar", None)
            user_info = {
                "id": user.id,
                "username": user.name,
                "display_name": getattr(user, "display_name", user.name),
                "avatar_url": str(display_avatar.url) if display_avatar else None,
            }

        return {
            "id": self.bot_id,
            "token_masked": self.token_masked,
            "ready": self.is_ready(),
            "is_in_voice": voice_channel is not None,
            "target_channel_id": self.target_channel_id,
            "channel_name": getattr(info_channel, "name", None),
            "guild_name": getattr(guild, "name", None),
            "is_mute": is_mute,
            "is_deaf": is_deaf,
            "is_video": is_video,
            "is_streaming": self.is_streaming,
            "is_leader": self.is_leader,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "uptime_seconds": self.uptime_seconds,
            "user": user_info,
            "account_key": self.account_key,
            "profile": self._profile_snapshot(guild),
        }

    def notify_state_change(self) -> None:
        """Thông báo state mới cho callback (nếu có)."""
        if self.on_state_change is not None:
            _invoke_callback(self.on_state_change, self.to_dict())

    # ------------------------------------------------------------------
    # Discord events
    # ------------------------------------------------------------------
    async def on_ready(self) -> None:
        """Sự kiện khi bot login thành công."""
        self.ready_at = time.time()
        self.error = None
        app_logger.info(
            "Đã đăng nhập: %s (%s...)", self.user, self.token_str[:6]
        )
        await self.join_vc()
        self.notify_state_change()

    async def on_message(self, message: discord.Message) -> None:
        """Lắng nghe lệnh chat đặc biệt ``<!nội dung>`` từ owner."""
        if self.user is None or message.author.id == self.user.id:
            return
        # Đọc BotManager.owner_id tại thời điểm xử lý tin nhắn (qua
        # provider) để thay đổi từ UI có hiệu lực ngay; None = echo tắt.
        owner_id = self.owner_id
        if owner_id is None or message.author.id != owner_id:
            return

        content = message.content.strip()
        if not (content.startswith("<!") and content.endswith(">")):
            return

        msg_to_say = content[2:-1]
        if not msg_to_say:
            return

        try:
            # Delay ngẫu nhiên để tránh bot spam cùng 1 tích tắc
            await asyncio.sleep(random.uniform(0.5, 2.5))
            await message.channel.send(msg_to_say)
        except Exception as exc:
            app_logger.warning("Không thể echo tin nhắn (%s): %s", self.user, exc)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Theo dõi auto-room và cập nhật state cho dashboard."""
        if self.user is None or member.id != self.user.id:
            return

        if (
            self.is_leader
            and before.channel is not None
            and after.channel is not None
            and before.channel.id != after.channel.id
            and before.channel.id == self.target_channel_id
        ):
            self.moved_to_channel = after.channel.id
            app_logger.info(
                "LEADER %s được move sang room: %s (%s)",
                self.user,
                after.channel.name,
                after.channel.id,
            )

        self.is_connected = after.channel is not None
        if after.channel is None and self.is_streaming:
            # Rời voice thì stream cũng kết thúc
            self.is_streaming = False
        self.notify_state_change()

    # ------------------------------------------------------------------
    # Hành động
    # ------------------------------------------------------------------
    async def join_vc(self, channel_id: int | None = None) -> bool:
        """Join voice channel, trả về True nếu thành công.

        Nếu ``channel_id`` được truyền, cập nhật ``target_channel_id`` trước.
        """
        if channel_id is not None:
            self.target_channel_id = channel_id

        max_retries = 3
        for attempt in range(max_retries):
            try:
                channel = self.get_channel(self.target_channel_id)
                if channel is None:
                    # Thử fetch channel nếu không có trong cache
                    try:
                        channel = await self.fetch_channel(self.target_channel_id)
                    except Exception as exc:
                        app_logger.debug(
                            "Không fetch được channel %s: %s",
                            self.target_channel_id,
                            exc,
                        )

                if channel is None:
                    self.error = f"Không tìm thấy channel {self.target_channel_id}"
                    app_logger.error("%s (%s)", self.error, self.user)
                    self.notify_state_change()
                    return False

                if not isinstance(
                    channel, (discord.VoiceChannel, discord.StageChannel)
                ):
                    self.error = f"ID {self.target_channel_id} không phải voice channel"
                    app_logger.warning("%s (%s)", self.error, self.user)
                    self.notify_state_change()
                    return False

                guild = channel.guild
                # Join bằng change_voice_state (nhẹ hơn, ít lỗi 4006 với selfbot)
                await guild.change_voice_state(
                    channel=channel, self_mute=False, self_deaf=False
                )

                # Polling chờ state cập nhật (tối đa 10s)
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    me = guild.me
                    if (
                        me is not None
                        and me.voice is not None
                        and me.voice.channel is not None
                        and me.voice.channel.id == channel.id
                    ):
                        self.is_connected = True
                        self.error = None
                        app_logger.info("Đã vào %s | %s", channel.name, self.user)
                        self.notify_state_change()
                        return True

                app_logger.warning(
                    "Đã gửi tín hiệu join nhưng state chưa cập nhật (%s)", self.user
                )
            except Exception as exc:
                self.error = str(exc)
                app_logger.error(
                    "Lỗi join VC (%s) lần %d/%d: %s",
                    self.user,
                    attempt + 1,
                    max_retries,
                    exc,
                )
                await asyncio.sleep(2)

        self.notify_state_change()
        return False

    async def toggle_state(
        self,
        mute: bool | None = None,
        deaf: bool | None = None,
        video: bool | None = None,
    ) -> bool:
        """Bật/tắt Mic/Deaf/Video trên voice channel bot đang hoạt động."""
        try:
            # Ưu tiên voice channel đang active (bot có thể đã bị move khỏi lobby)
            channel = self._current_voice_channel()
            if channel is None:
                channel = self.get_channel(self.target_channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(self.target_channel_id)
                except Exception as exc:
                    app_logger.debug(
                        "Không fetch được channel %s: %s", self.target_channel_id, exc
                    )

            if channel is None:
                self.error = f"Không tìm thấy channel {self.target_channel_id}"
                app_logger.warning("%s (không thể toggle)", self.error)
                self.notify_state_change()
                return False

            guild = channel.guild
            me = guild.me
            if me is None or me.voice is None or me.voice.channel is None:
                self.error = "Chưa tham gia voice nên không thể toggle"
                app_logger.warning(
                    "%s đã ready nhưng chưa ở trong voice.", self.user
                )
                self.notify_state_change()
                return False

            current = me.voice
            new_mute = mute if mute is not None else current.self_mute
            new_deaf = deaf if deaf is not None else current.self_deaf
            new_video = video if video is not None else current.self_video

            await guild.change_voice_state(
                channel=current.channel,
                self_mute=new_mute,
                self_deaf=new_deaf,
                self_video=new_video,
            )
            self.error = None
            app_logger.info(
                "Cập nhật %s: Mute=%s, Deaf=%s, Cam=%s",
                self.user,
                new_mute,
                new_deaf,
                new_video,
            )
            self.notify_state_change()
            return True
        except Exception as exc:
            self.error = str(exc)
            app_logger.error("Toggle thất bại cho %s: %s", self.user, exc)
            self.notify_state_change()
            return False

    async def start_stream(self) -> bool:
        """Bật stream (Go Live) bằng gateway Opcode 18 (STREAM_CREATE)."""
        try:
            channel = self._current_voice_channel()
            if channel is None:
                raise RuntimeError("Bot chưa tham gia voice channel")

            ws = self.ws
            if ws is None or getattr(ws, "closed", False):
                raise RuntimeError("WebSocket chưa kết nối")

            guild = channel.guild
            await ws.send_as_json(
                {
                    "op": 18,
                    "d": {
                        "type": "guild",
                        "guild_id": str(guild.id),
                        "channel_id": str(channel.id),
                    },
                }
            )
            self.is_streaming = True
            self.error = None
            app_logger.info("Đã bật stream cho %s tại %s", self.user, channel.name)
            self.notify_state_change()
            return True
        except Exception as exc:
            self.error = str(exc)
            app_logger.error("Bật stream thất bại cho %s: %s", self.user, exc)
            self.notify_state_change()
            return False

    async def stop_stream(self) -> bool:
        """Tắt stream bằng gateway Opcode 19 (STREAM_DELETE)."""
        try:
            channel = self._current_voice_channel()
            if channel is None:
                raise RuntimeError("Bot chưa tham gia voice channel")

            ws = self.ws
            if ws is None or getattr(ws, "closed", False):
                raise RuntimeError("WebSocket chưa kết nối")

            guild = channel.guild
            user = self.user
            if user is None:
                raise RuntimeError("Bot chưa đăng nhập")

            await ws.send_as_json(
                {
                    "op": 19,
                    "d": {
                        "stream_key": f"guild:{guild.id}:{channel.id}:{user.id}",
                    },
                }
            )
            self.is_streaming = False
            self.error = None
            app_logger.info("Đã tắt stream cho %s", self.user)
            self.notify_state_change()
            return True
        except Exception as exc:
            self.error = str(exc)
            app_logger.error("Tắt stream thất bại cho %s: %s", self.user, exc)
            self.notify_state_change()
            return False

    async def rename(self, new_nick: str | None) -> bool:
        """Đổi nickname; ``None`` hoặc ``"reset"`` để trả về tên mặc định."""
        if new_nick is None or new_nick.lower() == "reset":
            target_nick: str | None = None
        else:
            target_nick = new_nick

        try:
            channel = self._current_voice_channel() or self.get_channel(
                self.target_channel_id
            )
            if channel is None:
                try:
                    channel = await self.fetch_channel(self.target_channel_id)
                except Exception as exc:
                    app_logger.debug(
                        "Không fetch được channel %s: %s", self.target_channel_id, exc
                    )

            if channel is None:
                self.error = "Không tìm thấy guild để đổi tên"
                app_logger.warning("%s (%s)", self.error, self.user)
                self.notify_state_change()
                return False

            guild = channel.guild
            me = guild.me
            if me is None:
                self.error = "Không tìm thấy thành viên trong guild"
                app_logger.warning("%s (%s)", self.error, self.user)
                self.notify_state_change()
                return False

            await me.edit(nick=target_nick)
            self.error = None
            app_logger.info(
                "Đã đổi tên %s → %s", self.user, target_nick or "(mặc định)"
            )
            self.notify_state_change()
            return True
        except Exception as exc:
            self.error = str(exc)
            app_logger.error("Đổi tên thất bại cho %s: %s", self.user, exc)
            self.notify_state_change()
            return False

    async def send_message(self, channel_id: int, content: str) -> bool:
        """Gửi tin nhắn tới text channel; trả True nếu thành công."""
        try:
            channel = self.get_channel(channel_id)
            if channel is None:
                channel = await self.fetch_channel(channel_id)
            await channel.send(content)
            self.error = None
            app_logger.info("Đã gửi tin nhắn qua %s tới kênh %s", self.user, channel_id)
            return True
        except Exception as exc:
            self.error = str(exc)
            app_logger.error("Gửi tin nhắn qua %s thất bại: %s", self.user, exc)
            self.notify_state_change()
            return False

    async def send_dm(self, user_id: int, content: str) -> bool:
        """Gửi DM tới một user bằng ``fetch_user`` → ``create_dm`` → send.

        Bỏ qua (False) nếu chính bot này là user đích để tránh bot tự DM
        chính chủ tài khoản của nó. Không bao giờ raise.
        """
        if self.user is not None and self.user.id == user_id:
            app_logger.info(
                "Bỏ qua DM: bot %s chính là owner %s", self.user, user_id
            )
            return False
        try:
            user = await self.fetch_user(user_id)
            create_dm = getattr(user, "create_dm", None)
            if callable(create_dm):
                dm_channel = await create_dm()
            else:
                dm_channel = await self.create_dm(user)
            await dm_channel.send(content)
            self.error = None
            app_logger.info("Đã gửi DM tới user %s qua %s", user_id, self.user)
            return True
        except Exception as exc:
            self.error = str(exc)
            app_logger.warning("Gửi DM tới user %s qua %s thất bại: %s", user_id, self.user, exc)
            self.notify_state_change()
            return False

    async def apply_profile(self, field: str, value: Any) -> None:
        """Cập nhật một trường profile (avatar/bio/status) của riêng bot này.

        Không thực hiện read-back sau khi gửi để thân thiện với rate limit.
        Lỗi validation/Discord/mạng đều được đổi thành ``AccountProfileError``.
        """
        validated = _validate_profile_value(field, value)
        try:
            if field == "avatar":
                # discord.py-self 2.1.0: HTTPClient.edit_profile(payload) -> PATCH /users/@me
                await self.http.edit_profile({"avatar": validated})
            elif field == "bio":
                # discord.py-self 2.1.0: HTTPClient.edit_settings(**payload) -> PATCH /users/@me/settings
                await self.http.edit_settings(bio=validated)
            else:
                status_name, custom_status = validated
                # 2.1.0 change_presence: mặc định tham số là MISSING, None không
                # hợp lệ cho hầu hết; truyền tường minh status + activity + edit_settings.
                await self.change_presence(
                    status=_PROFILE_STATUS_ENUM[status_name],
                    activity=(
                        discord.CustomActivity(name=custom_status)
                        if custom_status
                        else None
                    ),
                    edit_settings=True,
                )
        except (discord.HTTPException, discord.RateLimited) as exc:
            app_logger.warning(
                "Cập nhật profile (%s) thất bại từ Discord: %s", field, exc
            )
            raise _discord_error_to_profile_error(exc) from exc
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
            app_logger.warning(
                "Cập nhật profile (%s) lỗi mạng: %s", field, exc
            )
            raise AccountProfileError(
                502, "Không thể kết nối tới Discord, thử lại sau"
            ) from exc
        except AccountProfileError:
            raise
        except Exception as exc:
            app_logger.warning(
                "Cập nhật profile (%s) thất bại: %s", field, exc
            )
            raise AccountProfileError(
                502, "Cập nhật profile thất bại, thử lại sau"
            ) from exc


class BotManager:
    """Quản lý tập trung các bot cho web dashboard."""

    def __init__(self, tokens_file: str = "tokens.txt") -> None:
        self.bots: list[Bot] = []
        self.tokens: list[str] = []
        self.channel_ids: list[int] = []  # Hỗ trợ nhiều channel
        self.tokens_file: str = tokens_file
        # Inject từ dashboard.py lúc boot + settings endpoint khi đổi
        # (engine không import config). Mặc định legacy như bản cũ;
        # dashboard sẽ ghi đè bằng giá trị từ env (None khi OWNER_ID="").
        self.owner_id: int | None = LEGACY_OWNER_ID
        self.auto_filter_tokens: bool = True
        # Health song song (aligned) với self.tokens: status từng token +
        # thời điểm kiểm tra gần nhất của token đó.
        self.token_health: list[dict[str, Any]] = []
        self.tokens_last_checked_at: float | None = None
        # Số token invalid đã loại ở lần lọc gần nhất; vẫn tính vào
        # tokens_health.invalid/total cho tới khi danh sách token đổi
        # qua load/save thông thường (xem get_tokens_health_summary).
        self._invalid_removed_last_filter: int = 0
        self._filtering: bool = False
        self._starting: bool = False  # chống START trùng lặp (kể cả lúc đang lọc preflight)
        self.state_listeners: list[StateListener] = []
        self.active_mode: str = "idle"  # "idle" / "normal" / "auto_room"
        self.start_timestamp: float = time.time()

    # ------------------------------------------------------------------
    # Listeners
    # ------------------------------------------------------------------
    def add_state_listener(self, callback: StateListener) -> None:
        """Đăng ký callback nhận state dict mỗi khi có bot thay đổi."""
        if callback not in self.state_listeners:
            self.state_listeners.append(callback)

    def remove_state_listener(self, callback: StateListener) -> None:
        """Gỡ callback đã đăng ký."""
        if callback in self.state_listeners:
            self.state_listeners.remove(callback)

    def _dispatch_state(self, state: BotState) -> None:
        """Chuyển state của bot tới toàn bộ listener."""
        for listener in list(self.state_listeners):
            _invoke_callback(listener, state)

    def _create_bot(
        self, token: str, channel_id: int, is_leader: bool = False
    ) -> Bot:
        """Tạo bot, gắn callback state và thêm vào danh sách quản lý."""
        bot = Bot(token, channel_id, owner_id_provider=lambda: self.owner_id)
        bot.is_leader = is_leader
        bot.on_state_change = self._dispatch_state
        self.bots.append(bot)
        return bot

    def _find_bot(self, bot_id: int | str) -> Bot | None:
        """Tìm bot theo ID duy nhất (user ID/hash token), token đầy đủ hoặc token đã che."""
        key = str(bot_id)
        for bot in self.bots:
            if key == bot.bot_id or key == bot.token_str or key == bot.token_masked:
                return bot
        return None

    async def apply_account_profile(
        self, account_key: str, field: str, value: Any
    ) -> dict[str, Any]:
        """Cập nhật một trường profile của đúng một tài khoản theo ``account_key``.

        Chỉ nhắm tới bot đã ``is_ready()``; không thao tác hàng loạt, không
        gọi read-back Discord sau khi cập nhật.
        """
        bot = next(
            (
                candidate
                for candidate in self.bots
                if getattr(candidate, "account_key", None) == account_key
            ),
            None,
        )
        if bot is None or not bot.is_ready():
            raise AccountProfileError(
                404,
                "Không tìm thấy tài khoản đang hoạt động (account_key không hợp lệ hoặc bot chưa sẵn sàng)",
            )
        await bot.apply_profile(field, value)
        return {"success": True, "field": field, "account_key": account_key}

    # ------------------------------------------------------------------
    # Token
    # ------------------------------------------------------------------
    def load_tokens(self, filepath: str | None = None) -> None:
        """Đọc token từ file; thiếu file thì log lỗi và để danh sách rỗng."""
        path = _resolve_tokens_path(filepath or self.tokens_file)
        if not path.exists():
            app_logger.error("Không tìm thấy file token: %s", path)
            self.tokens = []
            self.token_health = []
            self.tokens_last_checked_at = None
            self._invalid_removed_last_filter = 0
            return

        lines = path.read_text(encoding="utf-8").splitlines()
        raw_tokens = [line.strip() for line in lines if line.strip()]
        # Khử trùng giữ nguyên thứ tự: token trùng sẽ start đôi nếu không lọc.
        self.tokens = list(dict.fromkeys(raw_tokens))
        if len(self.tokens) != len(raw_tokens):
            app_logger.warning(
                "File token có %d dòng trùng; đã khử còn %d token duy nhất.",
                len(raw_tokens) - len(self.tokens),
                len(self.tokens),
            )
        self.token_health = [_unchecked_health_entry() for _ in self.tokens]
        self.tokens_last_checked_at = None
        self._invalid_removed_last_filter = 0
        app_logger.info("Đã nạp %d token từ %s", len(self.tokens), path)

    def _write_tokens_file(self, cleaned: list[str]) -> None:
        """Ghi danh sách token (đã clean) nguyên tử, giữ nguyên backup ``.bak``.

        Thứ tự: tạo ``.bak`` trước, rồi ghi file tạm cùng thư mục và
        ``os.replace`` đè lên file gốc — ghi dở dang không thể làm hỏng
        danh sách token hiện tại.
        """
        path = _resolve_tokens_path(self.tokens_file)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Sao lưu nội dung cũ trước khi ghi đè để tránh mất dữ liệu
        if path.exists():
            backup = path.with_name(path.name + ".bak")
            try:
                shutil.copy2(path, backup)
            except OSError as exc:
                app_logger.warning("Không tạo được backup %s: %s", backup, exc)

        content = "\n".join(cleaned)
        if content:
            content += "\n"
        temp_path = path.with_name(f"{path.name}.tmp")
        try:
            with temp_path.open("w", encoding="utf-8", newline="") as handle:
                handle.write(content)
            # File token là secret: khóa quyền 0o600 trước khi thay thế.
            with contextlib.suppress(OSError):
                os.chmod(temp_path, 0o600)
            os.replace(temp_path, path)
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        self.tokens = list(cleaned)
        app_logger.info("Đã lưu %d token vào %s", len(cleaned), path)

    def save_tokens(self, tokens: list[str]) -> None:
        """Ghi danh sách token vào file và cập nhật bộ nhớ (khử trùng, giữ thứ tự)."""
        cleaned = list(
            dict.fromkeys(token.strip() for token in tokens if token.strip())
        )

        # Giữ health của token đã kiểm tra nếu token còn trong danh sách mới.
        previous: dict[str, dict[str, Any]] = {}
        for old_token, entry in zip(self.tokens, self.token_health):
            previous.setdefault(old_token, dict(entry))

        self._write_tokens_file(cleaned)
        self.token_health = [
            dict(previous[token]) if token in previous else _unchecked_health_entry()
            for token in cleaned
        ]
        self._invalid_removed_last_filter = 0
        checked_times = [
            entry["last_checked_at"]
            for entry in self.token_health
            if entry.get("last_checked_at") is not None
        ]
        self.tokens_last_checked_at = max(checked_times) if checked_times else None

    def _append_dead_tokens(self, dead_tokens: list[str]) -> int:
        """Thêm token invalid vào ``dead_tokens.txt`` cạnh file token, khử trùng.

        Trả về số token thực sự được thêm (chưa có sẵn trong file).
        """
        if not dead_tokens:
            return 0

        path = _resolve_tokens_path(self.tokens_file).with_name("dead_tokens.txt")
        existing: set[str] = set()
        needs_newline = False
        if path.exists():
            content = path.read_text(encoding="utf-8")
            existing = {line.strip() for line in content.splitlines() if line.strip()}
            needs_newline = bool(content) and not content.endswith("\n")

        fresh: list[str] = []
        seen: set[str] = set(existing)
        for token in dead_tokens:
            if token not in seen:
                fresh.append(token)
                seen.add(token)
        if not fresh:
            return 0

        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            if needs_newline:
                handle.write("\n")
            for token in fresh:
                handle.write(f"{token}\n")
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        app_logger.info(
            "Đã thêm %d token hết hạn vào %s", len(fresh), path
        )
        return len(fresh)

    @property
    def is_filtering(self) -> bool:
        """True khi một đợt lọc token đang chạy."""
        return self._filtering

    def get_tokens_health_summary(self) -> dict[str, Any]:
        """Tổng hợp health cho ``/api/status`` (chỉ thêm field, không đổi field cũ).

        ``invalid`` gồm cả token invalid đã bị loại ở đợt lọc gần nhất
        (bảo toàn thông tin "đã tìm thấy bao nhiêu token chết"); vì vậy
        ``total = len(tokens) + invalid_removed_last_filter`` và tổng
        các nhóm luôn bằng ``total``. Đổi danh sách token qua
        load/save thông thường sẽ reset phần này.
        """
        entries = list(self.token_health[: len(self.tokens)])
        while len(entries) < len(self.tokens):
            entries.append(_unchecked_health_entry())

        counts = {"valid": 0, "invalid": 0, "locked": 0, "unknown": 0, "unchecked": 0}
        for entry in entries:
            status = entry.get("status", "unchecked")
            if status in counts:
                counts[status] += 1
            else:
                counts["unchecked"] += 1

        removed_invalid = self._invalid_removed_last_filter
        return {
            "total": len(self.tokens) + removed_invalid,
            "valid": counts["valid"],
            "invalid": counts["invalid"] + removed_invalid,
            "locked": counts["locked"],
            "unknown": counts["unknown"],
            "unchecked": counts["unchecked"],
            "last_checked_at": self.tokens_last_checked_at,
        }

    async def _check_token_status(
        self, session: aiohttp.ClientSession, token: str, semaphore: asyncio.Semaphore
    ) -> str:
        """Kiểm tra một token: 200=valid, 401=invalid, 403=locked, còn lại=unknown.

        Locked (bị khóa/xác minh) được giữ trong file nhưng loại khỏi
        lần launch này. Unknown (429/timeout/mạng/HTTP khác) luôn giữ
        và vẫn launch (fail-open), không bao giờ xóa token vì lý do
        không chắc chắn.
        """
        async with semaphore:
            try:
                async with session.get(
                    TOKEN_CHECK_URL,
                    headers={"Authorization": token},
                    timeout=aiohttp.ClientTimeout(
                        total=TOKEN_CHECK_TIMEOUT_SECONDS
                    ),
                ) as response:
                    if response.status == 200:
                        return "valid"
                    if response.status == 401:
                        return "invalid"
                    if response.status == 403:
                        app_logger.debug(
                            "Token %s... bị khóa (403); giữ trong file, loại khỏi launch",
                            token[:6],
                        )
                        return "locked"
                    app_logger.debug(
                        "Token %s... trả HTTP %d khi kiểm tra; giữ lại (unknown)",
                        token[:6],
                        response.status,
                    )
                    return "unknown"
            except Exception as exc:
                app_logger.debug(
                    "Không kiểm tra được token %s... (%s); giữ lại (unknown)",
                    token[:6],
                    exc,
                )
                return "unknown"

    async def filter_tokens(self) -> dict[str, Any]:
        """Kiểm tra toàn bộ token đang nạp và loại token invalid (HTTP 401).

        Token valid/locked/unknown được giữ nguyên thứ tự trong file;
        token invalid được append (khử trùng) vào ``dead_tokens.txt``
        và xóa khỏi file token qua ``_write_tokens_file`` (backup
        ``.bak`` trước, ghi nguyên tử). Locked ở lại trong file nhưng
        bị loại khỏi launch (xem ``_launchable_tokens``).
        Trả payload đúng contract cho ``POST /api/tokens/filter``
        (thêm field cộng ``locked``).
        """
        if self._filtering:
            raise RuntimeError("Đang lọc token, vui lòng chờ đợt lọc kết thúc")

        self._filtering = True
        try:
            snapshot = list(self.tokens)
            total = len(snapshot)
            app_logger.info("Bắt đầu lọc %d token...", total)
            semaphore = asyncio.Semaphore(TOKEN_CHECK_CONCURRENCY)
            done = 0

            async def _run(index: int, token: str) -> tuple[int, str]:
                nonlocal done
                status = await self._check_token_status(session, token, semaphore)
                done += 1
                app_logger.info(
                    "[%d/%d] Token %s... (%d): %s",
                    done,
                    total,
                    token[:6],
                    index,
                    status,
                )
                return index, status

            statuses: list[str] = []
            if total:
                async with aiohttp.ClientSession() as session:
                    pairs = await asyncio.gather(
                        *(_run(i, token) for i, token in enumerate(snapshot))
                    )
                statuses = [status for _, status in sorted(pairs)]

            checked_at = time.time()
            valid = statuses.count("valid")
            invalid = statuses.count("invalid")
            locked = statuses.count("locked")
            unknown = statuses.count("unknown")
            invalid_tokens = [
                token
                for token, status in zip(snapshot, statuses)
                if status == "invalid"
            ]
            remaining = [
                token
                for token, status in zip(snapshot, statuses)
                if status != "invalid"
            ]

            if invalid_tokens:
                self._append_dead_tokens(invalid_tokens)
                self._write_tokens_file(remaining)

            # Health của token còn lại aligned với danh sách active mới.
            self.token_health = [
                {"status": status, "last_checked_at": checked_at}
                for status in statuses
                if status != "invalid"
            ]
            self.tokens_last_checked_at = checked_at
            self._invalid_removed_last_filter = invalid

            details = [
                {"index": index, "masked": f"{token[:6]}...", "status": status}
                for index, (token, status) in enumerate(zip(snapshot, statuses))
            ]
            app_logger.info(
                "Lọc token xong: %d valid, %d invalid (đã xóa), %d locked "
                "(giữ file, loại khỏi launch), %d unknown, còn lại %d token",
                valid,
                invalid,
                locked,
                unknown,
                len(self.tokens),
            )
            return {
                "success": True,
                "valid": valid,
                "invalid": invalid,
                "locked": locked,
                "unknown": unknown,
                "removed": invalid,
                "details": details,
            }
        finally:
            self._filtering = False

    async def _maybe_auto_filter(self) -> None:
        """Lọc token trước khi start nếu AUTO_FILTER_TOKENS đang bật."""
        if not self.auto_filter_tokens:
            return
        if not self.tokens:
            return
        app_logger.info(
            "AUTO_FILTER_TOKENS bật: lọc token hết hạn trước khi khởi động..."
        )
        try:
            await self.filter_tokens()
        except Exception as exc:
            app_logger.warning(
                "Tự động lọc token thất bại (%s); khởi động với danh sách hiện tại",
                exc,
            )

    def _launchable_tokens(self) -> list[str]:
        """Token được phép launch lần này: mọi token trừ locked (403).

        Dựa trên health aligned với ``self.tokens``; token chưa kiểm
        tra (unchecked) và unknown (fail-open) đều được launch.
        """
        launchable: list[str] = []
        locked_count = 0
        for index, token in enumerate(self.tokens):
            status = "unchecked"
            if index < len(self.token_health):
                status = str(self.token_health[index].get("status", "unchecked"))
            if status == "locked":
                locked_count += 1
                continue
            launchable.append(token)
        if locked_count:
            app_logger.info(
                "Loại %d token locked (403) khỏi lần launch này (vẫn giữ trong file)",
                locked_count,
            )
        return launchable

    async def _launch_tokens_round_robin(
        self,
        tokens: list[str],
        channel_ids: list[int],
        delay: float = 5.0,
        first_index: int = 0,
    ) -> int:
        """Tạo bot cho ``tokens`` chia round-robin vào ``channel_ids``; trả số bot đã tạo."""
        launched = 0
        for offset, token in enumerate(tokens):
            if len(token) < 5:
                continue
            index = first_index + offset
            assigned_channel = channel_ids[offset % len(channel_ids)]
            bot = self._create_bot(token, assigned_channel)
            launched += 1
            app_logger.info("Bot %d → Channel %s", index + 1, assigned_channel)
            asyncio.create_task(self.safe_start_bot(bot, token))
            if offset < len(tokens) - 1 and delay > 0:
                app_logger.info(
                    "Chờ %.1fs trước lần login tiếp theo... (%d/%d)",
                    delay,
                    index + 1,
                    first_index + len(tokens),
                )
                await asyncio.sleep(delay)
        return launched

    # ------------------------------------------------------------------
    # Khởi động
    # ------------------------------------------------------------------
    async def safe_start_bot(self, bot: Bot, token: str) -> None:
        """Wrapper chạy bot an toàn, bắt lỗi login và cập nhật state.

        ``bot.start()`` cũ tương đương ``login() + connect()``. Ở đây:
        ``login()`` (HTTP) timeout ``LOGIN_TIMEOUT_SECONDS``; sau đó
        chờ bot ready tối đa ``READY_TIMEOUT_SECONDS`` (120s) — quá hạn
        thì đánh dấu error và đóng bot này, fleet vẫn tiếp tục. Khi đã
        ready, vòng ``connect()`` chạy dài hạn như trước.
        """
        connect_task: asyncio.Task[Any] | None = None
        ready_task: asyncio.Task[Any] | None = None
        try:
            await asyncio.wait_for(bot.login(token), timeout=LOGIN_TIMEOUT_SECONDS)
            connect_task = asyncio.create_task(bot.connect(reconnect=True))
            ready_task = asyncio.create_task(bot.wait_until_ready())
            done, _pending = await asyncio.wait(
                {connect_task, ready_task},
                timeout=READY_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_task in done:
                ready_task.result()
                await connect_task
            elif connect_task in done:
                # Mất kết nối/rớt trước khi ready: hủy task chờ ready rồi
                # nổi lỗi của connect_task ra các handler bên dưới.
                ready_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await ready_task
                connect_task.result()
            else:
                bot.error = (
                    f"Bot chưa ready sau {READY_TIMEOUT_SECONDS:.0f}s, bỏ qua token này"
                )
                app_logger.error(
                    "Ready timeout token %s... sau %.0fs; bỏ qua bot này, fleet tiếp tục.",
                    token[:6],
                    READY_TIMEOUT_SECONDS,
                )
                connect_task.cancel()
                ready_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.gather(
                        connect_task, ready_task, return_exceptions=True
                    )
                with contextlib.suppress(Exception):
                    await bot.close()
        except discord.LoginFailure:
            bot.error = "Token không hợp lệ hoặc đã hết hạn"
            app_logger.error(
                "Đăng nhập thất bại: token %s... không hợp lệ.", token[:6]
            )
        except asyncio.TimeoutError:
            bot.error = f"Login quá {LOGIN_TIMEOUT_SECONDS:.0f}s, bỏ qua token này"
            app_logger.error(
                "Login timeout token %s... sau %.0fs; bỏ qua bot này.",
                token[:6],
                LOGIN_TIMEOUT_SECONDS,
            )
            with contextlib.suppress(Exception):
                await bot.close()
        except asyncio.CancelledError:
            for task in (connect_task, ready_task):
                if task is not None and not task.done():
                    task.cancel()
            raise
        except Exception as exc:
            bot.error = str(exc)
            app_logger.exception("Lỗi khi chạy bot %s...: %s", token[:6], exc)
        finally:
            bot.notify_state_change()

    async def start_normal(
        self, channel_ids: list[int] | None = None, delay: float = 5.0
    ) -> None:
        """Chế độ thường: chia đều bot vào các voice channel (round-robin).

        Bỏ qua nếu đã có bot active hoặc một START khác đang chạy
        (chống trùng bot khi gọi START hai lần).
        """
        if self.bots or self._starting:
            app_logger.warning(
                "Bỏ qua START: bot đã active hoặc đang khởi động (stop trước khi start lại)."
            )
            return
        self._starting = True
        try:
            await self._start_normal_impl(channel_ids, delay)
        finally:
            self._starting = False

    async def _start_normal_impl(
        self, channel_ids: list[int] | None = None, delay: float = 5.0
    ) -> None:
        """Thân của ``start_normal`` (đã qua guard chống trùng lặp)."""
        if channel_ids:
            self.channel_ids = list(channel_ids)

        if not self.channel_ids:
            app_logger.error("Chưa cấu hình voice channel nào để khởi động.")
            return
        if not self.tokens:
            app_logger.error("Chưa có token nào; hãy gọi load_tokens() trước.")
            return

        await self._maybe_auto_filter()
        launch_tokens = self._launchable_tokens()
        if not launch_tokens:
            app_logger.error(
                "Không còn token nào để launch sau khi lọc/loại locked; không khởi động."
            )
            return

        self.active_mode = "normal"
        self.start_timestamp = time.time()
        await self._launch_tokens_round_robin(
            launch_tokens, list(self.channel_ids), delay
        )

    async def start_auto_room(
        self, lobby_id: int, leader_count: int = 5, delay: float = 5.0
    ) -> None:
        """Auto-Room: leader join lobby, đợi bị move, rồi phân phối phần còn lại.

        Bỏ qua nếu đã có bot active hoặc một START khác đang chạy.
        """
        if self.bots or self._starting:
            app_logger.warning(
                "Bỏ qua START: bot đã active hoặc đang khởi động (stop trước khi start lại)."
            )
            return
        self._starting = True
        try:
            await self._start_auto_room_impl(lobby_id, leader_count, delay)
        finally:
            self._starting = False

    async def _start_auto_room_impl(
        self, lobby_id: int, leader_count: int = 5, delay: float = 5.0
    ) -> None:
        """Thân của ``start_auto_room`` (đã qua guard chống trùng lặp)."""
        # Lọc token TRƯỚC khi chọn leader; leader/remaining cắt từ
        # danh sách đã lọc và đã loại locked.
        await self._maybe_auto_filter()
        launch_tokens = self._launchable_tokens()
        total = len(launch_tokens)
        if total < leader_count:
            app_logger.error(
                "Cần ít nhất %d token; hiện có %d.", leader_count, total
            )
            return

        self.active_mode = "auto_room"
        self.start_timestamp = time.time()

        # --- Bước 1: Gửi leader vào lobby ---
        app_logger.info("BƯỚC 1: Gửi %d leader vào lobby %s...", leader_count, lobby_id)
        leaders: list[Bot] = []
        for i, token in enumerate(launch_tokens[:leader_count]):
            if len(token) < 5:
                continue
            bot = self._create_bot(token, lobby_id, is_leader=True)
            leaders.append(bot)
            app_logger.info("Leader %d/%d → Lobby %s", i + 1, leader_count, lobby_id)
            asyncio.create_task(self.safe_start_bot(bot, token))
            if i < leader_count - 1 and delay > 0:
                app_logger.info(
                    "Chờ %.1fs... (%d/%d)", delay, i + 1, leader_count
                )
                await asyncio.sleep(delay)

        # --- Bước 2: Đợi leader được server bot move sang room mới ---
        app_logger.info("BƯỚC 2: Đang đợi server bot tạo room và move leader...")
        app_logger.info("(Timeout: %.0fs)", AUTO_ROOM_LEADER_TIMEOUT_SECONDS)

        timeout_seconds = int(AUTO_ROOM_LEADER_TIMEOUT_SECONDS)
        new_channel_id: int | None = None

        for tick in range(timeout_seconds * 2):
            await asyncio.sleep(0.5)
            for leader in leaders:
                if leader.moved_to_channel:
                    new_channel_id = leader.moved_to_channel
                    break
            if new_channel_id:
                break
            if tick > 0 and tick % 20 == 0:
                app_logger.info("... đã đợi %ds", tick // 2)

        if new_channel_id is None:
            app_logger.error(
                "TIMEOUT! Không phát hiện room mới sau %.0fs (leader có thể đã chết hết).",
                AUTO_ROOM_LEADER_TIMEOUT_SECONDS,
            )
            app_logger.warning(
                "Hãy đảm bảo server bot có auto-room khi join lobby; "
                "fallback: vẫn khởi động các token còn lại vào lobby."
            )
            # Fallback: phân phối token còn lại (sau leader) round-robin
            # vào các channel đã cấu hình, gồm lobby ở vị trí đầu.
            remaining_tokens = launch_tokens[leader_count:]
            if not remaining_tokens:
                app_logger.warning("Không còn token nào để phân phối (fallback).")
                return
            fallback_targets = list(
                dict.fromkeys([lobby_id, *self.channel_ids])
            )
            app_logger.info(
                "Fallback: phân phối %d token còn lại vào %s...",
                len(remaining_tokens),
                fallback_targets,
            )
            await self._launch_tokens_round_robin(
                remaining_tokens,
                fallback_targets,
                delay,
                first_index=leader_count,
            )
            app_logger.info(
                "HOÀN TẤT (fallback)! Đã khởi động phần token còn lại của %d token.",
                total,
            )
            return

        app_logger.info("Phát hiện room mới: %s", new_channel_id)

        # Đợi thêm 5s để tất cả leader đã được move
        app_logger.info("Đợi thêm 5s để ổn định...")
        await asyncio.sleep(5)

        new_rooms: list[int] = list(
            {
                leader.moved_to_channel
                for leader in leaders
                if leader.moved_to_channel
            }
        )
        app_logger.info("Tổng room mới phát hiện: %d → %s", len(new_rooms), new_rooms)

        # --- Bước 3: Phân phối token còn lại vào các room mới ---
        remaining_tokens = launch_tokens[leader_count:]
        if not remaining_tokens:
            app_logger.warning("Không còn token nào để phân phối.")
            return

        app_logger.info(
            "BƯỚC 3: Phân phối %d token còn lại vào %d room...",
            len(remaining_tokens),
            len(new_rooms),
        )
        await self._launch_tokens_round_robin(
            remaining_tokens,
            new_rooms,
            delay,
            first_index=leader_count,
        )

        app_logger.info("HOÀN TẤT! Đã phân phối tất cả %d token.", total)

    async def stop_all(self) -> None:
        """Đóng toàn bộ bot và đưa hệ thống về trạng thái idle."""
        app_logger.info("Đang dừng %d bot...", len(self.bots))
        if self.bots:
            await asyncio.gather(
                *(bot.close() for bot in self.bots), return_exceptions=True
            )
        self.bots.clear()
        self.active_mode = "idle"
        app_logger.info("Đã dừng toàn bộ bot.")

    # ------------------------------------------------------------------
    # Điều khiển
    # ------------------------------------------------------------------
    async def toggle_all(
        self,
        mute_toggle: bool = False,
        cam_toggle: bool = False,
        deaf_toggle: bool = False,
    ) -> int:
        """Toggle state cho toàn bộ bot đã ready; trả số bot thành công."""
        ready_bots = [bot for bot in self.bots if bot.is_ready()]
        app_logger.info("Tìm thấy %d bot ready; bắt đầu toggle...", len(ready_bots))

        if not ready_bots:
            app_logger.warning("Không có bot nào ở trạng thái ready.")
            return 0

        results = await asyncio.gather(
            *(
                bot.toggle_state(
                    mute=mute_toggle, deaf=deaf_toggle, video=cam_toggle
                )
                for bot in ready_bots
            )
        )
        count = sum(1 for result in results if result)
        app_logger.info("Đã toggle thành công %d/%d bot.", count, len(ready_bots))
        return count

    async def toggle_single(
        self,
        bot_id: int | str,
        mute: bool | None = None,
        deaf: bool | None = None,
        video: bool | None = None,
    ) -> bool:
        """Toggle state cho một bot theo ID/token; trả về kết quả."""
        bot = self._find_bot(bot_id)
        if bot is None:
            app_logger.warning("Không tìm thấy bot: %s", bot_id)
            return False
        return await bot.toggle_state(mute=mute, deaf=deaf, video=video)

    async def stream_single(self, bot_id: int | str, enable: bool) -> bool:
        """Bật/tắt stream cho một bot theo ID; trả về kết quả."""
        bot = self._find_bot(bot_id)
        if bot is None:
            app_logger.warning("Không tìm thấy bot: %s", bot_id)
            return False
        if not bot.is_ready():
            app_logger.warning("Bot chưa ready: %s", bot_id)
            return False
        return await (bot.start_stream() if enable else bot.stop_stream())

    async def stream_all(self, enable: bool) -> int:
        """Bật/tắt stream cho toàn bộ bot ready đang ở trong voice."""
        targets = [bot for bot in self.bots if bot.is_ready() and bot.is_in_voice]
        count = 0
        for bot in targets:
            if await (bot.start_stream() if enable else bot.stop_stream()):
                count += 1

        app_logger.info(
            "%s stream: %d/%d bot", "Bật" if enable else "Tắt", count, len(targets)
        )
        return count

    async def detect_first_emoji(
        self, channel_id: int, message_id: int
    ) -> tuple[str | None, str | None]:
        """Tìm emoji đầu tiên trong tin nhắn qua các bot ready (theo thứ tự).

        Thử từng bot ready: ``fetch_channel`` rồi ``fetch_message``
        (fallback ``get_channel`` nếu channel đã cache / fetch hỏng).
        Nếu ``fetch_message`` hỏng (user token bị Discord từ chối endpoint
        single-message bằng 403), fallback sang history-around qua
        ``_fetch_message_via_bot``. Bot đầu tiên fetch được tin nhắn sẽ thắng.

        Trả ``(emoji, None)`` khi tìm thấy emoji, ``(None, "no_emoji")``
        khi fetch được tin nhắn nhưng không có emoji, và
        ``(None, "fetch_failed")`` khi không bot nào fetch được tin nhắn.
        """
        for bot in self.bots:
            is_ready = getattr(bot, "is_ready", None)
            if callable(is_ready):
                try:
                    if not is_ready():
                        continue
                except Exception:
                    continue

            message = await self._fetch_message_via_bot(bot, channel_id, message_id)
            if message is None:
                continue

            # Fallback history-around trả dict thô ({'id': ..., 'content': ...});
            # fetch_message trả Message object. Hỗ trợ cả hai.
            if isinstance(message, dict):
                raw_content = message.get("content", "") or ""
            else:
                raw_content = getattr(message, "content", "") or ""
            content = raw_content if isinstance(raw_content, str) else ""

            # Ưu tiên emoji từ các reaction có sẵn trên message (theo thứ tự
            # Discord trả về), rồi mới fallback sang emoji trong nội dung text.
            candidates = _extract_reaction_emojis(message)
            text_emoji = extract_first_emoji(content)
            if text_emoji is not None:
                candidates.append(text_emoji)
            if not candidates:
                return None, "no_emoji"
            return candidates[0], None

        return None, "fetch_failed"

    @staticmethod
    async def _fetch_message_via_bot(
        bot: Any, channel_id: int, message_id: int
    ) -> Any | None:
        """Fetch tin nhắn qua một bot; trả message hoặc None nếu bot không thấy được.

        Thử ``fetch_message`` trước (hợp lệ với bot token). Với user token,
        endpoint single-message trả 403 nên fallback sang history-around:
        raw ``bot.http.get_message_history``/``logs_from`` (dict thô), rồi
        ``channel.history`` nếu raw HTTP không có sẵn.
        """

        async def _maybe_await(value: Any) -> Any:
            return await value if inspect.isawaitable(value) else value

        def _is_target(candidate_message: Any) -> bool:
            if isinstance(candidate_message, dict):
                raw_id = candidate_message.get("id")
            else:
                raw_id = getattr(candidate_message, "id", None)
            if raw_id is None:
                return False
            try:
                return int(raw_id) == int(message_id)
            except (TypeError, ValueError):
                return str(raw_id) == str(message_id)

        def _find_target(messages: Any) -> Any | None:
            if messages is None:
                return None
            if isinstance(messages, dict):
                return messages if _is_target(messages) else None
            try:
                iterator = iter(messages)
            except TypeError:
                return None
            for candidate_message in iterator:
                if _is_target(candidate_message):
                    return candidate_message
            return None

        candidates: list[Any] = []

        # Ưu tiên fetch_channel; hỏng thì fallback get_channel (cache).
        try:
            fetched = await _maybe_await(bot.fetch_channel(channel_id))
            if fetched is not None:
                candidates.append(fetched)
        except Exception as exc:
            app_logger.warning(
                "Bot %s fetch_channel %s thất bại: %s",
                getattr(bot, "user", bot),
                channel_id,
                exc,
            )

        try:
            cached = bot.get_channel(channel_id)
            if cached is not None and not any(c is cached for c in candidates):
                candidates.append(cached)
        except Exception:
            pass

        for channel in candidates:
            fetch_message = getattr(channel, "fetch_message", None)
            if not callable(fetch_message):
                continue
            try:
                return await _maybe_await(fetch_message(message_id))
            except Exception as exc:
                app_logger.warning(
                    "Bot %s fetch_message %s trong channel %s thất bại: %s",
                    getattr(bot, "user", bot),
                    message_id,
                    channel_id,
                    exc,
                )

        # Fallback history-around (một lần cho mỗi bot, không phụ thuộc
        # candidate): endpoint history dùng được với cả user token.
        # discord.py-self cài sẵn không có get_message_history; raw HTTP
        # tương đương của nó là logs_from(channel_id, limit, around=...)
        # -> GET /channels/{id}/messages?around=...&limit=... (dict thô).
        # Ưu tiên get_message_history nếu có, không thì logs_from.
        http = getattr(bot, "http", None)
        raw_history_succeeded = False
        if http is not None:
            get_message_history = getattr(http, "get_message_history", None)
            logs_from = (
                None
                if callable(get_message_history)
                else getattr(http, "logs_from", None)
            )
            raw_call: Any = None
            if callable(get_message_history):
                raw_call = lambda: get_message_history(  # noqa: E731
                    channel_id, around=message_id, limit=10
                )
            elif callable(logs_from):
                raw_call = lambda: logs_from(  # noqa: E731
                    channel_id, limit=10, around=message_id
                )
            if raw_call is not None:
                try:
                    messages = await _maybe_await(raw_call())
                    found: Any = None
                    if hasattr(messages, "__aiter__"):
                        raw_history_succeeded = True
                        async for candidate_message in messages:
                            if _is_target(candidate_message):
                                found = candidate_message
                                break
                    else:
                        found = _find_target(messages)
                        if isinstance(messages, (dict, list, tuple)):
                            raw_history_succeeded = True
                    if found is not None:
                        return found
                except Exception as exc:
                    app_logger.warning(
                        "Bot %s history-around tin nhắn %s trong channel %s thất bại: %s",
                        getattr(bot, "user", bot),
                        message_id,
                        channel_id,
                        exc,
                    )

        if raw_history_succeeded:
            # History chạy được nhưng cửa sổ quanh message_id không chứa
            # tin nhắn (vd tin quá cũ): coi như bot này không fetch được.
            app_logger.debug(
                "Bot %s history-around không chứa tin nhắn %s trong channel %s.",
                getattr(bot, "user", bot),
                message_id,
                channel_id,
            )
            return None

        # Raw HTTP không có sẵn/hỏng: thử channel.history(around=...).
        for channel in candidates:
            history = getattr(channel, "history", None)
            if not callable(history):
                continue
            try:
                history_result = history(around=message_id, limit=10)
                if inspect.isawaitable(history_result):
                    history_result = await history_result
                found = None
                if hasattr(history_result, "__aiter__"):
                    async for candidate_message in history_result:
                        if _is_target(candidate_message):
                            found = candidate_message
                            break
                else:
                    found = _find_target(history_result)
                if found is not None:
                    return found
            except Exception as exc:
                app_logger.warning(
                    "Bot %s history tin nhắn %s trong channel %s thất bại: %s",
                    getattr(bot, "user", bot),
                    message_id,
                    channel_id,
                    exc,
                )
        return None

    async def spam_reaction(self, channel_id: int, message_id: int, emoji: str) -> int:
        """Cho toàn bộ bot ready thả reaction; trả số lần thành công."""
        ready_bots = [bot for bot in self.bots if bot.is_ready()]
        app_logger.info(
            "Tìm thấy %d bot ready; bắt đầu thả %s...", len(ready_bots), emoji
        )

        count = 0
        for bot in ready_bots:
            try:
                # Dùng HTTP request trực tiếp để nhanh hơn
                await bot.http.add_reaction(channel_id, message_id, emoji)
                count += 1
                await asyncio.sleep(0.1)
            except Exception as exc:
                app_logger.error("Bot %s thả reaction thất bại: %s", bot.user, exc)

        app_logger.info("Đã thả reaction %d/%d lần.", count, len(ready_bots))
        return count

    async def rename_all(self, new_name: str) -> int:
        """Đổi nickname cho toàn bộ bot ready; trả số bot thành công."""
        ready_bots = [bot for bot in self.bots if bot.is_ready()]
        label = "mặc định" if new_name.lower() == "reset" else new_name
        app_logger.info("Đang đổi tên %d bot → '%s'...", len(ready_bots), label)

        count = 0
        for bot in ready_bots:
            if await bot.rename(new_name):
                count += 1
            # Delay an toàn
            await asyncio.sleep(1.0)

        app_logger.info("Đổi tên thành công %d/%d bot.", count, len(ready_bots))
        return count

    async def rename_single(self, bot_id: int | str, name: str) -> bool:
        """Đổi nickname cho một bot theo ID/token; trả về kết quả."""
        bot = self._find_bot(bot_id)
        if bot is None:
            app_logger.warning("Không tìm thấy bot: %s", bot_id)
            return False
        return await bot.rename(name)

    async def move_bots(
        self, channel_id: int, bot_ids: list[int | str] | None = None
    ) -> int:
        """Di chuyển bot ready tới channel; trả số bot di chuyển thành công."""
        if bot_ids is None:
            targets = list(self.bots)
        else:
            targets = [
                bot
                for bot in (self._find_bot(bot_id) for bot_id in bot_ids)
                if bot is not None
            ]

        moved = 0
        for bot in targets:
            if not bot.is_ready():
                app_logger.warning("Bỏ qua %s: bot chưa ready.", bot.token_masked)
                continue
            if await bot.join_vc(channel_id):
                moved += 1

        app_logger.info(
            "Đã di chuyển %d/%d bot tới channel %s", moved, len(targets), channel_id
        )
        return moved

    async def broadcast_message(self, channel_id: int, content: str) -> int:
        """Gửi tin nhắn bằng toàn bộ bot ready; trả số lần gửi thành công."""
        sent = 0
        for bot in self.bots:
            if not bot.is_ready():
                continue
            try:
                channel = bot.get_channel(channel_id)
                if channel is None:
                    channel = await bot.fetch_channel(channel_id)
                await channel.send(content)
                sent += 1
                # Delay nhỏ để tránh rate limit
                await asyncio.sleep(0.1)
            except Exception as exc:
                app_logger.error(
                    "Gửi tin nhắn thất bại qua %s: %s", bot.token_masked, exc
                )

        app_logger.info(
            "Đã gửi tin nhắn bằng %d bot tới channel %s", sent, channel_id
        )
        return sent

    def get_available_voice_channels(self, bot_id: int | str) -> list[dict[str, Any]]:
        """Liệt kê voice/stage channel trong các guild mà bot đang tham gia."""
        bot = self._find_bot(bot_id)
        if bot is None:
            app_logger.warning("Không tìm thấy bot: %s", bot_id)
            return []

        channels: list[dict[str, Any]] = []
        for guild in bot.guilds:
            try:
                for channel in list(guild.voice_channels) + list(
                    guild.stage_channels
                ):
                    channels.append(
                        {
                            "id": str(channel.id),
                            "name": channel.name,
                            "guild_name": guild.name,
                            "user_limit": channel.user_limit,
                            "member_count": len(channel.members),
                        }
                    )
            except Exception as exc:
                app_logger.warning(
                    "Không lấy được danh sách kênh của guild %s: %s", guild.id, exc
                )
        return channels

    async def chat_single(self, bot_id: int | str, channel_id: int, message: str) -> bool:
        """Gửi tin nhắn bằng một bot tới text channel chỉ định."""
        bot = self._find_bot(bot_id)
        if bot is None:
            app_logger.warning("Không tìm thấy bot: %s", bot_id)
            return False
        return await bot.send_message(channel_id, message)

    async def chat_all(
        self, channel_id: int, message: str, delay: float = 1.0
    ) -> int:
        """Gửi tin nhắn bằng toàn bộ bot ready, nghỉ ``delay`` giây giữa mỗi bot."""
        ready_bots = [bot for bot in self.bots if bot.is_ready()]
        sent = 0
        for bot in ready_bots:
            if await bot.send_message(channel_id, message):
                sent += 1
            if delay > 0:
                await asyncio.sleep(delay)

        app_logger.info(
            "Chat all: %d/%d bot gửi thành công tới kênh %s",
            sent,
            len(ready_bots),
            channel_id,
        )
        return sent

    # ------------------------------------------------------------------
    # Tổng quan
    # ------------------------------------------------------------------
    def get_summary(self) -> dict[str, Any]:
        """Trả tổng quan hệ thống cho API dashboard."""
        ready_bots = sum(1 for bot in self.bots if bot.is_ready())
        bots_in_voice = sum(1 for bot in self.bots if bot.is_in_voice)
        leaders = sum(1 for bot in self.bots if bot.is_leader)

        return {
            "active_mode": self.active_mode,
            "start_timestamp": self.start_timestamp,
            "uptime_seconds": round(time.time() - self.start_timestamp, 1),
            "tokens_file": self.tokens_file,
            "total_tokens": len(self.tokens),
            "total_bots": len(self.bots),
            "ready_bots": ready_bots,
            "bots_in_voice": bots_in_voice,
            "leaders": leaders,
            "channel_ids": list(self.channel_ids),
            "tokens_health": self.get_tokens_health_summary(),
            "bots": [bot.to_dict() for bot in self.bots],
        }


bot_manager = BotManager()

__all__ = ["Bot", "BotManager", "BotState", "StateListener", "bot_manager"]
