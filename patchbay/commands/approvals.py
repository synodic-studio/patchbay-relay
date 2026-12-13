"""Cobalt approval commands: /approve <ticket title> and /decisions.

/approve records Adrien's answer to a ticket's "## Decision Needed" section so
the hourly host agent can act on it. The private ledger is the record an
"## Approved" section is checked against; only this handler writes it. Every request must come from Adrien's own
private chat, as a fresh, original, unedited message that has not been seen
before; anything else gets a short refusal and changes nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

from patchbay.standalone import read_pass_secret

ADRIEN_USER_ID_SECRET = "telegram-adrien-user-id"
MAX_MESSAGE_AGE = timedelta(hours=24)

# Overridable so tests (and a relocated vault) never touch the live files.
COBALT_VAULT = Path(os.environ.get("COBALT_VAULT", "~/Cobalt")).expanduser()
APPROVALS_LEDGER = Path(
    os.environ.get("COBALT_APPROVALS_LEDGER", "~/.local/state/cobalt-approvals/ledger.jsonl")
).expanduser()

_adrien_user_id: int | None = None
# Updates run concurrently; serialize so a duplicate delivery cannot pass the
# replay check twice before either ledger write lands.
_approve_lock = asyncio.Lock()

_DECISIONS_TITLE_RE = re.compile(r"^### \[\[(.+?)\]\]\s*$")


def _tickets_dir() -> Path:
    return COBALT_VAULT / "10-pursuits" / "tickets"


def _decisions_file() -> Path:
    return COBALT_VAULT / "10-pursuits" / "Decisions.md"


def _load_adrien_user_id() -> int | None:
    """Load Adrien's Telegram user ID from pass once; None (fail closed) when unavailable."""
    global _adrien_user_id
    if _adrien_user_id is None:
        raw = read_pass_secret(ADRIEN_USER_ID_SECRET)
        try:
            _adrien_user_id = int(raw)
        except ValueError:
            return None
    return _adrien_user_id


def _rejection(update: Update) -> str | None:
    """Return a short refusal reason, or None when the message is trusted."""
    adrien = _load_adrien_user_id()
    if adrien is None:
        return "Approvals are unavailable: Adrien's user ID is not configured."
    if update.edited_message is not None:
        return "Edited messages can't approve anything."
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return "Not accepted."
    if chat.type != "private" or chat.id != adrien or user.id != adrien:
        return "Not accepted here."
    if message.edit_date is not None:
        return "Edited messages can't approve anything."
    forwarded = any(
        getattr(message, attr, None) is not None
        for attr in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name", "forward_date")
    )
    if forwarded:
        return "Forwarded messages can't approve anything."
    if message.sender_chat is not None or message.via_bot is not None:
        return "Not accepted."
    sent = message.date
    if sent is None or datetime.now(UTC) - sent > MAX_MESSAGE_AGE:
        return "That message is too old to approve anything."
    return None


async def _reply(update: Update, text: str) -> None:
    target = update.effective_message
    if target is not None:
        await target.reply_text(text)


def _parse_title(text: str) -> str:
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _resolve_ticket(title: str) -> Path | None:
    """Return the ticket path for an exact title, or None when it is unsafe or missing."""
    if not title or "/" in title or "\\" in title or ".." in title or "\x00" in title:
        return None
    tickets = _tickets_dir().resolve()
    candidate = (tickets / f"{title}.md").resolve()
    if candidate.parent != tickets:
        return None
    try:
        names = os.listdir(tickets)
    except OSError:
        return None
    # Exact name match, so case-insensitive filesystems can't widen the title.
    if candidate.name not in names or not candidate.is_file():
        return None
    return candidate


def _section_bounds(lines: list[str], heading: str) -> tuple[int, int] | None:
    """Return [start, end) line indexes of a "## " section, heading included."""
    for i, line in enumerate(lines):
        if line.rstrip() == heading:
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
            return i, end
    return None


def _ledger_has(update_id: int, chat_id: int, message_id: int) -> bool:
    if not APPROVALS_LEDGER.exists():
        return False
    with APPROVALS_LEDGER.open() as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("update_id") == update_id:
                return True
            if entry.get("chat_id") == chat_id and entry.get("message_id") == message_id:
                return True
    return False


