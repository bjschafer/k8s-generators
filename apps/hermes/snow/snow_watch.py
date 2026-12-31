"""Says when it's going to snow enough to matter at home.

A Hermes cron job without a model: whatever this prints goes to Telegram, and
printing nothing sends nothing. Forecasts are the National Weather Service's.
"""

import http.client
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

STATE = Path("/opt/data/state/snow-watch.json")
LOCAL = ZoneInfo("America/Chicago")
HOUR = timedelta(hours=1)
# Anything else is a bug, and should show up as a failed job right away.
UNREACHABLE = (OSError, http.client.HTTPException, ValueError)

MIN_INCHES = 1
AHEAD = 72 * HOUR
# What counts as news about a storm he already knows of.
CHANGED_INCHES = 2
CHANGED_START = 6 * HOUR
# Snow after a break this long is another storm.
GAP = 12 * HOUR
# Less than this in one forecast period doesn't start or extend a storm.
TRACE_MM = 1
ALERTS = ("Winter Storm", "Winter Weather", "Ice Storm", "Blizzard", "Freezing Rain", "Lake Effect Snow")
# A day of failed checks, allowing for the jobs not starting on the second.
FAILING = 23 * 3600


def get(url):
    agent = "hermes-snow-watch (github.com/bjschafer/k8s-generators)"
    # weather.gov often answers 5xx for a few seconds, and the next run is
    # half a day away.
    for wait in (5, 20, None):
        try:
            with urlopen(Request(url, headers={"User-Agent": agent}), timeout=20) as response:
                return json.load(response)
        except UNREACHABLE:
            if wait is None:
                raise
            time.sleep(wait)


def period(text):
    """Start and end of an ISO 8601 interval like 2027-01-03T00:00:00+00:00/P1DT6H."""
    start, duration = text.split("/")
    days, hours = re.fullmatch(r"P(?:(\d+)D)?(?:T(\d+)H)?", duration).groups(default="0")
    start = datetime.fromisoformat(start)
    return start, start + timedelta(days=int(days), hours=int(hours))


def find_storms(grid, now):
    storms = []
    for value in grid["properties"]["snowfallAmount"]["values"]:
        start, end = period(value["validTime"])
        if end <= now or (value["value"] or 0) < TRACE_MM:
            continue
        inches = value["value"] / 25.4
        if storms and start - storms[-1]["end"] < GAP:
            storms[-1]["end"] = end
            storms[-1]["inches"] += inches
        else:
            storms.append({"start": start, "end": end, "inches": inches})
    return storms


def part_of_day(when):
    # Snow amounts come in six-hour periods, so a clock time would claim more
    # than the forecast does.
    when = when.astimezone(LOCAL)
    if when.hour < 6:
        return f"early {when:%A}"
    return f"{when:%A} " + ("morning" if when.hour < 12 else "afternoon" if when.hour < 18 else "evening")


def amount(inches):
    rounded = round(inches * 2) / 2
    return f"about {rounded:g} inch" + ("" if rounded == 1 else "es")


def describe(storm, now):
    last = part_of_day(storm["end"] - timedelta(seconds=1))
    if storm["start"] <= now:
        return f"Snow now through {last}: {amount(storm['inches'])} still to come."
    first = part_of_day(storm["start"])
    return f"Snow {first if first == last else f'{first} through {last}'}: {amount(storm['inches'])}."


