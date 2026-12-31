"""Deletes Telegram topics nobody has used for a few days.

Hermes starts a topic per conversation and never removes one. It keeps its own
copy of the conversation, so this only drops Telegram's.
"""

import json
import os
import signal
import sqlite3
import sys
import time
from contextlib import closing
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HOME = "/opt/data"
IDLE_SECONDS = 3 * 86400
CHECK_SECONDS = 3600


def scheduled_topics(home):
    """Topics a scheduled job posts to."""
    try:
        with open(f"{home}/cron/jobs.json") as file:
            jobs = json.load(file)["jobs"]
    except FileNotFoundError:
        return set()
    topics = set()
    for job in jobs:
        topics.add(str((job.get("origin") or {}).get("thread_id")))
        # `deliver` can name one: telegram:<chat>:<topic>.
        topics.update(str(job.get("deliver")).replace(",", ":").split(":"))
    return topics


def idle_topics(db, chat, keep, now):
    # A topic can have had several sessions (/new), so the latest one counts.
    rows = db.execute(
        """
        SELECT b.thread_id,
               MAX(b.updated_at,
                   COALESCE(MAX(s.started_at), 0),
                   COALESCE(MAX(s.last_activity_at), 0)) AS used
        FROM telegram_dm_topic_bindings b
        LEFT JOIN sessions s
          ON s.source = 'telegram' AND s.chat_id = b.chat_id AND s.thread_id = b.thread_id
        WHERE b.chat_id = ?
        GROUP BY b.profile_name, b.thread_id
        """,
        (chat,),
    )
    return [topic for topic, used in rows if topic not in keep and used < now - IDLE_SECONDS]


def delete_topic(token, chat, topic):
    request = Request(
        f"https://api.telegram.org/bot{token}/deleteForumTopic",
        data=json.dumps({"chat_id": int(chat), "message_thread_id": int(topic)}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=20):
            pass
    except HTTPError as error:
        reason = json.load(error).get("description", "")
        # Already deleted by hand.
        if error.code == 400 and ("not found" in reason or "TOPIC_ID_INVALID" in reason):
            return
        raise RuntimeError(f"Telegram answered {error.code}: {reason}") from None


def clean(home, token, chat, alerts, now):
    keep = scheduled_topics(home) | {alerts}
    # mode=rw: never create the database if Hermes hasn't yet.
    with closing(sqlite3.connect(f"file:{home}/state.db?mode=rw", uri=True, timeout=30)) as db:
        for topic in idle_topics(db, chat, keep, now):
            delete_topic(token, chat, topic)
            # Otherwise Hermes can route a message from the main chat to it.
            with db:
                db.execute(
                    "DELETE FROM telegram_dm_topic_bindings WHERE chat_id = ? AND thread_id = ?",
                    (chat, topic),
                )
            print(f"Deleted idle topic {topic}")


def main():
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat = os.environ["TELEGRAM_USER"]
    alerts = os.environ["TELEGRAM_THREAD"]
    while True:
        try:
            clean(HOME, token, chat, alerts, time.time())
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            print(f"Cleanup failed, retrying in an hour: {error}")
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    # As PID 1 the default SIGTERM disposition doesn't stop this process.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    main()
