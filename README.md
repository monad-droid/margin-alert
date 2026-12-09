# margin-alert

Hourly check of Robinhood's `maintenance_ratio` (from
`https://api.robinhood.com/instruments/?symbol=...`, no auth) for the symbols in
`SYMBOLS` at the top of `margin_watch.py` (currently `IBIT`, `BOT`).

Alerts go through the **existing RoboStrategy Telegram bot**. systemd loads
`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from edgar-alert's
`/etc/edgar-alert/edgar-alert.env`. That file is only read, never changed.

## Rules

| Event | Telegram |
|---|---|
| First successful read of a symbol | none (baseline saved) |
| Value goes up vs stored value | `IBIT maintenance ratio in Robinhood's feed went up: 0.3000 to 0.4000. Check the app.` |
| Unchanged or down | none (stored value updated) |
| No good read for 24h (HTTP error, non-200, empty results, missing/non-numeric field) | one alert with last good value + time + last error |
| First good read after that alert | one "recovered" message |
| Script crashes | one alert with the error, at most once per 24h |
| Telegram send fails | the increase alert is retried next run (stored value kept); healthchecks ping withheld |

Values are compared as numbers (`0.30` = `0.3000`). Each run is logged to
`margin_watch.log` next to the script (rotated at 1 MB, 5 old files kept) and to
journald. State is `state.json` next to the script.

healthchecks.io: set `HEALTHCHECK_URL` in `/etc/margin-alert/margin-alert.env`.
Empty = no ping. It is pinged at the end of a run that finished without a crash
and without a failed Telegram send.

## Install on the server

```bash
git clone https://github.com/monad-droid/margin-alert && cd margin-alert
git checkout claude/keen-hamilton-huclef
sudo ./scripts/install.sh
```

1. `install.sh` copies the script to `/opt/margin-alert/`, creates
   `/etc/margin-alert/margin-alert.env`, and installs
   `margin-alert.service` + `margin-alert.timer`.
2. Optional: put your healthchecks.io URL in `/etc/margin-alert/margin-alert.env`.
3. Baseline run: `sudo systemctl start margin-alert.service`
4. Check it: `sudo cat /opt/margin-alert/state.json` and `sudo tail /opt/margin-alert/margin_watch.log`
5. Test message: `sudo systemd-run --wait --pipe -p EnvironmentFile=/etc/edgar-alert/edgar-alert.env /usr/bin/python3 /opt/margin-alert/margin_watch.py --test-telegram`
6. Start hourly runs: `sudo systemctl enable --now margin-alert.timer`

To change symbols: edit `SYMBOLS` and re-run `install.sh`. A new symbol gets
its own baseline on its first run.

Tests: `python3 -m unittest discover -s tests`
