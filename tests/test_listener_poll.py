from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import src.listener as listener_mod
from src.listener import SeenMessages, SignalListener
from src.models import GroupConfig

PIPS = -1001569906975
SIGNAL = "#XAUUSD SELL 3874-3877\nTP 3871\nTP 3868\nTP 3864\nSL 3987"
# Technical Pips, 24.11: the SL was a typo, corrected and later moved, all as replies.
TYPO = "#XAUUSD SELL 3544-3547\nTP 3541\nTP 3538\nTP 3534\nTP 3529\nTP 3524\nTP 3514\nSL 3657"
T0 = datetime(2026, 11, 24, 22, 32, tzinfo=timezone.utc)


def _msg(msg_id: int, text: str, reply_to: int | None = None, minutes: int = 0, edit_date=None):
    return SimpleNamespace(
        id=msg_id,
        raw_text=text,
        date=T0 + timedelta(minutes=minutes),
        reply_to_msg_id=reply_to,
        edit_date=edit_date,
    )


def test_seen_messages_skips_old_and_duplicates():
    seen = SeenMessages(keep=3)
    seen.set_baseline(PIPS, 100)
    assert not seen.first_time(PIPS, 99)
    assert not seen.first_time(PIPS, 100)
    assert seen.first_time(PIPS, 101)
    assert not seen.first_time(PIPS, 101)
    assert seen.first_time(-1, 5)


def test_baseline_is_kept_across_reconnects():
    seen = SeenMessages()
    seen.set_baseline(PIPS, 100)
    seen.set_baseline(PIPS, 120)
    assert seen.first_time(PIPS, 110)


class FakeClient:
    def __init__(self, messages):
        self.messages = messages

    async def get_messages(self, entity, limit=None, ids=None, max_id=None):
        if isinstance(ids, list):
            return [next((m for m in self.messages if m.id == i), None) for i in ids]
        if ids is not None:
            return next((m for m in self.messages if m.id == ids), None)
        msgs = [m for m in reversed(self.messages) if max_id is None or m.id < max_id]
        return msgs[:limit]


def _service(tmp_path: Path, messages) -> SignalListener:
    service = SignalListener.__new__(SignalListener)
    service.cfg = SimpleNamespace(outbox_dir=tmp_path, tz=ZoneInfo("Asia/Jerusalem"))
    service.seen = SeenMessages()
    service.stalled = False
    service._edits = {}
    service.client = FakeClient(messages)
    service._entities = {PIPS: (GroupConfig(name="technical_pips", chat_id=PIPS, title="Pips"), object())}
    return service


def _group(service):
    return service._entities[PIPS][0]


def _feed(service, *msgs):
    for m in msgs:
        service.client.messages.append(m)
        asyncio.run(service._handle(_group(service), PIPS, m, "Pips", polled=False))


def _json(tmp_path: Path, name: str) -> dict:
    return json.loads((tmp_path / name).read_text(encoding="utf-8"))


def test_direct_read_writes_signal_missed_by_live_updates(tmp_path: Path, monkeypatch):
    service = _service(tmp_path, [_msg(10, "old"), _msg(11, "GOLD SELL 3874"), _msg(12, SIGNAL)])
    service.seen.set_baseline(PIPS, 10)
    rounds = {"n": 0}

    async def fake_sleep(_seconds):
        rounds["n"] += 1
        if rounds["n"] > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(listener_mod.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(service._poll_loop())

    files = sorted(p.name for p in tmp_path.glob("*.json"))
    assert files == [f"{PIPS}_12.json"]
    data = _json(tmp_path, files[0])
    assert data["side"] == "SELL" and data["sl"] == 3987
    assert not service.seen.first_time(PIPS, 12)


def test_typo_sl_then_sl_move_follow_the_signal(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(
        service,
        _msg(500, TYPO),
        _msg(501, "Mistake SL 3557", reply_to=500, minutes=1),
        _msg(502, "TP1 HIT 30+ PIPS PROFIT DONE", reply_to=500, minutes=2),
        _msg(503, "TP3 HIT 100+ PIPS PROFIT DONE", reply_to=500, minutes=3),
        _msg(504, "SL MOVE 3563", reply_to=500, minutes=9),
        _msg(505, "I'M STILL HOLDING", reply_to=500, minutes=9),
        _msg(506, "BEST OF LUCK ✌️", reply_to=500, minutes=10),
    )
    files = sorted(p.name for p in tmp_path.glob("*.json"))
    assert files == [f"{PIPS}_500.json", f"{PIPS}_501.json", f"{PIPS}_504.json"]

    fix = _json(tmp_path, f"{PIPS}_501.json")
    assert fix["type"] == "update" and fix["action"] == "levels"
    assert fix["target_msg_id"] == 500
    assert (fix["old_sl"], fix["sl"]) == (3657, 3557)
    assert fix["tps"] == fix["old_tps"] == [3541, 3538, 3534, 3529, 3524, 3514]

    move = _json(tmp_path, f"{PIPS}_504.json")
    assert (move["old_sl"], move["sl"]) == (3557, 3563)

    signal = _json(tmp_path, f"{PIPS}_500.json")
    assert signal["sl"] == 3563 and signal["msg_sl"] == 3657


def test_update_without_reply_uses_latest_signal(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, "Sorry guys, SL 3557 not 3657", minutes=1))
    assert _json(tmp_path, f"{PIPS}_501.json")["sl"] == 3557


def test_vip_teaser_before_a_new_signal_is_not_an_update(tmp_path: Path):
    # VIP, 24.11: "GOLD SELL 3542" and "SL 3555" posted just before the full signal.
    service = _service(tmp_path, [])
    _feed(
        service,
        _msg(400, SIGNAL.replace("3874-3877", "3554-3557").replace("TP 3871\nTP 3868\nTP 3864", "TP 3550").replace("SL 3987", "SL 3567")),
        _msg(401, "GOLD SELL 3542", minutes=60),
        _msg(402, "SL 3555", minutes=60),
        _msg(403, "SL MOVE 3560", minutes=61),
    )
    assert sorted(p.name for p in tmp_path.glob("*.json")) == [f"{PIPS}_400.json"]


def test_update_long_after_the_signal_is_ignored(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, "SL MOVE 3563", minutes=8 * 60))
    assert not (tmp_path / f"{PIPS}_501.json").exists()