def storm_news(storms, told, now):
    """Messages, and what he's been told about each storm that isn't over."""
    news, keep, left = [], [], list(storms)
    for old in told:
        storm = next((s for s in left if s["start"] < old["end"] + GAP and old["start"] < s["end"] + GAP), None)
        if storm:
            left.remove(storm)
        elif old["end"] <= now:
            continue
        inches = storm["inches"] if storm else 0
        more = inches - old["inches"]
        if old["start"] <= now:
            # The total only covers what hasn't fallen yet, so it shrinks and
            # the start moves by themselves.
            changed = more >= CHANGED_INCHES
        else:
            changed = (
                abs(more) >= CHANGED_INCHES
                or old["inches"] < MIN_INCHES <= inches
                or (inches >= MIN_INCHES and abs(storm["start"] - old["start"]) >= CHANGED_START)
            )
        if not changed:
            keep.append({**old, "end": storm["end"] if storm else old["end"]})
        elif inches < MIN_INCHES:
            news.append(
                f"The snow forecast for {part_of_day(old['start'])} is now under"
                f" {MIN_INCHES} inch. It was {amount(old['inches'])}."
            )
            keep.append({**old, "inches": inches})
        else:
            was = f" It was {amount(old['inches'])} from {part_of_day(old['start'])}."
            if old["inches"] < MIN_INCHES:
                was = ""
            news.append(f"Forecast change. {describe(storm, now)}{was}")
            keep.append(storm)
    for storm in left:
        if storm["inches"] >= MIN_INCHES and storm["start"] <= now + AHEAD:
            news.append(describe(storm, now))
            keep.append(storm)
    return news, keep


def clock(when):
    return f"{when.astimezone(LOCAL):%A %-I:%M %p}".replace(":00", "")


def alert_news(alerts, told, now):
    """Messages, and the ids of the alerts in effect."""
    news, active = [], []
    for alert in (feature["properties"] for feature in alerts["features"]):
        if not alert["event"].startswith(ALERTS):
            continue
        # /O.NEW.KMKX.WS.W.0002.<start>-<end>/: the office, type and number stay
        # the same when an alert is updated; the API's own id doesn't.
        _, action, *event = alert["parameters"]["VTEC"][0].split(".")[:6]
        # Replaced or cancelled ones stay listed for a while.
        if action in ("UPG", "CAN", "EXP"):
            continue
        key = ".".join(event)
        if key in active:
            continue
        active.append(key)
        if key in told:
            continue
        start = datetime.fromisoformat(alert["onset"])
        end = clock(datetime.fromisoformat(alert["ends"] or alert["expires"]))
        when = f"until {end}" if start <= now else f"from {clock(start)} to {end}"
        what = re.search(r"\* WHAT\.\.\.(.+?)(?:\n\n|\Z)", alert["description"] or "", re.DOTALL)
        news.append(f"{alert['event']} {when}." + (f" {' '.join(what[1].split())}" if what else ""))
    return news, active


def check(latitude, longitude, state, now):
    """Messages to send. Updates `state` only if every source answered."""
    point = f"{latitude:.2f},{longitude:.2f}"
    grid = get(get(f"https://api.weather.gov/points/{point}")["properties"]["forecastGridData"])
    alerts = get(f"https://api.weather.gov/alerts/active?point={point}")

    told = [
        {**storm, "start": datetime.fromisoformat(storm["start"]), "end": datetime.fromisoformat(storm["end"])}
        for storm in state.get("storms", [])
    ]
    snow, storms = storm_news(find_storms(grid, now), told, now)
    warnings, active = alert_news(alerts, state.get("alerts", []), now)
    state["storms"] = [
        {**storm, "start": storm["start"].isoformat(), "end": storm["end"].isoformat()} for storm in storms
    ]
    state["alerts"] = active
    return snow + warnings


def run(homelab, state, now):
    try:
        home = get(f"{homelab}/hass/api/states/zone.home")["attributes"]
        news = check(home["latitude"], home["longitude"], state, now)
    except UNREACHABLE as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        since = state.setdefault("failing_since", now.timestamp())
        if now.timestamp() - since < FAILING or state.get("told_failing"):
            return []
        state["told_failing"] = True
        return [f"The snow check has failed for a day, so I can't tell you if snow is coming. {type(error).__name__}: {error}"]
    state.pop("failing_since", None)
    state.pop("told_failing", None)
    return news


def main():
    homelab = os.environ["HOMELAB"]
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    news = run(homelab, state, datetime.now(timezone.utc))
    STATE.parent.mkdir(exist_ok=True)
    partial = STATE.with_suffix(".tmp")
    partial.write_text(json.dumps(state))
    partial.replace(STATE)
    if news:
        print("\n\n".join(news))


if __name__ == "__main__":
    main()
