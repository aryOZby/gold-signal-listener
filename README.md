# Gold Trading — Telegram Group Listener

Ingest service for a gold-trading desk. Its only job is to listen: it watches Telegram signal groups, recognizes XAUUSD calls, and hands each one to the next service. It keeps no records, builds no reports, and never talks to MetaTrader.

| Service | Role |
|---|---|
| **Telegram Group Listener** (this repo) | Listen to groups by chat id and hand off each recognized signal |
| [Chart Executor](https://github.com/aryOZby/gold-trading-chart-executor) | Trade those signals on the MT5 chart |
| [Monthly Reports](https://github.com/aryOZby/gold-trading-reports) | Build monthly Excel tables per group and email them |

Identity is always the Telegram **chat id**. The live channel title travels with every signal so operators can recognize the group downstream.

## Hand-off

Each recognized signal becomes one file in `paths.outbox_dir` — MT5 `Common\Files\gt_signals`, where the Chart Executor EA reads it — named `<chat_id>_<message_id>.json`:

- group chat id, internal name, and original Telegram title
- message time
- side, symbol, entry, zone, SL, and take-profits
- the raw message text

Besides Telegram's live updates, every group is also read directly every 15 seconds, so a signal still gets through when Telegram silently stops pushing updates; the log then says "caught by direct read". Each message is handled once.

The EA picks the file up and moves it out of the folder. Promotional or malformed messages are ignored and never reach the outbox.

## Follow-up messages

A message about a signal already posted becomes an update file `<chat_id>_<message_id>.json` with `"type": "update"`, the `target_msg_id` of that signal, and one action:

| Action | Recognized from (examples) |
|---|---|
| `levels` — new SL and/or TPs | `Mistake SL 3557`, `SL MOVE 3563`, `Sorry SL 3557 not 3657`, `New TP3 3530`, a corrected re-post of the signal, an edit of the signal message |
| `breakeven` — SL to entry | `Move SL to entry`, `SL to BE`, `TP1 hit, move SL to entry` |
| `close` | `Close now`, `Close all trades`, `Exit now` |
| `cancel` — delete waiting orders | `Cancel the limit`, `Delete pending orders` |

The signal is the message the update replies to (following a reply to a reply), otherwise the group's latest signal from the last 6 hours — unless a partial new signal (`GOLD SELL 3542`) came after it. A bare `SL 3555` that is not a reply and names no change (move, new, mistake...) is not an update, since groups post it while building a new signal. When a value is ambiguous, implausible for gold, or would put the SL past the last TP, that part is left out and logged. Status lines (`TP1 HIT 30+ PIPS`, `I'M STILL HOLDING`) and any message with a BUY/SELL price are never updates. An edit sends on only the levels the edit changed, and the signal file in the outbox gets the new levels too, so a terminal that has not opened it yet opens it with them.

Groups often delete a mistyped signal and post it again. A new signal whose group deleted an earlier signal on the same side within the last hour is written with `"replaces": <deleted message id>` (the first post of a chain of re-posts), and the executor applies its levels to the trades of the deleted signal instead of opening new ones.

```
Update [Technical Pips ™ | -1001569906975] 2026-11-24 22:33:00 levels for signal 500 (SELL) sl 3657.0 -> 3557.0 tps [...] -> [...] | 'Mistake SL 3557'
```

Log line for a recognized signal:

```
Signal [Technical Pips ™ | -1001569906975] 2026-11-03 11:15:00 SELL XAUUSD entry=4315.0 sl=4327.0 tps=[...]
```

## Groups

Configure groups in `config.yaml`. `name` is a stable internal key. `title` is the human label; at runtime it is replaced with the live Telegram title.

```yaml
    - name: gold_sniper
      title: "GOLD SNIPER"
      username: GOLDSNNPER786
      chat_id: -1001754381715
```

Add another group by appending a block and restarting. The account that logs in must already be a member of that channel. `python scripts/list_chats.py` prints id + original title.

## Setup (Windows VPS)

```bat
cd C:\Users\Administrator\gold-signal-listener
copy config.example.yaml config.yaml
copy .env.example .env
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe scripts\login_telegram.py
.venv\Scripts\python.exe main.py
```

`.env` needs `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `TELEGRAM_PHONE` from [my.telegram.org](https://my.telegram.org). Keep the CMD window open while listening.
