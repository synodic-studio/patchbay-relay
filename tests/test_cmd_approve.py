"""Tests for /approve and /decisions: Adrien approves Cobalt decisions from Telegram."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import bridge
from patchbay.commands import approvals

ADRIEN = 424242
TITLE = "Sample Ticket"

TICKET = """---
executor: host
parent: '[[Career]]'
status: blocked
---
## Description

Do the thing.

## Decision Needed

Say yes or no.

## Change Log

1. December 12, 2026. Claimed.

## Notes

1.
"""

DECISIONS = """# Decisions

## Open

### [[Other Ticket]]

Other question?

```reply
```

### [[Sample Ticket]]

Yes or no?

```reply
maybe
```

### [[Last Ticket]]

Last question?

```reply
```
"""


@pytest.fixture
def vault(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    tickets = root / "10-pursuits" / "tickets"
    tickets.mkdir(parents=True)
    (tickets / f"{TITLE}.md").write_text(TICKET)
    (root / "10-pursuits" / "Decisions.md").write_text(DECISIONS)
    (root / "secret.md").write_text("## Decision Needed\n\nx\n")
    ledger = tmp_path / "state" / "cobalt-approvals" / "ledger.jsonl"
    monkeypatch.setattr(approvals, "COBALT_VAULT", root)
    monkeypatch.setattr(approvals, "APPROVALS_LEDGER", ledger)
    monkeypatch.setattr(approvals, "_adrien_user_id", None)
    monkeypatch.setattr(approvals, "read_pass_secret", lambda name: str(ADRIEN))
    return SimpleNamespace(root=root, ticket=tickets / f"{TITLE}.md", ledger=ledger)


def _update(
    text: str = f"/approve {TITLE}",
    *,
    chat_type: str = "private",
    chat_id: int = ADRIEN,
    user_id: int = ADRIEN,
    update_id: int = 1001,
    message_id: int = 77,
    age: timedelta = timedelta(minutes=1),
    edited: bool = False,
    **message_attrs,
):
    message = SimpleNamespace(
        text=text,
        chat_id=chat_id,
        message_id=message_id,
        date=datetime.now(UTC) - age,
        edit_date=None,
        forward_origin=None,
        sender_chat=None,
        via_bot=None,
        reply_text=AsyncMock(),
    )
    for key, value in message_attrs.items():
        setattr(message, key, value)
    return SimpleNamespace(
        update_id=update_id,
        message=None if edited else message,
        edited_message=message if edited else None,
        effective_message=message,
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id),
    )


def _reply(update) -> str:
    return update.effective_message.reply_text.call_args[0][0]


async def _approve(update) -> str:
    await bridge.cmd_approve(update, MagicMock())
    return _reply(update)


async def test_accept_rewrites_ticket_ledger_and_decisions(vault):
    update = _update()
    reply = await _approve(update)
    assert reply == f"Approved: {TITLE}. The host picks it up on its next run."

    text = vault.ticket.read_text()
    assert "## Decision Needed" not in text
    assert "status: open\n" in text and "status: blocked" not in text
    sent = update.message.date.astimezone(UTC)
    assert (
        f'## Approved\n\nAdrien, Telegram /approve, {sent.isoformat()} (message 77): "/approve {TITLE}". '
        "Ledger-verified.\n\n## Change Log" in text
    )
    assert (
        f"1. December 12, 2026. Claimed.\n- {sent.date().isoformat()}: Approved by Adrien via Telegram (message 77).\n\n## Notes"
        in text
    )

    entries = [json.loads(line) for line in vault.ledger.read_text().splitlines()]
    assert entries == [
        {
            "update_id": 1001,
            "message_id": 77,
            "chat_id": ADRIEN,
            "date": sent.isoformat(),
            "text": f"/approve {TITLE}",
            "ticket": TITLE,
        }
    ]
    assert stat.S_IMODE(vault.ledger.stat().st_mode) == 0o600
    assert stat.S_IMODE(vault.ledger.parent.stat().st_mode) == 0o700


async def test_decisions_entry_removed(vault):
    await _approve(_update())
    decisions = (vault.root / "10-pursuits" / "Decisions.md").read_text()
    assert "Sample Ticket" not in decisions and "maybe" not in decisions
    assert "```reply\n```\n\n### [[Last Ticket]]" in decisions
    assert "### [[Other Ticket]]" in decisions


@pytest.mark.parametrize(
    "kwargs",
    [
        {"user_id": 999},
        {"chat_id": 999},
        {"chat_type": "group", "chat_id": -100123},
        {"chat_type": "supergroup"},
        {"forward_origin": object()},
        {"forward_from": object()},
        {"forward_from_chat": object()},
        {"edited": True},
        {"edit_date": datetime.now(UTC)},
        {"sender_chat": object()},
        {"via_bot": object()},
        {"age": timedelta(hours=25)},
    ],
    ids=[
        "wrong-user",
        "wrong-chat",
        "group",
        "supergroup",
        "forwarded",
        "legacy-forward-from",
        "legacy-forward-chat",
        "edited-update",
        "edit-date",
        "sender-chat",
        "via-bot",
        "stale",
    ],
)
async def test_rejected_senders_change_nothing(vault, kwargs):
    update = _update(**kwargs)
    reply = await _approve(update)
    assert not reply.startswith("Approved")
    assert vault.ticket.read_text() == TICKET
    assert not vault.ledger.exists()


async def test_missing_user_id_fails_closed(vault, monkeypatch):
    monkeypatch.setattr(approvals, "read_pass_secret", lambda name: "")
    reply = await _approve(_update())
    assert "not configured" in reply
    assert vault.ticket.read_text() == TICKET


async def test_replay_rejected(vault):
    await _approve(_update())
    vault.ticket.write_text(TICKET)
    for update in (_update(), _update(update_id=2002), _update(message_id=88)):
        assert "Already recorded" in await _approve(update)
    assert vault.ticket.read_text() == TICKET
    assert len(vault.ledger.read_text().splitlines()) == 1
    assert (await _approve(_update(update_id=2002, message_id=88))).startswith("Approved")
    assert len(vault.ledger.read_text().splitlines()) == 2


async def test_missing_decision_needed(vault):
    vault.ticket.write_text(TICKET.replace("## Decision Needed", "## Result"))
    reply = await _approve(_update())
    assert reply == f"Nothing to approve on {TITLE}."
    assert not vault.ledger.exists()


@pytest.mark.parametrize("title", ["../secret", "../../vault/secret", "sub/ticket", "..", "a\\b", "sample ticket"])
async def test_unsafe_or_unknown_titles(vault, title):
    reply = await _approve(_update(f"/approve {title}"))
    assert reply.startswith("No ticket titled")
    assert not vault.ledger.exists()


async def test_empty_title_shows_usage(vault):
    assert (await _approve(_update("/approve"))) == "Usage: /approve <ticket title>"


async def test_decisions_lists_titles(vault):
    update = _update("/decisions")
    await bridge.cmd_decisions(update, MagicMock())
    assert _reply(update) == "Open decisions:\n- Other Ticket\n- Sample Ticket\n- Last Ticket"


async def test_decisions_rejects_group(vault):
    update = _update("/decisions", chat_type="group", chat_id=-1)
    await bridge.cmd_decisions(update, MagicMock())
    assert "Open decisions" not in _reply(update)
