#!/usr/bin/env python3
"""margin-alert: watch Robinhood's maintenance_ratio for a few symbols.

One run = one poll. Schedule it hourly (systemd timer in systemd/).

  python3 margin_watch.py                 normal run
  python3 margin_watch.py --test-telegram send one message labeled TEST

Telegram credentials come from the environment (TELEGRAM_BOT_TOKEN,
TELEGRAM_CHAT_ID). On the server they are loaded by systemd from the existing
edgar-alert env file, so the RoboStrategy bot is reused. Nothing secret is
stored in this file. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

# ---------------------------------------------------------------------------
# Edit this list to change which symbols are watched.
SYMBOLS = ["IBIT", "BOT"]
# ---------------------------------------------------------------------------

INSTRUMENTS_URL = "https://api.robinhood.com/instruments/?symbol={symbol}"
STALE_AFTER_SECONDS = 24 * 3600  # no good read for this long -> failure alert
CRASH_ALERT_EVERY_SECONDS = 24 * 3600  # at most one crash alert per this window
HTTP_TIMEOUT = 20
USER_AGENT = "margin-alert/1.0"

HERE = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("MARGIN_ALERT_STATE_FILE", HERE / "state.json"))
LOG_FILE = Path(os.environ.get("MARGIN_ALERT_LOG_FILE", HERE / "margin_watch.log"))
TELEGRAM_API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")

log = logging.getLogger("margin-alert")


# ---- small helpers --------------------------------------------------------

def setup_logging() -> None:
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)  # ends up in journalctl
    sh.setFormatter(fmt)
    log.addHandler(sh)


def now_ts() -> float:
    return time.time()


def fmt_ts(ts: float | None) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def http_get_json(url: str) -> dict:
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return json.loads(resp.read().decode("utf-8"))


# ---- state ----------------------------------------------------------------

def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"symbols": {}, "last_crash_alert_at": None}
    with open(STATE_FILE, encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("symbols", {})
    state.setdefault("last_crash_alert_at", None)
    return state


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_FILE.parent, prefix=".state.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_FILE)  # atomic: never leaves a half-written file


# ---- Telegram (plain text) ------------------------------------------------

def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or "REPLACE_ME" in token + chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    body = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                raise RuntimeError(f"Telegram replied not ok: {data.get('description')}")
            return
        except Exception as exc:  # noqa: BLE001 - retry anything, then re-raise
            # never let the token (part of the URL) reach the log
            last_exc = RuntimeError(str(exc).replace(token, "<token>"))
            time.sleep(2 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


# ---- Robinhood ------------------------------------------------------------

def read_ratio(symbol: str) -> str:
    """Return maintenance_ratio as the exact string Robinhood sent, or raise."""
    url = INSTRUMENTS_URL.format(symbol=urllib.parse.quote(symbol))
    try:
        data = http_get_json(url)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"request failed: {exc.reason}") from None
    results = data.get("results") or []
    if not results:
        raise RuntimeError("empty results")
    first = results[0]
    got_symbol = str(first.get("symbol", "")).upper()
    if got_symbol != symbol.upper():
        raise RuntimeError(f"results[0] is {got_symbol!r}, not {symbol!r}")
    raw = first.get("maintenance_ratio")
    if raw is None:
        raise RuntimeError("maintenance_ratio missing")
    try:
        val = Decimal(str(raw))
    except InvalidOperation:
        raise RuntimeError(f"maintenance_ratio not numeric: {raw!r}") from None
    if not val.is_finite():
        raise RuntimeError(f"maintenance_ratio not numeric: {raw!r}")
    return str(raw)


# ---- one run --------------------------------------------------------------

def run() -> int:
    state = load_state()
    syms = state["symbols"]
    now = now_ts()
    send_failures = 0

    for symbol in SYMBOLS:
        s = syms.setdefault(
            symbol,
            {"value": None, "last_ok_at": None, "first_seen_at": now,
             "last_error": None, "last_error_at": None, "failure_alerted": False},
        )
        try:
            value = read_ratio(symbol)
        except Exception as exc:  # noqa: BLE001
            s["last_error"] = str(exc)
            s["last_error_at"] = now
            since = s.get("last_ok_at") or s.get("first_seen_at") or now
            log.warning("%s read FAILED: %s (last good %s at %s)",
                        symbol, exc, s.get("value"), fmt_ts(s.get("last_ok_at")))
            if now - since >= STALE_AFTER_SECONDS and not s.get("failure_alerted"):
                msg = (
                    f"margin-alert: no successful read of {symbol} for 24h+.\n"
                    f"Last good value: {s.get('value') or 'none'} at {fmt_ts(s.get('last_ok_at'))}\n"
                    f"Last error: {exc}"
                )
                try:
                    send_telegram(msg)
                    s["failure_alerted"] = True
                    log.info("%s stale alert sent", symbol)
                except Exception as texc:  # noqa: BLE001 - retried next run
                    send_failures += 1
                    log.error("%s stale alert NOT sent: %s", symbol, texc)
            continue

        prev = s.get("value")
        log.info("%s maintenance_ratio=%s (previous %s)", symbol, value, prev)

        if s.get("failure_alerted"):
            msg = (f"margin-alert: {symbol} recovered. "
                   f"maintenance_ratio read OK again: {value}.")
            try:
                send_telegram(msg)
                s["failure_alerted"] = False
                log.info("%s recovered alert sent", symbol)
            except Exception as texc:  # noqa: BLE001
                send_failures += 1
                log.error("%s recovered alert NOT sent: %s", symbol, texc)

        if prev is None:
            log.info("%s baseline saved: %s (no alert)", symbol, value)
            s["value"] = value
        elif Decimal(value) > Decimal(prev):
            msg = (f"{symbol} maintenance ratio in Robinhood's feed went up: "
                   f"{prev} to {value}. Check the app.")
            try:
                send_telegram(msg)
                s["value"] = value
                log.info("%s INCREASE alert sent: %s -> %s", symbol, prev, value)
            except Exception as texc:  # noqa: BLE001
                # keep the old value so the next run retries this alert
                send_failures += 1
                log.error("%s increase alert NOT sent (will retry): %s", symbol, texc)
        else:
            if value != prev:
                log.info("%s changed without increase: %s -> %s (no alert)", symbol, prev, value)
            s["value"] = value

        s["last_ok_at"] = now
        s["last_error"] = None
        s["last_error_at"] = None

    save_state(state)
    ping_healthcheck(send_failures)
    return 0


def ping_healthcheck(send_failures: int) -> None:
    url = os.environ.get("HEALTHCHECK_URL", "").strip()
    if not url:
        log.info("HEALTHCHECK_URL empty; ping skipped")
        return
    if send_failures:
        # Telegram is broken, so healthchecks.io is the only channel left:
        # withhold the ping so it raises the alarm.
        log.warning("ping withheld: %d Telegram send(s) failed this run", send_failures)
        return
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT):
            pass
        log.info("healthcheck pinged")
    except Exception as exc:  # noqa: BLE001
        log.error("healthcheck ping failed: %s", exc)


def report_crash(exc: BaseException) -> None:
    log.error("CRASH: %s\n%s", exc, traceback.format_exc())
    try:
        state = load_state()
    except Exception:  # noqa: BLE001 - state may be what broke
        state = {"symbols": {}, "last_crash_alert_at": None}
    last = state.get("last_crash_alert_at") or 0
    if now_ts() - last < CRASH_ALERT_EVERY_SECONDS:
        log.info("crash alert suppressed (one already sent within 24h)")
        return
    try:
        send_telegram(f"margin-alert crashed: {type(exc).__name__}: {exc}")
    except Exception as texc:  # noqa: BLE001
        log.error("crash alert NOT sent: %s", texc)
        return
    state["last_crash_alert_at"] = now_ts()
    try:
        save_state(state)
    except Exception as sexc:  # noqa: BLE001
        log.error("could not record crash alert time: %s", sexc)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--test-telegram", action="store_true",
                    help="send one message labeled as a test, then exit")
    args = ap.parse_args()
    setup_logging()
    try:
        if args.test_telegram:
            send_telegram(
                "[TEST] margin-alert test message. Watching Robinhood "
                f"maintenance_ratio hourly for: {', '.join(SYMBOLS)}. No action needed."
            )
            log.info("test Telegram message sent")
            return 0
        log.info("run start; symbols=%s", ",".join(SYMBOLS))
        return run()
    except Exception as exc:  # noqa: BLE001 - top-level crash handler
        report_crash(exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
