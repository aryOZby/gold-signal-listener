from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from .models import Action, ParsedSignal, Side, UpdateText
from .parser import looks_like_new_signal, parse_signal

# A follow-up that is not a reply refers to the group's latest signal from at most this long ago.
UPDATE_WINDOW_SEC = 6 * 3600
# How many earlier messages are searched for that signal.
LOOKBACK_MESSAGES = 30
# Gold prices only: "SL 3557 (100 pips)" must not read 100 as a price.
PLAUSIBLE_FRACTION = 0.1


def _entry(signal: ParsedSignal) -> float:
    return signal.entry or signal.zone_low


def _plausible(signal: ParsedSignal, price: float) -> bool:
    return abs(price - _entry(signal)) <= _entry(signal) * PLAUSIBLE_FRACTION


def _pick(values: list[float], current: float) -> tuple[Optional[float], bool]:
    """One value, or the one left after dropping the current (wrong) one. (value, ambiguous)."""
    unique = sorted(set(values))
    if len(unique) == 1:
        return unique[0], False
    others = [v for v in unique if v != current]
    if len(others) == 1:
        return others[0], False
    return None, len(unique) > 1


def apply_levels(
    signal: ParsedSignal, sl: float, tps: tuple[float, ...], fix: UpdateText
) -> tuple[float, tuple[float, ...], list[str]]:
    """SL and TPs after `fix`, starting from the current `sl` / `tps`, plus parts not used and why.

    An SL stays beyond the last TP and a TP beyond the SL, so a misread number can never
    turn a stop into a target.
    """
    notes: list[str] = []
    is_buy = signal.side is Side.BUY
    far_tp = max(tps) if is_buy else min(tps)

    values = [p for p in fix.sl if _plausible(signal, p)]
    if fix.sl and not values:
        notes.append(f"SL {list(fix.sl)} is not a gold price near {_entry(signal)}")
    new_sl, ambiguous = _pick(values, sl)
    if ambiguous:
        notes.append(f"several SL values {sorted(set(values))}")
    elif new_sl is not None:
        if (is_buy and new_sl < far_tp) or (not is_buy and new_sl > far_tp):
            sl = new_sl
        else:
            notes.append(f"SL {new_sl} is past the last TP {far_tp}")

    rows = list(tps)
    for index, prices in sorted(fix.tps.items()):
        row = index
        if row == 0:
            if len(rows) != 1:
                notes.append(f"TP {list(prices)} has no number and the signal has {len(rows)} TPs")
                continue
            row = 1
        if row > len(rows):
            notes.append(f"TP{row} does not exist (signal has {len(rows)} TPs)")
            continue
        values = [p for p in prices if _plausible(signal, p)]
        new_tp, ambiguous = _pick(values, rows[row - 1])
        if ambiguous:
            notes.append(f"several TP{row} values {sorted(set(values))}")
        elif new_tp is not None:
            if (is_buy and new_tp > sl) or (not is_buy and new_tp < sl):
                rows[row - 1] = new_tp
            else:
                notes.append(f"TP{row} {new_tp} is on the SL side")
    return sl, tuple(rows), notes


def full_fix(signal: ParsedSignal) -> UpdateText:
    """A corrected re-post of the whole signal: every level is a correction."""
    return UpdateText(Action.LEVELS, sl=(signal.sl,), tps={i + 1: (tp,) for i, tp in enumerate(signal.tps)})


def latest_signal(
    messages: Iterable, before_id: int, before: Optional[datetime]
) -> Optional[tuple[int, ParsedSignal]]:
    """The newest message before `before_id` that is a signal, if recent enough.

    None when a partial new signal ("GOLD SELL 3542") came after it: the follow-up then
    belongs to the signal being posted, not to the previous one.
    """
    for msg in sorted(messages, key=lambda m: m.id, reverse=True):
        if msg.id >= before_id:
            continue
        text = getattr(msg, "raw_text", "") or ""
        parsed = parse_signal(text)
        if parsed is None:
            if looks_like_new_signal(text):
                return None
            continue
        if before is not None and msg.date is not None:
            if (before - msg.date).total_seconds() > UPDATE_WINDOW_SEC:
                return None
        return int(msg.id), parsed
    return None
