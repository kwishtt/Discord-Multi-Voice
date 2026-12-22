"""Phục vụ HTML dashboard và WebSocket realtime."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

from core.auth import verify_token
from core.engine import bot_manager
from core.logger import app_logger, log_handler
from core.tunnel import tunnel_manager

router: APIRouter = APIRouter()

AUTH_TIMEOUT_SECONDS = 10.0
MESSAGE_QUEUE_SIZE = 1000


# -----------------------------------------------------------------------------
# WebSocket
# -----------------------------------------------------------------------------
async def _reject(websocket: WebSocket) -> None:
    """Gửi lỗi Unauthorized rồi đóng kết nối."""
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "error", "message": "Unauthorized"})
    with contextlib.suppress(Exception):
        await websocket.close(code=1008)


def _enqueue(queue: asyncio.Queue[dict[str, Any]], message: dict[str, Any]) -> None:
    """Thêm message vào queue, bỏ qua nếu queue đầy."""
    try:
        queue.put_nowait(message)
    except asyncio.QueueFull:
        app_logger.debug("Queue WebSocket đầy; bỏ qua %s", message.get("type"))


async def _writer_loop(
    websocket: WebSocket, queue: asyncio.Queue[dict[str, Any]]
) -> None:
    """Gửi message từ queue tới client theo đúng thứ tự."""
    while True:
        message = await queue.get()
        try:
            await websocket.send_json(message)
        except Exception:
            return


async def _stream_events(websocket: WebSocket) -> None:
    """Đăng ký listener và đẩy state/log realtime cho tới khi client ngắt."""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MESSAGE_QUEUE_SIZE)

    async def on_state(_state: dict[str, Any]) -> None:
        _enqueue(queue, {"type": "state_update", "data": bot_manager.get_summary()})

    async def on_log(entry: dict[str, str]) -> None:
        _enqueue(queue, {"type": "log", "data": entry})

    bot_manager.add_state_listener(on_state)
    log_handler.add_listener(on_log)
    writer_task = asyncio.create_task(_writer_loop(websocket, queue))

    try:
        await websocket.send_json(
            {"type": "state_update", "data": bot_manager.get_summary()}
        )
        await websocket.send_json(
            {"type": "logs_history", "data": log_handler.get_recent_logs()}
        )
        await websocket.send_json(
            {"type": "tunnel_status", "data": tunnel_manager.get_status()}
        )

        while True:
            await websocket.receive()
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        app_logger.warning("WebSocket session kết thúc: %s", exc)
    finally:
        writer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await writer_task
        bot_manager.remove_state_listener(on_state)
        log_handler.remove_listener(on_log)


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """Xác thực JWT qua message đầu tiên rồi mở luồng realtime."""
    await websocket.accept()

    try:
        raw = await asyncio.wait_for(
            websocket.receive_json(), timeout=AUTH_TIMEOUT_SECONDS
        )
    except WebSocketDisconnect:
        return
    except (asyncio.TimeoutError, ValueError, json.JSONDecodeError):
        await _reject(websocket)
        return

    token = (
        raw.get("token")
        if isinstance(raw, dict) and raw.get("type") == "auth"
        else None
    )
    if not isinstance(token, str) or verify_token(token) is None:
        await _reject(websocket)
        return

    # Handler log cần event loop để đẩy log từ mọi thread tới dashboard
    log_handler.set_loop(asyncio.get_running_loop())
    app_logger.info("Dashboard kết nối WebSocket.")
    await _stream_events(websocket)


# -----------------------------------------------------------------------------
# Dashboard HTML
# -----------------------------------------------------------------------------
@router.get("/", response_class=HTMLResponse)
async def dashboard() -> HTMLResponse:
    """Trả toàn bộ HTML dashboard dưới dạng single-page app."""
    return HTMLResponse(content=get_dashboard_html())


# Alias để dashboard.py đăng ký route trực tiếp
dashboard_route = dashboard


def get_dashboard_html() -> str:
    """Trả HTML/CSS/JS inline của dashboard (không phụ thuộc bên ngoài)."""
    return _DASHBOARD_HTML


_DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kwishtt</title>
<style>
:root{
  --bg:#1e1f22; --surface:#2b2d31; --surface-2:#313338; --surface-3:#383a40;
  --border:#3f4147; --border-strong:#4e5058;
  --text:#f2f3f5; --text-muted:#b5bac1; --text-faint:#949ba4;
  --accent:#5865f2; --accent-hover:#4752c4; --accent-soft:rgba(88,101,242,.16);
  --green:#23a55a; --yellow:#f0b232; --red:#f23f43; --gray:#80848e;
  --radius:10px; --radius-lg:14px;
  --shadow:0 12px 32px rgba(0,0,0,.5);
  --mono:"Cascadia Code","Fira Code",Consolas,"Courier New",monospace;
}
*{box-sizing:border-box;}
html,body{margin:0;padding:0;}
body{background:var(--bg);color:var(--text);font-family:"Segoe UI",Roboto,Helvetica,Arial,sans-serif;font-size:14px;line-height:1.5;}
.hidden{display:none !important;}
.mono{font-family:var(--mono);}
h2{margin:0;font-size:15px;font-weight:600;}
h3{margin:0 0 8px;font-size:16px;}
a{color:var(--accent);}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:4px;}
::selection{background:var(--accent-soft);}
@media (prefers-reduced-motion:reduce){
  *{transition:none !important;animation:none !important;}
}

/* ---------- Icons ---------- */
.ico{display:inline-flex;width:16px;height:16px;flex:0 0 auto;}
.ico svg{width:100%;height:100%;display:block;}

/* ---------- Login ---------- */
.login-screen{position:fixed;inset:0;z-index:100;background:var(--bg);display:flex;align-items:center;justify-content:center;padding:20px;}
.login-card{position:relative;width:100%;max-width:400px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:32px 28px;text-align:center;box-shadow:var(--shadow);}
.login-logo{width:56px;height:56px;margin:0 auto 14px;border-radius:16px;background:var(--accent-soft);border:1px solid var(--accent);display:flex;align-items:center;justify-content:center;color:var(--accent);}
.login-logo .ico{width:28px;height:28px;}
.login-card h1{font-size:20px;margin-bottom:6px;}
.login-sub{color:var(--text-muted);font-size:13px;margin:0 0 22px;}
.login-card .lang-switch{position:absolute;top:14px;right:14px;}
.password-field{position:relative;margin-bottom:6px;}
.password-field input{width:100%;padding-right:44px !important;}
.password-field .icon-btn{position:absolute;right:4px;top:50%;transform:translateY(-50%);}
.login-error{color:var(--red);min-height:18px;font-size:12px;margin:8px 0;}

/* ---------- Buttons & inputs ---------- */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:38px;padding:8px 14px;border-radius:8px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font:inherit;font-size:13px;font-weight:600;cursor:pointer;transition:background .15s,border-color .15s,color .15s,transform .05s;}
.btn:hover{border-color:var(--border-strong);background:var(--surface-3);}
.btn:active{transform:translateY(1px);}
.btn:disabled{opacity:.5;cursor:not-allowed;}
.btn-block{width:100%;}
.btn-sm{min-height:32px;padding:5px 10px;font-size:12px;}
.btn-primary{background:var(--accent);border-color:var(--accent);color:#fff;}
.btn-primary:hover{background:var(--accent-hover);border-color:var(--accent-hover);}
.btn-success{background:var(--green);border-color:var(--green);color:#fff;}
.btn-success:hover{filter:brightness(1.08);background:var(--green);}
.btn-danger{background:var(--red);border-color:var(--red);color:#fff;}
.btn-danger:hover{filter:brightness(1.08);background:var(--red);}
.btn-ghost{background:transparent;border-color:transparent;color:var(--text-muted);}
.btn-ghost:hover{background:var(--surface-3);border-color:transparent;color:var(--text);}
.icon-btn{display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--text-muted);cursor:pointer;transition:background .15s,color .15s;}
.icon-btn:hover:not(:disabled){background:var(--surface-3);color:var(--text);}
.icon-btn:disabled{opacity:.45;cursor:not-allowed;}
input[type="text"],input[type="password"],input[type="number"],select,textarea{background:var(--bg);border:1px solid var(--border);color:var(--text);border-radius:8px;padding:9px 11px;font:inherit;font-size:13px;outline:none;transition:border-color .15s;}
input:focus,select:focus,textarea:focus{border-color:var(--accent);}
input::placeholder,textarea::placeholder{color:var(--text-faint);}
label{display:flex;flex-direction:column;gap:5px;color:var(--text-muted);font-size:12px;font-weight:600;}

/* ---------- Layout ---------- */
.container{max-width:1440px;margin:0 auto;padding:16px;display:grid;gap:16px;}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:16px;}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;}
.count{color:var(--text-faint);font-size:12px;font-weight:600;background:var(--bg);border:1px solid var(--border);border-radius:999px;padding:2px 10px;}

/* ---------- Header ---------- */
.header{display:flex;align-items:center;gap:14px;flex-wrap:wrap;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:10px 16px;}
.logo{display:flex;align-items:center;gap:9px;font-size:16px;font-weight:700;letter-spacing:.3px;}
.logo-mark{width:30px;height:30px;border-radius:9px;background:var(--accent-soft);border:1px solid var(--accent);color:var(--accent);display:flex;align-items:center;justify-content:center;}
.logo-mark .ico{width:17px;height:17px;}
.pill{display:inline-flex;align-items:center;gap:6px;background:var(--bg);border:1px solid var(--border);border-radius:999px;padding:4px 12px;color:var(--text-muted);font-size:12px;}
.pill b{color:var(--text);font-weight:600;font-variant-numeric:tabular-nums;}
.header-right{margin-left:auto;display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.tunnel{display:flex;align-items:center;gap:6px;background:var(--bg);border:1px solid var(--border);border-radius:999px;padding:3px 4px 3px 12px;max-width:100%;}
.tunnel-url{color:var(--accent);font-family:var(--mono);font-size:12px;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-decoration:none;}
.tunnel-url:hover{text-decoration:underline;}

/* ---------- Tabs ---------- */
.tab-bar{display:flex;gap:4px;overflow-x:auto;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:6px;scrollbar-width:none;}
.tab-bar::-webkit-scrollbar{display:none;}
.tab-btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;flex:0 0 auto;min-height:38px;padding:8px 18px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--text-muted);font:inherit;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap;transition:background .15s,color .15s,border-color .15s;}
.tab-btn:hover{color:var(--text);background:var(--surface-3);}
.tab-btn[aria-selected="true"]{background:var(--accent-soft);border-color:var(--accent);color:var(--accent);}
.tab-btn .ico{width:15px;height:15px;}
.tab-panel{display:grid;gap:16px;}
.tab-panel[hidden]{display:none !important;}
#panel-log .log-console{height:min(540px,62vh);}

/* ---------- Language ---------- */
.lang-switch{display:flex;gap:4px;background:var(--bg);border:1px solid var(--border);border-radius:999px;padding:3px;}
.lang-btn{display:inline-flex;align-items:center;gap:6px;background:transparent;border:none;border-radius:999px;padding:4px 10px;color:var(--text-muted);font:inherit;font-size:12px;font-weight:600;cursor:pointer;transition:background .15s,color .15s;}
.lang-btn:hover{color:var(--text);}
.lang-btn.active{background:var(--accent-soft);color:var(--accent);}
.lang-btn .flag{width:18px;height:12px;border-radius:2px;display:block;flex:0 0 auto;}

/* ---------- Stat cards ---------- */
.stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;}
.stat-card{display:flex;align-items:center;gap:12px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:14px 16px;}
.stat-ico{width:38px;height:38px;border-radius:10px;background:var(--bg);border:1px solid var(--border);display:flex;align-items:center;justify-content:center;color:var(--text-muted);}
.stat-ico .ico{width:18px;height:18px;}
.stat-value{font-size:22px;font-weight:700;line-height:1.2;font-variant-numeric:tabular-nums;}
.stat-label{color:var(--text-muted);font-size:12px;font-weight:600;}
.stat-card.online .stat-ico{color:var(--green);border-color:var(--green);background:rgba(35,165,90,.12);}
.stat-card.voice .stat-ico{color:var(--accent);border-color:var(--accent);background:var(--accent-soft);}
.stat-card.errors .stat-ico{color:var(--red);border-color:var(--red);background:rgba(242,63,67,.12);}
.stat-card.errors.has-errors .stat-value{color:var(--red);}

/* ---------- Main grid ---------- */
.main-grid{display:grid;grid-template-columns:minmax(0,1fr) 400px;gap:16px;align-items:start;}
.side-col{display:grid;gap:16px;position:sticky;top:16px;}
@media (max-width:1180px){
  .main-grid{grid-template-columns:1fr;}
  .side-col{position:static;}
  .bottom-grid{grid-template-columns:1fr;}
}

/* ---------- Bot cards ---------- */
.bots-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px;}
.bot-card{background:var(--surface-2);border:1px solid var(--border);border-radius:var(--radius);padding:12px;display:flex;flex-direction:column;gap:10px;transition:border-color .15s;}
.bot-card:hover{border-color:var(--border-strong);}
.bot-top{display:flex;align-items:center;gap:10px;}
.avatar{width:40px;height:40px;border-radius:50%;object-fit:cover;flex:0 0 auto;}
.avatar-fallback{display:inline-flex;align-items:center;justify-content:center;background:var(--surface-3);color:var(--text-muted);border:1px solid var(--border);}
.avatar-fallback .ico{width:18px;height:18px;}
.bot-id{min-width:0;flex:1;}
.bot-name{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.bot-token{color:var(--text-faint);font-size:11px;font-family:var(--mono);}
.badge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:999px;font-size:10.5px;font-weight:700;letter-spacing:.4px;border:1px solid;white-space:nowrap;}
.badge .dot{flex:0 0 auto;}
.badge-voice{color:var(--green);border-color:var(--green);background:rgba(35,165,90,.12);}
.badge-ready{color:var(--yellow);border-color:var(--yellow);background:rgba(240,178,50,.12);}
.badge-error{color:var(--red);border-color:var(--red);background:rgba(242,63,67,.12);}
.badge-connecting{color:var(--gray);border-color:var(--gray);background:rgba(128,132,142,.12);}
.bot-details{display:flex;flex-wrap:wrap;gap:10px;color:var(--text-muted);font-size:12px;}
.bot-details span{display:inline-flex;align-items:center;gap:5px;font-variant-numeric:tabular-nums;}
.bot-details .ico{width:13px;height:13px;}
.bot-error{color:var(--red);font-size:11.5px;background:rgba(242,63,67,.08);border:1px solid rgba(242,63,67,.35);border-radius:8px;padding:6px 8px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.bot-controls{display:flex;gap:8px;margin-top:auto;}
.toggle-btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;flex:1;min-height:36px;padding:6px 8px;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--text-muted);font:inherit;font-size:12px;font-weight:600;cursor:pointer;transition:background .15s,border-color .15s,color .15s;}
.toggle-btn:hover{border-color:var(--accent);color:var(--text);}
.toggle-btn.on{background:var(--accent-soft);border-color:var(--accent);color:var(--accent);}
.empty{color:var(--text-muted);text-align:center;padding:26px 12px;font-size:13px;display:flex;flex-direction:column;align-items:center;gap:8px;}
.empty .ico{width:26px;height:26px;color:var(--text-faint);}

/* ---------- Batch selection & Inspector ---------- */
.batch-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px;padding-bottom:12px;border-bottom:1px solid var(--border);}
.batch-toolbar .btn-sm{min-height:30px;}
.batch-count{display:inline-flex;align-items:center;gap:6px;margin-left:auto;background:var(--bg);border:1px solid var(--border);border-radius:999px;padding:3px 10px;color:var(--text-faint);font-size:11.5px;font-weight:600;font-variant-numeric:tabular-nums;}
.batch-count.has-selection{background:var(--accent-soft);border-color:var(--accent);color:var(--accent);}
.bot-select{width:16px;height:16px;flex:0 0 auto;margin:0;accent-color:var(--accent);cursor:pointer;}
.bot-card.selected{border-color:var(--accent);background:linear-gradient(180deg,var(--accent-soft),var(--surface-2) 72px);}
.bot-card.is-inspected{box-shadow:0 0 0 1px var(--accent),0 6px 18px rgba(88,101,242,.16);}
.bot-inspect{display:flex;align-items:center;gap:10px;min-width:0;flex:1;cursor:pointer;border-radius:8px;transition:background .15s;}
.bot-inspect:hover .bot-name{color:var(--accent);}
.bot-inspect:focus-visible{outline:2px solid var(--accent);outline-offset:2px;}
.inspector-panel{position:relative;overflow:hidden;}
.inspector-panel::before{content:"";position:absolute;top:0;left:0;right:0;height:2px;background:linear-gradient(90deg,var(--accent),transparent);}
.inspector-body{display:grid;gap:12px;}
.inspector-empty{min-height:150px;justify-content:center;}
.inspector-head{display:flex;align-items:center;gap:12px;}
.inspector-avatar{width:52px;height:52px;}
.inspector-identity{min-width:0;flex:1;}
.inspector-name{font-size:15px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.inspector-key{color:var(--text-faint);font-size:11px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.inspector-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;}
.inspector-metric{background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:8px 10px;display:flex;flex-direction:column;gap:2px;min-width:0;}
.inspector-error{display:flex;align-items:flex-start;gap:8px;color:var(--red);font-size:11.5px;background:rgba(242,63,67,.08);border:1px solid rgba(242,63,67,.35);border-radius:8px;padding:8px 10px;word-break:break-word;}
.inspector-error .ico{width:14px;height:14px;margin-top:1px;}
.inspector-section-title{font-size:11px;font-weight:700;letter-spacing:.8px;text-transform:uppercase;color:var(--text-faint);padding-top:10px;border-top:1px solid var(--border);}
.inspector-fields{display:grid;gap:2px;}
.inspector-field{display:grid;grid-template-columns:110px minmax(0,1fr);gap:10px;padding:6px 0;border-bottom:1px solid rgba(63,65,71,.45);font-size:12px;}
.inspector-field:last-child{border-bottom:none;}
.inspector-label{color:var(--text-faint);font-weight:600;}
.inspector-value{color:var(--text);min-width:0;overflow-wrap:anywhere;}
/* ---------- Inspector profile editor ---------- */
.edit-profile{display:grid;gap:12px;padding-top:2px;}
.edit-row{display:grid;gap:6px;}
.edit-avatar-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}
.edit-avatar-preview{width:44px;height:44px;border-radius:50%;object-fit:cover;border:1px solid var(--border-strong);background:var(--surface-2);flex:0 0 auto;}
.edit-file-btn{display:inline-flex;flex-direction:row;align-items:center;gap:6px;position:relative;overflow:hidden;flex:1;min-width:110px;cursor:pointer;margin:0;}
.edit-file-btn input[type="file"]{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer;}
.edit-row textarea{width:100%;min-height:66px;resize:vertical;}
.edit-row select,.edit-row input[type="text"]{width:100%;}
.edit-save-row{display:flex;justify-content:flex-end;}
.edit-save-btn{min-width:124px;}

/* ---------- Controls ---------- */
.control-row{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;margin-bottom:10px;}
.control-row:last-child{margin-bottom:0;}
.control-row .grow{flex:1;min-width:150px;}
.control-row input,.control-row select{width:100%;}
.mode-row{display:grid;grid-template-columns:1fr 1fr;gap:10px;}
.bulk-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;}
.bulk-grid .btn{min-height:36px;font-size:12px;}

/* ---------- Log console ---------- */
.log-console{height:300px;overflow-y:auto;background:#0f1014;border:1px solid var(--border);border-radius:var(--radius);padding:10px;font-family:var(--mono);font-size:12px;line-height:1.55;}
.log-line{white-space:pre-wrap;word-break:break-word;}
.log-info{color:var(--text);}
.log-warning{color:var(--yellow);}
.log-error{color:var(--red);}
.log-debug{color:var(--text-faint);}

/* ---------- Token manager ---------- */
.token-head{display:flex;align-items:center;gap:10px;width:100%;background:none;border:none;color:var(--text);font:inherit;cursor:pointer;padding:2px;text-align:left;}
.token-count{color:var(--text-faint);font-size:12px;margin-left:auto;}
.chevron{display:inline-flex;color:var(--text-muted);transition:transform .18s;}
.token-head.open .chevron{transform:rotate(180deg);}
#token-textarea{width:100%;height:180px;resize:vertical;font-family:var(--mono);font-size:12px;margin:14px 0 10px;}
.token-actions{display:flex;justify-content:flex-end;flex-wrap:wrap;gap:10px;}

/* ---------- Token health & rows ---------- */
.health-short{font-size:11.5px;}
.health-short .h-valid{color:var(--green);font-weight:700;}
.health-short .h-invalid{color:var(--red);font-weight:700;}
.health-short .h-unknown{color:var(--yellow);font-weight:700;}
.bottom-grid{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:16px;align-items:start;}
.health-bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:14px 0 12px;}
.health-bar:empty{display:none;}
.health-chip{display:inline-flex;gap:6px;align-items:center;background:var(--bg);border:1px solid var(--border);border-radius:999px;padding:4px 11px;font-size:12px;color:var(--text-muted);}
.health-chip b{color:var(--text);font-variant-numeric:tabular-nums;}
.health-dot{width:8px;height:8px;border-radius:50%;background:var(--gray);flex:0 0 auto;}
.health-chip.valid .health-dot{background:var(--green);}
.health-chip.invalid .health-dot{background:var(--red);}
.health-chip.unknown .health-dot{background:var(--yellow);}
.health-checked{color:var(--text-faint);font-size:11.5px;margin-left:auto;}
.token-rows{max-height:240px;overflow-y:auto;border:1px solid var(--border);border-radius:var(--radius);background:var(--surface-2);}
.token-row{display:flex;align-items:center;gap:10px;padding:7px 12px;border-bottom:1px solid var(--border);font-size:12px;}
.token-row:last-child{border-bottom:none;}
.token-index{color:var(--text-faint);min-width:36px;font-variant-numeric:tabular-nums;flex:0 0 auto;}
.token-masked{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text-muted);}
.token-empty{padding:16px 12px;text-align:center;color:var(--text-faint);font-size:12.5px;}
.token-badge-valid{color:var(--green);border-color:var(--green);background:rgba(35,165,90,.12);}
.token-badge-invalid{color:var(--red);border-color:var(--red);background:rgba(242,63,67,.12);}
.token-badge-unknown{color:var(--yellow);border-color:var(--yellow);background:rgba(240,178,50,.12);}
.token-badge-unchecked{color:var(--gray);border-color:var(--gray);background:rgba(128,132,142,.12);}
.token-badge-locked{color:#c084fc;border-color:#a855f7;background:rgba(168,85,247,.14);}
.health-chip.locked .health-dot{background:#a855f7;}
.health-short .h-locked{color:#c084fc;font-weight:700;}
.dead-group{margin-top:12px;border:1px dashed rgba(242,63,67,.45);border-radius:var(--radius);background:rgba(242,63,67,.06);}
.dead-head{display:flex;align-items:center;gap:8px;width:100%;padding:10px 12px;background:none;border:none;color:var(--text);font:inherit;font-size:13px;font-weight:600;cursor:pointer;text-align:left;}
.dead-head .chevron{transition:transform .18s;}
.dead-head.open .chevron{transform:rotate(180deg);}
#dead-body{padding:0 12px 12px;}
.dead-rows{background:var(--surface);margin-bottom:2px;}
.dead-hint{color:var(--text-faint);font-size:11.5px;margin:8px 0 0;}
.token-edit-label{margin-top:16px;}
#token-textarea{margin:6px 0 10px;}

/* ---------- Settings ---------- */
.panel-sub{color:var(--text-faint);font-size:12px;margin-top:2px;}
.settings-group{padding:14px 0;border-top:1px solid var(--border);}
.settings-group:first-of-type{border-top:none;padding-top:2px;}
.settings-group-title{font-size:11px;font-weight:700;letter-spacing:.8px;text-transform:uppercase;color:var(--text-faint);margin-bottom:12px;}
.settings-field{display:flex;flex-direction:column;gap:5px;margin-bottom:14px;}
.settings-field:last-child{margin-bottom:0;}
.field-label{display:block;color:var(--text-muted);font-size:12px;font-weight:600;margin-bottom:5px;}
.hint{display:block;color:var(--text-faint);font-size:11.5px;font-weight:400;line-height:1.45;}
.webhook-row{display:flex;gap:8px;align-items:stretch;}
.webhook-row input{flex:1;min-width:0;}
.webhook-row .btn{flex:0 0 auto;}
.webhook-status{margin-top:2px;}
.switch-row{flex-direction:row;align-items:flex-start;gap:12px;padding:10px 0;cursor:pointer;position:relative;}
.settings-group .switch-row:not(:last-child){border-bottom:1px solid var(--border);}
.switch-input{position:absolute;opacity:0;width:40px;height:22px;margin:0;cursor:pointer;}
.switch-track{width:40px;height:22px;border-radius:999px;background:var(--surface-3);border:1px solid var(--border-strong);flex:0 0 auto;position:relative;transition:background .15s,border-color .15s;margin-top:1px;}
.switch-track::after{content:"";position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;background:var(--text-muted);transition:transform .15s,background .15s;}
.switch-input:checked + .switch-track{background:var(--accent);border-color:var(--accent);}
.switch-input:checked + .switch-track::after{transform:translateX(18px);background:#fff;}
.switch-input:focus-visible + .switch-track{outline:2px solid var(--accent);outline-offset:2px;}
.switch-input:disabled + .switch-track{opacity:.5;}
.switch-text{display:flex;flex-direction:column;gap:2px;min-width:0;}
.switch-label{color:var(--text);font-size:13px;font-weight:600;}
.switch-hint{color:var(--text-faint);font-size:11.5px;font-weight:400;line-height:1.45;}
.settings-actions{display:flex;justify-content:flex-end;margin-top:16px;}
.settings-actions .btn{min-width:160px;}

/* ---------- Restart banner, danger zone, system, quick-add ---------- */
.restart-banner{position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:400;display:flex;align-items:center;gap:10px;background:var(--surface);border:1px solid var(--accent);border-radius:999px;padding:10px 18px;box-shadow:var(--shadow);font-size:13px;font-weight:600;max-width:calc(100vw - 32px);}
.danger-zone{border-top:1px solid rgba(242,63,67,.35);}
.settings-group-title.danger-title{color:var(--red);}
.danger-actions{display:grid;gap:10px;margin-top:14px;}
.danger-actions .btn{width:100%;}
.danger-sub{margin-top:16px;padding-top:14px;border-top:1px dashed var(--border);}
.panel-head-actions{display:flex;gap:4px;align-items:center;}
.system-status{display:grid;}
.sys-row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0;border-bottom:1px solid var(--border);font-size:12.5px;}
.sys-row:last-child{border-bottom:none;}
.sys-label{color:var(--text-muted);font-weight:600;}
.sys-value{font-family:var(--mono);font-variant-numeric:tabular-nums;text-align:right;min-width:0;}
.quickadd-block{margin-top:14px;}
#token-quickadd{width:100%;height:84px;resize:vertical;font-family:var(--mono);font-size:12px;margin:6px 0;}
.token-actions .btn-add-quick{margin-right:auto;}

/* ---------- Channel picker & chat ---------- */
.channel-list{display:grid;gap:6px;max-height:320px;overflow-y:auto;margin:4px 0 16px;}
.channel-item{display:flex;flex-direction:column;gap:2px;width:100%;text-align:left;background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:10px 12px;color:var(--text);font:inherit;font-size:13px;cursor:pointer;transition:border-color .15s,background .15s;}
.channel-item:hover{border-color:var(--accent);background:var(--surface-3);}
.channel-meta{color:var(--text-faint);font-size:11.5px;}
.muted{color:var(--text-muted);font-size:13px;}
.modal label{margin-bottom:12px;}
.modal label textarea,.modal label input{width:100%;}
#chatall-message{width:100%;height:70px;resize:vertical;font-size:13px;}
#chat-message{width:100%;height:80px;resize:vertical;}

/* ---------- Message reaction ---------- */
.spinner{width:14px;height:14px;border-radius:50%;border:2px solid rgba(255,255,255,.35);border-top-color:#fff;animation:spin .7s linear infinite;display:inline-block;flex:0 0 auto;}
@keyframes spin{to{transform:rotate(360deg);}}
input.invalid{border-color:var(--red) !important;}

/* ---------- Toasts ---------- */
.toast-container{position:fixed;top:16px;right:16px;z-index:300;display:flex;flex-direction:column;gap:8px;width:min(360px,calc(100vw - 32px));}
.toast{display:flex;align-items:flex-start;gap:10px;background:var(--surface);border:1px solid var(--border);border-left:3px solid var(--accent);border-radius:10px;padding:12px 14px;box-shadow:var(--shadow);font-size:13px;cursor:pointer;animation:toast-in .18s ease-out;}
.toast.success{border-left-color:var(--green);}
.toast.error{border-left-color:var(--red);}
.toast .ico{width:16px;height:16px;margin-top:1px;}
.toast.success .ico{color:var(--green);}
.toast.error .ico{color:var(--red);}
.toast.info .ico{color:var(--accent);}
@keyframes toast-in{from{opacity:0;transform:translateY(-8px);}to{opacity:1;transform:none;}}

/* ---------- Modal ---------- */
.modal-backdrop{position:fixed;inset:0;z-index:200;background:rgba(0,0,0,.65);display:flex;align-items:center;justify-content:center;padding:20px;}
.modal{width:100%;max-width:420px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:20px;box-shadow:var(--shadow);}
.modal p{color:var(--text-muted);font-size:13px;margin:0 0 18px;}
.modal-actions{display:flex;justify-content:flex-end;gap:10px;}

/* ---------- Responsive ---------- */
@media (max-width:860px){
  .container{padding:10px;gap:12px;}
  .header{gap:10px;}
  .header-right{margin-left:0;width:100%;}
  .tunnel-url{max-width:150px;}
  .stats-grid{grid-template-columns:repeat(2,1fr);}
  .bots-grid{grid-template-columns:1fr;}
  .toggle-btn{min-height:44px;}
  .btn{min-height:44px;}
  .bulk-grid{grid-template-columns:repeat(2,1fr);}
  .tab-btn{flex:1 0 auto;min-height:44px;padding:8px 10px;font-size:12.5px;}
  .toast-container{top:auto;bottom:16px;right:10px;left:10px;width:auto;}
  .inspector-field{grid-template-columns:96px minmax(0,1fr);}
}
</style>
</head>
<body>

<div id="toast-container" class="toast-container" aria-live="polite" aria-atomic="false"></div>

<div id="restart-banner" class="restart-banner hidden" role="alert">
  <span class="spinner"></span>
  <span data-i18n="msg_server_restarting">Server is restarting…</span>
</div>

<div id="confirm-modal" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="confirm-title" aria-describedby="confirm-message">
  <div class="modal">
    <h3 id="confirm-title">Confirm action</h3>
    <p id="confirm-message"></p>
    <div class="modal-actions">
      <button id="confirm-cancel" class="btn" type="button">Cancel</button>
      <button id="confirm-ok" class="btn btn-danger" type="button">Confirm</button>
    </div>
  </div>
</div>

<div id="move-modal" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="move-title">
  <div class="modal">
    <h3 id="move-title" data-i18n="move_title">Move to voice channel</h3>
    <div id="move-channels" class="channel-list"></div>
    <div class="modal-actions">
      <button id="move-cancel" class="btn" type="button" data-i18n="btn_cancel">Cancel</button>
    </div>
  </div>
</div>

<div id="chat-modal" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="chat-title">
  <div class="modal">
    <h3 id="chat-title" data-i18n="chat_title">Send message</h3>
    <label><span data-i18n="lbl_channel_id">Channel ID</span>
      <input id="chat-channel" type="text" data-i18n-ph="ph_text_channel" placeholder="Text channel ID">
    </label>
    <label><span data-i18n="lbl_message">Message</span>
      <textarea id="chat-message" data-i18n-ph="ph_message" placeholder="Message content..."></textarea>
    </label>
    <div class="modal-actions">
      <button id="chat-cancel" class="btn" type="button" data-i18n="btn_cancel">Cancel</button>
      <button id="chat-send" class="btn btn-primary" type="button" data-i18n="btn_send">Send</button>
    </div>
  </div>
</div>

<div id="login-screen" class="login-screen">
  <div class="login-card">
    <div class="lang-switch">
      <button class="lang-btn" data-lang="en" type="button" aria-pressed="false" data-i18n-title="lang_english">
        <span class="flag" data-flag="en"></span><span>EN</span>
      </button>
      <button class="lang-btn" data-lang="vi" type="button" aria-pressed="false" data-i18n-title="lang_vietnamese">
        <span class="flag" data-flag="vi"></span><span>VI</span>
      </button>
    </div>
    <div class="login-logo"><span class="ico" data-icon="bot"></span></div>
    <h1>kwishtt</h1>
    <p class="login-sub" data-i18n="login_sub">Sign in to manage your voice system</p>
    <div class="password-field">
      <input id="password-input" type="password" data-i18n-ph="ph_password" placeholder="Dashboard password" autocomplete="current-password" aria-label="Password">
      <button id="password-toggle" class="icon-btn" type="button" data-i18n-title="title_show_password" aria-label="Show password">
        <span class="ico" data-icon="eye"></span>
      </button>
    </div>
    <div class="login-error" id="login-error" role="alert"></div>
    <button id="login-btn" class="btn btn-primary btn-block" type="button" data-i18n="btn_login">Login</button>
  </div>
</div>

<div id="dashboard" class="hidden">
  <div class="container">

    <header class="header">
      <span class="logo"><span class="logo-mark"><span class="ico" data-icon="bot"></span></span>kwishtt</span>
      <span class="pill"><span data-i18n="stats_mode">Mode</span>: <b id="stat-mode">—</b></span>
      <span class="pill"><span data-i18n="stats_uptime">Uptime</span>: <b id="stat-uptime">00:00:00</b></span>
      <span class="pill"><span class="ico" data-icon="key"></span><span data-i18n="stats_tokens">Tokens</span>: <b id="stat-tokens">0</b><span id="tokens-health-short" class="health-short hidden"></span></span>
      <div class="header-right">
        <span class="tunnel">
          <span class="ico" data-icon="globe" title="Tunnel"></span>
          <a id="tunnel-url" class="tunnel-url" href="#" target="_blank" rel="noopener">-</a>
          <button id="restart-tunnel" class="icon-btn" type="button" data-i18n-title="title_restart_tunnel" aria-label="Restart tunnel">
            <span class="spinner hidden" id="tunnel-restart-spinner"></span>
            <span class="ico" id="tunnel-restart-icon" data-icon="refresh"></span>
          </button>
          <button id="copy-tunnel" class="icon-btn" type="button" disabled data-i18n-title="title_copy_tunnel" aria-label="Copy tunnel URL">
            <span class="ico" data-icon="copy"></span>
          </button>
        </span>
        <div class="lang-switch">
          <button class="lang-btn" data-lang="en" type="button" aria-pressed="false" data-i18n-title="lang_english">
            <span class="flag" data-flag="en"></span><span>EN</span>
          </button>
          <button class="lang-btn" data-lang="vi" type="button" aria-pressed="false" data-i18n-title="lang_vietnamese">
            <span class="flag" data-flag="vi"></span><span>VI</span>
          </button>
        </div>
        <button id="logout-btn" class="btn btn-ghost" type="button">
          <span class="ico" data-icon="logout"></span><span data-i18n="btn_logout">Logout</span>
        </button>
      </div>
    </header>

    <section class="stats-grid">
      <div class="stat-card">
        <span class="stat-ico"><span class="ico" data-icon="server"></span></span>
        <div><div class="stat-value" id="stat-total">0</div><div class="stat-label" data-i18n="stat_total">Total Bots</div></div>
      </div>
      <div class="stat-card online">
        <span class="stat-ico"><span class="ico" data-icon="wifi"></span></span>
        <div><div class="stat-value" id="stat-online">0</div><div class="stat-label" data-i18n="stat_online">Online</div></div>
      </div>
      <div class="stat-card voice">
        <span class="stat-ico"><span class="ico" data-icon="volume"></span></span>
        <div><div class="stat-value" id="stat-voice">0</div><div class="stat-label" data-i18n="stat_in_voice">In Voice</div></div>
      </div>
      <div class="stat-card errors" id="stat-errors-card">
        <span class="stat-ico"><span class="ico" data-icon="alert"></span></span>
        <div><div class="stat-value" id="stat-errors">0</div><div class="stat-label" data-i18n="stat_errors">Errors</div></div>
      </div>
    </section>

    <nav class="tab-bar" role="tablist" aria-label="Dashboard sections">
      <button type="button" class="tab-btn" id="tab-control" role="tab" aria-selected="true" aria-controls="panel-control" data-tab="control" tabindex="0">
        <span class="ico" data-icon="bot"></span><span data-i18n="tab_control">Control</span>
      </button>
      <button type="button" class="tab-btn" id="tab-tokens" role="tab" aria-selected="false" aria-controls="panel-tokens" data-tab="tokens" tabindex="-1">
        <span class="ico" data-icon="key"></span><span data-i18n="tab_tokens">Tokens</span>
      </button>
      <button type="button" class="tab-btn" id="tab-log" role="tab" aria-selected="false" aria-controls="panel-log" data-tab="log" tabindex="-1">
        <span class="ico" data-icon="activity"></span><span data-i18n="tab_log">Log</span>
      </button>
      <button type="button" class="tab-btn" id="tab-settings" role="tab" aria-selected="false" aria-controls="panel-settings" data-tab="settings" tabindex="-1">
        <span class="ico" data-icon="settings"></span><span data-i18n="tab_settings">Settings</span>
      </button>
    </nav>

    <div class="tab-panel" id="panel-control" role="tabpanel" aria-labelledby="tab-control" tabindex="0">
    <main class="main-grid">
      <section class="panel">
        <div class="panel-head">
          <h2 data-i18n="bots_title">Bots</h2>
          <span class="count" id="bots-count">0</span>
        </div>
        <div class="batch-toolbar" id="batch-toolbar">
          <button id="select-all-btn" class="btn btn-sm" type="button" data-i18n="btn_select_all">Select all</button>
          <button id="clear-selection-btn" class="btn btn-sm" type="button" data-i18n="btn_clear_selection">Clear selection</button>
          <span class="batch-count" id="selected-count">0</span>
        </div>
        <div id="bots-grid" class="bots-grid"></div>
        <div id="bot-empty" class="empty">
          <span class="ico" data-icon="server"></span>
          <span data-i18n="no_bots">No bots yet</span>
        </div>
      </section>

      <aside class="side-col">
        <section class="panel inspector-panel" id="inspector-panel">
          <div class="panel-head">
            <h2 data-i18n="inspector_title">Account Inspector</h2>
            <button id="inspector-close" class="icon-btn" type="button" data-i18n-title="inspector_close" aria-label="Close inspector">
              <span class="ico" data-icon="close"></span>
            </button>
          </div>
          <div id="inspector-body" class="inspector-body"></div>
        </section>

        <section class="panel">
          <div class="panel-head"><h2 data-i18n="controls_title">Controls</h2></div>
          <div class="control-row mode-row">
            <label><span data-i18n="lbl_mode">Mode</span>
              <select id="mode-select">
                <option value="normal" data-i18n="opt_normal">Normal</option>
                <option value="auto_room" data-i18n="opt_auto_room">Auto-Room</option>
              </select>
            </label>
            <label><span data-i18n="lbl_delay">Delay (seconds)</span>
              <input id="delay-input" type="number" value="5" min="0" step="0.5">
            </label>
          </div>
          <div class="control-row">
            <label class="grow"><span data-i18n="lbl_channel_ids">Channel IDs</span>
              <input id="channel-ids" type="text" data-i18n-ph="ph_channel_ids" placeholder="e.g. 123456789 987654321">
            </label>
            <label id="leader-wrap" class="hidden"><span data-i18n="lbl_leader">Leaders</span>
              <input id="leader-count" type="number" value="5" min="1" style="width:90px">
            </label>
          </div>
          <div class="control-row">
            <button id="start-btn" class="btn btn-success grow" type="button">
              <span class="ico" data-icon="play"></span><span data-i18n="btn_start">START</span>
            </button>
            <button id="stop-btn" class="btn btn-danger grow" type="button">
              <span class="ico" data-icon="stop"></span><span data-i18n="btn_stop">STOP</span>
            </button>
          </div>
          <div class="bulk-grid">
            <button class="btn" type="button" data-toggle-field="mute" data-toggle-value="true">
              <span class="ico" data-icon="mic"></span><span data-i18n="btn_mute_all">Mute All</span>
            </button>
            <button class="btn" type="button" data-toggle-field="mute" data-toggle-value="false">
              <span class="ico" data-icon="micOff"></span><span data-i18n="btn_unmute_all">Unmute All</span>
            </button>
            <button class="btn" type="button" data-toggle-field="deaf" data-toggle-value="true">
              <span class="ico" data-icon="deaf"></span><span data-i18n="btn_deaf_all">Deaf All</span>
            </button>
            <button class="btn" type="button" data-toggle-field="deaf" data-toggle-value="false">
              <span class="ico" data-icon="deafOff"></span><span data-i18n="btn_undeaf_all">Undeaf All</span>
            </button>
            <button class="btn" type="button" data-toggle-field="video" data-toggle-value="true">
              <span class="ico" data-icon="cam"></span><span data-i18n="btn_cam_on">Cam On</span>
            </button>
            <button class="btn" type="button" data-toggle-field="video" data-toggle-value="false">
              <span class="ico" data-icon="camOff"></span><span data-i18n="btn_cam_off">Cam Off</span>
            </button>
            <button class="btn" type="button" data-toggle-field="stream" data-toggle-value="true">
              <span class="ico" data-icon="screen"></span><span data-i18n="btn_stream_on">Stream On</span>
            </button>
            <button class="btn" type="button" data-toggle-field="stream" data-toggle-value="false">
              <span class="ico" data-icon="screenOff"></span><span data-i18n="btn_stream_off">Stream Off</span>
            </button>
          </div>
          <div class="control-row" style="margin-top:10px">
            <label class="grow"><span data-i18n="lbl_rename">New nickname</span>
              <input id="rename-input" type="text" data-i18n-ph="ph_rename" placeholder="Enter nickname (reset = default)">
            </label>
            <button id="rename-all-btn" class="btn" type="button">
              <span class="ico" data-icon="user"></span><span data-i18n="btn_rename_all">Rename All</span>
            </button>
          </div>
        </section>

        <section class="panel">
          <div class="panel-head"><h2 data-i18n="chat_all_title">Chat All</h2></div>
          <div class="control-row">
            <label class="grow"><span data-i18n="lbl_channel_id">Channel ID</span>
              <input id="chatall-channel" type="text" data-i18n-ph="ph_text_channel" placeholder="Text channel ID">
            </label>
            <label><span data-i18n="lbl_delay">Delay (seconds)</span>
              <input id="chatall-delay" type="number" value="1" min="0" step="0.1" style="width:110px">
            </label>
          </div>
          <div class="control-row">
            <label class="grow"><span data-i18n="lbl_message">Message</span>
              <textarea id="chatall-message" data-i18n-ph="ph_message" placeholder="Message content..."></textarea>
            </label>
          </div>
          <div class="control-row">
            <button id="chatall-send" class="btn btn-primary btn-block" type="button">
              <span class="ico" data-icon="send"></span><span data-i18n="btn_send_all">Send to All</span>
            </button>
          </div>
        </section>

        <section class="panel">
          <div class="panel-head"><h2 data-i18n="reaction_title">Discord Message Reaction</h2></div>
          <div class="control-row">
            <label class="grow"><span data-i18n="lbl_message_link">Discord message link</span>
              <input id="reaction-link" type="text" autocomplete="off" spellcheck="false" data-i18n-ph="ph_reaction_link" placeholder="https://discord.com/channels/.../.../...">
            </label>
          </div>
          <div class="control-row">
            <button id="reaction-send" class="btn btn-primary btn-block" type="button">
              <span class="spinner hidden" id="reaction-spinner"></span>
              <span class="ico" data-icon="send"></span>
              <span data-i18n="btn_send_reaction">React with first emoji in message</span>
            </button>
          </div>
        </section>

      </aside>
    </main>
    </div>

    <div class="tab-panel" id="panel-tokens" role="tabpanel" aria-labelledby="tab-tokens" tabindex="0" hidden>
      <section class="panel">
        <button class="token-head" id="token-head" type="button" aria-expanded="false" aria-controls="token-body">
          <span class="chevron"><span class="ico" data-icon="chevron"></span></span>
          <h2 data-i18n="token_title">Token Manager</h2>
          <span class="token-count" id="token-count">Managing 0 tokens</span>
        </button>
        <div id="token-body" class="hidden">
          <div id="tokens-health-bar" class="health-bar" aria-live="polite"></div>
          <div id="token-rows" class="token-rows"></div>
          <div id="dead-group" class="dead-group hidden">
            <button class="dead-head" id="dead-head" type="button" aria-expanded="false" aria-controls="dead-body">
              <span class="chevron"><span class="ico" data-icon="chevron"></span></span>
              <span id="dead-title">Non-valid tokens</span>
            </button>
            <div id="dead-body" class="hidden">
              <div id="dead-rows" class="token-rows dead-rows"></div>
              <p class="dead-hint" data-i18n="invalid_tokens_hint">Invalid tokens are kept in dead_tokens.txt for review. Locked tokens stay in the token list but are excluded from launch.</p>
            </div>
          </div>
          <label class="token-edit-label"><span data-i18n="token_edit_hint">Full tokens — one per line</span></label>
          <textarea id="token-textarea" spellcheck="false" data-i18n-ph="ph_tokens" placeholder="One token per line..."></textarea>
          <div class="quickadd-block">
            <span class="field-label" data-i18n="token_quickadd_title">Quick-add tokens</span>
            <textarea id="token-quickadd" spellcheck="false" data-i18n-ph="ph_tokens" placeholder="One token per line..."></textarea>
            <span class="hint" data-i18n="token_quickadd_hint">Paste tokens here (one per line). They are merged into the current list when you add or save.</span>
          </div>
          <div class="token-actions">
            <button id="add-quick-tokens" class="btn btn-add-quick" type="button">
              <span class="ico" data-icon="plus"></span>
              <span data-i18n="btn_add_quick_tokens">Add to list</span>
            </button>
            <button id="filter-tokens" class="btn" type="button">
              <span class="spinner hidden" id="filter-spinner"></span>
              <span class="ico" data-icon="filter"></span>
              <span id="filter-label" data-i18n="btn_filter_tokens">Filter invalid / expired tokens</span>
            </button>
            <button id="save-tokens" class="btn btn-primary" type="button">
              <span class="ico" data-icon="save"></span><span data-i18n="btn_save_tokens">Save Tokens</span>
            </button>
          </div>
        </div>
      </section>

    </div>

    <div class="tab-panel" id="panel-log" role="tabpanel" aria-labelledby="tab-log" tabindex="0" hidden>
        <section class="panel">
          <div class="panel-head">
            <h2 data-i18n="log_title">Log Console</h2>
            <span class="panel-head-actions">
              <button id="download-logs" class="btn btn-ghost btn-sm" type="button" data-i18n-title="title_download_logs" title="Download logs (.txt)">
                <span class="ico" data-icon="download"></span><span data-i18n="btn_download_logs">Download</span>
              </button>
              <button id="clear-logs" class="btn btn-ghost btn-sm" type="button">
                <span class="ico" data-icon="trash"></span><span data-i18n="btn_clear_logs">Clear</span>
              </button>
            </span>
          </div>
          <div id="log-console" class="log-console" role="log" aria-live="polite"></div>
        </section>

    </div>

    <div class="tab-panel" id="panel-settings" role="tabpanel" aria-labelledby="tab-settings" tabindex="0" hidden>
      <div class="bottom-grid">
      <section class="panel" id="settings-panel">
        <div class="panel-head">
          <div>
            <h2 data-i18n="settings_title">Settings</h2>
            <div class="panel-sub" data-i18n="settings_subtitle">Owner, webhook and notifications</div>
          </div>
          <span class="logo-mark"><span class="ico" data-icon="settings"></span></span>
        </div>
        <div class="settings-group">
          <div class="settings-group-title" data-i18n="settings_group_owner">Owner &amp; Webhook</div>
          <label class="settings-field"><span data-i18n="settings_owner">Owner ID</span>
            <input id="settings-owner" type="text" inputmode="numeric" autocomplete="off" data-i18n-ph="ph_snowflake" placeholder="e.g. 123456789012345678">
            <span class="hint" data-i18n="settings_owner_hint">Numeric Discord user ID (snowflake, 17–20 digits). Powers the &lt;!message&gt; echo command and receiving the new tunnel link by DM.</span>
          </label>
          <div class="settings-field">
            <span class="field-label" data-i18n="settings_webhook">Discord Webhook URL</span>
            <span class="webhook-row">
              <input id="settings-webhook" type="password" autocomplete="off" aria-label="Discord Webhook URL" data-i18n-ph="ph_webhook" placeholder="https://discord.com/api/webhooks/...">
              <button id="settings-webhook-clear" class="btn btn-sm hidden" type="button" data-i18n="btn_clear_webhook">Clear webhook</button>
            </span>
            <span class="hint" data-i18n="settings_webhook_hint">Leave the masked value untouched to keep the saved webhook. Delete the content and save to clear it.</span>
            <span class="webhook-status"><span id="settings-webhook-status" class="badge badge-connecting">—</span></span>
          </div>
        </div>
        <div class="settings-group">
          <div class="settings-group-title" data-i18n="settings_group_notify">Notifications &amp; automation</div>
          <label class="switch-row">
            <input id="settings-notify-dm" class="switch-input" type="checkbox">
            <span class="switch-track"></span>
            <span class="switch-text">
              <span class="switch-label" data-i18n="settings_notify_dm">Notify new link via DM</span>
              <span class="switch-hint" data-i18n="settings_notify_dm_hint">Send the new tunnel link to the Owner by direct message when it changes.</span>
            </span>
          </label>
          <label class="switch-row">
            <input id="settings-auto-filter" class="switch-input" type="checkbox">
            <span class="switch-track"></span>
            <span class="switch-text">
              <span class="switch-label" data-i18n="settings_auto_filter">Auto-filter bad tokens on START</span>
              <span class="switch-hint" data-i18n="settings_auto_filter_hint">Remove invalid or expired tokens before starting the bots.</span>
            </span>
          </label>
          <label class="switch-row">
            <input id="settings-enable-tunnel" class="switch-input" type="checkbox">
            <span class="switch-track"></span>
            <span class="switch-text">
              <span class="switch-label" data-i18n="settings_enable_tunnel">Enable tunnel</span>
              <span class="switch-hint" data-i18n="settings_enable_tunnel_hint">Start the Cloudflare tunnel and expose the public dashboard URL.</span>
            </span>
          </label>
          <label class="switch-row">
            <input id="settings-auto-start" class="switch-input" type="checkbox">
            <span class="switch-track"></span>
            <span class="switch-text">
              <span class="switch-label" data-i18n="settings_auto_start">Auto-start bots on boot</span>
              <span class="switch-hint" data-i18n="settings_auto_start_hint">Start the bots automatically when the server starts, using the saved settings.</span>
            </span>
          </label>
        </div>
        <div class="settings-actions">
          <button id="save-settings" class="btn btn-primary" type="button">
            <span class="spinner hidden" id="settings-spinner"></span>
            <span class="ico" data-icon="save"></span>
            <span data-i18n="btn_save_settings">Save Settings</span>
          </button>
        </div>
        <div class="settings-group danger-zone">
          <div class="settings-group-title danger-title" data-i18n="settings_group_danger">Danger zone</div>
          <label class="settings-field"><span data-i18n="lbl_current_password">Current password</span>
            <input id="settings-current-password" type="password" autocomplete="current-password" data-i18n-ph="ph_current_password" placeholder="Current password">
          </label>
          <label class="settings-field"><span data-i18n="lbl_new_password">New password</span>
            <input id="settings-new-password" type="password" autocomplete="new-password" data-i18n-ph="ph_new_password" placeholder="New password">
          </label>
          <div class="danger-actions">
            <button id="change-password" class="btn" type="button">
              <span class="spinner hidden" id="password-spinner"></span>
              <span class="ico" data-icon="key"></span>
              <span data-i18n="btn_change_password">Change password</span>
            </button>
          </div>
          <div class="danger-sub">
            <span class="hint" data-i18n="settings_restart_hint" style="margin-bottom:10px">Restarting the dashboard briefly disconnects bots and the tunnel. This page reconnects automatically.</span>
            <div class="danger-actions" style="margin-top:0">
              <button id="restart-dashboard" class="btn btn-danger" type="button">
                <span class="ico" data-icon="power"></span>
                <span data-i18n="btn_restart_dashboard">Restart dashboard</span>
              </button>
            </div>
          </div>
        </div>
      </section>

        <section class="panel">
          <div class="panel-head">
            <h2 data-i18n="sys_title">System</h2>
            <span class="logo-mark"><span class="ico" data-icon="activity"></span></span>
          </div>
          <div class="system-status">
            <div class="sys-row"><span class="sys-label" data-i18n="sys_uptime">Process uptime</span><span class="sys-value" id="sys-uptime-val">—</span></div>
            <div class="sys-row"><span class="sys-label" data-i18n="sys_load">Load / CPU</span><span class="sys-value" id="sys-load-val">—</span></div>
            <div class="sys-row"><span class="sys-label" data-i18n="sys_ram">RAM used</span><span class="sys-value" id="sys-ram-val">—</span></div>
            <div class="sys-row"><span class="sys-label" data-i18n="sys_disk_free">Disk free</span><span class="sys-value" id="sys-disk-val">—</span></div>
            <div class="sys-row"><span class="sys-label" data-i18n="sys_python">Python version</span><span class="sys-value" id="sys-python-val">—</span></div>
          </div>
        </section>
      </div>
    </div>

  </div>
</div>

<script>
(function(){
  'use strict';

  /* ---------- SVG icons (no emoji) ---------- */
  var SVG_OPEN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">';
  function svg(inner){ return SVG_OPEN + inner + '</svg>'; }
  var ICONS = {
    bot: svg('<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1"/><line x1="9" x2="9.01" y1="13" y2="13"/><line x1="15" x2="15.01" y1="13" y2="13"/>'),
    server: svg('<rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" x2="6.01" y1="6" y2="6"/><line x1="6" x2="6.01" y1="18" y2="18"/>'),
    wifi: svg('<path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" x2="12.01" y1="20" y2="20"/>'),
    volume: svg('<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/>'),
    alert: svg('<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" x2="12" y1="9" y2="13"/><line x1="12" x2="12.01" y1="17" y2="17"/>'),
    play: svg('<polygon points="6 3 20 12 6 21 6 3"/>'),
    stop: svg('<rect x="5" y="5" width="14" height="14" rx="2"/>'),
    mic: svg('<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0"/><line x1="12" y1="19" x2="12" y2="22"/>'),
    micOff: svg('<line x1="2" y1="2" x2="22" y2="22"/><path d="M9 9v3a3 3 0 0 0 4.5 2.6"/><path d="M15 9.3V5a3 3 0 0 0-5.7-1.3"/><path d="M5 10a7 7 0 0 0 10.7 6"/><path d="M19 10v2a7 7 0 0 1-.6 2.8"/><line x1="12" y1="19" x2="12" y2="22"/>'),
    deaf: svg('<path d="M3 14v-3a9 9 0 0 1 18 0v3"/><path d="M21 14v3a2 2 0 0 1-2 2h-1v-7h1a2 2 0 0 1 2 2Z"/><path d="M3 14v3a2 2 0 0 0 2 2h1v-7H5a2 2 0 0 0-2 2Z"/>'),
    deafOff: svg('<line x1="2" y1="2" x2="22" y2="22"/><path d="M3 14v-3a9 9 0 0 1 13.6-7.6"/><path d="M21 11v0"/><path d="M21 14v3a2 2 0 0 1-1.2 1.8"/><path d="M3 14v3a2 2 0 0 0 2 2h1v-7H5a2 2 0 0 0-2 2Z"/>'),
    cam: svg('<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"/><circle cx="12" cy="13" r="3"/>'),
    camOff: svg('<line x1="2" y1="2" x2="22" y2="22"/><path d="M9.5 4h5L17 7h3a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H7"/><path d="M4 7h-.5A1.5 1.5 0 0 0 2 8.5V18a2 2 0 0 0 2 2h11"/><circle cx="12" cy="13" r="3"/>'),
    copy: svg('<rect width="14" height="14" x="8" y="8" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>'),
    logout: svg('<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/>'),
    trash: svg('<path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>'),
    chevron: svg('<path d="m6 9 6 6 6-6"/>'),
    user: svg('<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>'),
    activity: svg('<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>'),
    hash: svg('<line x1="4" x2="20" y1="9" y2="9"/><line x1="4" x2="20" y1="15" y2="15"/><line x1="10" x2="8" y1="3" y2="21"/><line x1="16" x2="14" y1="3" y2="21"/>'),
    globe: svg('<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>'),
    eye: svg('<path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/>'),
    eyeOff: svg('<path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.4 10.4 0 0 1 12 5c7 0 10 7 10 7a13.2 13.2 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.5 13.5 0 0 0 2 12s3 7 10 7a9.7 9.7 0 0 0 5.39-1.61"/><line x1="2" y1="2" x2="22" y2="22"/>'),
    save: svg('<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/>'),
    check: svg('<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>'),
    info: svg('<circle cx="12" cy="12" r="10"/><line x1="12" x2="12" y1="16" y2="12"/><line x1="12" x2="12.01" y1="8" y2="8"/>'),
    key: svg('<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>'),
    move: svg('<path d="M3 5v14"/><path d="M21 12H7"/><path d="m15 18 6-6-6-6"/>'),
    message: svg('<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>'),
    send: svg('<line x1="22" x2="11" y1="2" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/>'),
    smile: svg('<circle cx="12" cy="12" r="10"/><path d="M8 14s1.5 2 4 2 4-2 4-2"/><line x1="9" x2="9.01" y1="9" y2="9"/><line x1="15" x2="15.01" y1="9" y2="9"/>'),
    screen: svg('<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" x2="16" y1="21" y2="21"/><line x1="12" x2="12" y1="17" y2="21"/><path d="m10 8 4 2.5-4 2.5z"/>'),
    screenOff: svg('<line x1="2" y1="2" x2="22" y2="22"/><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" x2="16" y1="21" y2="21"/><line x1="12" x2="12" y1="17" y2="21"/>'),
    filter: svg('<polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/>'),
    settings: svg('<circle cx="12" cy="12" r="3"/><path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/>'),
    refresh: svg('<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>'),
    download: svg('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>'),
    plus: svg('<path d="M5 12h14"/><path d="M12 5v14"/>'),
    close: svg('<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>'),
    power: svg('<path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.77.04"/>')
  };
  var FLAGS = {
    en: '<svg class="flag" viewBox="0 0 60 40" aria-hidden="true"><rect width="60" height="40" fill="#012169"/><path d="M0,0 L60,40 M60,0 L0,40" stroke="#ffffff" stroke-width="8"/><path d="M0,0 L60,40 M60,0 L0,40" stroke="#c8102e" stroke-width="4"/><path d="M30,0 L30,40 M0,20 L60,20" stroke="#ffffff" stroke-width="14"/><path d="M30,0 L30,40 M0,20 L60,20" stroke="#c8102e" stroke-width="8"/></svg>',
    vi: '<svg class="flag" viewBox="0 0 60 40" aria-hidden="true"><rect width="60" height="40" fill="#da251d"/><polygon points="30,10 32.35,16.76 39.51,16.91 33.80,21.24 35.88,28.09 30,24 24.12,28.09 26.20,21.24 20.49,16.91 27.65,16.76" fill="#ffdd00"/></svg>'
  };
  function icon(name){
    return '<span class="ico">' + (ICONS[name] || '') + '</span>';
  }
  function injectAssets(root){
    (root || document).querySelectorAll('[data-icon]').forEach(function(el){
      el.innerHTML = ICONS[el.getAttribute('data-icon')] || '';
    });
    (root || document).querySelectorAll('[data-flag]').forEach(function(el){
      el.innerHTML = FLAGS[el.getAttribute('data-flag')] || '';
    });
  }

  /* ---------- i18n ---------- */
  var I18N = {
    en: {
      login_sub: 'Sign in to manage your voice system',
      ph_password: 'Dashboard password',
      btn_login: 'Login',
      title_show_password: 'Show password',
      title_hide_password: 'Hide password',
      lang_english: 'English',
      lang_vietnamese: 'Tiếng Việt',
      err_wrong_password: 'Incorrect password.',
      err_enter_password: 'Please enter a password.',
      err_connect: 'Cannot connect to the server.',
      err_session_expired: 'Session expired, please log in again.',
      stats_mode: 'Mode', stats_uptime: 'Uptime', stats_tokens: 'Tokens',
      title_copy_tunnel: 'Copy tunnel URL', btn_copy: 'Copy', title_logout: 'Logout', btn_logout: 'Logout',
      stat_total: 'Total Bots', stat_online: 'Online', stat_in_voice: 'In Voice', stat_errors: 'Errors',
      bots_title: 'Bots', no_bots: 'No bots yet',
      btn_select_all: 'Select all', btn_clear_selection: 'Clear selection',
      selected_count: 'Selected {n} nick(s)',
      title_toggle_select: 'Select account', title_inspect: 'View account details',
      inspector_title: 'Account Inspector', inspector_close: 'Close inspector',
      inspector_empty: 'Select an account to view details', inspector_profile: 'Profile',
      inspector_ping: 'Ping', inspector_channel: 'Channel', inspector_guild: 'Server',
      inspector_field_account: 'Account key', inspector_field_username: 'Username',
      inspector_field_display_name: 'Display name', inspector_field_global_name: 'Global name',
      inspector_field_bio: 'Bio', inspector_field_status: 'Status',
      inspector_field_custom_status: 'Custom status', inspector_field_nickname: 'Nickname',
      tab_control: 'Control', tab_tokens: 'Tokens', tab_log: 'Log', tab_settings: 'Settings',
      controls_title: 'Controls',
      lbl_mode: 'Mode', opt_normal: 'Normal', opt_auto_room: 'Auto-Room',
      lbl_channel_ids: 'Channel IDs', ph_channel_ids: 'e.g. 123456789 987654321',
      lbl_delay: 'Delay (seconds)', lbl_leader: 'Leaders',
      btn_start: 'START', btn_stop: 'STOP',
      btn_mute_all: 'Mute All', btn_unmute_all: 'Unmute All', btn_deaf_all: 'Deaf All',
      btn_undeaf_all: 'Undeaf All', btn_cam_on: 'Cam On', btn_cam_off: 'Cam Off',
      btn_stream_on: 'Stream On', btn_stream_off: 'Stream Off',
      lbl_stream: 'Stream', title_toggle_stream: 'Toggle stream',
      lbl_rename: 'New nickname', ph_rename: 'Enter nickname (reset = default)', btn_rename_all: 'Rename All',
      btn_move: 'Move', btn_chat: 'Chat',
      move_title: 'Move to voice channel', move_loading: 'Loading channels...', move_empty: 'No voice channels available.',
      chat_title: 'Send message', lbl_channel_id: 'Channel ID', ph_text_channel: 'Text channel ID',
      lbl_message: 'Message', ph_message: 'Message content...', btn_send: 'Send',
      chat_all_title: 'Chat All', btn_send_all: 'Send to All',
      reaction_title: 'Discord Message Reaction',
      lbl_message_link: 'Discord message link', ph_snowflake: 'e.g. 123456789012345678',
      ph_reaction_link: 'https://discord.com/channels/.../.../...',
      btn_send_reaction: 'React with first emoji in message',
      err_reaction_link_invalid: 'Paste a valid Discord message link.',
      err_reaction_no_emoji: 'That message has no emoji to react with.',
      err_reaction_fetch_failed: 'Could not fetch that message. Check the link and bot permissions.',
      msg_reaction_sent: 'Reacted with {emoji} by {n} bot(s).',
      msg_reaction_none: 'No bots reacted. Check the link and bot permissions.',
      log_title: 'Log Console', btn_clear_logs: 'Clear',
      token_title: 'Token Manager', token_count: 'Managing {n} tokens',
      btn_save_tokens: 'Save Tokens', ph_tokens: 'One token per line...',
      lbl_mic: 'Mic', lbl_deaf: 'Deaf', lbl_cam: 'Cam',
      title_toggle_mute: 'Toggle microphone', title_toggle_deaf: 'Toggle deafen', title_toggle_cam: 'Toggle camera',
      status_voice: 'VOICE', status_ready: 'READY', status_error: 'ERROR', status_connecting: 'CONNECTING',
      mode_idle: 'idle', mode_normal: 'normal', mode_auto_room: 'auto_room',
      msg_enter_channel: 'Enter at least one channel ID.',
      err_enter_nickname: 'Enter a new nickname.',
      err_request_failed: 'Request failed. Please try again.',
      err_server_error: 'Internal Server Error. Please try again.',
      msg_started_normal: 'Started normal mode with {n} channel(s).',
      msg_started_auto: 'Started auto-room mode at lobby {id} with {n} leader(s).',
      msg_stopped: 'All bots stopped.',
      msg_sent_command: '{action}: {n} bot(s).',
      msg_renamed: 'Renamed {n} bot(s).',
      msg_no_bots: 'No bots affected.',
      msg_moved: 'Moved {n} bot(s).',
      msg_chat_sent: 'Message sent.',
      msg_chat_all_sent: 'Sent by {n} bot(s).',
      err_enter_message: 'Enter a message.',
      err_enter_channel_id: 'Enter a text channel ID.',
      msg_not_logged_in: 'Not logged in',
      msg_copied: 'Tunnel URL copied.', msg_copy_failed: 'Could not copy the URL.',
      msg_tokens_saved: 'Saved {n} tokens.', msg_logs_cleared: 'Logs cleared.',
      msg_saved: 'Saved successfully.',
      confirm_title: 'Confirm action',
      confirm_stop_msg: 'Stop all bots and disconnect them from voice channels?',
      confirm_save_tokens_msg: 'Save tokens to the file? The old content will be backed up to tokens.txt.bak.',
      confirm_rename_all_msg: 'Rename all online bots?',
      btn_confirm: 'Confirm', btn_cancel: 'Cancel',
      title_clear_logs: 'Clear logs',
      settings_title: 'Settings',
      settings_subtitle: 'Owner, webhook and notifications',
      settings_group_owner: 'Owner & Webhook',
      settings_owner: 'Owner ID',
      settings_owner_hint: 'Numeric Discord user ID (snowflake, 17–20 digits). Powers the <!message> echo command and receiving the new tunnel link by DM.',
      settings_webhook: 'Discord Webhook URL',
      settings_webhook_hint: 'Leave the masked value untouched to keep the saved webhook. Delete the content and save to clear it.',
      settings_webhook_saved: 'Webhook saved',
      settings_webhook_none: 'No webhook saved',
      btn_clear_webhook: 'Clear webhook',
      ph_webhook: 'https://discord.com/api/webhooks/...',
      settings_group_notify: 'Notifications & automation',
      settings_notify_dm: 'Notify new link via DM',
      settings_notify_dm_hint: 'Send the new tunnel link to the Owner by direct message when it changes.',
      settings_auto_filter: 'Auto-filter bad tokens on START',
      settings_auto_filter_hint: 'Remove invalid or expired tokens before starting the bots.',
      btn_save_settings: 'Save Settings',
      msg_settings_saved: 'Settings saved.',
      err_settings_save: 'Could not save settings. Please try again.',
      err_owner_id_invalid: 'Owner ID must be 17–20 digits (or empty).',
      btn_filter_tokens: 'Filter invalid / expired tokens',
      filter_running: 'Filtering tokens…',
      confirm_filter_msg: 'Check all tokens now? Invalid or expired tokens will be removed from the list and moved to dead_tokens.txt. Locked tokens are kept in the list but excluded from launch. Tokens that could not be checked due to network errors will be kept.',
      msg_filter_done: 'Filter done: {valid} valid, {invalid} invalid removed, {locked} locked kept, {unknown} unknown kept.',
      health_total: 'Total', health_valid: 'Valid', health_invalid: 'Invalid',
      health_unknown: 'Unknown', health_unchecked: 'Unchecked', health_locked: 'Locked',
      health_last_checked: 'Last checked',
      invalid_tokens_title: 'Invalid tokens ({n})',
      nonvalid_tokens_title: 'Non-valid tokens ({n})',
      invalid_tokens_hint: 'Invalid tokens are kept in dead_tokens.txt for review. Locked tokens stay in the token list but are excluded from launch.',
      token_empty: 'No tokens yet.',
      token_edit_hint: 'Full tokens — one per line',
      settings_enable_tunnel: 'Enable tunnel',
      settings_enable_tunnel_hint: 'Start the Cloudflare tunnel and expose the public dashboard URL.',
      settings_auto_start: 'Auto-start bots on boot',
      settings_auto_start_hint: 'Start the bots automatically when the server starts, using the saved settings.',
      title_restart_tunnel: 'Restart tunnel',
      btn_restart_tunnel: 'Restart tunnel',
      msg_tunnel_restarted: 'Tunnel restarted. The new link will be sent via webhook/DM.',
      err_tunnel_restart_failed: 'Could not restart the tunnel. Please try again.',
      settings_group_danger: 'Danger zone',
      lbl_current_password: 'Current password',
      lbl_new_password: 'New password',
      ph_current_password: 'Current password',
      ph_new_password: 'New password',
      btn_change_password: 'Change password',
      msg_password_changed: 'Password changed successfully.',
      err_current_password_wrong: 'Current password is incorrect.',
      err_password_change_failed: 'Could not change the password. Please try again.',
      err_enter_current_password: 'Enter the current password.',
      err_enter_new_password: 'Enter a new password.',
      settings_restart_hint: 'Restarting the dashboard briefly disconnects bots and the tunnel. This page reconnects automatically.',
      btn_restart_dashboard: 'Restart dashboard',
      confirm_restart_msg: 'Restart the dashboard server? Bots and the tunnel will disconnect briefly, and this page will reconnect automatically.',
      msg_server_restarting: 'Server is restarting…',
      msg_restart_started: 'Dashboard restart requested. Reconnecting…',
      err_restart_failed: 'Could not restart the dashboard. Please try again.',
      sys_title: 'System',
      sys_uptime: 'Process uptime',
      sys_load: 'Load / CPU',
      sys_ram: 'RAM used',
      sys_disk_free: 'Disk free',
      sys_python: 'Python version',
      btn_download_logs: 'Download',
      title_download_logs: 'Download logs (.txt)',
      msg_logs_downloaded: 'Log file downloaded.',
      err_logs_empty: 'No logs to download yet.',
      token_quickadd_title: 'Quick-add tokens',
      token_quickadd_hint: 'Paste tokens here (one per line). They are merged into the current list when you add or save.',
      btn_add_quick_tokens: 'Add to list',
      msg_tokens_added: 'Added {n} token(s) to the list.',
      err_quickadd_empty: 'Paste at least one token into the quick-add box.',
      edit_profile_title: 'Edit profile',
      edit_avatar_label: 'Avatar',
      btn_choose_image: 'Choose image',
      btn_save_avatar: 'Save avatar',
      btn_save_bio: 'Save bio',
      btn_save_status: 'Save status',
      ph_custom_status: 'Custom status (optional)',
      status_online: 'Online', status_idle: 'Idle',
      status_dnd: 'Do Not Disturb', status_invisible: 'Invisible',
      saving_label: 'Saving…',
      err_avatar_no_file: 'Choose an image first.',
      err_avatar_too_large: 'Image is too large (max 8MB)',
      err_avatar_format: 'Unsupported image format',
      err_avatar_read_failed: 'Could not read the selected image.',
      err_profile_save: 'Could not save profile changes. Please try again.',
      err_profile_rate_limited: 'Too many requests. Please wait a moment and try again.',
      msg_profile_avatar_saved: 'Avatar updated.',
      msg_profile_bio_saved: 'Bio updated.',
      msg_profile_status_saved: 'Status updated.',
      confirm_edit_avatar_msg: 'Update the avatar for this account?',
      confirm_edit_bio_msg: 'Save the new bio for this account?',
      confirm_edit_status_msg: 'Save the new status for this account?'
    },
    vi: {
      login_sub: 'Đăng nhập để quản lý hệ thống voice',
      ph_password: 'Mật khẩu dashboard',
      btn_login: 'Đăng nhập',
      title_show_password: 'Hiện mật khẩu',
      title_hide_password: 'Ẩn mật khẩu',
      lang_english: 'English',
      lang_vietnamese: 'Tiếng Việt',
      err_wrong_password: 'Sai mật khẩu.',
      err_enter_password: 'Vui lòng nhập mật khẩu.',
      err_connect: 'Không kết nối được server.',
      err_session_expired: 'Phiên đăng nhập đã hết hạn, vui lòng đăng nhập lại.',
      stats_mode: 'Chế độ', stats_uptime: 'Thời gian chạy', stats_tokens: 'Tổng Token',
      title_copy_tunnel: 'Copy URL tunnel', btn_copy: 'Copy', title_logout: 'Đăng xuất', btn_logout: 'Đăng xuất',
      stat_total: 'Tổng số Bot', stat_online: 'Online', stat_in_voice: 'Trong Voice', stat_errors: 'Lỗi',
      bots_title: 'Bot', no_bots: 'Chưa có bot nào',
      btn_select_all: 'Chọn tất cả', btn_clear_selection: 'Bỏ chọn',
      selected_count: 'Đã chọn {n} nick',
      title_toggle_select: 'Chọn tài khoản', title_inspect: 'Xem chi tiết tài khoản',
      inspector_title: 'Thông tin tài khoản', inspector_close: 'Đóng thông tin',
      inspector_empty: 'Chọn một nick để xem chi tiết', inspector_profile: 'Hồ sơ',
      inspector_ping: 'Ping', inspector_channel: 'Kênh', inspector_guild: 'Server',
      inspector_field_account: 'Mã tài khoản', inspector_field_username: 'Tên đăng nhập',
      inspector_field_display_name: 'Tên hiển thị', inspector_field_global_name: 'Tên toàn cục',
      inspector_field_bio: 'Tiểu sử', inspector_field_status: 'Trạng thái',
      inspector_field_custom_status: 'Trạng thái tùy chỉnh', inspector_field_nickname: 'Nickname',
      tab_control: 'Điều khiển', tab_tokens: 'Token', tab_log: 'Nhật ký', tab_settings: 'Cài đặt',
      controls_title: 'Điều khiển',
      lbl_mode: 'Chế độ', opt_normal: 'Normal', opt_auto_room: 'Auto-Room',
      lbl_channel_ids: 'Channel IDs', ph_channel_ids: 'VD: 123456789 987654321',
      lbl_delay: 'Delay (giây)', lbl_leader: 'Số leader',
      btn_start: 'START', btn_stop: 'STOP',
      btn_mute_all: 'Tắt Mic', btn_unmute_all: 'Bật Mic', btn_deaf_all: 'Tắt Tai Nghe',
      btn_undeaf_all: 'Bật Tai Nghe', btn_cam_on: 'Bật Cam', btn_cam_off: 'Tắt Cam',
      btn_stream_on: 'Bật Stream', btn_stream_off: 'Tắt Stream',
      lbl_stream: 'Luồng', title_toggle_stream: 'Bật/tắt phát trực tiếp',
      lbl_rename: 'Nickname mới', ph_rename: 'Nhập nickname (reset = mặc định)', btn_rename_all: 'Đổi tên tất cả',
      btn_move: 'Di chuyển', btn_chat: 'Chat',
      move_title: 'Di chuyển tới voice channel', move_loading: 'Đang tải danh sách kênh...', move_empty: 'Không có voice channel khả dụng.',
      chat_title: 'Gửi tin nhắn', lbl_channel_id: 'ID kênh', ph_text_channel: 'ID kênh văn bản',
      lbl_message: 'Nội dung', ph_message: 'Nội dung tin nhắn...', btn_send: 'Gửi',
      chat_all_title: 'Chat All', btn_send_all: 'Gửi tất cả',
      reaction_title: 'Reaction Tin Nhắn Discord',
      lbl_message_link: 'Link tin nhắn Discord', ph_snowflake: 'VD: 123456789012345678',
      ph_reaction_link: 'https://discord.com/channels/.../.../...',
      btn_send_reaction: 'Thả emoji đầu tiên trong tin nhắn',
      err_reaction_link_invalid: 'Dán link tin nhắn Discord hợp lệ.',
      err_reaction_no_emoji: 'Tin nhắn đó không có emoji nào để thả.',
      err_reaction_fetch_failed: 'Không lấy được tin nhắn đó. Kiểm tra lại link và quyền của bot.',
      msg_reaction_sent: 'Đã thả {emoji} bằng {n} bot.',
      msg_reaction_none: 'Không có bot nào thả reaction. Kiểm tra lại link và quyền của bot.',
      log_title: 'Log Console', btn_clear_logs: 'Xóa log',
      token_title: 'Quản lý Token', token_count: 'Đang quản lý {n} tokens',
      btn_save_tokens: 'Lưu Token', ph_tokens: 'Mỗi dòng một token...',
      lbl_mic: 'Mic', lbl_deaf: 'Tai nghe', lbl_cam: 'Cam',
      title_toggle_mute: 'Bật/tắt mic', title_toggle_deaf: 'Bật/tắt tai nghe', title_toggle_cam: 'Bật/tắt camera',
      status_voice: 'VOICE', status_ready: 'SẴN SÀNG', status_error: 'LỖI', status_connecting: 'ĐANG KẾT NỐI',
      mode_idle: 'chờ', mode_normal: 'normal', mode_auto_room: 'auto_room',
      msg_enter_channel: 'Nhập ít nhất một channel ID.',
      err_enter_nickname: 'Nhập nickname mới.',
      err_request_failed: 'Yêu cầu thất bại, vui lòng thử lại.',
      err_server_error: 'Lỗi máy chủ (500). Vui lòng thử lại.',
      msg_started_normal: 'Đã bắt đầu chế độ normal với {n} channel.',
      msg_started_auto: 'Đã bắt đầu chế độ auto_room tại lobby {id} với {n} leader.',
      msg_stopped: 'Đã dừng tất cả bots.',
      msg_sent_command: '{action}: {n} bot.',
      msg_renamed: 'Đã đổi tên {n} bot.',
      msg_no_bots: 'Không có bot nào bị ảnh hưởng.',
      msg_moved: 'Đã di chuyển {n} bot.',
      msg_chat_sent: 'Đã gửi tin nhắn.',
      msg_chat_all_sent: 'Đã gửi bằng {n} bot.',
      err_enter_message: 'Nhập nội dung tin nhắn.',
      err_enter_channel_id: 'Nhập ID kênh văn bản.',
      msg_not_logged_in: 'Chưa đăng nhập',
      msg_copied: 'Đã copy tunnel URL.', msg_copy_failed: 'Không copy được URL.',
      msg_tokens_saved: 'Đã lưu {n} tokens.', msg_logs_cleared: 'Đã xóa log.',
      msg_saved: 'Đã lưu thành công.',
      confirm_title: 'Xác nhận hành động',
      confirm_stop_msg: 'Dừng toàn bộ bot và ngắt kết nối khỏi voice?',
      confirm_save_tokens_msg: 'Lưu tokens vào file? Nội dung cũ sẽ được sao lưu vào tokens.txt.bak.',
      confirm_rename_all_msg: 'Đổi tên toàn bộ bot đang online?',
      btn_confirm: 'Xác nhận', btn_cancel: 'Hủy',
      title_clear_logs: 'Xóa log',
      settings_title: 'Cài đặt',
      settings_subtitle: 'Owner, webhook và thông báo',
      settings_group_owner: 'Owner & Webhook',
      settings_owner: 'ID Owner',
      settings_owner_hint: 'ID người dùng Discord dạng số (snowflake, 17–20 chữ số). Dùng cho lệnh echo <!message> và nhận link tunnel mới qua DM.',
      settings_webhook: 'URL Webhook Discord',
      settings_webhook_hint: 'Giữ nguyên giá trị đã che để giữ webhook đã lưu. Xóa nội dung rồi lưu để xóa webhook.',
      settings_webhook_saved: 'Đã lưu webhook',
      settings_webhook_none: 'Chưa lưu webhook',
      btn_clear_webhook: 'Xóa webhook',
      ph_webhook: 'https://discord.com/api/webhooks/...',
      settings_group_notify: 'Thông báo & tự động hóa',
      settings_notify_dm: 'Thông báo link mới qua DM',
      settings_notify_dm_hint: 'Gửi link tunnel mới cho Owner qua tin nhắn trực tiếp khi link thay đổi.',
      settings_auto_filter: 'Tự động lọc token lỗi khi START',
      settings_auto_filter_hint: 'Loại bỏ token không hợp lệ hoặc hết hạn trước khi khởi động bot.',
      btn_save_settings: 'Lưu cài đặt',
      msg_settings_saved: 'Đã lưu cài đặt.',
      err_settings_save: 'Không lưu được cài đặt. Vui lòng thử lại.',
      err_owner_id_invalid: 'ID Owner phải gồm 17–20 chữ số (hoặc để trống).',
      btn_filter_tokens: 'Lọc token lỗi hết hạn',
      filter_running: 'Đang lọc token…',
      confirm_filter_msg: 'Kiểm tra toàn bộ token ngay? Token không hợp lệ hoặc hết hạn sẽ bị loại khỏi danh sách và chuyển vào dead_tokens.txt. Token bị khóa được giữ trong danh sách nhưng không dùng để khởi động. Token không kiểm tra được do lỗi mạng sẽ được giữ lại.',
      msg_filter_done: 'Đã lọc xong: {valid} hợp lệ, {invalid} lỗi đã loại, {locked} bị khóa được giữ lại, {unknown} không rõ được giữ lại.',
      health_total: 'Tổng', health_valid: 'Hợp lệ', health_invalid: 'Không hợp lệ',
      health_unknown: 'Chưa rõ', health_unchecked: 'Chưa kiểm tra', health_locked: 'Bị khóa',
      health_last_checked: 'Kiểm tra cuối',
      invalid_tokens_title: 'Token không hợp lệ ({n})',
      nonvalid_tokens_title: 'Token lỗi / bị khóa ({n})',
      invalid_tokens_hint: 'Token không hợp lệ được giữ trong dead_tokens.txt để xem lại. Token bị khóa vẫn nằm trong danh sách nhưng không dùng để khởi động.',
      token_empty: 'Chưa có token nào.',
      token_edit_hint: 'Token đầy đủ — mỗi dòng một token',
      settings_enable_tunnel: 'Bật tunnel',
      settings_enable_tunnel_hint: 'Khởi động tunnel Cloudflare và mở URL dashboard công khai.',
      settings_auto_start: 'Tự động khởi động bot',
      settings_auto_start_hint: 'Tự động chạy bot khi server khởi động, dùng cấu hình đã lưu.',
      title_restart_tunnel: 'Khởi động lại tunnel',
      btn_restart_tunnel: 'Khởi động lại tunnel',
      msg_tunnel_restarted: 'Đã khởi động lại tunnel. Link mới sẽ được gửi qua webhook/DM.',
      err_tunnel_restart_failed: 'Không khởi động lại được tunnel. Vui lòng thử lại.',
      settings_group_danger: 'Vùng nguy hiểm',
      lbl_current_password: 'Mật khẩu hiện tại',
      lbl_new_password: 'Mật khẩu mới',
      ph_current_password: 'Mật khẩu hiện tại',
      ph_new_password: 'Mật khẩu mới',
      btn_change_password: 'Đổi mật khẩu',
      msg_password_changed: 'Đã đổi mật khẩu thành công.',
      err_current_password_wrong: 'Mật khẩu hiện tại không đúng.',
      err_password_change_failed: 'Không đổi được mật khẩu. Vui lòng thử lại.',
      err_enter_current_password: 'Nhập mật khẩu hiện tại.',
      err_enter_new_password: 'Nhập mật khẩu mới.',
      settings_restart_hint: 'Khởi động lại dashboard sẽ ngắt bot và tunnel trong giây lát. Trang này sẽ tự kết nối lại.',
      btn_restart_dashboard: 'Khởi động lại dashboard',
      confirm_restart_msg: 'Khởi động lại dashboard server? Bot và tunnel sẽ bị ngắt trong giây lát, trang này sẽ tự kết nối lại.',
      msg_server_restarting: 'Server đang khởi động lại…',
      msg_restart_started: 'Đã yêu cầu khởi động lại dashboard. Đang kết nối lại…',
      err_restart_failed: 'Không khởi động lại được dashboard. Vui lòng thử lại.',
      sys_title: 'Hệ thống',
      sys_uptime: 'Uptime tiến trình',
      sys_load: 'Load / CPU',
      sys_ram: 'RAM đã dùng',
      sys_disk_free: 'Ổ đĩa trống',
      sys_python: 'Phiên bản Python',
      btn_download_logs: 'Tải log',
      title_download_logs: 'Tải log (.txt)',
      msg_logs_downloaded: 'Đã tải file log.',
      err_logs_empty: 'Chưa có log nào để tải.',
      token_quickadd_title: 'Thêm token nhanh',
      token_quickadd_hint: 'Dán token vào đây (mỗi dòng một token). Token sẽ được gộp vào danh sách hiện tại khi bấm Thêm hoặc Lưu.',
      btn_add_quick_tokens: 'Thêm vào danh sách',
      msg_tokens_added: 'Đã thêm {n} token vào danh sách.',
      err_quickadd_empty: 'Dán ít nhất một token vào ô thêm token nhanh.',
      edit_profile_title: 'Chỉnh hồ sơ',
      edit_avatar_label: 'Ảnh đại diện',
      btn_choose_image: 'Chọn ảnh',
      btn_save_avatar: 'Lưu avatar',
      btn_save_bio: 'Lưu bio',
      btn_save_status: 'Lưu trạng thái',
      ph_custom_status: 'Trạng thái tùy chỉnh (không bắt buộc)',
      status_online: 'Online', status_idle: 'Ở chế độ chờ',
      status_dnd: 'Không làm phiền', status_invisible: 'Ẩn',
      saving_label: 'Đang lưu…',
      err_avatar_no_file: 'Chọn ảnh trước khi lưu.',
      err_avatar_too_large: 'Ảnh quá lớn (tối đa 8MB)',
      err_avatar_format: 'Định dạng ảnh không hỗ trợ',
      err_avatar_read_failed: 'Không đọc được ảnh đã chọn.',
      err_profile_save: 'Không lưu được thay đổi hồ sơ. Vui lòng thử lại.',
      err_profile_rate_limited: 'Thao tác quá nhanh. Vui lòng đợi một lát rồi thử lại.',
      msg_profile_avatar_saved: 'Đã cập nhật ảnh đại diện.',
      msg_profile_bio_saved: 'Đã cập nhật tiểu sử.',
      msg_profile_status_saved: 'Đã cập nhật trạng thái.',
      confirm_edit_avatar_msg: 'Cập nhật ảnh đại diện cho tài khoản này?',
      confirm_edit_bio_msg: 'Lưu tiểu sử mới cho tài khoản này?',
      confirm_edit_status_msg: 'Lưu trạng thái mới cho tài khoản này?'
    }
  };
  var lang = localStorage.getItem('mgl_lang') === 'vi' ? 'vi' : 'en';
  function t(key){
    var table = I18N[lang] || I18N.en;
    return table[key] || I18N.en[key] || key;
  }
  function tOr(key, fallback){
    var table = I18N[lang] || I18N.en;
    return table[key] || I18N.en[key] || fallback;
  }

  function $(id){ return document.getElementById(id); }
  function esc(value){
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, function(ch){
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];
    });
  }

  /* ---------- Elements ---------- */
  var loginScreen = $('login-screen'), dashboard = $('dashboard');
  var passwordInput = $('password-input'), loginBtn = $('login-btn'), loginError = $('login-error');
  var passwordToggle = $('password-toggle');
  var statTotal = $('stat-total'), statOnline = $('stat-online'), statVoice = $('stat-voice');
  var statErrors = $('stat-errors'), statErrorsCard = $('stat-errors-card');
  var statMode = $('stat-mode'), statUptime = $('stat-uptime'), statTokens = $('stat-tokens');
  var tunnelLabel = $('tunnel-url'), copyBtn = $('copy-tunnel'), logoutBtn = $('logout-btn');
  var modeSelect = $('mode-select'), channelIdsInput = $('channel-ids'), delayInput = $('delay-input');
  var leaderWrap = $('leader-wrap'), leaderCountInput = $('leader-count');
  var startBtn = $('start-btn'), stopBtn = $('stop-btn');
  var renameInput = $('rename-input'), renameAllBtn = $('rename-all-btn');
  var botsGrid = $('bots-grid'), botsCount = $('bots-count'), botEmpty = $('bot-empty');
  var selectAllBtn = $('select-all-btn'), clearSelectionBtn = $('clear-selection-btn'), selectedCount = $('selected-count');
  var inspectorPanel = $('inspector-panel'), inspectorBody = $('inspector-body'), inspectorClose = $('inspector-close');
  var logConsole = $('log-console'), clearLogsBtn = $('clear-logs');
  var tokenHead = $('token-head'), tokenBody = $('token-body'), tokenTextarea = $('token-textarea');
  var saveTokensBtn = $('save-tokens'), tokenCount = $('token-count');
  var tokensHealthBar = $('tokens-health-bar'), tokensHealthShort = $('tokens-health-short');
  var tokenRowsEl = $('token-rows');
  var deadGroup = $('dead-group'), deadHead = $('dead-head'), deadBody = $('dead-body');
  var deadTitle = $('dead-title'), deadRowsEl = $('dead-rows');
  var filterTokensBtn = $('filter-tokens'), filterSpinner = $('filter-spinner'), filterLabel = $('filter-label');
  var settingsOwnerInput = $('settings-owner'), settingsWebhookInput = $('settings-webhook');
  var webhookClearBtn = $('settings-webhook-clear'), webhookStatusEl = $('settings-webhook-status');
  var notifyDmToggle = $('settings-notify-dm'), autoFilterToggle = $('settings-auto-filter');
  var saveSettingsBtn = $('save-settings'), settingsSpinner = $('settings-spinner');
  var enableTunnelToggle = $('settings-enable-tunnel'), autoStartToggle = $('settings-auto-start');
  var currentPwInput = $('settings-current-password'), newPwInput = $('settings-new-password');
  var changePwBtn = $('change-password'), pwSpinner = $('password-spinner');
  var restartDashboardBtn = $('restart-dashboard'), restartBanner = $('restart-banner');
  var restartTunnelBtn = $('restart-tunnel'), tunnelRestartSpinner = $('tunnel-restart-spinner');
  var tunnelRestartIcon = $('tunnel-restart-icon');
  var downloadLogsBtn = $('download-logs');
  var quickAddTextarea = $('token-quickadd'), addQuickBtn = $('add-quick-tokens');
  var sysUptimeVal = $('sys-uptime-val'), sysLoadVal = $('sys-load-val'), sysRamVal = $('sys-ram-val');
  var sysDiskVal = $('sys-disk-val'), sysPythonVal = $('sys-python-val');
  var toastContainer = $('toast-container');
  var confirmModal = $('confirm-modal'), confirmTitle = $('confirm-title'), confirmMessage = $('confirm-message');
  var confirmOk = $('confirm-ok'), confirmCancel = $('confirm-cancel');
  var moveModal = $('move-modal'), moveChannels = $('move-channels'), moveCancel = $('move-cancel');
  var chatModal = $('chat-modal'), chatChannel = $('chat-channel'), chatMessage = $('chat-message');
  var chatCancel = $('chat-cancel'), chatSend = $('chat-send');
  var chatAllChannel = $('chatall-channel'), chatAllMessage = $('chatall-message');
  var chatAllDelay = $('chatall-delay'), chatAllSend = $('chatall-send');
  var reactionLink = $('reaction-link');
  var reactionSend = $('reaction-send'), reactionSpinner = $('reaction-spinner');

  var TOKEN_KEY = 'mgl_dashboard_token';
  var CHAT_CHANNEL_KEY = 'mgl_chat_channel';
  var token = localStorage.getItem(TOKEN_KEY) || '';
  var ws = null, wsRetryTimer = null, authFailed = false;
  var baseUptime = 0, baseUptimeStamp = Date.now();
  var lastSummary = null, lastTokenCount = 0, loginErrorKey = '';
  var lastBots = [];
  var selectedAccounts = new Set();
  var inspectorAccountKey = null;
  var inspectorDrafts = {};
  var profileSaving = {};
  var EDIT_STATUS_OPTIONS = ['online', 'idle', 'dnd', 'invisible'];
  var ALLOWED_AVATAR_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'];
  var MAX_AVATAR_BYTES = 8 * 1024 * 1024;
  var moveBotId = '', chatBotId = '';
  var lastHealth = null;
  var lastTokenItems = [];
  var tokenStatusByMasked = {};
  var DEAD_TOKENS_KEY = 'mgl_dead_tokens';
  var LOCKED_TOKENS_KEY = 'mgl_locked_tokens';
  var deadTokens = loadDeadTokens();
  var lockedTokens = loadLockedTokens();
  var settingsMasked = '', webhookSet = false;
  var lastSystemStatus = null;
  var restarting = false, restartBannerTimer = null;

  /* ---------- Toast ---------- */
  function toast(message, type){
    var el = document.createElement('div');
    el.className = 'toast ' + (type || 'info');
    el.setAttribute('role', 'status');
    el.innerHTML = icon(type === 'success' ? 'check' : (type === 'error' ? 'alert' : 'info'))
      + '<span>' + esc(message) + '</span>';
    el.addEventListener('click', function(){ el.remove(); });
    toastContainer.appendChild(el);
    setTimeout(function(){ el.remove(); }, 4000);
  }

  /* ---------- Confirm dialog ---------- */
  var confirmResolve = null, lastFocused = null;
  function askConfirm(messageKey){
    return new Promise(function(resolve){
      confirmResolve = resolve;
      lastFocused = document.activeElement;
      confirmTitle.textContent = t('confirm_title');
      confirmMessage.textContent = t(messageKey);
      confirmOk.textContent = t('btn_confirm');
      confirmCancel.textContent = t('btn_cancel');
      confirmModal.classList.remove('hidden');
      confirmOk.focus();
    });
  }
  function closeConfirm(result){
    if (confirmModal.classList.contains('hidden')) { return; }
    confirmModal.classList.add('hidden');
    if (lastFocused && lastFocused.focus) { lastFocused.focus(); }
    if (confirmResolve) { confirmResolve(result); confirmResolve = null; }
  }
  confirmOk.addEventListener('click', function(){ closeConfirm(true); });
  confirmCancel.addEventListener('click', function(){ closeConfirm(false); });
  confirmModal.addEventListener('click', function(event){
    if (event.target === confirmModal) { closeConfirm(false); }
  });
  document.addEventListener('keydown', function(event){
    if (event.key !== 'Escape') { return; }
    closeConfirm(false);
    closeModal(moveModal);
    closeModal(chatModal);
  });

  /* ---------- i18n apply ---------- */
  function setLoginError(key){
    loginErrorKey = key || '';
    loginError.textContent = loginErrorKey ? t(loginErrorKey) : '';
  }
  function setTokenCount(count){
    lastTokenCount = count || 0;
    tokenCount.textContent = t('token_count').replace('{n}', lastTokenCount);
  }
  function applyLanguage(){
    document.documentElement.lang = lang;
    document.querySelectorAll('[data-i18n]').forEach(function(el){
      el.textContent = t(el.getAttribute('data-i18n'));
    });
    document.querySelectorAll('[data-i18n-ph]').forEach(function(el){
      el.setAttribute('placeholder', t(el.getAttribute('data-i18n-ph')));
    });
    document.querySelectorAll('[data-i18n-title]').forEach(function(el){
      el.setAttribute('title', t(el.getAttribute('data-i18n-title')));
    });
    document.querySelectorAll('.lang-btn').forEach(function(btn){
      var active = btn.getAttribute('data-lang') === lang;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    updatePasswordToggle();
    if (loginErrorKey) { loginError.textContent = t(loginErrorKey); }
    setTokenCount(lastTokenCount);
    if (lastSummary) { renderSummary(lastSummary); }
    if (lastHealth) { renderTokensHealth(lastHealth); }
    renderTokenRows();
    renderNonValidGroup();
    renderWebhookStatus();
    updateSelectionVisuals();
    renderInspector();
  }
  document.addEventListener('click', function(event){
    var btn = event.target.closest('.lang-btn');
    if (!btn) { return; }
    lang = btn.getAttribute('data-lang') === 'vi' ? 'vi' : 'en';
    localStorage.setItem('mgl_lang', lang);
    applyLanguage();
  });

  /* ---------- Password toggle ---------- */
  function updatePasswordToggle(){
    var visible = passwordInput.type === 'text';
    passwordToggle.setAttribute('title', t(visible ? 'title_hide_password' : 'title_show_password'));
    passwordToggle.setAttribute('aria-label', t(visible ? 'title_hide_password' : 'title_show_password'));
    passwordToggle.querySelector('.ico').innerHTML = visible ? ICONS.eyeOff : ICONS.eye;
  }
  passwordToggle.addEventListener('click', function(){
    passwordInput.type = passwordInput.type === 'password' ? 'text' : 'password';
    updatePasswordToggle();
    passwordInput.focus();
  });

  /* ---------- API ---------- */
  function api(path, method, body){
    var headers = {};
    if (body !== null && body !== undefined) { headers['Content-Type'] = 'application/json'; }
    if (token) { headers['Authorization'] = 'Bearer ' + token; }
    return fetch(path, {
      method: method || 'POST',
      headers: headers,
      body: (body !== null && body !== undefined) ? JSON.stringify(body) : undefined
    }).then(function(res){
      if (res.status === 401) { doLogout(); return null; }
      return res.json().catch(function(){ return null; });
    }).catch(function(){ return null; });
  }
  function apiWithStatus(path, method, body){
    var headers = {};
    if (body !== null && body !== undefined) { headers['Content-Type'] = 'application/json'; }
    if (token) { headers['Authorization'] = 'Bearer ' + token; }
    return fetch(path, {
      method: method || 'POST',
      headers: headers,
      body: (body !== null && body !== undefined) ? JSON.stringify(body) : undefined
    }).then(function(res){
      if (res.status === 401) { doLogout(); return {status: 401, data: null}; }
      return res.json().then(function(data){
        return {status: res.status, data: data};
      }).catch(function(){
        return {status: res.status, data: null};
      });
    }).catch(function(){
      return {status: 0, data: null};
    });
  }

  /* ---------- Login / logout ---------- */
  function doLogin(){
    setLoginError('');
    var password = passwordInput.value;
    if (!password) { setLoginError('err_enter_password'); return; }
    loginBtn.disabled = true;
    fetch('/api/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: password})
    }).then(function(res){
      if (!res.ok) { setLoginError('err_wrong_password'); return null; }
      return res.json();
    }).then(function(data){
      if (!data) { return; }
      token = data.token;
      localStorage.setItem(TOKEN_KEY, token);
      authFailed = false;
      showDashboard();
      connectWS();
      refreshStatus();
    }).catch(function(){
      setLoginError('err_connect');
    }).then(function(){
      loginBtn.disabled = false;
    });
  }
  function doLogout(){
    token = '';
    localStorage.removeItem(TOKEN_KEY);
    authFailed = true;
    hideRestartBanner();
    if (ws) { try { ws.close(); } catch (err) {} ws = null; }
    if (wsRetryTimer) { clearTimeout(wsRetryTimer); wsRetryTimer = null; }
    passwordInput.value = '';
    setLoginError('');
    showLogin();
  }
  loginBtn.addEventListener('click', doLogin);
  passwordInput.addEventListener('keydown', function(event){
    if (event.key === 'Enter') { doLogin(); }
  });
  logoutBtn.addEventListener('click', doLogout);

  function showLogin(){
    loginScreen.classList.remove('hidden');
    dashboard.classList.add('hidden');
  }
  function showDashboard(){
    loginScreen.classList.add('hidden');
    dashboard.classList.remove('hidden');
    loadSettings();
    if (typeof tabPanels !== 'undefined' && tabPanels.tokens && !tabPanels.tokens.hidden) { loadTokens(); }
  }
  function isTokenExpired(jwt){
    try {
      var payload = JSON.parse(atob(jwt.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
      return payload.exp ? payload.exp * 1000 <= Date.now() : false;
    } catch (err) {
      return true;
    }
  }

  /* ---------- WebSocket ---------- */
  function connectWS(){
    if (!token) { return; }
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) { return; }
    authFailed = false;
    var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    ws = new WebSocket(proto + location.host + '/ws');
    ws.onopen = function(){
      try { ws.send(JSON.stringify({type: 'auth', token: token})); } catch (err) {}
      if (restarting) { hideRestartBanner(); }
    };
    ws.onmessage = function(event){
      var msg;
      try { msg = JSON.parse(event.data); } catch (err) { return; }
      handleMessage(msg);
    };
    ws.onclose = function(){
      ws = null;
      if (!token || authFailed) { return; }
      if (wsRetryTimer) { clearTimeout(wsRetryTimer); }
      wsRetryTimer = setTimeout(connectWS, 3000);
    };
  }
  function handleMessage(msg){
    if (msg.type === 'state_update') {
      renderSummary(msg.data || {});
      if (restarting) { hideRestartBanner(); }
    }
    else if (msg.type === 'logs_history') { renderLogs(msg.data || []); }
    else if (msg.type === 'log') { appendLog(msg.data || {}); }
    else if (msg.type === 'tunnel_status') { renderTunnel(msg.data || {}); }
    else if (msg.type === 'error' && msg.message === 'Unauthorized') {
      authFailed = true;
      token = '';
      localStorage.removeItem(TOKEN_KEY);
      setLoginError('err_session_expired');
      showLogin();
    }
  }

  /* ---------- Render ---------- */
  function fmtUptime(seconds){
    seconds = Math.max(0, Math.floor(seconds));
    var h = String(Math.floor(seconds / 3600)).padStart(2, '0');
    var m = String(Math.floor((seconds % 3600) / 60)).padStart(2, '0');
    var s = String(seconds % 60).padStart(2, '0');
    return h + ':' + m + ':' + s;
  }
  function normalizeTokenStatus(value){
    var s = String(value === null || value === undefined ? '' : value).toLowerCase();
    if (s === 'valid' || s === 'ok' || s === 'alive' || s === 'healthy') { return 'valid'; }
    if (s === 'invalid' || s === 'dead' || s === 'expired' || s === 'error_invalid') { return 'invalid'; }
    if (s === 'locked' || s === 'lock' || s === 'forbidden' || s === '403') { return 'locked'; }
    if (s === 'unknown' || s === 'unchecked' || s === 'unverified' || s === '') {
      return s === 'unknown' ? 'unknown' : 'unchecked';
    }
    if (s.indexOf('invalid') !== -1 || s.indexOf('dead') !== -1 || s.indexOf('expired') !== -1) { return 'invalid'; }
    if (s.indexOf('lock') !== -1) { return 'locked'; }
    if (s.indexOf('valid') !== -1) { return 'valid'; }
    return 'unknown';
  }
  function isDeadBot(bot){
    var s = String(bot.token_status || bot.tokenStatus || bot.health_status || bot.health || '').toLowerCase();
    if (s === 'invalid' || s === 'dead' || s === 'expired' || s === 'locked') { return true; }
    if (bot.token_valid === false || bot.valid === false) { return true; }
    return false;
  }
  function renderSummary(summary){
    lastSummary = summary;
    var allBots = summary.bots || [];
    var bots = allBots.filter(function(bot){ return !isDeadBot(bot); });
    var errors = bots.filter(function(bot){ return !!bot.error; }).length;
    if (summary.tokens_health) { renderTokensHealth(summary.tokens_health); }

    statTotal.textContent = summary.total_bots || 0;
    statTokens.textContent = summary.total_tokens || 0;
    statOnline.textContent = summary.ready_bots || 0;
    statVoice.textContent = summary.bots_in_voice || 0;
    statErrors.textContent = errors;
    statErrorsCard.classList.toggle('has-errors', errors > 0);

    var mode = summary.active_mode || 'idle';
    statMode.textContent = tOr('mode_' + mode, mode);
    baseUptime = summary.uptime_seconds || 0;
    baseUptimeStamp = Date.now();

    renderBotList(bots);
    renderInspector();
  }
  function statusOf(bot){
    if (bot.error) { return {label: t('status_error'), cls: 'badge-error'}; }
    if (bot.is_in_voice) { return {label: t('status_voice'), cls: 'badge-voice'}; }
    if (bot.ready) { return {label: t('status_ready'), cls: 'badge-ready'}; }
    return {label: t('status_connecting'), cls: 'badge-connecting'};
  }
  function statusBadge(bot){
    var st = statusOf(bot);
    return '<span class="badge ' + st.cls + '"><span class="dot"><svg viewBox="0 0 10 10" width="8" height="8"><circle cx="5" cy="5" r="4" fill="currentColor"/></svg></span>' + esc(st.label) + '</span>';
  }
  function accountKeyOf(bot){
    return String(bot && (bot.account_key || bot.id || bot.token_masked) || '');
  }
  function shortAccountKey(key){
    return key.length > 12 ? key.slice(0, 12) + '…' : key;
  }
  function toggleButton(bot, field, active, iconName, labelKey){
    return '<button class="toggle-btn' + (active ? ' on' : '') + '" type="button"'
      + ' data-bot-id="' + esc(bot.id || bot.token_masked) + '"'
      + ' data-field="' + field + '"'
      + ' data-value="' + (active ? 'false' : 'true') + '"'
      + ' title="' + esc(t('title_toggle_' + field)) + '"'
      + ' aria-pressed="' + (active ? 'true' : 'false') + '">'
      + icon(iconName) + '<span>' + esc(t(labelKey)) + '</span></button>';
  }
  function actionButton(bot, action, iconName, labelKey){
    return '<button class="toggle-btn" type="button"'
      + ' data-action="' + action + '"'
      + ' data-bot-id="' + esc(bot.id || bot.token_masked) + '"'
      + ' title="' + esc(t(labelKey)) + '">'
      + icon(iconName) + '<span>' + esc(t(labelKey)) + '</span></button>';
  }
  function botCard(bot){
    var user = bot.user || {};
    var profile = bot.profile && typeof bot.profile === 'object' ? bot.profile : {};
    var name = profile.display_name || user.display_name || user.username || t('msg_not_logged_in');
    var avatarUrl = profile.avatar_url || user.avatar_url;
    var avatar = avatarUrl
      ? '<img class="avatar" src="' + esc(avatarUrl) + '" alt="">'
      : '<span class="avatar avatar-fallback">' + icon('user') + '</span>';
    var ping = (typeof bot.latency_ms === 'number' && bot.latency_ms >= 0) ? bot.latency_ms + ' ms' : '—';
    var error = bot.error
      ? '<div class="bot-error" title="' + esc(bot.error) + '">' + esc(bot.error) + '</div>'
      : '';
    var key = accountKeyOf(bot);
    var inspected = inspectorAccountKey !== null && key && key === inspectorAccountKey;
    return '<article class="bot-card' + (selectedAccounts.has(key) ? ' selected' : '') + (inspected ? ' is-inspected' : '') + '"'
      + ' data-bot-id="' + esc(bot.id || bot.token_masked) + '"'
      + ' data-account-key="' + esc(key) + '">'
      + '<div class="bot-top">'
      + '<input type="checkbox" class="bot-select" data-account-key="' + esc(key) + '"'
      + ' title="' + esc(t('title_toggle_select')) + '" aria-label="' + esc(t('title_toggle_select')) + '"'
      + (selectedAccounts.has(key) ? ' checked' : '') + '>'
      + '<div class="bot-inspect" role="button" tabindex="0" data-inspect="1" data-account-key="' + esc(key) + '"'
      + ' title="' + esc(t('title_inspect')) + '" aria-label="' + esc(t('title_inspect')) + '"'
      + ' aria-pressed="' + (inspected ? 'true' : 'false') + '">' + avatar
      + '<div class="bot-id"><div class="bot-name">' + esc(name) + '</div>'
      + '<div class="bot-token">' + esc(bot.token_masked) + '</div></div></div>'
      + statusBadge(bot)
      + '</div>'
      + '<div class="bot-details">'
      + '<span title="Ping">' + icon('activity') + esc(ping) + '</span>'
      + '<span>' + icon('hash') + esc(bot.channel_name || '—') + '</span>'
      + '<span>' + icon('server') + esc(bot.guild_name || '—') + '</span>'
      + '</div>'
      + error
      + '<div class="bot-controls">'
      + toggleButton(bot, 'mute', !!bot.is_mute, bot.is_mute ? 'mic' : 'micOff', 'lbl_mic')
      + toggleButton(bot, 'deaf', !!bot.is_deaf, bot.is_deaf ? 'deaf' : 'deafOff', 'lbl_deaf')
      + toggleButton(bot, 'video', !!bot.is_video, bot.is_video ? 'cam' : 'camOff', 'lbl_cam')
      + toggleButton(bot, 'stream', !!bot.is_streaming, bot.is_streaming ? 'screen' : 'screenOff', 'lbl_stream')
      + '</div>'
      + '<div class="bot-controls">'
      + actionButton(bot, 'move', 'move', 'btn_move')
      + actionButton(bot, 'chat', 'message', 'btn_chat')
      + '</div></article>';
  }
  function updateSelectionVisuals(){
    var cards = botsGrid.querySelectorAll('.bot-card');
    Array.prototype.forEach.call(cards, function(card){
      var key = card.getAttribute('data-account-key') || card.getAttribute('data-bot-id') || '';
      var isSelected = !!key && selectedAccounts.has(key);
      var isInspected = inspectorAccountKey !== null && !!key && key === inspectorAccountKey;
      card.classList.toggle('selected', isSelected);
      card.classList.toggle('is-inspected', isInspected);
      var box = card.querySelector('.bot-select');
      if (box) { box.checked = isSelected; }
      var inspect = card.querySelector('.bot-inspect');
      if (inspect) { inspect.setAttribute('aria-pressed', isInspected ? 'true' : 'false'); }
    });
    if (selectAllBtn) { selectAllBtn.disabled = !lastBots.length; }
    if (clearSelectionBtn) { clearSelectionBtn.disabled = selectedAccounts.size === 0; }
    if (selectedCount) {
      selectedCount.textContent = t('selected_count').replace('{n}', selectedAccounts.size);
      selectedCount.classList.toggle('has-selection', selectedAccounts.size > 0);
    }
  }
  function renderBotList(bots){
    lastBots = Array.isArray(bots) ? bots : [];
    botsCount.textContent = lastBots.length;
    var visibleKeys = {};
    lastBots.forEach(function(bot){
      var key = accountKeyOf(bot);
      if (key) { visibleKeys[key] = true; }
    });
    selectedAccounts.forEach(function(key){
      if (!visibleKeys[key]) { selectedAccounts.delete(key); }
    });
    if (!lastBots.length) {
      botsGrid.innerHTML = '';
      botEmpty.classList.remove('hidden');
      updateSelectionVisuals();
      return;
    }
    botEmpty.classList.add('hidden');
    botsGrid.innerHTML = lastBots.map(botCard).join('');
    updateSelectionVisuals();
  }
  function inspectorField(labelKey, value){
    var text = (value === null || value === undefined || String(value).trim() === '') ? '—' : String(value);
    return '<div class="inspector-field"><span class="inspector-label">' + esc(t(labelKey)) + '</span>'
      + '<span class="inspector-value">' + esc(text) + '</span></div>';
  }
  function customStatusText(value){
    if (value === null || value === undefined) { return ''; }
    if (typeof value === 'string') { return value; }
    if (typeof value === 'object') {
      var text = value.text !== undefined ? value.text
        : (value.custom_status !== undefined ? value.custom_status : value.name);
      return typeof text === 'string' ? text : '';
    }
    return '';
  }
  function normalizeProfileStatus(value){
    var s = String(value === null || value === undefined ? '' : value).toLowerCase();
    if (s.indexOf('idle') !== -1 || s.indexOf('away') !== -1) { return 'idle'; }
    if (s.indexOf('dnd') !== -1 || s.indexOf('do_not_disturb') !== -1) { return 'dnd'; }
    if (s.indexOf('invisible') !== -1 || s.indexOf('offline') !== -1) { return 'invisible'; }
    return 'online';
  }
  function inspectorDraft(key){
    if (!inspectorDrafts[key]) { inspectorDrafts[key] = {}; }
    return inspectorDrafts[key];
  }
  function editSaveButton(field, extraDisabled){
    var busy = !!profileSaving[field];
    var disabled = busy || !!extraDisabled;
    return '<button type="button" class="btn btn-primary btn-sm edit-save-btn"'
      + ' data-edit-action="save" data-edit-field="' + field + '"'
      + (disabled ? ' disabled' : '') + '>'
      + '<span data-edit-label="' + field + '">' + esc(t(busy ? 'saving_label' : ('btn_save_' + field))) + '</span>'
      + '<span class="spinner' + (busy ? '' : ' hidden') + '" data-edit-spinner="' + field + '"></span>'
      + '</button>';
  }
  function renderEditProfile(bot, profile, avatarUrl){
    var key = accountKeyOf(bot);
    var draft = inspectorDraft(key);
    var bioValue = typeof draft.bio === 'string' ? draft.bio : (profile.bio || '');
    var statusValue = (typeof draft.status === 'string' && EDIT_STATUS_OPTIONS.indexOf(draft.status) !== -1)
      ? draft.status : normalizeProfileStatus(profile.status);
    var customValue = typeof draft.custom_status === 'string'
      ? draft.custom_status : customStatusText(profile.custom_status);
    var previewSrc = draft.avatarDataUrl || avatarUrl || '';
    var statusOptions = EDIT_STATUS_OPTIONS.map(function(option){
      return '<option value="' + option + '"' + (option === statusValue ? ' selected' : '') + '>'
        + esc(t('status_' + option)) + '</option>';
    }).join('');
    return '<div class="inspector-section-title">' + esc(t('edit_profile_title')) + '</div>'
      + '<div class="edit-profile">'
      + '<div class="edit-row" data-edit-field="avatar">'
      + '<span class="field-label">' + esc(t('edit_avatar_label')) + '</span>'
      + '<div class="edit-avatar-row">'
      + '<img id="inspector-avatar-preview" class="edit-avatar-preview' + (previewSrc ? '' : ' hidden') + '"'
      + ' src="' + esc(previewSrc) + '" alt="">'
      + '<label class="btn btn-sm edit-file-btn">'
      + '<span>' + esc(t('btn_choose_image')) + '</span>'
      + '<input type="file" data-edit-field="avatar" data-edit-input="avatar-file"'
      + ' accept="image/png,image/jpeg,image/gif,image/webp" aria-label="' + esc(t('btn_choose_image')) + '">'
      + '</label>'
      + editSaveButton('avatar', !draft.avatarDataUrl)
      + '</div></div>'
      + '<div class="edit-row" data-edit-field="bio">'
      + '<span class="field-label">' + esc(t('inspector_field_bio')) + '</span>'
      + '<textarea data-edit-field="bio" data-edit-input="bio" maxlength="190" rows="3">'
      + esc(bioValue) + '</textarea>'
      + '<div class="edit-save-row">' + editSaveButton('bio') + '</div>'
      + '</div>'
      + '<div class="edit-row" data-edit-field="status">'
      + '<span class="field-label">' + esc(t('inspector_field_status')) + '</span>'
      + '<select data-edit-field="status" data-edit-input="status">' + statusOptions + '</select>'
      + '<input type="text" data-edit-field="status" data-edit-input="custom_status"'
      + ' maxlength="128" data-i18n-ph="ph_custom_status"'
      + ' placeholder="' + esc(t('ph_custom_status')) + '" value="' + esc(customValue) + '">'
      + '<div class="edit-save-row">' + editSaveButton('status') + '</div>'
      + '</div></div>';
  }
  function renderInspector(){
    if (!inspectorBody) { return; }
    var bot = null;
    if (inspectorAccountKey) {
      for (var i = 0; i < lastBots.length; i++) {
        if (accountKeyOf(lastBots[i]) === inspectorAccountKey) { bot = lastBots[i]; break; }
      }
    }
    if (!bot) {
      inspectorAccountKey = null;
      inspectorBody.innerHTML = '<div class="empty inspector-empty">' + icon('user')
        + '<span>' + esc(t('inspector_empty')) + '</span></div>';
      return;
    }
    var user = bot.user && typeof bot.user === 'object' ? bot.user : {};
    var profile = bot.profile && typeof bot.profile === 'object' ? bot.profile : {};
    var name = profile.display_name || user.display_name || profile.global_name || user.global_name
      || profile.username || user.username || t('msg_not_logged_in');
    var avatarUrl = profile.avatar_url || user.avatar_url;
    var avatar = avatarUrl
      ? '<img class="avatar inspector-avatar" src="' + esc(avatarUrl) + '" alt="">'
      : '<span class="avatar avatar-fallback inspector-avatar">' + icon('user') + '</span>';
    var ping = (typeof bot.latency_ms === 'number' && bot.latency_ms >= 0) ? bot.latency_ms + ' ms' : '—';
    var key = accountKeyOf(bot);
    var shortKey = shortAccountKey(key);
    var errorHtml = bot.error
      ? '<div class="inspector-error">' + icon('alert') + '<span>' + esc(bot.error) + '</span></div>'
      : '';
    inspectorBody.innerHTML = '<div class="inspector-head">' + avatar
      + '<div class="inspector-identity"><div class="inspector-name">' + esc(name) + '</div>'
      + '<div class="inspector-key mono" title="' + esc(key) + '">' + esc(shortKey) + '</div></div>'
      + statusBadge(bot)
      + '</div>'
      + '<div class="inspector-metrics">'
      + '<div class="inspector-metric"><span class="inspector-label">' + esc(t('inspector_ping')) + '</span><span class="inspector-value">' + esc(ping) + '</span></div>'
      + '<div class="inspector-metric"><span class="inspector-label">' + esc(t('inspector_channel')) + '</span><span class="inspector-value">' + esc(bot.channel_name || '—') + '</span></div>'
      + '<div class="inspector-metric"><span class="inspector-label">' + esc(t('inspector_guild')) + '</span><span class="inspector-value">' + esc(bot.guild_name || '—') + '</span></div>'
      + '</div>'
      + errorHtml
      + '<div class="inspector-section-title">' + esc(t('inspector_profile')) + '</div>'
      + '<div class="inspector-fields">'
      + inspectorField('inspector_field_account', shortKey)
      + inspectorField('inspector_field_username', profile.username || user.username)
      + inspectorField('inspector_field_display_name', profile.display_name || user.display_name)
      + inspectorField('inspector_field_global_name', profile.global_name)
      + inspectorField('inspector_field_bio', profile.bio)
      + inspectorField('inspector_field_status', profile.status)
      + inspectorField('inspector_field_custom_status', customStatusText(profile.custom_status))
      + inspectorField('inspector_field_nickname', profile.nickname)
      + '</div>'
      + (bot.ready && !bot.error ? renderEditProfile(bot, profile, avatarUrl) : '');
  }
  function renderTunnel(status){
    var url = status.public_url || '';
    tunnelLabel.textContent = url || '—';
    tunnelLabel.href = url || '#';
    copyBtn.disabled = !url;
    copyBtn.setAttribute('data-url', url);
  }
  function refreshStatus(){
    if (!token) { return; }
    api('/api/status', 'GET').then(function(data){
      if (data) {
        renderTunnel(data);
        renderSummary(data);
      }
    });
    refreshSystemStatus();
  }
  function fmtNum(value, digits){
    var n = Number(value);
    return isNaN(n) ? null : n.toFixed(digits);
  }
  function renderSystemStatus(status){
    var s = status || {};
    lastSystemStatus = s;
    sysUptimeVal.textContent = (typeof s.process_uptime_s === 'number' && !isNaN(s.process_uptime_s))
      ? fmtUptime(s.process_uptime_s) : '—';
    var loadText = '—';
    if (Array.isArray(s.load_avg) && s.load_avg.length) {
      var parts = s.load_avg.map(function(v){ var f = fmtNum(v, 2); return f === null ? '—' : f; });
      loadText = parts.join(' / ');
    }
    if (typeof s.cpu_count === 'number' && s.cpu_count) {
      loadText += (loadText === '—' ? '' : ' · ') + s.cpu_count + ' CPU';
    }
    sysLoadVal.textContent = loadText;
    var ram = fmtNum(s.mem_used_percent, 0);
    sysRamVal.textContent = ram === null ? '—' : ram + '%';
    if (typeof s.disk_free_mb === 'number' && !isNaN(s.disk_free_mb)) {
      sysDiskVal.textContent = s.disk_free_mb >= 1024
        ? (s.disk_free_mb / 1024).toFixed(1) + ' GB'
        : Math.round(s.disk_free_mb) + ' MB';
    } else {
      sysDiskVal.textContent = '—';
    }
    sysPythonVal.textContent = s.python_version ? String(s.python_version) : '—';
  }
  function refreshSystemStatus(){
    if (!token) { return; }
    api('/api/system/status', 'GET').then(function(data){
      if (data) { renderSystemStatus(data.system_status || data.system || data); }
    });
  }
  function appendLog(entry){
    var line = document.createElement('div');
    var level = (entry.level || 'INFO').toLowerCase();
    line.className = 'log-line log-' + level;
    line.textContent = '[' + (entry.timestamp || '') + '] [' + (entry.level || 'INFO') + '] ' + (entry.message || '');
    logConsole.appendChild(line);
    while (logConsole.childElementCount > 500) { logConsole.removeChild(logConsole.firstChild); }
    logConsole.scrollTop = logConsole.scrollHeight;
  }
  function renderLogs(entries){
    logConsole.innerHTML = '';
    entries.forEach(appendLog);
  }

  /* ---------- Actions ---------- */
  function runToggle(payload, label){
    api('/api/toggle', 'POST', payload).then(function(data){
      if (!data) { toast(t('err_request_failed'), 'error'); return; }
      if (data.affected === 0) { toast(t('msg_no_bots'), 'error'); }
      else { toast(t('msg_sent_command').replace('{action}', label).replace('{n}', data.affected), 'success'); }
    });
  }
  document.querySelectorAll('[data-toggle-field]').forEach(function(button){
    button.addEventListener('click', function(){
      var field = button.getAttribute('data-toggle-field');
      var value = button.getAttribute('data-toggle-value') === 'true';
      var payload = {};
      payload[field] = value;
      runToggle(payload, button.textContent.trim());
    });
  });
  function setInspectorTarget(key){
    inspectorAccountKey = key || null;
    renderInspector();
    updateSelectionVisuals();
  }
  botsGrid.addEventListener('click', function(event){
    var actionBtn = event.target.closest('[data-action]');
    if (actionBtn) {
      var action = actionBtn.getAttribute('data-action');
      var actionBotId = actionBtn.getAttribute('data-bot-id');
      if (action === 'move') { openMoveModal(actionBotId); }
      else if (action === 'chat') { openChatModal(actionBotId); }
      return;
    }
    var button = event.target.closest('.toggle-btn');
    if (button) {
      var field = button.getAttribute('data-field');
      var labelKeys = {mute: 'lbl_mic', deaf: 'lbl_deaf', video: 'lbl_cam', stream: 'lbl_stream'};
      var fieldLabel = t(labelKeys[field] || 'lbl_cam');
      var payload = {bot_id: button.getAttribute('data-bot-id')};
      payload[field] = button.getAttribute('data-value') === 'true';
      api('/api/toggle', 'POST', payload).then(function(data){
        if (!data) { toast(t('err_request_failed'), 'error'); return; }
        if (data.affected === 0) { toast(t('msg_no_bots'), 'error'); }
        else { toast(t('msg_sent_command').replace('{action}', fieldLabel).replace('{n}', data.affected), 'success'); }
      });
      return;
    }
    if (event.target.closest('.bot-select')) { return; }
    var inspect = event.target.closest('.bot-inspect');
    if (inspect) {
      var card = inspect.closest('.bot-card');
      var key = inspect.getAttribute('data-account-key') || (card && card.getAttribute('data-account-key'));
      setInspectorTarget(key);
    }
  });
  botsGrid.addEventListener('keydown', function(event){
    if (event.key !== 'Enter' && event.key !== ' ') { return; }
    var inspect = event.target.closest && event.target.closest('.bot-inspect');
    if (!inspect) { return; }
    event.preventDefault();
    var card = inspect.closest('.bot-card');
    setInspectorTarget(inspect.getAttribute('data-account-key') || (card && card.getAttribute('data-account-key')));
  });
  botsGrid.addEventListener('change', function(event){
    var box = event.target.closest && event.target.closest('.bot-select');
    if (!box) { return; }
    var key = box.getAttribute('data-account-key');
    if (!key) { return; }
    if (box.checked) { selectedAccounts.add(key); }
    else { selectedAccounts.delete(key); }
    updateSelectionVisuals();
  });
  selectAllBtn.addEventListener('click', function(){
    lastBots.forEach(function(bot){
      var key = accountKeyOf(bot);
      if (key) { selectedAccounts.add(key); }
    });
    updateSelectionVisuals();
  });
  clearSelectionBtn.addEventListener('click', function(){
    selectedAccounts.clear();
    updateSelectionVisuals();
  });
  inspectorClose.addEventListener('click', function(){
    setInspectorTarget(null);
  });

  /* ---------- Inspector profile editor (event delegation on static node) ---------- */
  function updateAvatarSaveState(){
    var saveBtn = inspectorBody.querySelector('[data-edit-action="save"][data-edit-field="avatar"]');
    if (!saveBtn) { return; }
    var key = inspectorAccountKey;
    saveBtn.disabled = !!profileSaving.avatar || !key || !inspectorDraft(key).avatarDataUrl;
  }
  function updateAvatarPreview(src){
    var preview = inspectorBody.querySelector('#inspector-avatar-preview');
    if (preview) {
      if (src) { preview.src = src; preview.classList.remove('hidden'); }
      else { preview.removeAttribute('src'); preview.classList.add('hidden'); }
    }
    updateAvatarSaveState();
  }
  function setProfileSavingState(field, busy){
    profileSaving[field] = busy;
    var btn = inspectorBody.querySelector('[data-edit-action="save"][data-edit-field="' + field + '"]');
    if (btn) { btn.disabled = busy; }
    var label = inspectorBody.querySelector('[data-edit-label="' + field + '"]');
    if (label) { label.textContent = t(busy ? 'saving_label' : ('btn_save_' + field)); }
    var spinner = inspectorBody.querySelector('[data-edit-spinner="' + field + '"]');
    if (spinner) { spinner.classList.toggle('hidden', !busy); }
    if (field === 'avatar') { updateAvatarSaveState(); }
  }
  function handleAvatarFile(input){
    var key = inspectorAccountKey;
    if (!key) { return; }
    var file = input.files && input.files[0];
    var draft = inspectorDraft(key);
    draft.avatarToken = (draft.avatarToken || 0) + 1;
    var token = draft.avatarToken;
    if (!file) {
      draft.avatarDataUrl = '';
      updateAvatarPreview('');
      return;
    }
    if (file.size > MAX_AVATAR_BYTES) {
      input.value = '';
      draft.avatarDataUrl = '';
      updateAvatarPreview('');
      toast(t('err_avatar_too_large'), 'error');
      return;
    }
    if (ALLOWED_AVATAR_TYPES.indexOf(file.type) === -1) {
      input.value = '';
      draft.avatarDataUrl = '';
      updateAvatarPreview('');
      toast(t('err_avatar_format'), 'error');
      return;
    }
    var reader = new FileReader();
    reader.onload = function(){
      if (inspectorAccountKey !== key || draft.avatarToken !== token) { return; }
      var dataUrl = typeof reader.result === 'string' ? reader.result : '';
      draft.avatarDataUrl = dataUrl;
      updateAvatarPreview(dataUrl);
    };
    reader.onerror = function(){
      if (inspectorAccountKey === key && draft.avatarToken === token) {
        toast(t('err_avatar_read_failed'), 'error');
      }
    };
    reader.readAsDataURL(file);
  }
  function profileErrorToast(result, fallbackKey){
    var data = result.data;
    if (result.status === 401) { return; }
    if (result.status === 429 && !(data && data.detail)) {
      toast(t('err_profile_rate_limited'), 'error');
      return;
    }
    toast(data && data.detail ? String(data.detail) : t(fallbackKey), 'error');
  }
  function saveProfileField(field){
    var key = inspectorAccountKey;
    if (!key || profileSaving[field]) { return; }
    var payload = {account_key: key, field: field, value: null};
    if (field === 'avatar') {
      var draft = inspectorDraft(key);
      if (!draft.avatarDataUrl) { toast(t('err_avatar_no_file'), 'error'); return; }
      payload.value = draft.avatarDataUrl;
    } else if (field === 'bio') {
      var bioEl = inspectorBody.querySelector('[data-edit-input="bio"]');
      payload.value = bioEl ? bioEl.value : (inspectorDraft(key).bio || '');
    } else if (field === 'status') {
      var statusEl = inspectorBody.querySelector('[data-edit-input="status"]');
      var customEl = inspectorBody.querySelector('[data-edit-input="custom_status"]');
      payload.value = {
        status: statusEl ? statusEl.value : 'online',
        custom_status: customEl ? customEl.value : ''
      };
    } else { return; }
    askConfirm('confirm_edit_' + field + '_msg').then(function(ok){
      if (!ok || inspectorAccountKey !== key) { return; }
      setProfileSavingState(field, true);
      apiWithStatus('/api/account/profile', 'POST', payload).then(function(result){
        setProfileSavingState(field, false);
        if (result.status === 401) { return; }
        if (result.status === 200 && result.data && result.data.success !== false) {
          var d = inspectorDraft(key);
          if (field === 'avatar') {
            d.avatarDataUrl = '';
            d.avatarToken = (d.avatarToken || 0) + 1;
            if (inspectorAccountKey === key) {
              var fileInput = inspectorBody.querySelector('[data-edit-input="avatar-file"]');
              if (fileInput) { fileInput.value = ''; }
              updateAvatarPreview('');
            }
            toast(t('msg_profile_avatar_saved'), 'success');
          } else if (field === 'bio') {
            delete d.bio;
            toast(t('msg_profile_bio_saved'), 'success');
          } else if (field === 'status') {
            delete d.status;
            delete d.custom_status;
            toast(t('msg_profile_status_saved'), 'success');
          }
          refreshStatus();
          return;
        }
        profileErrorToast(result, 'err_profile_save');
      });
    });
  }
  inspectorBody.addEventListener('click', function(event){
    var btn = event.target && event.target.closest && event.target.closest('[data-edit-action="save"]');
    if (!btn) { return; }
    saveProfileField(btn.getAttribute('data-edit-field'));
  });
  inspectorBody.addEventListener('input', function(event){
    var el = event.target && event.target.closest && event.target.closest('[data-edit-input]');
    if (!el || !inspectorAccountKey) { return; }
    var name = el.getAttribute('data-edit-input');
    if (name === 'bio' || name === 'status' || name === 'custom_status') {
      inspectorDraft(inspectorAccountKey)[name] = el.value;
    }
  });
  inspectorBody.addEventListener('change', function(event){
    var el = event.target && event.target.closest && event.target.closest('[data-edit-input]');
    if (!el) { return; }
    var name = el.getAttribute('data-edit-input');
    if (name === 'avatar-file') { handleAvatarFile(el); return; }
    if (inspectorAccountKey && (name === 'bio' || name === 'status' || name === 'custom_status')) {
      inspectorDraft(inspectorAccountKey)[name] = el.value;
    }
  });

  startBtn.addEventListener('click', function(){
    var ids = channelIdsInput.value.split(/[\s,]+/).filter(Boolean);
    if (!ids.length) { toast(t('msg_enter_channel'), 'error'); return; }
    var payload = {
      mode: modeSelect.value,
      channel_ids: ids,
      delay: parseFloat(delayInput.value) || 0,
      leader_count: parseInt(leaderCountInput.value, 10) || 5
    };
    api('/api/start', 'POST', payload).then(function(data){
      if (!data) { toast(t('err_request_failed'), 'error'); return; }
      if (payload.mode === 'auto_room') {
        toast(t('msg_started_auto').replace('{id}', ids[0]).replace('{n}', payload.leader_count), 'success');
      } else {
        toast(t('msg_started_normal').replace('{n}', ids.length), 'success');
      }
    });
  });
  stopBtn.addEventListener('click', function(){
    askConfirm('confirm_stop_msg').then(function(ok){
      if (!ok) { return; }
      api('/api/stop', 'POST').then(function(data){
        if (!data) { toast(t('err_request_failed'), 'error'); return; }
        toast(t('msg_stopped'), 'success');
      });
    });
  });
  renameAllBtn.addEventListener('click', function(){
    var name = renameInput.value.trim();
    if (!name) { toast(t('err_enter_nickname'), 'error'); return; }
    askConfirm('confirm_rename_all_msg').then(function(ok){
      if (!ok) { return; }
      api('/api/rename', 'POST', {name: name}).then(function(data){
        if (!data) { toast(t('err_request_failed'), 'error'); return; }
        toast(t('msg_renamed').replace('{n}', data.affected), 'success');
      });
    });
  });
  clearLogsBtn.addEventListener('click', function(){
    api('/api/logs', 'DELETE').then(function(){
      logConsole.innerHTML = '';
      toast(t('msg_logs_cleared'), 'info');
    });
  });
  downloadLogsBtn.addEventListener('click', function(){
    var lines = Array.prototype.map.call(logConsole.children, function(el){ return el.textContent; });
    if (!lines.length) {
      var text = (logConsole.textContent || '').trim();
      if (!text) { toast(t('err_logs_empty'), 'error'); return; }
      lines = text.split('\n');
    }
    var stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
    var blob = new Blob([lines.join('\n') + '\n'], {type: 'text/plain;charset=utf-8'});
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'kwishtt-logs-' + stamp + '.txt';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function(){ URL.revokeObjectURL(url); }, 1000);
    toast(t('msg_logs_downloaded'), 'success');
  });
  copyBtn.addEventListener('click', function(){
    var url = copyBtn.getAttribute('data-url') || '';
    if (!url) { return; }
    function done(){ toast(t('msg_copied'), 'success'); }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(url).then(done).catch(function(){ fallbackCopy(url, done); });
    } else {
      fallbackCopy(url, done);
    }
  });
  function fallbackCopy(text, done){
    var area = document.createElement('textarea');
    area.value = text;
    document.body.appendChild(area);
    area.select();
    try { document.execCommand('copy'); done(); }
    catch (err) { toast(t('msg_copy_failed'), 'error'); }
    document.body.removeChild(area);
  }
  restartTunnelBtn.addEventListener('click', function(){
    restartTunnelBtn.disabled = true;
    tunnelRestartSpinner.classList.remove('hidden');
    tunnelRestartIcon.classList.add('hidden');
    apiWithStatus('/api/tunnel/restart', 'POST', {}).then(function(result){
      restartTunnelBtn.disabled = false;
      tunnelRestartSpinner.classList.add('hidden');
      tunnelRestartIcon.classList.remove('hidden');
      var data = result.data;
      if (result.status === 401) { return; }
      if (result.status === 200 && data && data.success !== false) {
        if (data.public_url) { renderTunnel({public_url: data.public_url}); }
        else { refreshStatus(); }
        toast(t('msg_tunnel_restarted'), 'success');
        return;
      }
      toast(data && (data.error || data.detail || data.message) ? String(data.error || data.detail || data.message) : t('err_tunnel_restart_failed'), 'error');
    });
  });

  /* ---------- Token health ---------- */
  function healthChip(cls, labelKey, n){
    return '<span class="health-chip ' + cls + '"><span class="health-dot"></span>'
      + '<span>' + esc(t(labelKey)) + '</span><b>' + esc(n) + '</b></span>';
  }
  function formatCheckedAt(value){
    if (!value) { return ''; }
    var d = new Date(value);
    if (isNaN(d.getTime())) { return String(value); }
    try { return d.toLocaleString(lang === 'vi' ? 'vi-VN' : 'en-US'); }
    catch (err) { return String(value); }
  }
  function renderTokensHealth(health){
    if (!health || typeof health !== 'object') {
      tokensHealthBar.innerHTML = '';
      tokensHealthShort.innerHTML = '';
      tokensHealthShort.classList.add('hidden');
      return;
    }
    lastHealth = health;
    var total = health.total || 0;
    var valid = health.valid || 0;
    var invalid = health.invalid || 0;
    var unknown = health.unknown || 0;
    var unchecked = health.unchecked || 0;
    var locked = health.locked || 0;
    var html = healthChip('', 'health_total', total)
      + healthChip('valid', 'health_valid', valid)
      + healthChip('invalid', 'health_invalid', invalid)
      + (typeof health.locked === 'number' ? healthChip('locked', 'health_locked', locked) : '')
      + healthChip('unknown', 'health_unknown', unknown)
      + healthChip('', 'health_unchecked', unchecked);
    if (health.last_checked_at) {
      html += '<span class="health-checked">' + esc(t('health_last_checked')) + ': ' + esc(formatCheckedAt(health.last_checked_at)) + '</span>';
    }
    tokensHealthBar.innerHTML = html;
    tokensHealthShort.innerHTML = ' · <span class="h-valid">' + esc(valid) + ' ' + esc(t('health_valid')) + '</span>'
      + ' · <span class="h-invalid">' + esc(invalid) + ' ' + esc(t('health_invalid')) + '</span>'
      + (locked ? ' · <span class="h-locked">' + esc(locked) + ' ' + esc(t('health_locked')) + '</span>' : '')
      + (unknown ? ' · <span class="h-unknown">' + esc(unknown) + ' ' + esc(t('health_unknown')) + '</span>' : '');
    tokensHealthShort.classList.remove('hidden');
  }

  /* ---------- Token manager ---------- */
  function loadDeadTokens(){
    try {
      var raw = localStorage.getItem(DEAD_TOKENS_KEY);
      if (!raw) { return []; }
      var parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) { return []; }
      return parsed.filter(function(item){ return item && item.masked; })
        .map(function(item){ return {masked: String(item.masked), status: 'invalid'}; });
    } catch (err) { return []; }
  }
  function persistDeadTokens(){
    try { localStorage.setItem(DEAD_TOKENS_KEY, JSON.stringify(deadTokens.slice(0, 500))); }
    catch (err) {}
  }
  function addDeadToken(masked){
    if (!masked) { return; }
    var exists = deadTokens.some(function(item){ return item.masked === masked; });
    if (!exists) { deadTokens.push({masked: String(masked), status: 'invalid'}); }
  }
  function loadLockedTokens(){
    try {
      var raw = localStorage.getItem(LOCKED_TOKENS_KEY);
      if (!raw) { return []; }
      var parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) { return []; }
      return parsed.filter(function(item){ return item && item.masked; })
        .map(function(item){ return {masked: String(item.masked), status: 'locked'}; });
    } catch (err) { return []; }
  }
  function persistLockedTokens(){
    try { localStorage.setItem(LOCKED_TOKENS_KEY, JSON.stringify(lockedTokens.slice(0, 500))); }
    catch (err) {}
  }
  function addLockedToken(masked){
    if (!masked) { return; }
    var exists = lockedTokens.some(function(item){ return item.masked === masked; });
    if (!exists) { lockedTokens.push({masked: String(masked), status: 'locked'}); }
  }
  function removeLockedToken(masked){
    if (!masked) { return; }
    lockedTokens = lockedTokens.filter(function(item){ return item.masked !== masked; });
  }
  function maskToken(full){
    var value = String(full || '');
    if (value.length <= 8) { return '••••'; }
    return value.slice(0, 4) + '••••' + value.slice(-4);
  }
  function tokenStatusBadge(status){
    var s = normalizeTokenStatus(status);
    var labelKey = s === 'valid' ? 'health_valid' : (s === 'invalid' ? 'health_invalid' : (s === 'locked' ? 'health_locked' : (s === 'unknown' ? 'health_unknown' : 'health_unchecked')));
    return '<span class="badge token-badge-' + s + '">' + esc(t(labelKey)) + '</span>';
  }
  function renderTokenRows(){
    if (!tokenRowsEl) { return; }
    if (!lastTokenItems.length) {
      tokenRowsEl.innerHTML = '<div class="token-empty">' + esc(t('token_empty')) + '</div>';
      return;
    }
    tokenRowsEl.innerHTML = lastTokenItems.map(function(item, i){
      var status = item.status ? normalizeTokenStatus(item.status) : (tokenStatusByMasked[item.masked] || 'unchecked');
      return '<div class="token-row"><span class="token-index">#' + esc(i + 1) + '</span>'
        + '<span class="token-masked mono">' + esc(item.masked) + '</span>'
        + tokenStatusBadge(status) + '</div>';
    }).join('');
  }
  function renderNonValidGroup(){
    if (!deadGroup) { return; }
    var nonValid = deadTokens.concat(lockedTokens);
    deadTitle.textContent = t('nonvalid_tokens_title').replace('{n}', nonValid.length);
    if (!nonValid.length) {
      deadGroup.classList.add('hidden');
      deadRowsEl.innerHTML = '';
      return;
    }
    deadGroup.classList.remove('hidden');
    deadRowsEl.innerHTML = nonValid.map(function(item, i){
      var status = item.status === 'locked' ? 'locked' : 'invalid';
      return '<div class="token-row"><span class="token-index">#' + esc(i + 1) + '</span>'
        + '<span class="token-masked mono">' + esc(item.masked) + '</span>'
        + tokenStatusBadge(status) + '</div>';
    }).join('');
  }
  deadHead.addEventListener('click', function(){
    var opening = deadBody.classList.contains('hidden');
    deadBody.classList.toggle('hidden', !opening);
    deadHead.classList.toggle('open', opening);
    deadHead.setAttribute('aria-expanded', opening ? 'true' : 'false');
  });
  /* Server-sourced token lists first; localStorage is only a fallback
     (see syncTokenGroupsFromServer in loadTokens). */
  function maskedFromList(list){
    if (!Array.isArray(list)) { return null; }
    var seen = {}, out = [];
    list.forEach(function(item){
      var masked = typeof item === 'string' ? item : (item && item.masked);
      if (masked && !seen[masked]) { seen[masked] = true; out.push(String(masked)); }
    });
    return out;
  }
  function serverTokenList(data, keys, healthKeys){
    if (!data || typeof data !== 'object') { return null; }
    for (var i = 0; i < keys.length; i++) {
      if (Array.isArray(data[keys[i]])) { return data[keys[i]]; }
    }
    if (data.tokens_health && typeof data.tokens_health === 'object') {
      for (var j = 0; j < healthKeys.length; j++) {
        if (Array.isArray(data.tokens_health[healthKeys[j]])) { return data.tokens_health[healthKeys[j]]; }
      }
    }
    return null;
  }
  function mergeDeadFrom(data){
    var deadList = maskedFromList(serverTokenList(data, ['dead_tokens', 'invalid_tokens'], ['dead_tokens', 'invalid_tokens']));
    if (deadList) {
      deadList.forEach(function(masked){ addDeadToken(masked); });
      persistDeadTokens();
    }
    var lockedList = maskedFromList(serverTokenList(data, ['locked_tokens'], ['locked_tokens']));
    if (lockedList) {
      lockedList.forEach(function(masked){ addLockedToken(masked); });
      persistLockedTokens();
    }
  }
  tokenHead.addEventListener('click', function(){
    var opening = tokenBody.classList.contains('hidden');
    tokenBody.classList.toggle('hidden');
    tokenHead.classList.toggle('open', opening);
    tokenHead.setAttribute('aria-expanded', opening ? 'true' : 'false');
    if (opening) { loadTokens(); }
  });
  function loadTokens(){
    api('/api/tokens', 'GET').then(function(data){
      if (!data) { return; }
      mergeDeadFrom(data);
      var sawAnyStatus = false;
      var items = (data.tokens || []).map(function(item){
        if (typeof item === 'string') { return {full: item, masked: maskToken(item)}; }
        var entry = item || {};
        var masked = entry.masked || maskToken(entry.full || '');
        var status = entry.status || entry.health || entry.token_status || null;
        if (masked && status) {
          sawAnyStatus = true;
          tokenStatusByMasked[masked] = normalizeTokenStatus(status);
        }
        return {index: entry.index, full: entry.full || '', masked: masked, status: status};
      });
      lastTokenItems = items;
      var activeMasked = {};
      var itemStatusByMasked = {};
      items.forEach(function(item){
        if (!item.masked) { return; }
        activeMasked[item.masked] = true;
        if (item.status) { itemStatusByMasked[item.masked] = normalizeTokenStatus(item.status); }
      });
      /* Server first: an explicit dead/invalid list from GET /api/tokens is
         authoritative (even when empty); otherwise invalid-status items are
         merged in and local dead entries are pruned only when the server now
         reports that token with a non-invalid status. The localStorage cache
         remains only as a fallback when the server sends no dead-token info,
         so the group still renders on a fresh browser/device. */
      var explicitDead = maskedFromList(serverTokenList(data, ['dead_tokens', 'invalid_tokens'], ['dead_tokens', 'invalid_tokens']));
      if (explicitDead !== null) {
        deadTokens = explicitDead.map(function(masked){ return {masked: masked, status: 'invalid'}; });
      } else {
        items.forEach(function(item){
          if (item.status && normalizeTokenStatus(item.status) === 'invalid' && item.masked) {
            addDeadToken(item.masked);
          }
        });
        deadTokens = deadTokens.filter(function(item){
          if (!activeMasked[item.masked]) { return true; }
          return itemStatusByMasked[item.masked] === 'invalid';
        });
      }
      persistDeadTokens();
      var lockedFromItems = [];
      items.forEach(function(item){
        if (item.status && normalizeTokenStatus(item.status) === 'locked' && item.masked) {
          var seenLocked = lockedFromItems.some(function(entry){ return entry.masked === item.masked; });
          if (!seenLocked) { lockedFromItems.push({masked: item.masked, status: 'locked'}); }
        }
      });
      var explicitLocked = maskedFromList(serverTokenList(data, ['locked_tokens'], ['locked_tokens']));
      if (explicitLocked !== null) {
        lockedTokens = explicitLocked.map(function(masked){ return {masked: masked, status: 'locked'}; });
      } else if (lockedFromItems.length || sawAnyStatus) {
        lockedTokens = lockedFromItems;
      } else {
        lockedTokens = lockedTokens.filter(function(item){ return !!activeMasked[item.masked]; });
      }
      persistLockedTokens();
      if (items.some(function(item){ return item.full; })) {
        tokenTextarea.value = items.map(function(item){ return item.full; }).filter(Boolean).join('\n');
      }
      setTokenCount(typeof data.count === 'number' ? data.count : items.length);
      if (data.tokens_health) { renderTokensHealth(data.tokens_health); }
      renderTokenRows();
      renderNonValidGroup();
    });
  }
  function tokenLinesFrom(text){
    return String(text || '').split('\n').map(function(item){ return item.trim(); }).filter(Boolean);
  }
  function appendTokenLines(existing, additions){
    var seen = {};
    existing.forEach(function(item){ seen[item] = true; });
    var merged = existing.slice();
    additions.forEach(function(item){
      if (!seen[item]) { seen[item] = true; merged.push(item); }
    });
    return merged;
  }
  addQuickBtn.addEventListener('click', function(){
    var additions = tokenLinesFrom(quickAddTextarea.value);
    if (!additions.length) { toast(t('err_quickadd_empty'), 'error'); quickAddTextarea.focus(); return; }
    var existing = tokenLinesFrom(tokenTextarea.value);
    var merged = appendTokenLines(existing, additions);
    var added = merged.length - existing.length;
    tokenTextarea.value = merged.join('\n');
    quickAddTextarea.value = '';
    toast(t('msg_tokens_added').replace('{n}', added), 'success');
  });
  saveTokensBtn.addEventListener('click', function(){
    var lines = appendTokenLines(tokenLinesFrom(tokenTextarea.value), tokenLinesFrom(quickAddTextarea.value));
    askConfirm('confirm_save_tokens_msg').then(function(ok){
      if (!ok) { return; }
      api('/api/tokens', 'PUT', {tokens: lines}).then(function(data){
        if (!data) { toast(t('err_request_failed'), 'error'); return; }
        quickAddTextarea.value = '';
        setTokenCount(data.count);
        toast(t('msg_tokens_saved').replace('{n}', data.count), 'success');
        loadTokens();
      });
    });
  });
  filterTokensBtn.addEventListener('click', function(){
    askConfirm('confirm_filter_msg').then(function(ok){
      if (!ok) { return; }
      filterTokensBtn.disabled = true;
      filterSpinner.classList.remove('hidden');
      filterLabel.textContent = t('filter_running');
      apiWithStatus('/api/tokens/filter', 'POST', {}).then(function(result){
        filterTokensBtn.disabled = false;
        filterSpinner.classList.add('hidden');
        filterLabel.textContent = t('btn_filter_tokens');
        var data = result.data;
        if (result.status === 401) { return; }
        if (result.status === 400) {
          toast(data && (data.error || data.detail || data.message) ? String(data.error || data.detail || data.message) : t('err_request_failed'), 'error');
          return;
        }
        if (result.status !== 200 || !data || data.success === false) {
          toast(data && (data.error || data.detail || data.message) ? String(data.error || data.detail || data.message) : t('err_request_failed'), 'error');
          return;
        }
        var details = Array.isArray(data.details) ? data.details : [];
        details.forEach(function(detail){
          if (!detail || !detail.masked) { return; }
          var status = normalizeTokenStatus(detail.status);
          if (status === 'invalid') {
            delete tokenStatusByMasked[detail.masked];
            addDeadToken(detail.masked);
            removeLockedToken(detail.masked);
          } else if (status === 'locked') {
            tokenStatusByMasked[detail.masked] = 'locked';
            addLockedToken(detail.masked);
          } else {
            tokenStatusByMasked[detail.masked] = status;
            removeLockedToken(detail.masked);
          }
        });
        persistDeadTokens();
        persistLockedTokens();
        var valid = data.valid || 0;
        var invalid = data.invalid || 0;
        var unknown = data.unknown || 0;
        var lockedCount = typeof data.locked === 'number' ? data.locked
          : details.filter(function(detail){ return detail && normalizeTokenStatus(detail.status) === 'locked'; }).length;
        var removed = typeof data.removed === 'number' ? data.removed : invalid;
        renderTokensHealth({
          total: valid + lockedCount + unknown,
          valid: valid,
          invalid: invalid,
          locked: lockedCount,
          unknown: unknown,
          unchecked: 0,
          last_checked_at: new Date().toISOString()
        });
        toast(t('msg_filter_done')
          .replace('{valid}', valid)
          .replace('{invalid}', removed)
          .replace('{locked}', lockedCount)
          .replace('{unknown}', unknown), 'success');
        loadTokens();
        refreshStatus();
      });
    });
  });

  /* ---------- Settings ---------- */
  function renderWebhookStatus(){
    if (!webhookStatusEl) { return; }
    webhookStatusEl.textContent = webhookSet ? t('settings_webhook_saved') : t('settings_webhook_none');
    webhookStatusEl.className = 'badge ' + (webhookSet ? 'token-badge-valid' : 'badge-connecting');
    if (webhookClearBtn) { webhookClearBtn.classList.toggle('hidden', !webhookSet); }
  }
  function applySettings(settings){
    if (!settings || typeof settings !== 'object') { return; }
    settingsOwnerInput.value = settings.owner_id || '';
    settingsMasked = settings.webhook_url_masked || '';
    webhookSet = !!settings.webhook_set;
    settingsWebhookInput.value = settingsMasked;
    notifyDmToggle.checked = !!settings.notify_dm;
    autoFilterToggle.checked = !!settings.auto_filter_tokens;
    enableTunnelToggle.checked = !!settings.enable_tunnel;
    autoStartToggle.checked = !!settings.auto_start_bots;
    renderWebhookStatus();
  }
  function loadSettings(){
    if (!token) { return; }
    api('/api/settings', 'GET').then(function(data){
      if (!data) { return; }
      applySettings(data.settings || data);
    });
  }
  settingsOwnerInput.addEventListener('input', function(){
    settingsOwnerInput.classList.remove('invalid');
  });
  webhookClearBtn.addEventListener('click', function(){
    settingsWebhookInput.value = '';
    settingsWebhookInput.focus();
  });
  saveSettingsBtn.addEventListener('click', function(){
    var owner = settingsOwnerInput.value.trim();
    if (owner && !/^\d{17,20}$/.test(owner)) {
      settingsOwnerInput.classList.add('invalid');
      settingsOwnerInput.focus();
      toast(t('err_owner_id_invalid'), 'error');
      return;
    }
    var webhookValue = settingsWebhookInput.value.trim();
    var payload = {
      owner_id: owner,
      notify_dm: notifyDmToggle.checked,
      auto_filter_tokens: autoFilterToggle.checked,
      enable_tunnel: enableTunnelToggle.checked,
      auto_start_bots: autoStartToggle.checked
    };
    if (webhookValue !== settingsMasked) { payload.webhook_url = webhookValue; }
    saveSettingsBtn.disabled = true;
    settingsSpinner.classList.remove('hidden');
    apiWithStatus('/api/settings', 'PUT', payload).then(function(result){
      saveSettingsBtn.disabled = false;
      settingsSpinner.classList.add('hidden');
      var data = result.data;
      if (result.status === 401) { return; }
      if (result.status === 200 && data && data.success !== false) {
        if (data.settings) {
          applySettings(data.settings);
        } else {
          if (payload.webhook_url !== undefined) {
            settingsMasked = payload.webhook_url;
            webhookSet = !!payload.webhook_url;
            settingsWebhookInput.value = settingsMasked;
          }
          renderWebhookStatus();
        }
        toast(t('msg_settings_saved'), 'success');
        return;
      }
      toast(data && (data.error || data.detail || data.message) ? String(data.error || data.detail || data.message) : t('err_settings_save'), 'error');
    });
  });
  [currentPwInput, newPwInput].forEach(function(input){
    input.addEventListener('input', function(){ input.classList.remove('invalid'); });
  });
  changePwBtn.addEventListener('click', function(){
    var current = currentPwInput.value;
    var next = newPwInput.value;
    if (!current) {
      currentPwInput.classList.add('invalid'); currentPwInput.focus();
      toast(t('err_enter_current_password'), 'error'); return;
    }
    if (!next) {
      newPwInput.classList.add('invalid'); newPwInput.focus();
      toast(t('err_enter_new_password'), 'error'); return;
    }
    changePwBtn.disabled = true;
    pwSpinner.classList.remove('hidden');
    var headers = {'Content-Type': 'application/json'};
    if (token) { headers['Authorization'] = 'Bearer ' + token; }
    fetch('/api/settings/password', {
      method: 'POST',
      headers: headers,
      body: JSON.stringify({current_password: current, new_password: next})
    }).then(function(res){
      return res.json().catch(function(){ return null; }).then(function(data){
        return {status: res.status, data: data};
      });
    }).then(function(result){
      changePwBtn.disabled = false;
      pwSpinner.classList.add('hidden');
      var data = result.data;
      if (result.status === 200 && data && data.success !== false) {
        currentPwInput.value = '';
        newPwInput.value = '';
        toast(t('msg_password_changed'), 'success');
        return;
      }
      if (result.status === 401) {
        currentPwInput.classList.add('invalid'); currentPwInput.focus();
        toast(t('err_current_password_wrong'), 'error');
        return;
      }
      toast(data && (data.error || data.detail || data.message) ? String(data.error || data.detail || data.message) : t('err_password_change_failed'), 'error');
    }).catch(function(){
      changePwBtn.disabled = false;
      pwSpinner.classList.add('hidden');
      if (token) { toast(t('err_password_change_failed'), 'error'); }
    });
  });
  function showRestartBanner(){
    restarting = true;
    restartBanner.classList.remove('hidden');
    restartDashboardBtn.disabled = true;
    if (restartBannerTimer) { clearTimeout(restartBannerTimer); }
    restartBannerTimer = setTimeout(function(){ hideRestartBanner(); }, 90000);
  }
  function hideRestartBanner(){
    restarting = false;
    if (restartBanner) { restartBanner.classList.add('hidden'); }
    if (restartDashboardBtn) { restartDashboardBtn.disabled = false; }
    if (restartBannerTimer) { clearTimeout(restartBannerTimer); restartBannerTimer = null; }
  }
  restartDashboardBtn.addEventListener('click', function(){
    askConfirm('confirm_restart_msg').then(function(ok){
      if (!ok) { return; }
      showRestartBanner();
      apiWithStatus('/api/system/restart', 'POST', {}).then(function(result){
        var data = result.data;
        if (result.status === 401) { hideRestartBanner(); return; }
        if (result.status === 200 && data && data.success !== false) {
          toast(t('msg_restart_started'), 'info');
          return;
        }
        if (result.status === 0) { return; }
        hideRestartBanner();
        toast(data && (data.error || data.detail || data.message) ? String(data.error || data.detail || data.message) : t('err_restart_failed'), 'error');
      });
    });
  });

  /* ---------- Message Reaction ---------- */
  function parseReactionLink(value){
    var text = String(value || '').trim();
    if (!text) { return null; }
    text = text.split(/[?#]/)[0].trim();
    if (!text) { return null; }
    var withoutScheme = text.replace(/^[a-z][a-z0-9+.-]*:\/\//i, '');
    var segments = withoutScheme.split('/').map(function(seg){ return seg.trim(); }).filter(function(seg){ return seg !== ''; });
    if (!segments.length) { return null; }
    var channelsIdx = -1;
    for (var i = 0; i < segments.length; i++) {
      if (segments[i].toLowerCase() === 'channels') { channelsIdx = i; break; }
    }
    var host = null;
    if (channelsIdx > 0) { host = segments[0]; }
    else if (channelsIdx === -1 && segments[0].indexOf('.') !== -1) { host = segments[0]; }
    if (host && !/^(?:[a-z0-9-]+\.)*(?:discord\.com|discordapp\.com)$/i.test(host)) { return null; }
    var pathSegments = channelsIdx >= 0 ? segments.slice(channelsIdx + 1) : segments;
    if (channelsIdx >= 0 && pathSegments.length < 3) { return null; }
    var ids = pathSegments.filter(function(seg){ return /^\d{17,20}$/.test(seg); });
    if (ids.length < 2) { return null; }
    return { channel_id: ids[ids.length - 2], message_id: ids[ids.length - 1] };
  }
  function submitReaction(){
    var parsed = parseReactionLink(reactionLink.value);
    if (!parsed) {
      reactionLink.classList.add('invalid');
      reactionLink.setAttribute('aria-invalid', 'true');
      toast(t('err_reaction_link_invalid'), 'error');
      return;
    }
    reactionLink.classList.remove('invalid');
    reactionLink.setAttribute('aria-invalid', 'false');

    reactionSend.disabled = true;
    reactionSpinner.classList.remove('hidden');
    apiWithStatus('/api/reaction', 'POST', {
      channel_id: parsed.channel_id,
      message_id: parsed.message_id,
      emoji: ''
    }).then(function(result){
      reactionSend.disabled = false;
      reactionSpinner.classList.add('hidden');
      var data = result.data;
      if (result.status === 200 && data && typeof data.reacted === 'number') {
        if (data.error === 'no_emoji') {
          toast(t('err_reaction_no_emoji'), 'error');
          return;
        }
        if (data.error === 'fetch_failed') {
          toast(t('err_reaction_fetch_failed'), 'error');
          return;
        }
        if (data.success && data.reacted > 0) {
          var msg = t('msg_reaction_sent').replace('{n}', data.reacted);
          if (data.emoji) {
            msg = msg.replace('{emoji}', String(data.emoji));
          } else {
            msg = msg.replace('{emoji} ', '').replace('{emoji}', '');
          }
          toast(msg, 'success');
        } else if (data.success) {
          toast(t('msg_reaction_none'), 'error');
        }
        if (data.success) { return; }
      }
      if (result.status === 500 || result.status === 503) {
        toast(t('err_server_error'), 'error');
        return;
      }
      toast(data && data.detail ? String(data.detail) : t('err_request_failed'), 'error');
    });
  }
  reactionLink.addEventListener('input', function(){
    reactionLink.classList.remove('invalid');
    reactionLink.setAttribute('aria-invalid', 'false');
  });
  reactionSend.addEventListener('click', submitReaction);

  /* ---------- Modals: Move / Chat ---------- */
  function openModal(el){
    el.classList.remove('hidden');
    var first = el.querySelector('input, textarea, button');
    if (first) { first.focus(); }
  }
  function closeModal(el){
    if (el) { el.classList.add('hidden'); }
  }
  function openMoveModal(botId){
    moveBotId = botId;
    moveChannels.innerHTML = '<div class="muted">' + esc(t('move_loading')) + '</div>';
    openModal(moveModal);
    api('/api/bots/' + encodeURIComponent(botId) + '/voice-channels', 'GET').then(function(data){
      if (!data) { toast(t('err_request_failed'), 'error'); closeModal(moveModal); return; }
      var channels = data.channels || [];
      if (!channels.length) {
        moveChannels.innerHTML = '<div class="muted">' + esc(t('move_empty')) + '</div>';
        return;
      }
      moveChannels.innerHTML = channels.map(function(ch){
        var limit = ch.user_limit ? String(ch.user_limit) : '∞';
        return '<button class="channel-item" type="button" data-channel-id="' + esc(ch.id) + '">'
          + '<span>' + esc(ch.name) + '</span>'
          + '<span class="channel-meta">' + esc(ch.guild_name) + ' · ' + (ch.member_count || 0) + '/' + limit + '</span>'
          + '</button>';
      }).join('');
    });
  }
  moveChannels.addEventListener('click', function(event){
    var item = event.target.closest('.channel-item');
    if (!item || !moveBotId) { return; }
    var channelId = item.getAttribute('data-channel-id');
    api('/api/move', 'POST', {target_channel_id: channelId, bot_ids: [moveBotId]}).then(function(data){
      if (!data) { toast(t('err_request_failed'), 'error'); return; }
      toast(t('msg_moved').replace('{n}', data.moved), 'success');
      closeModal(moveModal);
    });
  });
  moveCancel.addEventListener('click', function(){ closeModal(moveModal); });
  moveModal.addEventListener('click', function(event){
    if (event.target === moveModal) { closeModal(moveModal); }
  });

  function openChatModal(botId){
    chatBotId = botId;
    chatChannel.value = localStorage.getItem(CHAT_CHANNEL_KEY) || '';
    chatMessage.value = '';
    openModal(chatModal);
    chatChannel.focus();
  }
  function sendChatSingle(){
    var channelId = chatChannel.value.trim();
    var message = chatMessage.value.trim();
    if (!channelId) { toast(t('err_enter_channel_id'), 'error'); return; }
    if (!message) { toast(t('err_enter_message'), 'error'); return; }
    localStorage.setItem(CHAT_CHANNEL_KEY, channelId);
    api('/api/chat/single', 'POST', {bot_id: chatBotId, channel_id: channelId, message: message}).then(function(data){
      if (!data || !data.sent) { toast(t('err_request_failed'), 'error'); return; }
      toast(t('msg_chat_sent'), 'success');
      closeModal(chatModal);
    });
  }
  chatSend.addEventListener('click', sendChatSingle);
  chatMessage.addEventListener('keydown', function(event){
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { sendChatSingle(); }
  });
  chatCancel.addEventListener('click', function(){ closeModal(chatModal); });
  chatModal.addEventListener('click', function(event){
    if (event.target === chatModal) { closeModal(chatModal); }
  });

  /* ---------- Chat All ---------- */
  chatAllChannel.value = localStorage.getItem(CHAT_CHANNEL_KEY) || '';
  chatAllSend.addEventListener('click', function(){
    var channelId = chatAllChannel.value.trim();
    var message = chatAllMessage.value.trim();
    var delay = parseFloat(chatAllDelay.value);
    if (!channelId) { toast(t('err_enter_channel_id'), 'error'); return; }
    if (!message) { toast(t('err_enter_message'), 'error'); return; }
    if (!isFinite(delay) || delay < 0) { delay = 0; }
    localStorage.setItem(CHAT_CHANNEL_KEY, channelId);
    chatAllSend.disabled = true;
    api('/api/chat/all', 'POST', {channel_id: channelId, message: message, delay: delay}).then(function(data){
      chatAllSend.disabled = false;
      if (!data) { toast(t('err_request_failed'), 'error'); return; }
      toast(t('msg_chat_all_sent').replace('{n}', data.sent), 'success');
    });
  });

  /* ---------- Tabs ---------- */
  var TAB_STORAGE_KEY = 'mgl_active_tab';
  var TAB_NAMES = ['control', 'tokens', 'log', 'settings'];
  var tabButtons = Array.prototype.slice.call(document.querySelectorAll('.tab-btn'));
  var tabPanels = {
    control: $('panel-control'),
    tokens: $('panel-tokens'),
    log: $('panel-log'),
    settings: $('panel-settings')
  };
  var tabButtonsByName = {};
  tabButtons.forEach(function(btn){ tabButtonsByName[btn.getAttribute('data-tab')] = btn; });
  function savedTabName(){
    try {
      var saved = localStorage.getItem(TAB_STORAGE_KEY);
      return TAB_NAMES.indexOf(saved) !== -1 ? saved : 'control';
    } catch (err) { return 'control'; }
  }
  function scrollLogToBottom(){
    if (!logConsole) { return; }
    logConsole.scrollTop = logConsole.scrollHeight;
    if (window.requestAnimationFrame) {
      window.requestAnimationFrame(function(){ logConsole.scrollTop = logConsole.scrollHeight; });
    }
  }
  function ensureTokenPanelOpen(){
    if (!tokenBody || !tokenBody.classList.contains('hidden')) { return; }
    tokenBody.classList.remove('hidden');
    if (tokenHead) {
      tokenHead.classList.add('open');
      tokenHead.setAttribute('aria-expanded', 'true');
    }
    if (token && !isTokenExpired(token)) { loadTokens(); }
  }
  function activateTab(name){
    var active = TAB_NAMES.indexOf(name) !== -1 ? name : 'control';
    TAB_NAMES.forEach(function(tabName){
      var selected = tabName === active;
      var btn = tabButtonsByName[tabName];
      if (btn) {
        btn.setAttribute('aria-selected', selected ? 'true' : 'false');
        btn.tabIndex = selected ? 0 : -1;
      }
      var panel = tabPanels[tabName];
      if (panel) { panel.hidden = !selected; }
    });
    try { localStorage.setItem(TAB_STORAGE_KEY, active); } catch (err) {}
    if (active === 'log') { scrollLogToBottom(); }
    if (active === 'tokens') { ensureTokenPanelOpen(); }
    return active;
  }
  tabButtons.forEach(function(btn){
    btn.addEventListener('click', function(){ activateTab(btn.getAttribute('data-tab')); });
  });
  var tabList = document.querySelector('.tab-bar');
  if (tabList) {
    tabList.addEventListener('keydown', function(event){
      var keys = ['ArrowRight', 'ArrowLeft', 'Home', 'End'];
      if (keys.indexOf(event.key) === -1) { return; }
      var focusedName = document.activeElement && document.activeElement.getAttribute('data-tab');
      var current = TAB_NAMES.indexOf(focusedName);
      if (current === -1) { return; }
      var next = current;
      if (event.key === 'ArrowRight') { next = (current + 1) % TAB_NAMES.length; }
      else if (event.key === 'ArrowLeft') { next = (current - 1 + TAB_NAMES.length) % TAB_NAMES.length; }
      else if (event.key === 'Home') { next = 0; }
      else if (event.key === 'End') { next = TAB_NAMES.length - 1; }
      event.preventDefault();
      activateTab(TAB_NAMES[next]);
      var btn = tabButtonsByName[TAB_NAMES[next]];
      if (btn) { btn.focus(); }
    });
  }

  /* ---------- Init ---------- */
  injectAssets();
  applyLanguage();
  activateTab(savedTabName());
  modeSelect.addEventListener('change', function(){
    leaderWrap.classList.toggle('hidden', modeSelect.value !== 'auto_room');
  });
  setInterval(function(){
    statUptime.textContent = fmtUptime(baseUptime + (Date.now() - baseUptimeStamp) / 1000);
  }, 1000);
  setInterval(function(){ if (token) { refreshStatus(); } }, 30000);

  if (token && !isTokenExpired(token)) {
    showDashboard();
    connectWS();
    refreshStatus();
  } else {
    token = '';
    localStorage.removeItem(TOKEN_KEY);
    showLogin();
    passwordInput.focus();
  }
})();
</script>
</body>
</html>
"""
