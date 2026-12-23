#!/usr/bin/env python3
"""Token Tools — a dark Textual console for inspecting Discord tokens.

Run from this directory:

    ../.venv/bin/python token_tui.py

Requires ``textual>=8`` and ``aiohttp`` to be installed in ``../.venv``.
The UI mirrors the checks from ``check_info_token.py`` but never overwrites
``tokens.txt``. Bulk runs write:

    tokens_valid.txt    valid tokens (one per line)
    dead_tokens.txt     dead tokens (only when there are any)
    token_details.csv   account details (only when there are valid accounts)
    tokens.bak          backup of the raw input

All file IO is resolved from this file's own directory, not the cwd.
"""

from __future__ import annotations

import asyncio
import csv
import io
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Iterable, Sequence, cast

import aiohttp
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import (
    Button,
    DataTable,
    Input,
    LoadingIndicator,
    ProgressBar,
    RichLog,
    Static,
)
from textual.worker import Worker

BASE_DIR: Final[Path] = Path(__file__).resolve().parent
TOKENS_FILE: Final[Path] = BASE_DIR / "tokens.txt"
VALID_FILE: Final[Path] = BASE_DIR / "tokens_valid.txt"
DEAD_FILE: Final[Path] = BASE_DIR / "dead_tokens.txt"
DETAILS_FILE: Final[Path] = BASE_DIR / "token_details.csv"
BACKUP_FILE: Final[Path] = BASE_DIR / "tokens.bak"

API_URL: Final[str] = "https://discord.com/api/v9/users/@me"
DEFAULT_CONCURRENCY: Final[int] = 20
MIN_CONCURRENCY: Final[int] = 1
MAX_CONCURRENCY: Final[int] = 50
PREVIEW_LENGTH: Final[int] = 10
MAX_TABLE_ROWS: Final[int] = 1000
REQUEST_TIMEOUT: Final[float] = 30.0

# Palette used by Rich renderables. The stylesheet mirrors these values.
COLOR_TEXT: Final[str] = "#e8ecf4"
COLOR_MUTED: Final[str] = "#8a94a8"
COLOR_DIM: Final[str] = "#5f6b80"
COLOR_ACCENT: Final[str] = "#e8b15e"
COLOR_VALID: Final[str] = "#3ddc97"
COLOR_DEAD: Final[str] = "#f2636f"

MENU_NOTE: Final[str] = (
    "tokens.txt is read-only  ·  results: tokens_valid.txt, dead_tokens.txt, "
    "token_details.csv"
)


# ---------------------------------------------------------------------------
# Discord checks and file helpers
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class TokenCheck:
    """Outcome of checking a single token."""

    token: str
    valid: bool
    username: str = ""
    email: str | None = None
    phone: str | None = None
    verified: bool = False
    message: str = ""
    http_status: int | None = None
    elapsed: float = 0.0


async def check_token(
    session: aiohttp.ClientSession,
    token: str,
    semaphore: asyncio.Semaphore,
) -> TokenCheck:
    """Check one token against Discord's ``/@me`` endpoint."""

    if not token or len(token) < 10:
        return TokenCheck(
            token=token, valid=False, message="Format error (token too short)"
        )

    async with semaphore:
        started = time.perf_counter()
        try:
            async with session.get(
                API_URL, headers={"Authorization": token}
            ) as response:
                if response.status == 200:
                    try:
                        data = await response.json(content_type=None)
                    except (ValueError, aiohttp.ContentTypeError):
                        return TokenCheck(
                            token=token,
                            valid=False,
                            message="Unreadable response",
                            http_status=200,
                            elapsed=time.perf_counter() - started,
                        )
                    username = str(data.get("username") or "unknown")
                    discriminator = str(data.get("discriminator") or "0")
                    email = data.get("email")
                    phone = data.get("phone")
                    return TokenCheck(
                        token=token,
                        valid=True,
                        username=f"{username}#{discriminator}",
                        email=email if isinstance(email, str) and email else None,
                        phone=phone if isinstance(phone, str) and phone else None,
                        verified=bool(data.get("verified", False)),
                        message="OK",
                        http_status=200,
                        elapsed=time.perf_counter() - started,
                    )
                if response.status == 401:
                    message = "Unauthorized (dead)"
                elif response.status == 403:
                    message = "Locked (phone/verification)"
                elif response.status == 429:
                    message = "Rate limited"
                else:
                    message = f"HTTP {response.status}"
                return TokenCheck(
                    token=token,
                    valid=False,
                    message=message,
                    http_status=response.status,
                    elapsed=time.perf_counter() - started,
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return TokenCheck(token=token, valid=False, message="Timed out")
        except aiohttp.ClientError as exc:
            return TokenCheck(
                token=token,
                valid=False,
                message=f"Network error ({type(exc).__name__})",
            )
        except Exception as exc:  # noqa: BLE001 - report, never crash the UI
            detail = f"{type(exc).__name__}: {exc}"
            return TokenCheck(token=token, valid=False, message=detail[:120])


def mask_token(token: str) -> str:
    """Return the first ten characters of a token, plus an ellipsis."""

    if len(token) <= PREVIEW_LENGTH:
        return token
    return f"{token[:PREVIEW_LENGTH]}…"


def read_tokens(path: Path) -> tuple[list[str], list[str]]:
    """Read a token file and return ``(raw, unique)`` preserving order."""

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    raw = [line.strip() for line in text.splitlines() if line.strip()]
    return raw, list(dict.fromkeys(raw))


def count_tokens(path: Path) -> int:
    """Count non-empty lines in a token file."""

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    return sum(1 for line in text.splitlines() if line.strip())


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text through a temporary file so a partial write can't corrupt it."""

    temp = path.with_name(f"{path.name}.tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temp, path)
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def _lines(values: Iterable[str]) -> str:
    joined = "\n".join(values)
    return f"{joined}\n" if joined else ""


def write_run_outputs(raw: Sequence[str], checks: Sequence[TokenCheck]) -> list[str]:
    """Write run artefacts safely and return the file names that were written."""

    valid_checks = [check for check in checks if check.valid]
    dead_checks = [check for check in checks if not check.valid]
    saved: list[str] = []

    _atomic_write_text(BACKUP_FILE, _lines(raw))
    saved.append(BACKUP_FILE.name)

    # Always replace the valid list so stale tokens from a previous run disappear.
    _atomic_write_text(VALID_FILE, _lines([check.token for check in valid_checks]))
    saved.append(VALID_FILE.name)

    # Never wipe an existing dead list when this run found no dead tokens.
    if dead_checks:
        _atomic_write_text(DEAD_FILE, _lines([check.token for check in dead_checks]))
        saved.append(DEAD_FILE.name)

    if valid_checks:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["Token", "Username", "Email", "Phone", "Verified"])
        for check in valid_checks:
            writer.writerow(
                [
                    check.token,
                    check.username,
                    check.email or "",
                    check.phone or "",
                    str(check.verified),
                ]
            )
        _atomic_write_text(DETAILS_FILE, buffer.getvalue())
        saved.append(DETAILS_FILE.name)

    return saved


def load_details(path: Path) -> tuple[list[dict[str, str]], bool]:
    """Load the details CSV, returning up to ``MAX_TABLE_ROWS`` rows + truncation flag."""

    fields = ("Token", "Username", "Email", "Phone", "Verified")
    if not path.exists():
        return [], False

    rows: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return [], False
        for record in reader:
            token = (record.get("Token") or "").strip()
            if not token:
                continue
            rows.append({field: (record.get(field) or "").strip() for field in fields})
            if len(rows) > MAX_TABLE_ROWS:
                return rows, True
    return rows, False


# ---------------------------------------------------------------------------
# Small shared widgets
# ---------------------------------------------------------------------------


class AppHeader(Horizontal):
    """Persistent brand bar."""

    def __init__(self, context: str) -> None:
        super().__init__(classes="topbar")
        # NOTE: do not use ``_context`` here — MessagePump._context is a method.
        self._scope = context

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble(
                ("◆ ", f"bold {COLOR_ACCENT}"),
                ("TOKEN", f"bold {COLOR_TEXT}"),
                (" / ", COLOR_DIM),
                ("TOOLS", f"bold {COLOR_ACCENT}"),
            ),
            classes="brand",
        )
        yield Static(
            f"{self._scope.upper()}  ·  DISCORD API V9",
            classes="topbar-meta",
            markup=False,
        )


