from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class ParsedSignal:
    symbol: str
    side: Side
    zone_low: float
    zone_high: float
    tps: tuple[float, ...]
    sl: float
    raw_text: str
    entry: float = 0.0

    @property
    def tp_count(self) -> int:
        return len(self.tps)


class Action(str, Enum):
    LEVELS = "levels"  # new SL and / or TPs
    BREAKEVEN = "breakeven"  # SL to each position's entry price
    CLOSE = "close"  # close the positions and delete the waiting orders
    CANCEL = "cancel"  # delete the waiting orders only


@dataclass(frozen=True)
class UpdateText:
    """What a follow-up message asks for. Prices are candidates; TP index 0 = no number given."""

    action: Action
    sl: tuple[float, ...] = ()
    tps: dict[int, tuple[float, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class SignalUpdate:
    """An instruction for the trades of one signal already handed off.

    Levels are row-aligned with the signal's TPs; old_* are the levels before this update.
    """

    group_name: str
    group_id: int
    group_title: str
    telegram_msg_id: int
    target_msg_id: int
    received_at: datetime
    side: Side
    action: Action
    old_sl: float
    sl: float
    old_tps: tuple[float, ...]
    tps: tuple[float, ...]
    raw_text: str
    file_id: str


@dataclass
class GroupConfig:
    name: str
    chat_id: int
    username: str = ""
    title: str = ""


@dataclass(frozen=True)
class SignalMessage:
    group_name: str
    group_id: int
    group_title: str
    telegram_msg_id: int
    received_at: datetime
    parsed: ParsedSignal
    # Message id of an earlier signal the group deleted and posted again as this one.
    replaces: Optional[int] = None

    @property
    def id(self) -> str:
        return f"{self.group_id}_{self.telegram_msg_id}"
