from __future__ import annotations

import asyncio
import logging
from datetime import timedelta, timezone
from pathlib import Path
from typing import Optional

from telethon import TelegramClient, events
from telethon.tl.custom.message import Message
from telethon.utils import get_peer_id

from .config import AppConfig, group_by_chat_id, group_by_username
from .models import Action, GroupConfig, ParsedSignal, SignalMessage, SignalUpdate, UpdateText
from .outbox import patch_signal_file, read_signal_file, recent_signals, write_outbox, write_update
from .parser import is_correction_text, parse_signal, parse_update, says_to_change
from .timeutil import display_dt, utcnow
from .updates import LOOKBACK_MESSAGES, apply_levels, full_fix, latest_signal

_LOG = logging.getLogger(__name__)

# Telegram can stop pushing updates without dropping the connection, so every group is also
# read directly on this interval and anything the live updates missed is handled then.
POLL_INTERVAL_SEC = 15
POLL_LIMIT = 5
POLL_TIMEOUT_SEC = 30
HEARTBEAT_EVERY_SEC = 1800
# A connection can stay open while every reply is lost. After this many direct reads in a row
# time out, the connection is dropped so the caller can open a fresh one.
STALL_TIMEOUTS = 2
REPLY_CHAIN_DEPTH = 3
EDITS_KEEP = 2000
# A signal posted again after the group deleted an earlier one on the same side within this
# long is a corrected re-post of it, not a new trade.
REPOST_WINDOW_SEC = 3600


class SeenMessages:
    """Message ids already handled per chat, so live updates and polling never double up."""

    def __init__(self, keep: int = 500):
        self.keep = keep
        self._baseline: dict[int, int] = {}
        self._seen: dict[int, set[int]] = {}

    def set_baseline(self, chat_id: int, last_id: int) -> None:
        """Messages up to last_id existed before the listener started and are not handled.

        Kept from the first connection, so messages sent while reconnecting are still read.
        """
        self._baseline.setdefault(chat_id, last_id)

    def first_time(self, chat_id: int, msg_id: int) -> bool:
        if msg_id <= self._baseline.get(chat_id, 0):
            return False
        seen = self._seen.setdefault(chat_id, set())
        if msg_id in seen:
            return False
        seen.add(msg_id)
        if len(seen) > self.keep:
            seen.discard(min(seen))
        return True

    def forget(self, chat_id: int, msg_id: int) -> None:
        self._seen.get(chat_id, set()).discard(msg_id)


