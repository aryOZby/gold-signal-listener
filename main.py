from __future__ import annotations

import argparse
import asyncio
import logging
import time
from pathlib import Path

import yaml

from src.config import AppConfig, load_config
from src.listener import SeenMessages, SignalListener, describe_groups
from src.logging_setup import setup_logging
from src.single_instance import InstanceLock

_LOG = logging.getLogger(__name__)

RESTART_DELAY_SEC = 10
MAX_RESTART_DELAY_SEC = 300
HEALTHY_RUN_SEC = 300
LOCK_RETRY_SEC = 30
EXIT_ALREADY_RUNNING = 3


def run_once(cfg: AppConfig, seen: SeenMessages) -> bool:
    """One Telegram connection until it ends. True when it ended because it was stuck."""
    service = SignalListener(cfg, seen)

    async def runner():
        try:
            await service.start()
            await service.run_until_disconnected()
        finally:
            await service.client.disconnect()

    asyncio.run(runner())
    return service.stalled


def run_forever(cfg: AppConfig) -> None:
    """Reconnect after a Telegram disconnect, a stuck connection, or a crash; Ctrl+C stops."""
    seen = SeenMessages()
    delay = RESTART_DELAY_SEC
    while True:
        started = time.monotonic()
        stalled = False
        try:
            stalled = run_once(cfg, seen)
            _LOG.warning("Telegram connection ended — starting again in %ss", delay)
        except Exception:
            _LOG.exception("Listener stopped with an error — starting again in %ss", delay)
        time.sleep(delay)
        healthy = stalled or time.monotonic() - started >= HEALTHY_RUN_SEC
        delay = RESTART_DELAY_SEC if healthy else min(delay * 2, MAX_RESTART_DELAY_SEC)


def main() -> int:
    parser = argparse.ArgumentParser(description="Gold Trading — Telegram Group Listener")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument(
        "--wait-for-lock",
        action="store_true",
        help="if another listener is running, wait and take over when it stops (used by the startup task)",
    )
    args = parser.parse_args()

    try:
        cfg = load_config(Path(args.config) if args.config else None)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        print(f"config.yaml syntax error{where}: {getattr(exc, 'problem', exc)}")
        return 1
    except (ValueError, KeyError) as exc:
        print(f"config.yaml rejected: {exc}")
        return 1

    setup_logging(cfg.logs_dir)
    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        _LOG.error("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env")
        return 1

    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.outbox_dir.mkdir(parents=True, exist_ok=True)
    lock = InstanceLock(cfg.data_dir / "listener.lock")
    if not lock.acquire():
        if not args.wait_for_lock:
            _LOG.error("Another listener is already running from this folder — close it first")
            return EXIT_ALREADY_RUNNING
        _LOG.info("Another listener is running — waiting to take over when it stops")
        while not lock.acquire():
            time.sleep(LOCK_RETRY_SEC)

    _LOG.info("Listener start groups=%s tz=%s", describe_groups(cfg.groups), cfg.timezone)
    _LOG.info("Signals are written to %s", cfg.outbox_dir)
    try:
        run_forever(cfg)
    except KeyboardInterrupt:
        _LOG.info("Interrupted")
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
