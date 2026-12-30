"""Approval gate for privileged actions, through a Telegram bot of its own.

Hermes can only propose. The preview and its buttons are in a chat of a bot
whose token it doesn't have, so nothing it reads or says can press Approve.

Deliberately no ACTIONS here, and privileged is imported as a module: whatever
collects ACTIONS from the bridge modules must never find the gated ones.
"""

import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

import privileged
from common import ApiError, env, need, request

DB_PATH = "/data/approvals.db"
TTL = 600
POLL = 50
MAX_PENDING = 5
MAX_PER_HOUR = 30
# Telegram's limit. The preview is ASCII, so len() counts the way Telegram does.
MAX_MESSAGE = 4096
TOKEN = re.compile(r"([0-9]+):[A-Za-z0-9_-]+")

log = logging.getLogger(__name__)
# Held while a preview is sent and recorded, so a press can't arrive in between.
_lock = threading.Lock()


def _config():
    token, hermes = env("APPROVAL_BOT_TOKEN"), env("TELEGRAM_BOT_TOKEN")
    user = env("TELEGRAM_USER")
    bot, other = TOKEN.fullmatch(token), TOKEN.fullmatch(hermes)
    if not bot or not other or not user.isdecimal():
        raise ApiError(
            503, "approvals need APPROVAL_BOT_TOKEN, TELEGRAM_BOT_TOKEN and TELEGRAM_USER"
        )
    # The number before the colon names the bot and survives a token reset.
    if bot[1] == other[1]:
        raise ApiError(503, "APPROVAL_BOT_TOKEN is Hermes' bot; approvals need their own")
    return token, int(user)


def _call(token, method, data, timeout=12):
    # The token is in the URL, so nothing else about a failure is passed on.
    try:
        return request(
            f"https://api.telegram.org/bot{token}/{method}",
            method="POST",
            data=data,
            timeout=timeout,
        )["result"]
    except ApiError as error:
        raise ApiError(502, f"Telegram {method} failed (HTTP {error.status})") from None
    except Exception as error:
        raise ApiError(502, f"Telegram {method} failed ({type(error).__name__})") from None


def _try(token, method, data):
    """For chat upkeep, whose failure must not stop or repeat an action."""
    try:
        _call(token, method, data)
    except ApiError as error:
        log.warning("%s", error.message)


def _say(token, user, text, reply_to):
    _try(
        token,
        "sendMessage",
        {
            "chat_id": user,
            "text": text,
            "reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True},
            "link_preview_options": {"is_disabled": True},
        },
    )


@contextmanager
def _db():
    db = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, nonce TEXT NOT NULL UNIQUE,"
            " action TEXT NOT NULL, args TEXT NOT NULL, message_id INTEGER NOT NULL,"
            " expires REAL NOT NULL, state TEXT NOT NULL)"
        )
        yield db
    finally:
        db.close()


def _pending(proposal, seconds):
    return {
        "status": "pending",
        "id": proposal,
        "expires_in": int(seconds),
        "note": "Nothing has run. The user has to approve it in the approval bot's chat.",
    }