class SignalListener:
    def __init__(self, cfg: AppConfig, seen: SeenMessages | None = None):
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        session = Path(cfg.data_dir) / cfg.session_name
        self.client = TelegramClient(str(session), cfg.telegram_api_id, cfg.telegram_api_hash)
        self.seen = seen or SeenMessages()
        self.stalled = False
        self._edits: dict[tuple[int, int], object] = {}
        self._entities: dict[int, tuple[GroupConfig, object]] = {}
        self._poll_task: asyncio.Task | None = None

    async def start(self) -> None:
        await self.client.start(phone=self.cfg.telegram_phone or None)
        me = await self.client.get_me()
        _LOG.info("Telegram signed in as %s id=%s", getattr(me, "username", None) or me.id, me.id)
        await self._subscribe_groups()
        targets = [g.chat_id for g in self.cfg.groups if g.chat_id]
        if targets:
            self.client.add_event_handler(self._on_message, events.NewMessage(chats=targets))
            self.client.add_event_handler(self._on_edit, events.MessageEdited(chats=targets))
            _LOG.info("Listening only to %s", describe_groups(self.cfg.groups))
        else:
            self.client.add_event_handler(self._on_message, events.NewMessage())
            _LOG.warning("No group chat_id resolved — listening to all chats")
        if self._entities:
            self._poll_task = asyncio.create_task(self._poll_loop())
            _LOG.info("Also reading every group directly every %ss", POLL_INTERVAL_SEC)

    async def _subscribe_groups(self) -> None:
        for group in self.cfg.groups:
            target = group.chat_id or group.username
            if not target:
                _LOG.warning("Missing chat_id/username for group %s", group.name)
                continue
            try:
                entity = await self.client.get_entity(target)
                group.chat_id = int(get_peer_id(entity))
                live = getattr(entity, "title", None) or getattr(entity, "username", None)
                if live:
                    group.title = str(live)
                latest = await self.client.get_messages(entity, limit=1)
                self.seen.set_baseline(group.chat_id, latest[0].id if latest else 0)
                self._entities[group.chat_id] = (group, entity)
                _LOG.info(
                    "Subscribed %s | title=%s | chat_id=%s",
                    group.name,
                    group.title,
                    group.chat_id,
                )
            except Exception:
                _LOG.exception(
                    "Failed to subscribe to %s (%s) — the account must already be a member",
                    group.name,
                    target,
                )

    async def run_until_disconnected(self) -> None:
        await self.client.run_until_disconnected()

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        msg: Message = event.message
        chat_id = event.chat_id
        if chat_id is None:
            return
        text = msg.raw_text or ""
        group = group_by_chat_id(self.cfg, int(chat_id))
        if group is None:
            group = await self._match_by_username(event, int(chat_id))
        if group is None:
            if text.strip():
                _LOG.info("Ignored chat_id=%s. Preview: %s", chat_id, text[:80])
            return
        if not self.seen.first_time(int(chat_id), int(msg.id)):
            return
        title = await self._chat_title(event, group)
        await self._handle(group, int(chat_id), msg, title, polled=False)

    async def _on_edit(self, event: events.MessageEdited.Event) -> None:
        chat_id = event.chat_id
        if chat_id is None:
            return
        group = group_by_chat_id(self.cfg, int(chat_id))
        if group is None:
            return
        try:
            await self._handle_edit(group, int(chat_id), event.message)
        except Exception:
            _LOG.exception("Failed to handle edit of message %s from %s", event.message.id, group.name)

    async def _poll_loop(self) -> None:
        loop = asyncio.get_running_loop()
        last_beat = loop.time()
        timeouts = 0
        while True:
            await asyncio.sleep(POLL_INTERVAL_SEC)
            failed = 0
            for chat_id, (group, entity) in list(self._entities.items()):
                try:
                    msgs = await asyncio.wait_for(
                        self.client.get_messages(entity, limit=POLL_LIMIT), timeout=POLL_TIMEOUT_SEC
                    )
                except asyncio.TimeoutError:
                    failed += 1
                    timeouts += 1
                    _LOG.warning("Direct read of %s got no answer in %ss", group.name, POLL_TIMEOUT_SEC)
                    if timeouts >= STALL_TIMEOUTS:
                        _LOG.warning("Telegram connection is stuck — reconnecting")
                        self.stalled = True
                        await self.client.disconnect()
                        return
                    continue
                except Exception as exc:
                    failed += 1
                    _LOG.warning("Direct read of %s failed: %s", group.name, exc)
                    continue
                timeouts = 0
                for msg in sorted(msgs, key=lambda m: m.id):
                    try:
                        if self.seen.first_time(chat_id, int(msg.id)):
                            await self._handle(group, chat_id, msg, group.title or group.name, polled=True)
                        elif getattr(msg, "edit_date", None) is not None:
                            await self._handle_edit(group, chat_id, msg)
                    except Exception:
                        _LOG.exception("Failed to handle message %s from %s", msg.id, group.name)
            if loop.time() - last_beat >= HEARTBEAT_EVERY_SEC:
                last_beat = loop.time()
                _LOG.info("Alive: reading %d groups, %d failed this round", len(self._entities), failed)

    async def _handle(self, group: GroupConfig, chat_id: int, msg: Message, title: str, polled: bool) -> None:
        text = msg.raw_text or ""
        via = " (missed by live updates, caught by direct read)" if polled else ""
        self._remember_edit(chat_id, msg)
        parsed = parse_signal(text)
        if parsed is not None and is_correction_text(text):
            # A corrected re-post of the signal it replies to (or the last one), not a new trade.
            target = await self._update_target(chat_id, msg)
            if target is not None and target[1].side is parsed.side:
                self._send_update(group, chat_id, msg, title, target, full_fix(parsed), via)
                return
        if parsed is None:
            fix = parse_update(text)
            if fix is not None and not getattr(msg, "reply_to_msg_id", None) and fix.action is Action.LEVELS:
                if not says_to_change(text):
                    _LOG.info(
                        "Bare levels from %s, not a reply and no change asked — not an update%s: %s",
                        group.name,
                        via,
                        text[:120],
                    )
                    return
            if fix is not None:
                target = await self._update_target(chat_id, msg)
                if target is None:
                    _LOG.warning(
                        "Update from %s (%s) has no recent signal to apply to%s: %s",
                        group.name,
                        chat_id,
                        via,
                        text[:120],
                    )
                else:
                    self._send_update(group, chat_id, msg, title, target, fix, via)
                return
            if text.strip():
                _LOG.info(
                    "Not a signal from %s (%s / %s)%s. Preview: %s",
                    group.name,
                    group.title or "?",
                    chat_id,
                    via,
                    text[:120],
                )
            return
        replaces = await self._deleted_original(group, chat_id, msg, parsed)
        signal = SignalMessage(
            group_name=group.name,
            group_id=chat_id,
            group_title=title,
            telegram_msg_id=int(msg.id),
            received_at=_msg_time(msg),
            parsed=parsed,
            replaces=replaces,
        )
        write_outbox(self.cfg.outbox_dir, signal)
        _LOG.info("Signal%s %s", via, format_signal(signal, self.cfg.tz))

    async def _deleted_original(
        self, group: GroupConfig, chat_id: int, msg: Message, parsed: ParsedSignal
    ) -> Optional[int]:
        """The earlier signal this one re-posts: same side, recent, and deleted in Telegram."""
        since = _msg_time(msg) - timedelta(seconds=REPOST_WINDOW_SEC)
        earlier = recent_signals(self.cfg.outbox_dir, chat_id, parsed.side.value, int(msg.id), since)
        if not earlier:
            return None
        entity = self._entities.get(chat_id, (None, chat_id))[1]
        try:
            found = await asyncio.wait_for(
                self.client.get_messages(entity, ids=[msg_id for msg_id, _ in earlier]),
                timeout=POLL_TIMEOUT_SEC,
            )
        except Exception as exc:
            # The executor still recognises a re-post by its side and entry zone.
            _LOG.warning("Could not check whether earlier signals of %s were deleted: %s", group.name, exc)
            return None
        for (msg_id, original), still_there in zip(earlier, found):
            if still_there is None:
                _LOG.info(
                    "Signal %s from %s re-posts deleted signal %s — its trades take the new levels",
                    msg.id,
                    group.name,
                    msg_id,
                )
                return original
        return None

    async def _update_target(self, chat_id: int, msg: Message) -> Optional[tuple[int, ParsedSignal]]:
        """The signal a follow-up is about: the one it replies to, else the group's latest."""
        try:
            return await self._find_target(chat_id, msg)
        except Exception:
            # Read again on the next direct read instead of losing the instruction.
            self.seen.forget(chat_id, int(msg.id))
            raise

    async def _find_target(self, chat_id: int, msg: Message) -> Optional[tuple[int, ParsedSignal]]:
        entity = self._entities.get(chat_id, (None, chat_id))[1]
        reply_id = getattr(msg, "reply_to_msg_id", None)
        if reply_id:
            # A reply to "TP1 HIT" that itself replies to the signal still means that signal.
            for _ in range(REPLY_CHAIN_DEPTH):
                replied = await asyncio.wait_for(
                    self.client.get_messages(entity, ids=reply_id), timeout=POLL_TIMEOUT_SEC
                )
                if replied is None:
                    return None
                parsed = parse_signal(replied.raw_text or "")
                if parsed is not None:
                    return int(replied.id), parsed
                reply_id = getattr(replied, "reply_to_msg_id", None)
                if not reply_id:
                    return None
            return None
        earlier = await asyncio.wait_for(
            self.client.get_messages(entity, limit=LOOKBACK_MESSAGES, max_id=int(msg.id)),
            timeout=POLL_TIMEOUT_SEC,
        )
        return latest_signal(earlier, int(msg.id), _msg_time(msg))

    def _send_update(
        self,
        group: GroupConfig,
        chat_id: int,
        msg: Message,
        title: str,
        target: tuple[int, ParsedSignal],
        fix: UpdateText,
        via: str,
        file_id: str | None = None,
    ) -> None:
        target_id, signal = target
        current = read_signal_file(self.cfg.outbox_dir, chat_id, target_id)
        old_sl = current["sl"] if current else signal.sl
        old_tps = tuple(current["tps"]) if current else signal.tps
        sl, tps = old_sl, old_tps
        if fix.action is Action.LEVELS:
            sl, tps, notes = apply_levels(signal, old_sl, old_tps, fix)
            for note in notes:
                _LOG.warning("Update from %s for signal %s: not used — %s", group.name, target_id, note)
            if sl == old_sl and tps == old_tps:
                _LOG.info(
                    "Update from %s for signal %s changes nothing (sl=%s tps=%s)%s: %s",
                    group.name,
                    target_id,
                    old_sl,
                    list(old_tps),
                    via,
                    (msg.raw_text or "")[:120],
                )
                return
            patch_signal_file(self.cfg.outbox_dir, chat_id, target_id, sl=sl, tps=tps)
        update = SignalUpdate(
            group_name=group.name,
            group_id=chat_id,
            group_title=title,
            telegram_msg_id=int(msg.id),
            target_msg_id=target_id,
            received_at=_msg_time(msg),
            side=signal.side,
            action=fix.action,
            old_sl=old_sl,
            sl=sl,
            old_tps=old_tps,
            tps=tps,
            raw_text=(msg.raw_text or "").strip(),
            file_id=file_id or f"{chat_id}_{msg.id}",
        )
        write_update(self.cfg.outbox_dir, update)
        _LOG.info("Update%s %s", via, format_update(update, self.cfg.tz))

    def _remember_edit(self, chat_id: int, msg: Message) -> None:
        self._edits[(chat_id, int(msg.id))] = getattr(msg, "edit_date", None)
        if len(self._edits) > EDITS_KEEP:
            self._edits.pop(next(iter(self._edits)))

    async def _handle_edit(self, group: GroupConfig, chat_id: int, msg: Message) -> None:
        """A signal edited in Telegram: only the levels the edit changed are sent on."""
        edited = getattr(msg, "edit_date", None)
        key = (chat_id, int(msg.id))
        if edited is None or (key in self._edits and self._edits[key] == edited):
            return
        self._remember_edit(chat_id, msg)
        data = read_signal_file(self.cfg.outbox_dir, chat_id, int(msg.id))
        if data is None:
            return
        parsed = parse_signal(msg.raw_text or "")
        if parsed is None:
            return
        if parsed.side.value != data.get("side"):
            _LOG.warning("Signal %s from %s was edited to the other side — not applied", msg.id, group.name)
            return
        msg_sl = float(data["msg_sl"])
        msg_tps = [float(tp) for tp in data["msg_tps"]]
        if len(parsed.tps) != len(msg_tps):
            _LOG.warning(
                "Signal %s from %s now has %d TPs instead of %d — only the common rows are updated",
                msg.id,
                group.name,
                len(parsed.tps),
                len(msg_tps),
            )
        fix = UpdateText(
            Action.LEVELS,
            sl=(parsed.sl,) if parsed.sl != msg_sl else (),
            tps={
                i + 1: (tp,) for i, tp in enumerate(parsed.tps) if i < len(msg_tps) and tp != msg_tps[i]
            },
        )
        patch_signal_file(self.cfg.outbox_dir, chat_id, int(msg.id), msg_sl=parsed.sl, msg_tps=parsed.tps)
        if not fix.sl and not fix.tps:
            return
        file_id = f"{chat_id}_{msg.id}-edit{int(edited.timestamp())}"
        self._send_update(group, chat_id, msg, group.title or group.name, (int(msg.id), parsed), fix, "", file_id)

    async def _chat_title(self, event: events.NewMessage.Event, group: GroupConfig) -> str:
        chat = event.chat
        if chat is None:
            try:
                chat = await event.get_chat()
            except Exception:
                return group.title or group.name
        live = getattr(chat, "title", None) or getattr(chat, "username", None)
        if live:
            group.title = str(live)
        return group.title or group.name

    async def _match_by_username(self, event: events.NewMessage.Event, chat_id: int) -> GroupConfig | None:
        chat = event.chat
        username = getattr(chat, "username", None) if chat is not None else None
        if not username:
            try:
                chat = await event.get_chat()
                username = getattr(chat, "username", None)
            except Exception:
                return None
        group = group_by_username(self.cfg, username)
        if group is not None and not group.chat_id:
            group.chat_id = chat_id
            _LOG.info("Bound @%s -> chat_id=%s", group.username, chat_id)
        return group


