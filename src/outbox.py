from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from .models import SignalMessage, SignalUpdate


def write_outbox(outbox_dir: Path, msg: SignalMessage) -> Path:
    """Hand one signal to the chart executor. The listener keeps no copy."""
    outbox_dir.mkdir(parents=True, exist_ok=True)
    path = outbox_dir / f"{msg.id}.json"
    parsed = msg.parsed
    payload = {
        "id": msg.id,
        "group": {
            "name": msg.group_name,
            "id": msg.group_id,
            "title": msg.group_title,
        },
        "received_at": msg.received_at.isoformat(),
        "telegram_msg_id": msg.telegram_msg_id,
        "side": parsed.side.value,
        "symbol": parsed.symbol,
        "entry": parsed.entry or parsed.zone_low,
        "zone_low": parsed.zone_low,
        "zone_high": parsed.zone_high,
        "sl": parsed.sl,
        "tps": list(parsed.tps),
        # Levels as written in the Telegram message; sl / tps above follow later updates.
        "msg_sl": parsed.sl,
        "msg_tps": list(parsed.tps),
        "raw_text": parsed.raw_text,
    }
    _write_json(path, payload)
    return path


def _write_json(path: Path, payload: dict) -> None:
    # The executor polls *.json, so it must never see a half-written file.
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _signal_path(outbox_dir: Path, chat_id: int, msg_id: int) -> Path:
    return outbox_dir / f"{chat_id}_{msg_id}.json"


def read_signal_file(outbox_dir: Path, chat_id: int, msg_id: int) -> Optional[dict]:
    """A signal file still in the outbox (the executor keeps them a day)."""
    try:
        data = json.loads(_signal_path(outbox_dir, chat_id, msg_id).read_text(encoding="utf-8"))
        data["sl"] = float(data["sl"])
        data["tps"] = [float(tp) for tp in data["tps"]]
        data.setdefault("msg_sl", data["sl"])
        data.setdefault("msg_tps", data["tps"])
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def patch_signal_file(outbox_dir: Path, chat_id: int, msg_id: int, **fields) -> None:
    """New levels for a signal file, so a terminal that has not opened it yet uses them."""
    data = read_signal_file(outbox_dir, chat_id, msg_id)
    if data is None:
        return
    for key, value in fields.items():
        data[key] = list(value) if isinstance(value, tuple) else value
    _write_json(_signal_path(outbox_dir, chat_id, msg_id), data)


def write_update(outbox_dir: Path, update: SignalUpdate) -> Path:
    """Hand one follow-up instruction for an earlier signal to the chart executor."""
    outbox_dir.mkdir(parents=True, exist_ok=True)
    path = outbox_dir / f"{update.file_id}.json"
    payload = {
        "type": "update",
        "id": update.file_id,
        "action": update.action.value,
        "target_msg_id": update.target_msg_id,
        "group": {
            "name": update.group_name,
            "id": update.group_id,
            "title": update.group_title,
        },
        "received_at": update.received_at.isoformat(),
        "telegram_msg_id": update.telegram_msg_id,
        "side": update.side.value,
        "old_sl": update.old_sl,
        "sl": update.sl,
        "old_tps": list(update.old_tps),
        "tps": list(update.tps),
        "raw_text": update.raw_text,
    }
    _write_json(path, payload)
    return path