class PageTitle(Horizontal):
    """Screen title with a right-aligned keyboard hint and a hairline rule."""

    def __init__(self, title: str, hint: str) -> None:
        super().__init__(classes="page-title-row")
        self._title = title
        self._hint = hint

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble(("▌ ", COLOR_ACCENT), (self._title.upper(), "bold")),
            classes="page-title",
        )
        yield Static(self._hint.upper(), classes="page-hint", markup=False)


def menu_label(key: str, title: str, description: str) -> Text:
    """Build a menu row label with a key chip and a fixed description column."""

    return Text.assemble(
        (f" {key} ", f"bold #0a0c11 on {COLOR_ACCENT}"),
        ("   ", ""),
        (f"{title:<26}", f"bold {COLOR_TEXT}"),
        (description, COLOR_MUTED),
    )


def action_label(label: str, hint: str) -> Text:
    return Text.assemble(
        (label, f"bold {COLOR_TEXT}"),
        (f"  [{hint}]", COLOR_DIM),
    )


def primary_action_label(label: str, hint: str) -> Text:
    return Text.assemble(
        (label, "bold #14100a"),
        (f"  [{hint}]", "#5c4310"),
    )


def quiet_action_label(label: str, hint: str) -> Text:
    return Text.assemble(
        (label, f"bold {COLOR_MUTED}"),
        (f"  [{hint}]", COLOR_DIM),
    )


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


class TokenScreen(Screen[None]):
    """Common screen base with a typed app accessor."""

    @property
    def token_app(self) -> TokenToolsApp:
        return cast("TokenToolsApp", self.app)


