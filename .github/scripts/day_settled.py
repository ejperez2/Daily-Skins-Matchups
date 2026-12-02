#!/usr/bin/env python3
"""Decide whether a run has anything left to update. Exit 0 = skip the run. Exit 1 = run.

A timed run (SKINS_SCHEDULED=true, sent by the external scheduler) is skipped while the day's first
game is still more than LEAD before tip-off, except at the pregame updates (6 AM, 9 AM, 12 PM and
3 PM Central) that keep the odds fresh. From 2 AM to 10 AM (pregame updates aside) a timed run is
skipped without any request at all, since no game starts that early. So the scheduler can fire every 20 minutes all day and live
updates still start with the first game, whatever time it tips. A day with no games only gets the
pregame updates. If ESPN can't be read, a timed run goes ahead only at the old fixed times (every
20 minutes 6:00 PM - 12:40 AM, plus the pregame updates). A "Refresh now" run is never held back
for this, so the odds can be refreshed by hand at any time.

Any run is skipped once the skins day is settled, which needs all three of these to agree:
  1. ESPN lists at least one game for the skins date and every one of them is final.
  2. skins_history/<date>.csv holds a result for exactly those teams, with the same winners and scores.
  3. The published page was built during this skins day and shows exactly those games, all final,
     with the same scores.

Anything else exits 1 and the run goes ahead as usual: a game still to play, a missing or different
score, a game missing from the file, a page from an earlier day, a site that can't be reached, or a
format this script doesn't recognise. So a mistake here can only cost an unnecessary run.

The skins sites (SportsLine, Gambletron, plaintextsports) are never contacted from here: one request
goes to ESPN's scoreboard API and one to our own GitHub Pages site.
"""
import csv
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CENTRAL = ZoneInfo("America/Chicago")
LEAD = timedelta(minutes=30)        # live updates start this long before the first tip-off
PREGAME_HOURS = (6, 9, 12, 15)      # Central; the update at the top of these hours always runs
NOT_PLAYED = ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_SUSPENDED")
QUIET_HOURS = range(2, 10)          # Central; no game starts this early, so timed runs skip without asking ESPN
# ESPN abbreviation -> ours (same list as espn_links() in skins_today.qmd)
ESPN_FIX = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}


class NotSettled(Exception):
    pass


def skins_date(now):
    """A skins day runs 2 AM - 2 AM Central (same rule as skins_today.qmd)."""
    return (now.astimezone(CENTRAL) - timedelta(hours=2)).date()


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (skins-gate)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8")


def read_source(env_file, url):
    """Test hook: a local file named in the environment replaces the request."""
    path = os.environ.get(env_file)
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read()
    return fetch(url)


def espn_events(day):
    text = read_source("SKINS_ESPN_FILE", "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates="
                       + day.strftime("%Y%m%d"))
    return json.loads(text).get("events", [])


def status_of(ev):
    return ev["competitions"][0].get("status", ev.get("status", {})).get("type", {})


def is_pregame_slot(now):
    """The 6 AM / 9 AM / 12 PM / 3 PM update (the scheduler fires on the hour; allow for a slow start)."""
    ct = now.astimezone(CENTRAL)
    return ct.hour in PREGAME_HOURS and ct.minute < 15


def on_old_schedule(now):
    """The fixed schedule used before tip-off times were checked: every 20 min 6:00 PM - 12:40 AM, plus the pregame updates."""
    ct = now.astimezone(CENTRAL)
    return ct.hour >= 18 or ct.hour == 0 or is_pregame_slot(now)


def quiet_hours(now):
    """2:00 - 9:59 AM Central, outside the pregame updates: nothing to do, and no need to ask ESPN."""
    return now.astimezone(CENTRAL).hour in QUIET_HOURS and not is_pregame_slot(now)


def waiting_for_tipoff(events, now):
    """Why a timed run can be skipped before the games start, or None if it should go ahead."""
    if is_pregame_slot(now):
        return None
    played = [ev for ev in events if status_of(ev).get("name") not in NOT_PLAYED]
    if not played:
        return "no games today"
    if any(status_of(ev).get("state") in ("in", "post") for ev in played):
        return None  # under way (or done: the settled check decides)
    first = min(datetime.fromisoformat(ev["date"].replace("Z", "+00:00")) for ev in played)
    if now >= first - LEAD:
        return None
    return "first tip-off is %s; live updates start %s" % (
        first.astimezone(CENTRAL).strftime("%I:%M %p").lstrip("0"),
        (first - LEAD).astimezone(CENTRAL).strftime("%I:%M %p").lstrip("0"))


