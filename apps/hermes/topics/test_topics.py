"""Offline: python -B -m unittest discover -s apps/hermes/topics."""

import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import topics

DAY = 86400
NOW = 100 * DAY


class Topics(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.db = sqlite3.connect(f"{self.home}/state.db")
        self.addCleanup(self.db.close)
        self.db.executescript(
            """
            CREATE TABLE telegram_dm_topic_bindings (
                profile_name TEXT, chat_id TEXT, thread_id TEXT, updated_at REAL);
            CREATE TABLE sessions (
                source TEXT, chat_id TEXT, thread_id TEXT, started_at REAL, last_activity_at REAL);
            """
        )

    def topic(self, topic, *used, bound=0):
        self.db.execute(
            "INSERT INTO telegram_dm_topic_bindings VALUES ('default', '7', ?, ?)", (topic, bound))
        self.db.executemany(
            "INSERT INTO sessions VALUES ('telegram', '7', ?, 0, ?)", [(topic, at) for at in used])
        self.db.commit()

    def bound(self):
        return {row[0] for row in self.db.execute("SELECT thread_id FROM telegram_dm_topic_bindings")}

    def clean(self):
        topics.clean(self.home, "token", "7", "9", NOW)

    def test_only_idle_topics_go(self):
        self.topic("9")  # Alerts
        self.topic("1", NOW - 4 * DAY)
        self.topic("2", NOW - 2 * DAY)
        self.topic("3", NOW - 9 * DAY, NOW - DAY)  # reset with /new
        self.topic("4", None, bound=NOW - DAY)  # opened, no reply yet
        self.topic("5", NOW - 9 * DAY)
        self.topic("6", NOW - 9 * DAY)
        cron = Path(self.home, "cron")
        cron.mkdir()
        cron.joinpath("jobs.json").write_text(json.dumps({"jobs": [
            {"origin": {"thread_id": "5"}, "deliver": "origin"},
            {"origin": None, "deliver": "telegram:7:6"},
        ]}))
        with patch.object(topics, "delete_topic") as delete:
            self.clean()
        delete.assert_called_once_with("token", "7", "1")
        self.assertEqual(self.bound(), {"9", "2", "3", "4", "5", "6"})

    def test_binding_survives_a_refusal_but_not_a_missing_topic(self):
        self.topic("1", 0)

        def refuse(code, description):
            body = io.BytesIO(json.dumps({"description": description}).encode())
            return patch.object(topics, "urlopen", side_effect=HTTPError("", code, "", {}, body))

        with refuse(429, "Too Many Requests"), self.assertRaises(RuntimeError):
            self.clean()
        self.assertEqual(self.bound(), {"1"})
        with refuse(400, "Bad Request: message thread not found"):
            self.clean()
        self.assertEqual(self.bound(), set())


if __name__ == "__main__":
    unittest.main()
