"""Entrypoint khởi động dashboard (thay thế self-bot.py)."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from contextlib import asynccontextmanager
from typing import AsyncIterator

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from config import config, configured_owner_id, first_run_setup, load_start_state
from core.api import router as api_router
from core.auth import auth_middleware
from core.engine import bot_manager
from core.logger import app_logger, log_handler
from core.notify import attach_bot_manager, notify_new_url
from core.tunnel import tunnel_manager
from core.web import dashboard_route, websocket_endpoint

BANNER = """
 ███╗   ███╗ ██████╗ ██╗
 ████╗ ████║██╔════╝ ██║
 ██╔████╔██║██║  ███╗██║
 ██║╚██╔╝██║██║   ██║██║
 ██║ ╚═╝ ██║╚██████╔╝███████╗
 ╚═╝     ╚═╝ ╚═════╝ ╚══════╝ 
"""


def get_local_ip() -> str:
    """Trả về LAN IP của máy (không phải loopback)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Không gửi dữ liệu thật; chỉ để OS chọn interface và IP nguồn
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


_shutdown_done = False


async def shutdown() -> None:
    """Dừng bot và tunnel; chỉ chạy cleanup một lần duy nhất."""
    global _shutdown_done
    if _shutdown_done:
        return
    _shutdown_done = True

    await bot_manager.stop_all()
    await tunnel_manager.stop()
    print("Hệ thống đã dừng.")
    sys.stdout.flush()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Cleanup khi uvicorn shutdown (Ctrl+C hoặc SIGTERM)."""
    yield
    await shutdown()


def create_app() -> FastAPI:
    """Tạo FastAPI app với middleware và toàn bộ route."""
    app = FastAPI(title="kwishtt", lifespan=lifespan)
    app.middleware("http")(auth_middleware)
    app.include_router(api_router)
    app.add_api_websocket_route("/ws", websocket_endpoint)
    app.add_api_route(
        "/", dashboard_route, methods=["GET"], response_class=HTMLResponse
    )
    return app


def _schedule_auto_start() -> None:
    """Tự khởi động bot từ payload START đã lưu nếu AUTO_START_BOTS bật.

    Chạy như background task (filter token + login vẫn diễn ra trong
    ``start_normal``/``start_auto_room``) để server không bị chặn chờ.
    """
    if not config.auto_start_bots:
        return

    payload = load_start_state()
    if payload is None:
        app_logger.info(
            "AUTO_START_BOTS bật nhưng chưa có payload START nào được lưu; bỏ qua."
        )
        return

    try:
        mode = str(payload.get("mode", ""))
        channel_ids = [int(cid) for cid in (payload.get("channel_ids") or [])]
        delay = float(payload.get("delay", 5.0))
        leader_count = int(payload.get("leader_count", 5))
    except (TypeError, ValueError):
        app_logger.warning("Payload START đã lưu không hợp lệ; bỏ qua auto-start.")
        return

    if mode not in ("normal", "auto_room") or not channel_ids:
        app_logger.warning("Payload START đã lưu không hợp lệ; bỏ qua auto-start.")
        return
    if not bot_manager.tokens:
        app_logger.warning(
            "AUTO_START_BOTS bật nhưng chưa có token nào; bỏ qua auto-start."
        )
        return

    app_logger.info(
        "AUTO_START_BOTS bật: tự khởi động bot (mode=%s, channels=%s, delay=%s)...",
        mode,
        channel_ids,
        delay,
    )
    if mode == "normal":
        asyncio.create_task(bot_manager.start_normal(channel_ids, delay))
    else:
        asyncio.create_task(
            bot_manager.start_auto_room(channel_ids[0], leader_count, delay)
        )


def print_banner(lan_ip: str, tunnel_url: str | None) -> None:
    """In banner và link truy cập ra terminal."""
    os.system("cls" if os.name == "nt" else "clear")
    print(BANNER)
    print()
    print(" Dashboard đang chạy!")
    print()
    print(f" Truy cập LAN   : http://{lan_ip}:{config.port}")
    if tunnel_url:
        print(f" Truy cập Remote: {tunnel_url}")
    else:
        print(" Cloudflare Tunnel không khả dụng")
    print()
    print(" Bấm Ctrl+C để dừng hệ thống.")
    # Đảm bảo banner hiện ngay cả khi stdout bị redirect
    sys.stdout.flush()


async def main() -> None:
    """Khởi động dashboard: config, tunnel, web server và cleanup khi dừng."""
    first_run_setup()
    config.reload()

    # Nạp token từ file để giữ nguyên dữ liệu giữa các phiên
    bot_manager.tokens_file = config.tokens_file
    bot_manager.load_tokens()

    # Inject cấu hình sống vào engine (engine không import config):
    # owner_id=None khi OWNER_ID="" (tắt), legacy khi env chưa đặt.
    bot_manager.owner_id = configured_owner_id()
    bot_manager.auto_filter_tokens = config.auto_filter_tokens

    loop = asyncio.get_running_loop()
    log_handler.set_loop(loop)

    # Nối thông báo link tunnel mới (webhook + DM owner) trước khi tunnel start
    attach_bot_manager(bot_manager)
    tunnel_manager.add_url_callback(notify_new_url)
    tunnel_manager.binary_path = config.cloudflared_path

    app = create_app()
    lan_ip = get_local_ip()

    try:
        tunnel_url: str | None = None
        if config.enable_tunnel:
            tunnel_url = await tunnel_manager.start(config.port)
            if tunnel_url is None:
                app_logger.warning("Không khởi động được Cloudflare Tunnel.")
        else:
            app_logger.info("Cloudflare Tunnel đang tắt trong cấu hình.")

        # Sau khi tunnel sẵn sàng: tự start bot nếu được bật trong cấu hình
        _schedule_auto_start()

        print_banner(lan_ip, tunnel_url)

        # uvicorn.run() sẽ tạo event loop mới, không gọi được trong async main;
        # dùng Server.serve() để chạy cùng loop với bot_manager/tunnel.
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=config.host,
                port=config.port,
                log_level="warning",
            )
        )
        await server.serve()
    finally:
        # Lưới an toàn nếu uvicorn thoát mà không chạy lifespan shutdown
        await shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Ctrl+C rơi ra ngoài main (ví dụ ngay lúc khởi động) -> thoát êm
        pass
