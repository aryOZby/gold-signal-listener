from __future__ import annotations

import logging
import re
import unicodedata
from typing import Optional

from .models import Action, ParsedSignal, Side, UpdateText

_LOG = logging.getLogger(__name__)

_DASHES = str.maketrans(
    {
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\xa0": " ",
        "\u202f": " ",
        "\u2007": " ",
    }
)

# Strategy templates 1–8 (GOLD / XAUUSD, market or PLAN, "SELL 4070", "Sell : 4070" or
# "SELL 3630 OR 3633", TP / TP1 / TP¹, "SL 3642" or "SL_3642" with trailing words).
_HEADER = re.compile(
    r"^#?\s*(?P<symbol>[A-Za-z0-9._]+)\s+"
    r"(?P<side>BUY|SELL)"
    r"(?:\s+PLAN)?(?:\s*:\s*|\s+)"
    r"@?(?P<first>\d+(?:\.\d+)?)"
    r"(?:(?:\s*[-_/,]\s*|\s+OR\s+)@?(?P<second>\d+(?:\.\d+)?))?\s*$",
    re.IGNORECASE,
)
_MORE = re.compile(r"^MORE\s+(BUY|SELL)\b", re.IGNORECASE)
_TP = re.compile(
    r"^T(?:P|ake\s*Profit)(?:\d{1,2})?\s*(?:\([^)]*\))?\s*[:@]?\s*@?(?P<price>\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)
_SL = re.compile(
    r"^S(?:L|top(?:\s*Loss)?)\s*(?:\([^)]*\))?\s*[:@_]?\s*@?(?P<price>\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.translate(_DASHES)
    lines = [" ".join(line.strip().split()) for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def parse_signal(text: str) -> Optional[ParsedSignal]:
    """Return a ParsedSignal if the message matches the XAUUSD BUY/SELL template."""
    if not text or not text.strip():
        return None

    normalized = _normalize(text)
    lines = normalized.split("\n")
    header = None
    header_index = None
    for i, line in enumerate(lines):
        match = _HEADER.match(line)
        if match:
            header = match
            header_index = i
            break
    if header is None:
        return None

    tps: list[float] = []
    sl: Optional[float] = None
    for line in lines[header_index + 1 :]:
        if _MORE.match(line) or line.upper() in {"TP OPEN", "TOPEN"}:
            continue
        tp_match = _TP.match(line)
        if tp_match:
            tps.append(float(tp_match.group("price")))
            continue
        sl_match = _SL.match(line)
        if sl_match:
            sl = float(sl_match.group("price"))

    if not tps or sl is None:
        _LOG.info("Header matched but missing TP/SL: tps=%s sl=%s", tps, sl)
        return None

    first = float(header.group("first"))
    second_raw = header.group("second")
    second = float(second_raw) if second_raw else first
    symbol = header.group("symbol").upper()
    if symbol == "GOLD":
        symbol = "XAUUSD"
    return ParsedSignal(
        symbol=symbol,
        side=Side.BUY if header.group("side").upper() == "BUY" else Side.SELL,
        zone_low=min(first, second),
        zone_high=max(first, second),
        tps=tuple(tps),
        sl=sl,
        raw_text=text.strip(),
        entry=first,
    )


# ---------------------------------------------------------------- Follow-up messages
# Instructions about a signal already posted: "Mistake SL 3557", "SL MOVE 3563",
# "Move SL to entry", "Close now", "Cancel the limit". Status lines ("TP1 HIT 30+ PIPS",
# "I'M STILL HOLDING") ask for nothing.

_CORRECTION_WORD = re.compile(
    r"\b(?:mistakes?|mistaken(?:ly)?|typo|correct(?:ed|ion)?|wrong|sorry|oops|edit(?:ed)?|fix(?:ed)?)\b"
    r"|\b(?:not|instead\s+of)\s*@?\d",
    re.IGNORECASE,
)
# Any BUY / SELL with a price is a (partial) new signal, never an update of the last one.
_NEW_SIGNAL = re.compile(r"\b(?:BUY|SELL)\b(?:\s+(?:NOW|LIMIT|STOP|PLAN))*\s*[:@]?\s*@?\d{3,6}", re.IGNORECASE)
_STATUS = re.compile(r"\b(?:hit|hits|hitted|touched|reached|booked|done|achieved|smashed)\b", re.IGNORECASE)
# "TP1 HIT, move SL to entry" is still an instruction; its TP number is only a report.
_INSTRUCTION = re.compile(
    r"\b(?:move|moved|set|shift|change|changed|put|modify|modified|new|update|updated|adjust|adjusted)\b",
    re.IGNORECASE,
)
_LABEL = re.compile(
    r"\b(?:(?P<sl>S(?:L|top\s*Loss))|T(?:P|ake\s*Profit)\s*(?P<index>\d{1,2}(?!\d))?)(?![A-Za-z])",
    re.IGNORECASE,
)
_PRICE = re.compile(r"(?<![\d.])\d{3,6}(?:\.\d+)?(?![\d.])")
_OLD_VALUE = re.compile(r"\b(?:not|instead\s+of)\s*:?\s*@?\d{3,6}(?:\.\d+)?", re.IGNORECASE)
_WORD = re.compile(r"[a-z]+")

_CLOSE_VERBS = {"close", "exit"}
_CLOSE_WORDS = {
    "now", "all", "the", "trade", "trades", "position", "positions", "signal", "it", "here",
    "full", "fully", "everything", "at", "market", "price", "early", "manually", "this",
    "guys", "please", "in", "profit", "loss", "with", "small", "and", "order", "orders",
    "sell", "buy", "gold", "xauusd", "them", "your", "my",
}
_CANCEL_VERBS = {"cancel", "cancelled", "canceled", "delete", "remove", "ignore"}
_CANCEL_WORDS = {
    "it", "the", "this", "that", "signal", "order", "orders", "limit", "limits", "pending",
    "entry", "entries", "trade", "now", "please", "guys", "sell", "buy", "gold", "xauusd", "all",
}
_LEADING = {"please", "guys", "now", "pls", "plz", "full", "fully"}
_BE_TARGET = re.compile(r"\b(?:breakeven|break\s*even|be|entry|entry\s*point|cost|open\s*price)\b", re.IGNORECASE)
_BE_SUBJECT = re.compile(r"\b(?:sl|stop\s*loss|stoploss|move|set|put|shift|secure|protect)\b", re.IGNORECASE)


def is_correction_text(text: str) -> bool:
    return bool(text) and _CORRECTION_WORD.search(_normalize(text)) is not None


def says_to_change(text: str) -> bool:
    """Names the change ("move", "new", "mistake"...); a bare "SL 3555" may start a new signal."""
    normalized = _normalize(text or "")
    return bool(_INSTRUCTION.search(normalized) or _CORRECTION_WORD.search(normalized))


def looks_like_new_signal(text: str) -> bool:
    """A (possibly partial) new signal such as "GOLD SELL 3542"."""
    return any(_NEW_SIGNAL.search(line) for line in _normalize(text or "").split("\n"))


def _command(line: str, verbs: set[str], words: set[str]) -> bool:
    """The whole line is one short command, e.g. "Close all trades now"."""
    tokens = _WORD.findall(line.lower())
    if not tokens or len(tokens) > 8 or any(ch.isdigit() for ch in line):
        return False
    while tokens and tokens[0] in _LEADING:
        tokens.pop(0)
    return bool(tokens) and tokens[0] in verbs and all(t in words for t in tokens[1:])


def _levels(lines: list[str]) -> tuple[list[float], dict[int, list[float]]]:
    """Every number after an SL / TP label up to the next label; "not 3657" is never one."""
    sl: list[float] = []
    tps: dict[int, list[float]] = {}
    for line in lines:
        line = _OLD_VALUE.sub(" ", line)
        labels = list(_LABEL.finditer(line))
        for n, label in enumerate(labels):
            end = labels[n + 1].start() if n + 1 < len(labels) else len(line)
            prices = [float(p) for p in _PRICE.findall(line[label.end() : end])]
            if not prices:
                continue
            if label.group("sl"):
                sl.extend(prices)
            else:
                tps.setdefault(int(label.group("index") or 0), []).extend(prices)
    return sl, tps


def parse_update(text: str) -> Optional[UpdateText]:
    """What a follow-up message asks to do with the trades of its signal, if anything."""
    if not text or not text.strip():
        return None
    lines = _normalize(text).split("\n")
    if any(_NEW_SIGNAL.search(line) for line in lines):
        return None
    plain: list[str] = []
    reports: list[str] = []
    for line in lines:
        if not _STATUS.search(line):
            plain.append(line)
        elif _INSTRUCTION.search(line) or _CORRECTION_WORD.search(line):
            reports.append(line)
    kept = plain + reports
    if not kept:
        return None
    if any(_command(line, _CLOSE_VERBS, _CLOSE_WORDS) for line in kept):
        return UpdateText(Action.CLOSE)
    if any(_command(line, _CANCEL_VERBS, _CANCEL_WORDS) for line in kept):
        return UpdateText(Action.CANCEL)
    sl, _ = _levels(kept)
    _, tps = _levels(plain)
    if sl:
        return UpdateText(Action.LEVELS, sl=tuple(sl), tps={k: tuple(v) for k, v in tps.items()})
    for line in kept:
        if _BE_TARGET.search(line) and _BE_SUBJECT.search(line):
            return UpdateText(Action.BREAKEVEN)
    if tps:
        return UpdateText(Action.LEVELS, tps={k: tuple(v) for k, v in tps.items()})
    return None