def describe_groups(groups: list[GroupConfig]) -> str:
    parts = []
    for g in groups:
        title = g.title or "?"
        parts.append(f"{title} | {g.chat_id or 'unresolved'}")
    return "; ".join(parts)


def _msg_time(msg: Message):
    received = msg.date
    if received is None:
        return utcnow()
    if received.tzinfo is None:
        return received.replace(tzinfo=timezone.utc)
    return received


def format_update(update: SignalUpdate, tz) -> str:
    text = (
        f"[{update.group_title} | {update.group_id}] {display_dt(update.received_at, tz)} "
        f"{update.action.value} for signal {update.target_msg_id} ({update.side.value})"
    )
    if update.action is Action.LEVELS:
        text += f" sl {update.old_sl} -> {update.sl} tps {list(update.old_tps)} -> {list(update.tps)}"
    return text + f" | {update.raw_text[:80]!r}"


def format_signal(signal: SignalMessage, tz) -> str:
    parsed = signal.parsed
    return (
        f"[{signal.group_title} | {signal.group_id}] "
        f"{display_dt(signal.received_at, tz)} "
        f"{parsed.side.value} {parsed.symbol} entry={parsed.entry} sl={parsed.sl} "
        f"tps={list(parsed.tps)}"
        + (f" (re-post of deleted signal {signal.replaces})" if signal.replaces is not None else "")
    )
