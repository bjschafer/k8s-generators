"""Offline: python -B -m unittest discover -s apps/hermes/snow."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import snow_watch

HOUR = timedelta(hours=1)
# Monday 5 PM in Chicago.
NOW = datetime(2027, 1, 4, 23, tzinfo=timezone.utc)
# Tuesday 6 PM.
START = datetime(2027, 1, 6, 0, tzinfo=timezone.utc)


def alert(vtec, event="Winter Storm Warning"):
    return {"properties": {
        "event": event,
        "onset": "2027-01-05T18:00:00-06:00",
        "ends": "2027-01-06T12:00:00-06:00",
        "expires": "2027-01-05T03:00:00-06:00",
        "description": "* WHAT...Heavy snow\nexpected.\n\n* WHERE...Dane.",
        "parameters": {"VTEC": [vtec]},
    }}


class SnowWatch(unittest.TestCase):
    def setUp(self):
        self.state = {}

    def run_check(self, *inches, start=START, now=NOW, alerts=()):
        """One run, with `inches` falling in consecutive six-hour periods."""
        values = [
            {"validTime": f"{(start + 6 * i * HOUR).isoformat()}/PT6H", "value": amount * 25.4}
            for i, amount in enumerate(inches)
        ]

        def get(url):
            if "zone.home" in url:
                return {"attributes": {"latitude": 1.23456, "longitude": -2.34567}}
            if "/points/" in url:
                self.assertTrue(url.endswith("/points/1.23,-2.35"))
                return {"properties": {"forecastGridData": "grid"}}
            if "/alerts/" in url:
                return {"features": list(alerts)}
            return {"properties": {"snowfallAmount": {"values": values}}}

        with patch.object(snow_watch, "get", get):
            return snow_watch.run("", self.state, now)

    def test_one_message_per_storm(self):
        self.assertEqual(self.run_check(1, 2.4), ["Snow Tuesday evening through early Wednesday: about 3.5 inches."])
        self.assertEqual(self.run_check(1.5, 3), [])

    def test_less_than_an_inch_is_silent(self):
        self.assertEqual(self.run_check(0.5, 0.4), [])
        self.assertEqual(len(self.run_check(0.5, 0.5)), 1)

    def test_waits_until_three_days_ahead(self):
        self.assertEqual(self.run_check(5, start=NOW + 73 * HOUR), [])
        self.assertEqual(len(self.run_check(5, start=NOW + 72 * HOUR)), 1)

    def test_a_long_break_makes_two_storms(self):
        self.assertEqual(len(self.run_check(2, 0, 2)), 1)
        self.state.clear()
        self.assertEqual(len(self.run_check(2, 0, 0, 2)), 2)

    def test_changes_worth_a_message(self):
        self.run_check(3)
        self.assertEqual(
            self.run_check(5),
            ["Forecast change. Snow Tuesday evening: about 5 inches. It was about 3 inches from Tuesday evening."],
        )
        self.assertEqual(
            self.run_check(5, start=START - 6 * HOUR),
            ["Forecast change. Snow Tuesday afternoon: about 5 inches. It was about 5 inches from Tuesday evening."],
        )
        self.assertEqual(self.run_check(5, start=START - 6 * HOUR), [])

    def test_cancelled_then_back(self):
        self.run_check(4)
        dropped = ["The snow forecast for Tuesday evening is now under 1 inch. It was about 4 inches."]
        self.assertEqual(self.run_check(), dropped)
        self.assertEqual(self.run_check(), [])
        self.assertEqual(self.run_check(1.5), ["Forecast change. Snow Tuesday evening: about 1.5 inches."])

    def test_a_storm_in_progress_shrinks_quietly(self):
        self.run_check(3, 3, 3)
        during = START + 7 * HOUR
        self.assertEqual(self.run_check(3, 3, 3, now=during), [])
        self.assertEqual(self.run_check(now=during), [])
        self.assertEqual(
            self.run_check(3, 3, 8, now=during),
            ["Forecast change. Snow now through Wednesday morning: about 11 inches still to come."
             " It was about 9 inches from Tuesday evening."],
        )

    def test_the_next_storm_is_news(self):
        self.run_check(3)
        self.assertEqual(len(self.run_check(3, start=START + 48 * HOUR, now=START + 24 * HOUR)), 1)

    def test_alerts(self):
        watch = "/O.NEW.KMKX.WS.A.0001.270106T0000Z-270106T1800Z/"
        self.assertEqual(
            self.run_check(alerts=[alert(watch, "Winter Storm Watch")]),
            ["Winter Storm Watch from Tuesday 6 PM to Wednesday 12 PM. Heavy snow expected."],
        )
        # Extended: same alert.
        self.assertEqual(self.run_check(alerts=[alert(watch.replace("NEW", "EXT"), "Winter Storm Watch")]), [])
        upgraded = [
            alert(watch.replace("NEW", "UPG"), "Winter Storm Watch"),
            alert("/O.NEW.KMKX.WS.W.0001.270106T0000Z-270106T1800Z/"),
        ]
        news = self.run_check(alerts=upgraded)
        self.assertEqual(len(news), 1)
        self.assertTrue(news[0].startswith("Winter Storm Warning from"))
        self.assertEqual(self.run_check(alerts=[alert("/O.NEW.KMKX.FG.Y.0001.x/", "Dense Fog Advisory")]), [])

    def test_a_day_of_failures_is_reported_once_and_forgets_nothing(self):
        self.run_check(3)

        def fail(now):
            with patch.object(snow_watch, "get", side_effect=OSError("down")):
                return snow_watch.run("", self.state, now)

        self.assertEqual(fail(NOW), [])
        self.assertEqual(fail(NOW + 14 * HOUR), [])
        self.assertIn("failed for a day", fail(NOW + 24 * HOUR)[0])
        self.assertEqual(fail(NOW + 38 * HOUR), [])
        self.assertEqual(self.run_check(3), [])
        self.assertEqual(fail(NOW + 48 * HOUR), [])


if __name__ == "__main__":
    unittest.main()
