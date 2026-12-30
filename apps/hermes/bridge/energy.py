"""Household electricity usage and cost, from the energy app's JSON feed.

The feed is one fixed file holding the whole history (apps/energy/export.sql
defines the row shapes); arguments only choose which part of it comes back.
"""

import re
from datetime import date

from common import need, request

FEED_URL = "http://energy-feed.energy.svc.cluster.local:8080/energy.json"

# Longest range per granularity, in days, so a reply stays small enough to read.
MAX_DAYS = {"hourly": 7, "daily": 92, "monthly": 1100, "billing": 1100}

DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


def _date(args, key):
    value = args.get(key)
    need(isinstance(value, str) and DATE.match(value), f"{key} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        need(False, f"{key} is not a real date")


def _total(values, digits):
    """Sum, or None if any part is unknown: a partial cost reads as a low one."""
    values = list(values)
    if not values or any(v is None for v in values):
        return None
    return round(sum(values), digits)


def _summarise(rows):
    return {
        "kwh": _total((r["kwh"] for r in rows), 3),
        "billed_cost_usd": _total((r["billed_cost_usd"] for r in rows), 2),
        "rd1_energy_usd": _total((r["rd1_energy_usd"] for r in rows), 2),
    }


def _hourly(feed, start, end):
    return [
        {"date": d, "hour": h, "kwh": kwh, "billed_cost_usd": billed, "rd1_energy_usd": rd1}
        for d, h, kwh, billed, rd1 in feed["hourly"]
        if start <= d <= end
    ]


def _daily(feed, start, end):
    hours = {}
    for row in _hourly(feed, start, end):
        hours.setdefault(row["date"], []).append(row)
    return [
        {
            "date": d,
            "kwh": kwh,
            "billed_cost_usd": _total((r["billed_cost_usd"] for r in hours.get(d, ())), 4),
            "rd1_energy_usd": _total((r["rd1_energy_usd"] for r in hours.get(d, ())), 4),
        }
        for d, kwh in feed["daily"]
        if start <= d <= end
    ]


def _monthly(feed, start, end):
    months = {}
    for row in _daily(feed, start, end):
        months.setdefault(row["date"][:7], []).append(row)
    return [
        {"month": month, "days_with_data": len(rows), **_summarise(rows)}
        for month, rows in months.items()
    ]


def _billing(feed, start, end):
    # A period covers the days after period_start up to and including period_end.
    return [
        {
            "period_start": first,
            "period_end": last,
            "kwh": kwh,
            "amount_usd": amount,
            "modelled_total_usd": modelled,
        }
        for first, last, kwh, amount, modelled in feed["billing"]
        if first < end and last >= start
    ]


def energy_usage(args):
    need(set(args) <= {"granularity", "start", "end"}, "only granularity, start and end are accepted")
    granularity = args.get("granularity")
    need(
        isinstance(granularity, str) and granularity in MAX_DAYS,
        "granularity must be hourly, daily, monthly or billing",
    )
    first, last = _date(args, "start"), _date(args, "end")
    need(first <= last, "start must not be after end")
    limit = MAX_DAYS[granularity]
    need((last - first).days < limit, f"{granularity} covers at most {limit} days")
    start, end = first.isoformat(), last.isoformat()

    feed = request(FEED_URL)
    result = {
        "granularity": granularity,
        "start": start,
        "end": end,
        "data_through": feed["daily"][-1][0] if feed["daily"] else None,
        "exported_at": feed["generated_at"],
    }
    if granularity == "billing":
        result["rows"] = _billing(feed, start, end)
        return result

    build = {"hourly": _hourly, "daily": _daily, "monthly": _monthly}[granularity]
    rows = build(feed, start, end)
    result["totals"] = _summarise(rows)
    result["rows"] = rows
    return result


ACTIONS = {"energy_usage": energy_usage}