def propose(action: str, args: dict) -> dict:
    """Show the user exactly what would run. Nothing runs until they approve."""
    need(action in privileged.ACTIONS, "unknown action")
    need(isinstance(args, dict), "args must be a JSON object")
    # This one string is what's shown, stored and run. ASCII escapes leave no
    # invisible, bidirectional or look-alike characters in it.
    try:
        exact = json.dumps(args, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ApiError(400, "args must be plain JSON") from None
    proposal = secrets.token_hex(4)
    text = (
        f"Approval request {proposal}\nAction: {action}\n"
        f"Valid for {TTL // 60} minutes. Runs once, with exactly:\n\n{exact}"
    )
    need(len(text) <= MAX_MESSAGE, "too long to show in full for approval")
    token, user = _config()

    with _lock, _db() as db:
        now = time.time()
        db.execute(
            "DELETE FROM proposals WHERE expires < ? AND state != 'executing'", (now - 3600,)
        )
        # A retry gets the request that's already waiting, not a second button.
        same = db.execute(
            "SELECT id, expires FROM proposals"
            " WHERE action = ? AND args = ? AND state = 'pending' AND expires > ?",
            (action, exact, now),
        ).fetchone()
        if same:
            return _pending(same[0], same[1] - now)
        waiting, recent = db.execute(
            "SELECT count(*) FILTER (WHERE state = 'pending' AND expires > ?),"
            " count(*) FILTER (WHERE expires > ?) FROM proposals",
            (now, now + TTL - 3600),
        ).fetchone()
        if waiting >= MAX_PENDING or recent >= MAX_PER_HOUR:
            raise ApiError(429, "too many approval requests; wait before proposing more")

        nonce = secrets.token_urlsafe(18)
        sent = _call(
            token,
            "sendMessage",
            {
                "chat_id": user,
                "text": text,
                "link_preview_options": {"is_disabled": True},
                "reply_markup": {
                    "inline_keyboard": [
                        [
                            {"text": "Approve", "callback_data": f"approve:{nonce}"},
                            {"text": "Deny", "callback_data": f"deny:{nonce}"},
                        ]
                    ]
                },
            },
        )
        # Never recorded, so its buttons do nothing.
        if sent.get("text") != text:
            raise ApiError(502, "Telegram altered the preview, so it can't be approved")
        db.execute(
            "INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, 'pending')",
            (proposal, nonce, action, exact, sent["message_id"], now + TTL),
        )
    return _pending(proposal, TTL)


def _execute(action, args):
    fn = privileged.ACTIONS.get(action)
    if fn is None:
        return "failed", "That action no longer exists. Nothing ran."
    try:
        result = json.dumps(fn(json.loads(args)), indent=2)
    except ApiError as error:
        return "failed", f"Failed (HTTP {error.status}): {error.message}\nCheck before retrying."
    except Exception as error:
        return "failed", (
            f"Failed ({type(error).__name__}). It may have partly run; check before retrying."
        )
    return "done", f"Done.\n{result}"


def _press(token, user, query):
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    verb, _, nonce = query.get("data", "").partition(":")
    who = (query["from"]["id"], chat.get("id"), chat.get("type"))
    if who != (user, user, "private") or verb not in ("approve", "deny"):
        _try(token, "answerCallbackQuery", {"callback_query_id": query["id"], "text": "Not allowed."})
        return
    message_id = message.get("message_id")
    # The only way out of pending, so a second or replayed press matches nothing.
    with _lock, _db() as db:
        rows = db.execute(
            "UPDATE proposals SET state = ? WHERE nonce = ? AND message_id = ?"
            " AND state = 'pending' AND expires > ? RETURNING id, action, args",
            ("executing" if verb == "approve" else "denied", nonce, message_id, time.time()),
        ).fetchall()

    answer = ("Running" if verb == "approve" else "Denied") if rows else "Expired or already used"
    _try(token, "answerCallbackQuery", {"callback_query_id": query["id"], "text": answer})
    # Without reply_markup this removes the buttons.
    _try(token, "editMessageReplyMarkup", {"chat_id": user, "message_id": message_id})
    if not rows:
        return

    proposal, action, args = rows[0]
    if verb == "deny":
        state, report = "denied", "Denied. Nothing ran."
    else:
        state, report = _execute(action, args)
        with _db() as db:
            db.execute("UPDATE proposals SET state = ? WHERE id = ?", (state, proposal))
    # Never args or results: they can hold private text.
    print(f"approval {proposal} {action}: {state}", flush=True)
    if len(report) > 2000:
        report = report[:2000] + "\n(result cut)"
    _say(token, user, f"{proposal}: {report}", message_id)


def run():
    """Wait for button presses. Run it once, as a daemon thread, in one replica."""
    try:
        token, user = _config()
    except ApiError as error:
        log.warning("approvals are off: %s", error.message)
        return
    # Still executing means a restart cut it off. It is not run again.
    with _db() as db:
        cut = db.execute(
            "UPDATE proposals SET state = 'unknown' WHERE state = 'executing'"
            " RETURNING id, message_id"
        ).fetchall()
    for proposal, message_id in cut:
        _say(token, user, f"{proposal}: cut off by a restart. It may or may not have run.", message_id)

    offset = 0
    while True:
        try:
            updates = _call(
                token,
                "getUpdates",
                {"offset": offset, "timeout": POLL, "allowed_updates": ["callback_query"]},
                timeout=POLL + 10,
            )
            for update in updates:
                offset = update["update_id"] + 1
                if query := update.get("callback_query"):
                    _press(token, user, query)
        except ApiError as error:
            log.warning("%s", error.message)
            time.sleep(5)
        except Exception as error:
            log.error("approval poll failed: %s", type(error).__name__)
            time.sleep(5)