def test_close_breakeven_and_cancel(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(
        service,
        _msg(500, TYPO),
        _msg(501, "TP1 hit, move SL to entry", reply_to=500, minutes=1),
        _msg(502, "Close all trades now", reply_to=500, minutes=2),
        _msg(503, "Cancel the limit orders", reply_to=500, minutes=3),
    )
    assert _json(tmp_path, f"{PIPS}_501.json")["action"] == "breakeven"
    assert _json(tmp_path, f"{PIPS}_502.json")["action"] == "close"
    assert _json(tmp_path, f"{PIPS}_503.json")["action"] == "cancel"


def test_tp_correction_by_row(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, "Mistake TP6 3504", reply_to=500, minutes=1))
    fix = _json(tmp_path, f"{PIPS}_501.json")
    assert fix["tps"] == [3541, 3538, 3534, 3529, 3524, 3504]
    assert fix["sl"] == 3657


def test_reposted_corrected_signal_is_not_a_new_trade(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, "Correction\n" + TYPO.replace("SL 3657", "SL 3557"), minutes=1))
    fix = _json(tmp_path, f"{PIPS}_501.json")
    assert fix["type"] == "update" and fix["target_msg_id"] == 500 and fix["sl"] == 3557


def _delete(service, msg_id: int):
    service.client.messages = [m for m in service.client.messages if m.id != msg_id]


FIXED = TYPO.replace("SL 3657", "SL 3557")


def test_signal_posted_again_after_delete_replaces_it(tmp_path: Path):
    # Technical Pips, 27.11: SL 3693 posted, deleted, and the signal posted again with SL 3593.
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO))
    _delete(service, 500)
    _feed(service, _msg(501, FIXED, minutes=1))
    assert _json(tmp_path, f"{PIPS}_501.json")["replaces"] == 500
    assert "replaces" not in _json(tmp_path, f"{PIPS}_500.json")


def test_signal_after_one_still_there_is_a_new_trade(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, FIXED, minutes=1))
    assert "replaces" not in _json(tmp_path, f"{PIPS}_501.json")


def test_deleted_signal_on_the_other_side_or_long_ago_is_not_replaced(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO))
    _delete(service, 500)
    buy = "#XAUUSD BUY 3544-3547\nTP 3550\nSL 3530"
    _feed(service, _msg(501, buy, minutes=1), _msg(502, FIXED, minutes=2 * 60))
    assert "replaces" not in _json(tmp_path, f"{PIPS}_501.json")
    assert "replaces" not in _json(tmp_path, f"{PIPS}_502.json")


def test_re_post_chain_points_at_the_first_post(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO))
    _delete(service, 500)
    _feed(service, _msg(501, FIXED, minutes=1))
    _delete(service, 501)
    _feed(service, _msg(502, FIXED, minutes=2))
    assert _json(tmp_path, f"{PIPS}_502.json")["replaces"] == 500
    # 501 was deleted but 502 stands for the trades now, so a later signal is a new trade.
    _feed(service, _msg(503, FIXED, minutes=3))
    assert "replaces" not in _json(tmp_path, f"{PIPS}_503.json")


def test_sl_beyond_the_tps_is_refused(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, "SL MOVE 3510", reply_to=500, minutes=1))
    assert not (tmp_path / f"{PIPS}_501.json").exists()


def test_edited_signal_sends_only_what_changed(tmp_path: Path):
    service = _service(tmp_path, [])
    _feed(service, _msg(500, TYPO), _msg(501, "SL MOVE 3563", reply_to=500, minutes=9))
    # The group edits the signal only to mark TP1; the SL text there is still the old typo.
    marked = _msg(500, TYPO + "\nTP1 ✅", edit_date=T0 + timedelta(minutes=10))
    asyncio.run(service._handle_edit(_group(service), PIPS, marked))
    assert len(list(tmp_path.glob("*-edit*.json"))) == 0
    assert _json(tmp_path, f"{PIPS}_500.json")["sl"] == 3563

    fixed = _msg(500, TYPO.replace("TP 3514", "TP 3510"), edit_date=T0 + timedelta(minutes=11))
    asyncio.run(service._handle_edit(_group(service), PIPS, fixed))
    [edit] = list(tmp_path.glob("*-edit*.json"))
    data = json.loads(edit.read_text(encoding="utf-8"))
    assert data["sl"] == 3563 and data["tps"][-1] == 3510
