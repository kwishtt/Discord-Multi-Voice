"""Thông báo link tunnel mới qua Discord webhook và DM owner.

Module này được ``dashboard.py`` nối vào hệ thống: dashboard đăng ký
``notify_new_url`` làm callback cho tunnel manager và gắn BotManager
qua ``attach_bot_manager`` để module gửi DM bằng bot đầu tiên ready.
Mọi đường gửi đều nuốt lỗi (log ra ``app_logger``) để không bao giờ
làm crash quá trình khởi động.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import aiohttp

from config import config
from core.logger import app_logger

WEBHOOK_TIMEOUT_SECONDS = 10.0
WEBHOOK_MAX_ATTEMPTS = 2
WEBHOOK_RETRY_DELAY_SECONDS = 1.0

_notified_urls: set[str] = set()
_dm_sent_urls: set[str] = set()
_pending_dm_urls: list[str] = []
_bot_manager_ref: Any | None = None
_flushing_dm: bool = False


def _configured_owner_id() -> int | None:
    """Đọc OWNER_ID từ cấu hình sống; rỗng/sai định dạng = không DM."""
    raw = (getattr(config, "owner_id", "") or "").strip()
    if not raw.isdigit():
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def attach_bot_manager(manager: Any) -> None:
    """Gắn BotManager và đăng ký listener vĩnh viễn xả hàng đợi DM khi bot ready.

    Listener được đăng ký một lần duy nhất lúc boot và không bao giờ gỡ,
    nên URL bị giữ lại vì chưa có bot gửi được sẽ tự thử lại ở mỗi lần có
    bot ready tiếp theo.
    """
    global _bot_manager_ref
    _bot_manager_ref = manager
    if manager is not None and hasattr(manager, "add_state_listener"):
        manager.add_state_listener(_on_bot_state)
        app_logger.info("Đã nối BotManager cho thông báo DM owner.")


async def _on_bot_state(state: dict[str, Any]) -> None:
    """State listener: bot ready lần đầu thì gửi DM link đang chờ."""
    if state.get("ready") and _pending_dm_urls:
        await _flush_pending_dms()


async def notify_new_url(url: str) -> None:
    """Gửi thông báo cho một public URL tunnel mới (một lần/URL/process)."""
    if not url:
        return
    if url in _notified_urls:
        app_logger.debug("Bỏ qua thông báo trùng cho URL %s", url)
        return
    _notified_urls.add(url)

    try:
        await _send_webhook_notification(url)

        if not getattr(config, "notify_dm", True):
            app_logger.info("NOTIFY_DM đang tắt; không gửi DM link tunnel mới.")
            return
        if _configured_owner_id() is None:
            app_logger.info("Chưa cấu hình OWNER_ID; không gửi DM link tunnel mới.")
            return

        if url not in _pending_dm_urls and url not in _dm_sent_urls:
            _pending_dm_urls.append(url)
        await _flush_pending_dms()
    except Exception as exc:  # không bao giờ làm crash startup
        app_logger.error("Thông báo link tunnel mới thất bại: %s", exc)


async def _flush_pending_dms() -> None:
    """Gửi các DM đang chờ bằng bot ready đầu tiên; giữ lại URL nếu chưa gửi được."""
    global _flushing_dm
    if _flushing_dm:
        return
    # Set guard TRƯỚC mọi await để state-change đồng thời không xả trùng.
    _flushing_dm = True
    try:
        while _pending_dm_urls:
            url = _pending_dm_urls[0]
            handled = await _send_dm_to_owner(url)
            if not handled:
                break
            _pending_dm_urls.pop(0)
    finally:
        _flushing_dm = False


async def _send_dm_to_owner(url: str) -> bool:
    """Thử DM owner bằng bot ready đầu tiên.

    Trả True khi đã xử lý xong (gửi thành công hoặc cố tình bỏ qua vì
    tắt notify/chưa cấu hình owner), False khi cần giữ URL trong hàng
    đợi để thử lại khi có bot ready (hoặc lần state change kế tiếp).
    """
    if url in _dm_sent_urls:
        return True
    if not getattr(config, "notify_dm", True):
        app_logger.info("NOTIFY_DM đang tắt; bỏ qua DM link tunnel.")
        return True

    manager = _bot_manager_ref
    if manager is None:
        app_logger.warning("Chưa gắn BotManager; giữ DM link tunnel trong hàng đợi.")
        return False

    # Nguồn sự thật là BotManager.owner_id (dashboard/settings inject);
    # fallback đọc config khi manager không có attribute này.
    if hasattr(manager, "owner_id"):
        owner_id = manager.owner_id
    else:
        owner_id = _configured_owner_id()
    if owner_id is None:
        app_logger.info("OWNER_ID đang tắt/chưa hợp lệ; bỏ qua DM link tunnel.")
        return True

    ready_bots = [b for b in getattr(manager, "bots", []) if b.is_ready()]
    if not ready_bots:
        app_logger.info("Chưa có bot ready; giữ link tunnel %s trong hàng đợi DM.", url)
        return False

    message = f"Link dashboard mới: {url}"
    for bot in ready_bots:
        bot_user_id = getattr(getattr(bot, "user", None), "id", None)
        if bot_user_id is not None and bot_user_id == owner_id:
            app_logger.info("Bỏ qua bot %s vì chính là owner; thử bot ready tiếp theo.", bot_user_id)
            continue
        try:
            send_dm = getattr(bot, "send_dm", None)
            if callable(send_dm):
                sent = await send_dm(owner_id, message)
            else:
                owner = await bot.fetch_user(owner_id)
                dm_channel = await owner.create_dm()
                await dm_channel.send(message)
                sent = True
        except Exception as exc:
            app_logger.warning("Gửi DM link tunnel cho owner thất bại: %s", exc)
            sent = False
        if sent:
            _dm_sent_urls.add(url)
            app_logger.info("Đã gửi DM link tunnel mới cho owner %s", owner_id)
            return True

    # Mọi bot ready đều skip/thất bại: giữ URL trong hàng đợi, listener
    # vĩnh viễn sẽ thử lại khi có bot ready khác ở state-change kế tiếp.
    app_logger.warning("Chưa bot ready nào gửi được DM link tunnel; giữ trong hàng đợi.")
    return False


async def _send_webhook_notification(url: str) -> bool:
    """POST link mới lên Discord webhook (embed, timeout 10s, thử lại 1 lần)."""
    webhook_url = (getattr(config, "webhook_url", "") or "").strip()
    if not webhook_url:
        app_logger.info("Chưa cấu hình WEBHOOK_URL; bỏ qua thông báo webhook.")
        return False

    payload: dict[str, Any] = {
        "content": url,
        "embeds": [
            {
                "title": "Discord Voice — link dashboard mới",
                "description": url,
                "color": 0x5865F2,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }

    for attempt in range(1, WEBHOOK_MAX_ATTEMPTS + 1):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    webhook_url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=WEBHOOK_TIMEOUT_SECONDS),
                ) as response:
                    if 200 <= response.status < 300:
                        app_logger.info(
                            "Đã gửi link tunnel mới lên Discord webhook (HTTP %d)",
                            response.status,
                        )
                        return True
                    body = ""
                    try:
                        body = (await response.text())[:200]
                    except Exception:
                        body = ""
                    app_logger.warning(
                        "Webhook trả HTTP %d (lần %d/%d): %s",
                        response.status,
                        attempt,
                        WEBHOOK_MAX_ATTEMPTS,
                        body,
                    )
        except Exception as exc:
            app_logger.warning(
                "Gửi webhook thất bại (lần %d/%d): %s",
                attempt,
                WEBHOOK_MAX_ATTEMPTS,
                exc,
            )

        if attempt < WEBHOOK_MAX_ATTEMPTS:
            await asyncio.sleep(WEBHOOK_RETRY_DELAY_SECONDS)

    app_logger.error("Không gửi được thông báo webhook sau %d lần thử.", WEBHOOK_MAX_ATTEMPTS)
    return False


__all__ = ["attach_bot_manager", "notify_new_url"]