def espn_finals(day, events):
    """{team: (own score, opponent score)} for the day, or NotSettled unless every game is final."""
    if not events:
        raise NotSettled("ESPN lists no games for " + str(day))
    finals = {}
    for ev in events:
        comp = ev["competitions"][0]
        status = status_of(ev)
        if status.get("name") != "STATUS_FINAL" or not status.get("completed"):
            raise NotSettled(ev.get("shortName", "a game") + " is not final (" + str(status.get("name")) + ")")
        teams = [(ESPN_FIX.get(c["team"]["abbreviation"], c["team"]["abbreviation"]), int(c["score"])) for c in comp["competitors"]]
        if len(teams) != 2 or teams[0][1] == teams[1][1]:
            raise NotSettled("unexpected ESPN result for " + ev.get("shortName", "a game"))
        for (team, own), (_, opp) in (teams, teams[::-1]):
            if team in finals:
                raise NotSettled(team + " appears twice on ESPN's scoreboard")
            finals[team] = (own, opp)
    return finals


def check_history(day, finals, history_dir):
    path = os.path.join(history_dir, str(day) + ".csv")
    if not os.path.exists(path):
        raise NotSettled("no history file for " + str(day))
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    teams = [r.get("Abbr", "") for r in rows]
    if sorted(teams) != sorted(finals):
        raise NotSettled("history file teams differ from ESPN's games: file has %d, ESPN has %d" % (len(teams), len(finals)))
    for r in rows:
        own, opp = finals[r["Abbr"]]
        if r.get("Won_Game") not in ("TRUE", "FALSE"):
            raise NotSettled("history file has no result yet for " + r["Abbr"])
        if (r["Won_Game"] == "TRUE") != (own > opp):
            raise NotSettled("history file has a different winner than ESPN for " + r["Abbr"])
        if r.get("Final_Score") != "%d-%d" % (own, opp):
            raise NotSettled("history file score for %s is %s, ESPN has %d-%d" % (r["Abbr"], r.get("Final_Score"), own, opp))


def check_page(day, finals, now):
    repo = os.environ.get("GITHUB_REPOSITORY", "ejperez2/Daily-Skins-Matchups")
    owner, name = repo.split("/", 1)
    # The query string only keeps a CDN from handing back an older copy
    html = read_source("SKINS_PAGE_FILE", "https://%s.github.io/%s/?gate=%d" % (owner, name, int(now.timestamp())))
    built = re.search(r"""data-built=["'](\d+)["']""", html)
    if not built:
        raise NotSettled("published page has no build time")
    built_day = skins_date(datetime.fromtimestamp(int(built.group(1)), CENTRAL))
    if built_day != day:
        raise NotSettled("published page is from " + str(built_day))
    start = re.search(r"""id=["']sk-today-games["']""", html)
    end = re.search(r"""id=["']fold-(?:odds|yesterday)["']""", html)  # whichever section follows the games
    if not start or not end or end.start() < start.end():
        raise NotSettled("published page has no games section")
    games = html[start.end():end.start()]
    states = re.findall(r"""<article\b[^>]*\bdata-state=["']([a-z]+)["']""", games)
    if len(states) * 2 != len(finals) or any(s != "final" for s in states):
        raise NotSettled("published page shows %d games, %d of them final; ESPN has %d" % (len(states), states.count("final"), len(finals) // 2))
    sides = re.findall(r"""<div class=["']abbr["']>([A-Z]{2,4})</div>.*?<div class=["']score["']>(\d*)</div>""", games, re.S)
    shown = dict(sides)
    if len(sides) != len(finals) or sorted(shown) != sorted(finals):
        raise NotSettled("published page teams differ from ESPN's games")
    for team, (own, _) in finals.items():
        if shown[team] != str(own):
            raise NotSettled("published page score for %s is %s, ESPN has %d" % (team, shown[team] or "blank", own))


def main():
    now = datetime.fromisoformat(os.environ["SKINS_NOW"]) if os.environ.get("SKINS_NOW") else datetime.now(CENTRAL)
    day = skins_date(now)
    scheduled = os.environ.get("SKINS_SCHEDULED", "").lower() == "true"
    if scheduled and quiet_hours(now):
        print("No games start before 10 AM and this is not a pregame update. Skipping.")
        return 0
    try:
        events = espn_events(day)
    except Exception as err:
        if scheduled and not on_old_schedule(now):
            print("Could not read ESPN (%s: %s) and this is not one of the fixed update times. Skipping." % (type(err).__name__, err))
            return 0
        print("Could not tell whether %s is settled (%s: %s). Running." % (day, type(err).__name__, err))
        return 1
    if scheduled:
        try:
            why = waiting_for_tipoff(events, now)
        except Exception as err:  # unexpected format: fall back to the fixed times
            why = None if on_old_schedule(now) else "could not read tip-off times (%s: %s)" % (type(err).__name__, err)
        if why:
            print("Waiting for tip-off on %s: %s. Skipping." % (day, why))
            return 0
    try:
        finals = espn_finals(day, events)
        check_history(day, finals, os.environ.get("SKINS_HISTORY_DIR", "skins_history"))
        check_page(day, finals, now)
    except NotSettled as why:
        print("Not settled for %s: %s. Running." % (day, why))
        return 1
    except Exception as err:  # unreachable site, unexpected format, anything else: run as usual
        print("Could not tell whether %s is settled (%s: %s). Running." % (day, type(err).__name__, err))
        return 1
    print("Settled for %s: all %d games are final, saved and published. Nothing to update." % (day, len(finals) // 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