def _append_ledger(entry: dict) -> None:
    APPROVALS_LEDGER.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(APPROVALS_LEDGER.parent, 0o700)
    fd = os.open(APPROVALS_LEDGER, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(text)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _set_status_open(lines: list[str]) -> list[str]:
    if not lines or lines[0].rstrip() != "---":
        return lines
    close = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if close is None:
        return lines
    for i in range(1, close):
        if lines[i].startswith("status:"):
            lines[i] = "status: open\n"
            return lines
    lines.insert(close, "status: open\n")
    return lines


def _approve_ticket_text(original: str, approval: str, changelog_line: str) -> str:
    lines = original.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    bounds = _section_bounds(lines, "## Decision Needed")
    if bounds is None:
        raise ValueError("ticket has no Decision Needed section")
    start, end = bounds
    replacement = ["## Approved\n", "\n", approval]
    if end < len(lines):
        replacement.append("\n")
    lines[start:end] = replacement
    lines = _set_status_open(lines)
    bounds = _section_bounds(lines, "## Change Log")
    if bounds is not None:
        cl_start, cl_end = bounds
        last = cl_end - 1
        while last > cl_start and not lines[last].strip():
            last -= 1
        lines.insert(last + 1, changelog_line)
    return "".join(lines)


def _remove_decision_entry(text: str, title: str) -> str:
    lines = text.splitlines(keepends=True)
    heading = f"### [[{title}]]"
    start = next((i for i, line in enumerate(lines) if line.rstrip() == heading), None)
    if start is None:
        return text
    end = None
    in_reply = False
    for j in range(start + 1, len(lines)):
        stripped = lines[j].rstrip()
        if not in_reply and (stripped.startswith("### ") or stripped.startswith("## ")):
            end = j
            break
        if not in_reply and stripped == "```reply":
            in_reply = True
        elif in_reply and stripped == "```":
            end = j + 1
            if end < len(lines) and not lines[end].strip():
                end += 1
            break
    if end is None:
        end = len(lines)
    del lines[start:end]
    return "".join(lines)


def _decision_titles() -> list[str]:
    path = _decisions_file()
    if not path.exists():
        return []
    titles = []
    for line in path.read_text().splitlines():
        match = _DECISIONS_TITLE_RE.match(line)
        if match:
            titles.append(match.group(1))
    return titles


async def cmd_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reason = _rejection(update)
    if reason is not None:
        await _reply(update, reason)
        return
    message = update.message
    text = message.text or ""
    title = _parse_title(text)
    if not title:
        await _reply(update, "Usage: /approve <ticket title>")
        return
    ticket = _resolve_ticket(title)
    if ticket is None:
        await _reply(update, f"No ticket titled {title!r}.")
        return

    async with _approve_lock:
        if _ledger_has(update.update_id, message.chat_id, message.message_id):
            await _reply(update, "Already recorded; ignoring the repeat.")
            return
        original = ticket.read_text()
        if _section_bounds(original.splitlines(keepends=True), "## Decision Needed") is None:
            await _reply(update, f"Nothing to approve on {title}.")
            return

        sent = message.date.astimezone(UTC)
        iso = sent.isoformat()
        _append_ledger(
            {
                "update_id": update.update_id,
                "message_id": message.message_id,
                "chat_id": message.chat_id,
                "date": iso,
                "text": text,
                "ticket": title,
            }
        )
        approval = f'Adrien, Telegram /approve, {iso} (message {message.message_id}): "{text}". Ledger-verified.\n'
        changelog = f"- {sent.date().isoformat()}: Approved by Adrien via Telegram (message {message.message_id}).\n"
        _atomic_write(ticket, _approve_ticket_text(original, approval, changelog))

        decisions = _decisions_file()
        if decisions.exists():
            current = decisions.read_text()
            updated = _remove_decision_entry(current, title)
            if updated != current:
                _atomic_write(decisions, updated)

    await _reply(update, f"Approved: {title}. The host picks it up on its next run.")


async def cmd_decisions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reason = _rejection(update)
    if reason is not None:
        await _reply(update, reason)
        return
    titles = _decision_titles()
    if not titles:
        await _reply(update, "No open decisions.")
        return
    await _reply(update, "Open decisions:\n" + "\n".join(f"- {t}" for t in titles))
