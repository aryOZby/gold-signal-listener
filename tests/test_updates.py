import pytest

from src.models import Action
from src.parser import parse_update

NOTHING = [
    "TP1 HIT 30+ PIPS PROFIT DONE",
    "I'M STILL HOLDING",
    "BEST OF LUCK ✌️",
    "SL HIT",
    "SL hit 3557",
    "GOLD SELL 3874",
    "Gold sell now 3874 SL 3887",
    "Market is volatile, be careful",
    "Price close to TP1",
    "Close half now",
    "Entry hit",
    "Hold your trades",
    "Close TP1",
    "TP2 smashed 3538 booked",
    "We are in profit 300 pips",
    "Running 200 pips profit",
]


@pytest.mark.parametrize("text", NOTHING)
def test_status_and_chat_ask_for_nothing(text):
    assert parse_update(text) is None


@pytest.mark.parametrize(
    "text,sl",
    [
        ("Mistake SL 3557", (3557,)),
        ("SL MOVE 3563", (3563,)),
        ("Stop loss moved to 3560", (3560,)),
        ("Sorry SL 3557 not 3657", (3557,)),
    ],
)
def test_new_sl(text, sl):
    update = parse_update(text)
    assert update.action is Action.LEVELS and update.sl == sl


def test_new_tp_by_row():
    update = parse_update("New TP3 3530")
    assert update.action is Action.LEVELS and update.tps == {3: (3530,)}


@pytest.mark.parametrize(
    "text,action",
    [
        ("Move SL to entry", Action.BREAKEVEN),
        ("SL to BE", Action.BREAKEVEN),
        ("Set breakeven now", Action.BREAKEVEN),
        ("TP1 HIT move SL entry", Action.BREAKEVEN),
        ("Close now", Action.CLOSE),
        ("EXIT NOW!!", Action.CLOSE),
        ("FULL CLOSE NOW", Action.CLOSE),
        ("Cancel the signal", Action.CANCEL),
        ("Delete pending orders", Action.CANCEL),
    ],
)
def test_commands(text, action):
    assert parse_update(text).action is action
