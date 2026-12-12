"""Gate for the scheduled 5-minute check: is a new match report of the watched team due?

Rules (times relative to kickoff, Europe/Berlin):
  - before +75 min: nothing to do
  - from +75 min: every run (every 5 min) asks handball4all whether the report is there; if yes -> run=true
  - +150 min (failsafe): still no report -> alert=true (the workflow then fails, GitHub sends an e-mail)
  - after that: check once an hour (first run of each hour) until midnight
A game counts as done once its report is in the cache directory.

Without a due game no request goes to handball4all: the kickoff times come from data/schedule.json,
which every update run rewrites.

Usage: python due_check.py --config CONFIG.json --cache DIR [--schedule data/schedule.json] [--now ISO]
Only the standard library is used, so the check runs without installing anything.
Writes run=true|false and alert=true|false to $GITHUB_OUTPUT (and prints them).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
API = "https://spo.handball4all.de/service/if_g_json.php"
UA = "zwoide-statistik/1.0 (private, non-commercial)"


def output(**kw: str) -> None:
    lines = [f"{k}={v}" for k, v in kw.items()]
    print("\n".join(lines))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def fetch_games(og: int, lid: int) -> list[dict]:
    url = API + "?" + urllib.parse.urlencode({"ca": 1, "cl": lid, "cmd": "ps", "og": og})
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
        return json.load(r)[0]["content"]["futureGames"]["games"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--cache", type=Path, required=True, help="directory with {sGID}.json of processed reports")
    ap.add_argument("--schedule", type=Path, default=Path("data/schedule.json"))
    ap.add_argument("--now", help="ISO time for testing")
    ap.add_argument("--write-schedule", action="store_true", help="only refresh the schedule file from the API")
    args = ap.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))
    watch = cfg.get("watch") or {"team": cfg["team"], **cfg["league"]}
    poll = {"first_check_min": 75, "alert_min": 150, "alert_window_min": 10, **cfg.get("poll", {})}
    now = datetime.fromisoformat(args.now).astimezone(TZ) if args.now else datetime.now(TZ)

    if args.write_schedule:
        out = []
        for g in fetch_games(watch["og"], watch["lid"]):
            if watch["team"] not in (g["gHomeTeam"].strip(), g["gGuestTeam"].strip()):
                continue
            try:
                ko = datetime.strptime(f"{g['gDate'].strip()} {g['gTime'].strip()}", "%d.%m.%y %H:%M").replace(tzinfo=TZ).isoformat()
            except ValueError:
                ko = None
            sg = str(g.get("sGID") or "").strip()
            out.append({"gid": str(g["gID"]), "kickoff": ko, "sgid": sg if sg not in ("", "0") else None,
                        "home": g["gHomeTeam"], "guest": g["gGuestTeam"]})
        args.schedule.parent.mkdir(parents=True, exist_ok=True)
        args.schedule.write_text(json.dumps({"team": watch["team"], "games": out}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"schedule: {len(out)} games of {watch['team']} -> {args.schedule}")
        return

    games = json.loads(args.schedule.read_text(encoding="utf-8"))["games"] if args.schedule.exists() else None
    if games is None:  # first run: no schedule yet -> ask the API once
        games = [{"gid": g["gID"], "sgid": g["sGID"], "kickoff": None, "_api": g} for g in fetch_games(watch["og"], watch["lid"])
                 if watch["team"] in (g["gHomeTeam"].strip(), g["gGuestTeam"].strip())]
        for g in games:
            a = g["_api"]
            try:
                g["kickoff"] = datetime.strptime(f"{a['gDate'].strip()} {a['gTime'].strip()}", "%d.%m.%y %H:%M").replace(tzinfo=TZ).isoformat()
            except ValueError:
                pass

    due = []
    for g in games:
        if not g.get("kickoff"):
            continue
        ko = datetime.fromisoformat(g["kickoff"]).astimezone(TZ)
        mins = (now - ko).total_seconds() / 60
        midnight = (ko + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if mins < poll["first_check_min"] or now >= midnight:
            continue
        sg = str(g.get("sgid") or "")
        if sg not in ("", "0", "None") and (args.cache / f"{sg}.json").exists():
            continue  # already processed
        due.append((g, ko, mins))

    if not due:
        print(f"{now:%Y-%m-%d %H:%M} no game due")
        output(run="false", alert="false")
        return

    hourly_only = all(m >= poll["alert_min"] + poll["alert_window_min"] for _, _, m in due)
    if hourly_only and now.minute >= 10:
        print(f"{now:%H:%M} report overdue, next hourly check at :00")
        output(run="false", alert="false")
        return

    api = {str(g["gID"]): g for g in fetch_games(watch["og"], watch["lid"])}
    run = alert = False
    for g, ko, mins in due:
        a = api.get(str(g["gid"]), {})
        sg = str(a.get("sGID") or "").strip()
        label = f"{a.get('gHomeTeam', '?')} - {a.get('gGuestTeam', '?')} ({ko:%d.%m. %H:%M})"
        if sg not in ("", "0"):
            if (args.cache / f"{sg}.json").exists():
                continue
            print(f"report available: {label}, sGID {sg}, {mins:.0f} min after kickoff")
            run = True
        elif poll["alert_min"] <= mins < poll["alert_min"] + poll["alert_window_min"]:
            print(f"::error::No match report {mins:.0f} min after kickoff: {label}. Checking hourly until midnight; the Monday run is the fallback.")
            alert = True
        else:
            print(f"no report yet: {label}, {mins:.0f} min after kickoff")
    output(run=str(run).lower(), alert=str(alert).lower())


if __name__ == "__main__":
    sys.exit(main())