class MenuScreen(TokenScreen):
    """Landing screen with the operation list."""

    BINDINGS = [
        Binding("1", "open_single", "Single token", show=True),
        Binding("2", "open_bulk", "Bulk check", show=True),
        Binding("3", "open_results", "Saved results", show=True),
        Binding("4", "open_settings", "Settings", show=True),
        Binding("q", "quit_app", "Quit", show=True),
    ]

    def compose(self) -> ComposeResult:
        yield AppHeader("main menu")
        with Vertical(classes="page menu-page"):
            yield PageTitle("Main menu", "1–4  select  ·  q  quit")
            with Vertical(id="menu-list"):
                yield Button(
                    menu_label("1", "Check single token", "inspect one token"),
                    id="menu-single",
                    classes="menu-row",
                )
                yield Button(
                    menu_label("2", "Check tokens from file", "bulk run over tokens.txt"),
                    id="menu-bulk",
                    classes="menu-row",
                )
                yield Button(
                    menu_label("3", "View saved results", "accounts from the last run"),
                    id="menu-results",
                    classes="menu-row",
                )
                yield Button(
                    menu_label(
                        "4", "Settings", f"parallel requests  ·  {DEFAULT_CONCURRENCY}"
                    ),
                    id="menu-settings",
                    classes="menu-row",
                )
                yield Button(
                    menu_label("q", "Quit", "leave the console"),
                    id="menu-quit",
                    classes="menu-row",
                )
            yield Static(MENU_NOTE, id="menu-note", markup=False)
        with Horizontal(id="menu-footer"):
            yield Static("tokens.txt  ·  checking…", id="menu-tokens", markup=False)
            yield Static("last run  ·  none this session", id="menu-last", markup=False)

    def on_mount(self) -> None:
        self._sync_menu()
        self.query_one("#menu-single", Button).focus()
        self._schedule_status()

    def on_screen_resume(self) -> None:
        self._sync_menu()
        self._schedule_status()

    def _schedule_status(self) -> None:
        self.run_worker(self._refresh_status(), group="menu-status", exclusive=True)

    def _sync_menu(self) -> None:
        settings = self.query_one("#menu-settings", Button)
        settings.label = menu_label(
            "4", "Settings", f"parallel requests  ·  {self.token_app.concurrency}"
        )

    async def _refresh_status(self) -> None:
        try:
            count = await asyncio.to_thread(count_tokens, TOKENS_FILE)
            token_text = f"tokens.txt  ·  {count} token{'' if count == 1 else 's'}"
        except FileNotFoundError:
            token_text = "tokens.txt  ·  not found"
        except Exception:  # noqa: BLE001 - status line must never crash the menu
            token_text = "tokens.txt  ·  unreadable"

        app = self.token_app
        if app.last_run_at is None:
            last_text = "last run  ·  none this session"
        else:
            last_text = (
                f"last run  ·  {app.last_run_at:%H:%M}  ·  "
                f"{app.last_valid} valid / {app.last_dead} dead"
            )

        if not self.is_attached:
            return
        self.query_one("#menu-tokens", Static).update(token_text)
        self.query_one("#menu-last", Static).update(last_text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        actions = {
            "menu-single": self.action_open_single,
            "menu-bulk": self.action_open_bulk,
            "menu-results": self.action_open_results,
            "menu-settings": self.action_open_settings,
            "menu-quit": self.action_quit_app,
        }
        action = actions.get(event.button.id or "")
        if action is not None:
            action()

    def action_open_single(self) -> None:
        self.app.push_screen(SingleTokenScreen())

    def action_open_bulk(self) -> None:
        self.app.push_screen(BulkCheckScreen())

    def action_open_results(self) -> None:
        self.app.push_screen(ResultsScreen())

    def action_open_settings(self) -> None:
        self.app.push_screen(SettingsScreen())

    def action_quit_app(self) -> None:
        self.app.exit()


class SingleTokenScreen(TokenScreen):
    """Paste one token, run one check, show a verdict card."""

    BINDINGS = [
        Binding("escape", "go_back", "Back", show=True),
    ]

    FIELDS: Final[tuple[tuple[str, str], ...]] = (
        ("USERNAME", "value-username"),
        ("EMAIL", "value-email"),
        ("PHONE", "value-phone"),
        ("VERIFIED", "value-verified"),
        ("STATUS", "value-status"),
    )

    def __init__(self) -> None:
        super().__init__()
        self._running = False
        self._worker: Worker[None] | None = None

    def compose(self) -> ComposeResult:
        yield AppHeader("single token")
        with Vertical(classes="page single-page"):
            yield PageTitle("Single token check", "esc  back")
            with Horizontal(classes="field-head"):
                yield Static("TOKEN", classes="section-label")
                yield Static(
                    "masked input  ·  ctrl+v paste", classes="field-note", markup=False
                )
            with Horizontal(id="token-row"):
                yield Input(
                    placeholder="Paste token here…",
                    password=True,
                    id="token-input",
                )
                yield Button(
                    primary_action_label("Check", "enter"),
                    id="btn-check",
                    variant="primary",
                )
            with Horizontal(id="single-actions"):
                yield Button(
                    action_label("Check another", "clear"),
                    id="btn-another",
                )
                yield Button(
                    quiet_action_label("Back", "esc"),
                    id="btn-back",
                    flat=True,
                )
                yield LoadingIndicator(id="check-loading")
            with Vertical(id="result-panel"):
                with Horizontal(id="verdict-row"):
                    yield Static("AWAITING", id="verdict-badge")
                    yield Static(
                        "Paste a token above and press enter.",
                        id="verdict-summary",
                        markup=False,
                    )
                with Grid(id="result-fields"):
                    for label, field_id in self.FIELDS:
                        yield Static(label, classes="field-label")
                        yield Static("—", id=field_id, classes="field-value", markup=False)
                with Horizontal(id="result-footer"):
                    yield Static("", id="token-echo", markup=False)
                    yield Static("", id="result-time", markup=False)

    def on_mount(self) -> None:
        self.query_one("#token-input", Input).focus()

    def on_unmount(self) -> None:
        if self._worker is not None and not self._worker.is_finished:
            self._worker.cancel()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "token-input":
            event.stop()
            self._start_check(event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "btn-check":
            self._start_check(self.query_one("#token-input", Input).value)
        elif button_id == "btn-another":
            self._reset()
        elif button_id == "btn-back":
            self.action_go_back()

    def _start_check(self, raw_token: str) -> None:
        if self._running:
            return
        token = raw_token.strip()
        if not token:
            self.notify(
                "Paste a token into the field first.",
                title="No token",
                severity="warning",
            )
            self.query_one("#token-input", Input).focus()
            return
        self._running = True
        self._set_busy(True)
        self._worker = self._check_worker(token)

    @work(exclusive=True, group="single", exit_on_error=False)
    async def _check_worker(self, token: str) -> None:
        result: TokenCheck | None = None
        try:
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                result = await check_token(session, token, asyncio.Semaphore(1))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced in the panel
            if self.is_attached:
                self.notify(
                    f"Check failed: {exc}", title="Error", severity="error", markup=False
                )
                self._show_failure(str(exc))
            return
        finally:
            if self.is_attached:
                self._set_busy(False)
        if result is not None and self.is_attached:
            self._show_result(result)

    def _set_busy(self, busy: bool) -> None:
        self._running = busy
        self.query_one("#token-input", Input).disabled = busy
        self.query_one("#btn-check", Button).disabled = busy
        self.query_one("#btn-another", Button).disabled = busy
        self.query_one("#check-loading", LoadingIndicator).display = busy
        if busy:
            self._paint_badge("CHECKING", "busy")
            self.query_one("#verdict-summary", Static).update(
                "Contacting discord.com…"
            )
            self.query_one("#result-panel").remove_class("valid", "dead")
            self.query_one("#result-panel").add_class("busy")
        else:
            self.query_one("#result-panel").remove_class("busy")
            self.query_one("#token-input", Input).focus()

    def _paint_badge(self, label: str, kind: str | None) -> None:
        badge = self.query_one("#verdict-badge", Static)
        badge.update(label)
        badge.remove_class("valid", "dead", "busy")
        if kind is not None:
            badge.add_class(kind)

    def _show_result(self, result: TokenCheck) -> None:
        panel = self.query_one("#result-panel")
        panel.remove_class("busy", "valid", "dead")
        if result.valid:
            self._paint_badge("VALID", "valid")
            panel.add_class("valid")
            summary = Text.assemble(
                (result.username, f"bold {COLOR_VALID}"),
                (
                    "  ·  verified" if result.verified else "  ·  unverified",
                    COLOR_MUTED,
                ),
            )
        else:
            self._paint_badge("DEAD", "dead")
            panel.add_class("dead")
            summary = Text.assemble(
                (result.message, COLOR_TEXT),
                ("  ·  no account access", COLOR_MUTED),
            )
        self.query_one("#verdict-summary", Static).update(summary)
        self._set_value("value-username", Text(result.username or "—"))
        self._set_value("value-email", Text(result.email or "No email"))
        self._set_value("value-phone", Text(result.phone or "No phone"))
        self._set_value(
            "value-verified",
            Text(
                "yes" if result.verified else "no",
                style=COLOR_VALID if result.verified else COLOR_MUTED,
            ),
        )
        self._set_value("value-status", Text(result.message))
        self.query_one("#token-echo", Static).update(
            f"token  {mask_token(result.token)}"
        )
        elapsed_ms = max(1, round(result.elapsed * 1000))
        self.query_one("#result-time", Static).update(f"{elapsed_ms} ms")

    def _show_failure(self, message: str) -> None:
        panel = self.query_one("#result-panel")
        panel.remove_class("busy", "valid")
        panel.add_class("dead")
        self._paint_badge("ERROR", "dead")
        self.query_one("#verdict-summary", Static).update(
            Text.assemble(("The check could not finish.", COLOR_TEXT))
        )
        self._set_value("value-status", Text(message))

    def _set_value(self, field_id: str, value: Text) -> None:
        self.query_one(f"#{field_id}", Static).update(value)

    def _reset(self) -> None:
        token_input = self.query_one("#token-input", Input)
        token_input.disabled = False
        token_input.value = ""
        self._paint_badge("AWAITING", None)
        self.query_one("#verdict-summary", Static).update(
            "Paste a token above and press enter."
        )
        for _, field_id in self.FIELDS:
            self._set_value(field_id, Text("—"))
        self.query_one("#token-echo", Static).update("")
        self.query_one("#result-time", Static).update("")
        panel = self.query_one("#result-panel")
        panel.remove_class("valid", "dead", "busy")
        token_input.focus()

    def action_go_back(self) -> None:
        self.app.pop_screen()


class BulkCheckScreen(TokenScreen):
    """Run the whole tokens.txt file with live progress and a scrolling log."""

    BINDINGS = [
        Binding("escape", "go_back", "Back / cancel", show=True),
        Binding("r", "reload", "Run again", show=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._running = False
        self._worker: Worker[None] | None = None
        self._raw: list[str] = []

    def compose(self) -> ComposeResult:
        yield AppHeader("bulk check")
        with Vertical(classes="page bulk-page"):
            yield PageTitle("Bulk check", "esc  back  ·  r  run again")
            with Horizontal(id="bulk-meta"):
                yield Static(
                    "Reading tokens.txt…", id="bulk-source", markup=False
                )
                yield Static("tokens.txt", id="bulk-file", markup=False)
            with Horizontal(id="bulk-progress-row"):
                yield ProgressBar(total=None, show_eta=True, id="bulk-bar")
                yield Static("—", id="bulk-count", markup=False)
            yield RichLog(
                id="bulk-log",
                max_lines=5000,
                min_width=20,
                wrap=False,
                markup=False,
                auto_scroll=True,
            )
            with Horizontal(id="bulk-outcome-row"):
                yield Static(
                    "Reading tokens.txt…", id="bulk-outcome", markup=False
                )
                yield Static("", id="bulk-saved", markup=False)
            with Horizontal(id="bulk-actions"):
                yield Button(
                    quiet_action_label("Back", "esc"),
                    id="btn-bulk-back",
                    flat=True,
                )
                yield Button(
                    action_label("Run again", "r"),
                    id="btn-rerun",
                    disabled=True,
                )
                yield Button(
                    action_label("View results", ""),
                    id="btn-results",
                    disabled=True,
                )

    def on_mount(self) -> None:
        self._worker = self._load_and_run()

    def on_unmount(self) -> None:
        if self._worker is not None and not self._worker.is_finished:
            self._worker.cancel()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "btn-bulk-back":
            self.action_go_back()
        elif button_id == "btn-rerun":
            self.action_reload()
        elif button_id == "btn-results":
            self.app.push_screen(ResultsScreen())

    @work(exclusive=True, group="bulk", exit_on_error=False)
    async def _load_and_run(self) -> None:
        log = self.query_one("#bulk-log", RichLog)
        log.clear()
        log.write(Text("Reading tokens.txt…", style=COLOR_MUTED))
        self._reset_progress()
        self.query_one("#bulk-source", Static).update("Reading tokens.txt…")
        self.query_one("#bulk-outcome", Static).update(
            Text("Reading tokens.txt…", style=COLOR_MUTED)
        )
        self.query_one("#bulk-saved", Static).update("")
        self.query_one("#btn-results", Button).disabled = True

        try:
            raw, unique = await asyncio.to_thread(read_tokens, TOKENS_FILE)
        except FileNotFoundError:
            self._show_missing()
            return
        except Exception as exc:  # noqa: BLE001 - friendly failure, no traceback
            self._show_missing(detail=f"{type(exc).__name__}: {exc}")
            return

        self._raw = raw
        duplicates = len(raw) - len(unique)
        self.query_one("#bulk-source", Static).update(
            Text.assemble(
                (str(len(raw)), f"bold {COLOR_TEXT}"),
                (" read  ·  ", COLOR_MUTED),
                (str(len(unique)), f"bold {COLOR_TEXT}"),
                (" unique  ·  ", COLOR_MUTED),
                (str(duplicates), f"bold {COLOR_ACCENT}"),
                (" duplicates removed", COLOR_MUTED),
            )
        )

        if not unique:
            log.write(
                Text("tokens.txt contains no tokens.", style=f"bold {COLOR_ACCENT}")
            )
            self.query_one("#bulk-outcome", Static).update(
                Text("Nothing to check.", style=COLOR_MUTED)
            )
            self.query_one("#bulk-count", Static).update("[0/0]")
            self._set_bar(0)
            self.notify(
                "tokens.txt has no tokens to check.",
                title="Empty file",
                severity="warning",
            )
            self.query_one("#btn-rerun", Button).disabled = False
            return

        log.write(
            Text(
                f"Checking {len(unique)} unique tokens…",
                style=COLOR_MUTED,
            )
        )
        await self._run_checks(unique)

    async def _run_checks(self, unique: Sequence[str]) -> None:
        total = len(unique)
        checks: list[TokenCheck] = []
        self._set_running(True)
        self._set_bar(total)
        count = self.query_one("#bulk-count", Static)
        count.update(f"[0/{total}]")
        self.query_one("#bulk-outcome", Static).update(
            Text.assemble(
                (f"{self.token_app.concurrency} parallel requests", f"bold {COLOR_ACCENT}"),
                ("  ·  running", COLOR_MUTED),
            )
        )

        log = self.query_one("#bulk-log", RichLog)
        bar = self.query_one("#bulk-bar", ProgressBar)
        semaphore = asyncio.Semaphore(self.token_app.concurrency)
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        tasks: list[asyncio.Task[TokenCheck]] = []
        started = time.perf_counter()

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                tasks = [
                    asyncio.create_task(check_token(session, token, semaphore))
                    for token in unique
                ]
                try:
                    for completed in asyncio.as_completed(tasks):
                        result = await completed
                        checks.append(result)
                        done = len(checks)
                        bar.advance(1)
                        count.update(f"[{done}/{total}]")
                        log.write(self._result_line(result))
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            if self.is_attached:
                self.notify(
                    "Run cancelled — your files were left untouched.",
                    title="Bulk check",
                    severity="warning",
                )
                log.write(
                    Text(
                        "Run cancelled — no files were written.",
                        style=f"bold {COLOR_ACCENT}",
                    )
                )
            raise
        except Exception as exc:  # noqa: BLE001 - keep the screen alive
            if self.is_attached:
                log.write(
                    Text(
                        f"Run failed: {type(exc).__name__}: {exc}",
                        style=f"bold {COLOR_DEAD}",
                    )
                )
                self.notify(
                    f"Run failed: {exc}", title="Bulk check", severity="error"
                )
            return
        finally:
            if self.is_attached:
                self._set_running(False)

        if not self.is_attached:
            return

        elapsed = time.perf_counter() - started
        valid = sum(1 for check in checks if check.valid)
        dead = len(checks) - valid

        try:
            saved = await asyncio.to_thread(write_run_outputs, self._raw, checks)
        except Exception as exc:  # noqa: BLE001 - report write failures clearly
            log.write(
                Text(
                    f"Could not save results: {type(exc).__name__}: {exc}",
                    style=f"bold {COLOR_DEAD}",
                )
            )
            self.notify(
                f"Could not save results: {exc}",
                title="File write failed",
                severity="error",
            )
            return

        self.token_app.record_run(valid, dead)
        self._log_done(valid, dead, elapsed, saved)
        self._show_outcome(valid, dead, elapsed, saved)
        self.query_one("#btn-results", Button).disabled = valid == 0
        self.notify(
            f"{valid} valid · {dead} dead",
            title="Bulk check complete",
            severity="information",
        )

    def _set_running(self, running: bool) -> None:
        self._running = running
        back = self.query_one("#btn-bulk-back", Button)
        if running:
            back.label = action_label("Cancel run", "esc")
            back.add_class("cancel")
        else:
            back.label = quiet_action_label("Back", "esc")
            back.remove_class("cancel")
        self.query_one("#btn-rerun", Button).disabled = running

    def _reset_progress(self) -> None:
        self._set_bar(None)
        self.query_one("#bulk-count", Static).update("—")

    def _set_bar(self, total: float | None) -> None:
        self.query_one("#bulk-bar", ProgressBar).update(total=total, progress=0)

    def _result_line(self, result: TokenCheck) -> Text:
        line = Text()
        line.append(datetime.now().strftime("%H:%M:%S"), style=COLOR_DIM)
        line.append("  ")
        if result.valid:
            line.append("VALID", style=f"bold {COLOR_VALID}")
            line.append(
                f" | {result.username} | {result.email or 'No email'}",
                style=COLOR_TEXT,
            )
        else:
            line.append("DEAD ", style=f"bold {COLOR_DEAD}")
            line.append(
                f" | {result.message} | {mask_token(result.token)}",
                style=COLOR_MUTED,
            )
        return line

    def _log_done(
        self, valid: int, dead: int, elapsed: float, saved: Sequence[str]
    ) -> None:
        log = self.query_one("#bulk-log", RichLog)
        done = Text()
        done.append("DONE", style=f"bold {COLOR_ACCENT}")
        done.append(
            f"  {valid} valid · {dead} dead · {elapsed:.1f}s", style=COLOR_TEXT
        )
        log.write(done)
        log.write(Text(f"saved  {' · '.join(saved)}", style=COLOR_DIM))
        log.write(Text("tokens.txt was not modified.", style=COLOR_DIM))
        if valid == 0:
            log.write(
                Text(
                    "token_details.csv left unchanged (no valid accounts).",
                    style=COLOR_DIM,
                )
            )

    def _show_outcome(
        self, valid: int, dead: int, elapsed: float, saved: Sequence[str]
    ) -> None:
        self.query_one("#bulk-outcome", Static).update(
            Text.assemble(
                (str(valid), f"bold {COLOR_VALID}"),
                (" valid  ·  ", COLOR_MUTED),
                (str(dead), f"bold {COLOR_DEAD}"),
                (" dead  ·  ", COLOR_MUTED),
                (f"{elapsed:.1f}s", f"bold {COLOR_TEXT}"),
            )
        )
        self.query_one("#bulk-saved", Static).update(
            f"{len(saved)} files saved" if saved else ""
        )

    def _show_missing(self, detail: str | None = None) -> None:
        log = self.query_one("#bulk-log", RichLog)
        log.write(
            Text(
                "tokens.txt was not found next to token_tui.py.",
                style=f"bold {COLOR_ACCENT}",
            )
        )
        log.write(
            Text(
                f"Add the file in {BASE_DIR} and press r to run again.",
                style=COLOR_MUTED,
            )
        )
        if detail:
            log.write(Text(detail, style=COLOR_DEAD))
        self.query_one("#bulk-source", Static).update("tokens.txt  ·  not found")
        self.query_one("#bulk-outcome", Static).update(
            Text("Waiting for tokens.txt", style=COLOR_MUTED)
        )
        self.query_one("#bulk-count", Static).update("—")
        self._set_bar(0)
        self.query_one("#btn-rerun", Button).disabled = False
        self.notify(
            "tokens.txt was not found. Add the file, then press r.",
            title="Missing tokens.txt",
            severity="warning",
        )

    def action_reload(self) -> None:
        if self._running:
            self.notify(
                "A check is already running.", title="Bulk check", severity="warning"
            )
            return
        self._worker = self._load_and_run()

    def action_go_back(self) -> None:
        if self._running and self._worker is not None and not self._worker.is_finished:
            self._worker.cancel()
            self.notify(
                "Run cancelled — your files were left untouched.",
                title="Bulk check",
                severity="warning",
            )
        self.app.pop_screen()


class ResultsScreen(TokenScreen):
    """Browse the valid accounts from the most recent bulk run."""

    BINDINGS = [
        Binding("r", "refresh", "Refresh", show=True),
        Binding("escape", "go_back", "Back", show=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._worker: Worker[None] | None = None

    def compose(self) -> ComposeResult:
        yield AppHeader("saved results")
        with Vertical(classes="page results-page"):
            yield PageTitle("Saved results", "r  refresh  ·  esc  back")
            with Horizontal(id="results-meta"):
                yield Static("token_details.csv", id="results-source", markup=False)
                yield Static("", id="results-count", markup=False)
            yield DataTable(
                id="results-table",
                show_row_labels=False,
                zebra_stripes=True,
                cursor_type="row",
                cell_padding=1,
            )
            yield Static("", id="results-empty", markup=False)
            with Horizontal(id="results-actions"):
                yield Button(
                    action_label("Refresh", "r"),
                    id="btn-refresh",
                )
                yield Button(
                    quiet_action_label("Back", "esc"),
                    id="btn-results-back",
                    flat=True,
                )

    def on_mount(self) -> None:
        self._worker = self._load()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-refresh":
            self.action_refresh()
        elif event.button.id == "btn-results-back":
            self.action_go_back()

    @work(exclusive=True, group="results", exit_on_error=False)
    async def _load(self) -> None:
        table = self.query_one("#results-table", DataTable)
        empty = self.query_one("#results-empty", Static)
        count = self.query_one("#results-count", Static)
        exists = await asyncio.to_thread(DETAILS_FILE.exists)
        rows, truncated = await asyncio.to_thread(load_details, DETAILS_FILE)

        if not self.is_attached:
            return

        table.clear(columns=True)
        if not rows:
            table.display = False
            empty.display = True
            count.update("—")
            if exists:
                empty.update(
                    "token_details.csv has no rows yet. Run a bulk check to fill it."
                )
            else:
                empty.update(
                    "No saved results yet. Run a bulk check first — valid accounts "
                    "are written to token_details.csv."
                )
            return

        table.display = True
        empty.display = False
        table.add_columns(
            ("Token", "token"),
            ("Username", "username"),
            ("Email", "email"),
            ("Phone", "phone"),
            ("Verified", "verified"),
        )
        shown = rows[:MAX_TABLE_ROWS]
        for row in shown:
            verified = row["Verified"].strip().lower() in {"true", "1", "yes"}
            table.add_row(
                mask_token(row["Token"]),
                row["Username"] or "—",
                row["Email"] or "No email",
                row["Phone"] or "No phone",
                Text(
                    "yes" if verified else "no",
                    style=COLOR_VALID if verified else COLOR_MUTED,
                ),
            )
        label = f"{len(shown)} account{'' if len(shown) == 1 else 's'}"
        if truncated:
            label = f"{label}  ·  showing first {MAX_TABLE_ROWS}"
        count.update(label)
        table.focus()

    def action_refresh(self) -> None:
        self._worker = self._load()

    def action_go_back(self) -> None:
        self.app.pop_screen()


class SettingsScreen(TokenScreen):
    """Session-scoped settings."""

    BINDINGS = [
        Binding("escape", "go_back", "Back", show=True),
    ]

    HINT: Final[str] = (
        "How many token checks run at the same time (1–50). Higher is faster, "
        "but Discord may rate-limit the whole IP."
    )

    def compose(self) -> ComposeResult:
        yield AppHeader("settings")
        with Vertical(classes="page"):
            yield PageTitle("Settings", "esc  back")
            with Vertical(id="settings-panel"):
                with Horizontal(classes="claim-row"):
                    yield Static("CONCURRENCY", classes="section-label")
                    yield Static(
                        f"range {MIN_CONCURRENCY}–{MAX_CONCURRENCY}  ·  "
                        f"default {DEFAULT_CONCURRENCY}",
                        classes="field-note",
                        markup=False,
                    )
                with Horizontal(id="concurrency-row"):
                    yield Input(
                        value=str(self.token_app.concurrency),
                        type="integer",
                        id="concurrency-input",
                    )
                    yield Static(
                        "checks running in parallel", classes="field-note", markup=False
                    )
                yield Static(self.HINT, classes="hint", markup=False)
                with Horizontal(id="preset-row"):
                    for preset in (5, 10, 20, 35, 50):
                        yield Button(
                            str(preset), id=f"preset-{preset}", classes="chip"
                        )
                yield Static(
                    "Applies to bulk checks for this session only — it resets when "
                    "you restart.",
                    classes="dim-note",
                    markup=False,
                )
                with Horizontal(id="settings-actions"):
                    yield Button(
                        primary_action_label("Save", "enter"),
                        id="btn-save",
                        variant="primary",
                    )
                    yield Button(
                        quiet_action_label("Back", "esc"),
                        id="btn-settings-back",
                        flat=True,
                    )

    def on_mount(self) -> None:
        self.query_one("#concurrency-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "concurrency-input":
            event.stop()
            self._save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "btn-save":
            self._save()
        elif button_id == "btn-settings-back":
            self.action_go_back()
        elif button_id.startswith("preset-"):
            preset = button_id.removeprefix("preset-")
            concurrency_input = self.query_one("#concurrency-input", Input)
            concurrency_input.value = preset
            concurrency_input.focus()

    def _save(self) -> None:
        raw = self.query_one("#concurrency-input", Input).value.strip()
        try:
            value = int(raw)
        except ValueError:
            self.notify(
                "Enter a whole number from 1 to 50.",
                title="Invalid value",
                severity="warning",
            )
            return
        if not MIN_CONCURRENCY <= value <= MAX_CONCURRENCY:
            self.notify(
                f"Concurrency must be between {MIN_CONCURRENCY} and {MAX_CONCURRENCY}.",
                title="Out of range",
                severity="warning",
            )
            return
        self.token_app.concurrency = value
        self.notify(
            f"Concurrency set to {value}.",
            title="Settings saved",
            severity="information",
        )
        self.app.pop_screen()

    def action_go_back(self) -> None:
        self.app.pop_screen()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


APP_CSS: Final[str] = """
/* ── Palette ───────────────────────────────────────────────────────────────
   ink        #0a0c11    panel      #0d1018    raised     #11151f
   hairline   #1d2430    strong     #33405a    hover      #141a25
   text       #e8ecf4    muted      #8a94a8    dim        #5f6b80
   accent     #e8b15e    valid      #3ddc97    dead       #f2636f
   ─────────────────────────────────────────────────────────────────────── */

Screen {
    background: #0a0c11;
    color: #e8ecf4;
}

/* Top brand bar ────────────────────────────────────────────────────────── */

.topbar {
    height: 2;
    padding: 0 2;
    border-bottom: solid #1d2430;
    background: #0a0c11;
    align-vertical: middle;
}

.topbar .brand {
    width: 1fr;
    height: 1;
}

.topbar .topbar-meta {
    width: auto;
    height: 1;
    color: #5f6b80;
    text-style: bold;
}

/* Page scaffolding ─────────────────────────────────────────────────────── */

.page {
    height: 1fr;
    padding: 1 2 0 2;
}

.single-page {
    padding-top: 0;
}

.page-title-row {
    height: 2;
    border-bottom: solid #1d2430;
}

.page-title {
    width: 1fr;
    height: 1;
    color: #e8ecf4;
    text-style: bold;
}

.page-hint {
    width: auto;
    height: 1;
    color: #5f6b80;
    text-style: bold;
}

.section-label {
    width: 1fr;
    height: 1;
    color: #8a94a8;
    text-style: bold;
}

.field-note {
    width: auto;
    height: 1;
    color: #5f6b80;
}

.hint {
    height: auto;
    margin-top: 1;
    color: #8a94a8;
}

.dim-note {
    height: auto;
    margin-top: 1;
    color: #5f6b80;
}

/* Buttons ──────────────────────────────────────────────────────────────── */

Button {
    height: 3;
    border: round #33405a;
    background: #11151f;
    color: #e8ecf4;
    text-style: bold;
    padding: 0 1;
}

Button:hover {
    background: #141a25;
    border: round #e8b15e;
}

Button:focus {
    background: #141a25;
    border: round #e8b15e;
}

Button.-primary {
    background: #e8b15e;
    color: #14100a;
    border: round #e8b15e;
}

Button.-primary:hover {
    background: #f0c072;
}

Button.-primary:focus {
    background: #f0c072;
    border: round #e8ecf4;
}

Button.-style-flat {
    background: transparent;
    border: none;
    color: #8a94a8;
}

Button.-style-flat:hover {
    background: #141a25;
    color: #e8ecf4;
}

Button.-style-flat:focus {
    background: #141a25;
    color: #e8ecf4;
}

Button:disabled {
    opacity: 0.38;
}

/* Menu ─────────────────────────────────────────────────────────────────── */

#menu-list {
    height: auto;
    width: 1fr;
    margin-top: 1;
    border: round #1d2430;
    background: #0d1018;
    padding: 0;
}

.menu-row {
    height: 2;
    width: 1fr;
    margin: 0;
    padding: 0 1;
    border: none;
    border-left: solid #1d2430;
    background: transparent;
    color: #e8ecf4;
    content-align: left middle;
    text-style: none;
}

.menu-row:hover {
    background: #141a25;
    border-left: solid #e8b15e;
}

.menu-row:focus {
    background: #141a25;
    border-left: solid #e8b15e;
}

#menu-note {
    height: auto;
    max-height: 2;
    margin-top: 1;
    color: #5f6b80;
}

#menu-footer {
    height: 2;
    border-top: solid #1d2430;
    padding: 0 2;
    background: #0a0c11;
    align-vertical: middle;
}

#menu-tokens {
    width: 1fr;
    height: 1;
    color: #8a94a8;
}

#menu-last {
    width: auto;
    height: 1;
    color: #5f6b80;
}

/* Single token ─────────────────────────────────────────────────────────── */

.field-head {
    height: 1;
}

#token-row {
    height: 3;
}

#token-input {
    width: 1fr;
    height: 3;
    border: round #33405a;
    background: #11151f;
    color: #e8ecf4;
    padding: 0 1;
}

#token-input:focus {
    border: round #e8b15e;
}

#token-input.-invalid {
    border: round #f2636f;
}

#token-input > .input--placeholder {
    color: #5f6b80;
}

#btn-check {
    width: 18;
    height: 3;
    margin-left: 1;
}

#single-actions {
    height: 3;
    margin-top: 1;
}

#single-actions Button {
    height: 3;
    margin-right: 1;
}

#btn-another {
    width: 22;
}

#btn-back {
    width: auto;
    min-width: 12;
}

#check-loading {
    width: 5;
    height: 3;
    color: #e8b15e;
    background: transparent;
    margin-left: 1;
}

#result-panel {
    height: 1fr;
    margin-top: 1;
    border: round #1d2430;
    background: #0d1018;
    padding: 0 2;
}

#result-panel.busy {
    border: round #6b5730;
}

#result-panel.valid {
    border: round #2f6f57;
}

#result-panel.dead {
    border: round #7a3038;
}

#verdict-row {
    height: 3;
}

#verdict-badge {
    width: 22;
    height: 3;
    content-align: center middle;
    text-style: bold;
    background: #161b26;
    color: #8a94a8;
}

#verdict-badge.busy {
    background: #e8b15e;
    color: #171003;
}

#verdict-badge.valid {
    background: #3ddc97;
    color: #04130d;
}

#verdict-badge.dead {
    background: #f2636f;
    color: #1a0507;
}

#verdict-summary {
    width: 1fr;
    height: 3;
    content-align: left middle;
    padding-left: 2;
    color: #8a94a8;
    text-wrap: nowrap;
    text-overflow: ellipsis;
}

#result-fields {
    grid-size: 2;
    grid-columns: 14 1fr;
    height: auto;
    margin-top: 1;
}

.field-label {
    height: 1;
    color: #5f6b80;
    text-style: bold;
}

.field-value {
    height: 1;
    color: #e8ecf4;
    text-wrap: nowrap;
    text-overflow: ellipsis;
}

#result-footer {
    height: 1;
    dock: bottom;
}

#token-echo {
    width: 1fr;
    height: 1;
    color: #5f6b80;
}

#result-time {
    width: auto;
    height: 1;
    color: #5f6b80;
}

/* Bulk check ───────────────────────────────────────────────────────────── */

#bulk-meta {
    height: 1;
}

#bulk-source {
    width: 1fr;
    height: 1;
    color: #8a94a8;
}

#bulk-file {
    width: auto;
    height: 1;
    color: #5f6b80;
}

#bulk-progress-row {
    height: 1;
    margin-top: 1;
}

#bulk-bar {
    width: 1fr;
    height: 1;
}

ProgressBar {
    & > .bar--bar {
        color: #33405a;
        background: #11151f;
    }
    & > .bar--complete {
        color: #3ddc97;
        background: #11151f;
    }
    & > .bar--indeterminate {
        color: #e8b15e;
        background: #11151f;
    }
}

#bulk-count {
    width: 14;
    height: 1;
    text-align: right;
    color: #e8ecf4;
    text-style: bold;
}

#bulk-log {
    height: 1fr;
    margin-top: 1;
    border: round #1d2430;
    background: #0d1018;
    padding: 0 1;
    scrollbar-size-vertical: 1;
}

#bulk-outcome-row {
    height: 1;
}

#bulk-outcome {
    width: 1fr;
    height: 1;
    color: #8a94a8;
}

#bulk-saved {
    width: auto;
    height: 1;
    color: #5f6b80;
}

#bulk-actions {
    height: 3;
    margin-top: 1;
}

#bulk-actions Button {
    height: 3;
    margin-right: 1;
}

#btn-bulk-back {
    width: auto;
    min-width: 14;
}

#btn-bulk-back.cancel {
    color: #f2636f;
    border: round #7a3038;
}

#btn-rerun {
    width: 18;
}

#btn-results {
    width: 18;
}

/* Saved results ────────────────────────────────────────────────────────── */

#results-meta {
    height: 1;
}

#results-source {
    width: 1fr;
    height: 1;
    color: #8a94a8;
}

#results-count {
    width: auto;
    height: 1;
    color: #5f6b80;
}

#results-table {
    height: 1fr;
    margin-top: 1;
    background: #0d1018;
    scrollbar-size-vertical: 1;
    scrollbar-size-horizontal: 1;
}

#results-table > .datatable--header {
    background: #11151f;
    color: #8a94a8;
    text-style: bold;
}

#results-table > .datatable--cursor {
    background: #e8b15e 30%;
    color: #e8ecf4;
}

#results-table > .datatable--odd-row {
    background: #0d1018;
}

#results-table > .datatable--even-row {
    background: #0f131c;
}

#results-empty {
    height: auto;
    margin-top: 2;
    color: #8a94a8;
}

#results-actions {
    height: 3;
    margin-top: 1;
}

#results-actions Button {
    height: 3;
    margin-right: 1;
}

#btn-refresh {
    width: 18;
}

#btn-results-back {
    width: auto;
    min-width: 12;
}

/* Settings ─────────────────────────────────────────────────────────────── */

#settings-panel {
    height: auto;
    margin-top: 1;
    border: round #1d2430;
    background: #0d1018;
    padding: 1 2;
}

.claim-row {
    height: 1;
    margin-bottom: 1;
}

#concurrency-row {
    height: 3;
}

#concurrency-input {
    width: 20;
    height: 3;
    border: round #33405a;
    background: #11151f;
    color: #e8ecf4;
}

#concurrency-input:focus {
    border: round #e8b15e;
}

#concurrency-row .field-note {
    width: 1fr;
    height: 3;
    content-align: left middle;
    padding-left: 2;
}

#preset-row {
    height: 3;
    margin-top: 1;
}

#preset-row .chip {
    width: 7;
    height: 3;
    margin-right: 1;
}

#settings-actions {
    height: 3;
    margin-top: 1;
}

#settings-actions Button {
    height: 3;
    margin-right: 1;
}

#btn-save {
    width: 16;
}

#btn-settings-back {
    width: auto;
    min-width: 12;
}
"""


class TokenToolsApp(App[None]):
    """Token Tools application shell."""

    TITLE = "Token Tools"
    SUB_TITLE = "Discord token console"
    CSS = APP_CSS
    ENABLE_COMMAND_PALETTE = False

    def __init__(self) -> None:
        super().__init__()
        self.concurrency: int = DEFAULT_CONCURRENCY
        self.last_run_at: datetime | None = None
        self.last_valid: int = 0
        self.last_dead: int = 0

    def get_default_screen(self) -> Screen[None]:
        return MenuScreen()

    def record_run(self, valid: int, dead: int) -> None:
        self.last_run_at = datetime.now()
        self.last_valid = valid
        self.last_dead = dead


if __name__ == "__main__":
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    TokenToolsApp().run()
