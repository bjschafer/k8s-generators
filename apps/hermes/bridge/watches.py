"""One-shot watches: message once when something happens.

The gateway polls, not the model. A watch lives in SQLite until its condition is
met, its deadline passes or it's cancelled, and it only ever messages the chat
and topic in the environment. Sources are read through the gateway's own
allowlisted routes. A garage timer is the one kind that also acts: it closes a
door at its deadline.
"""

import json
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import quote

import everyday
from common import ApiError, env, need, request

DB = "/data/watches.sqlite"
GATEWAY = "http://127.0.0.1:8080"
KLIPPER = ("trident", "pandora")
BAMBU = ("h2d", "p3c")
MAX_ACTIVE = 30
MAX_MINUTES = 7 * 24 * 60
# Seconds between checks, by kind.
INTERVAL = {"print": 30, "pr": 60, "entity": 30, "alert": 60, "garage": 30}
# A PR verdict has to hold this long: jobs that `need` others register late.
SETTLE = 120
WARN_AFTER = 30 * 60
GIVE_UP_SENDING = 24 * 60 * 60
KEEP = 7 * 24 * 60 * 60
# Past this many seconds after its time, a garage door is left alone: nobody
# expects it to move any more.
GARAGE_LATE = 10 * 60
# Seconds to close. Home Assistant says "closing" for up to 60 either way.
GARAGE_TRAVEL = 120

_lock = threading.Lock()


@contextmanager
def _db():
    connection = sqlite3.connect(DB, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(
            "CREATE TABLE IF NOT EXISTS watches (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " kind TEXT, key TEXT, spec TEXT, state TEXT, status TEXT, deadline REAL,"
            " quiet INTEGER, next_check REAL, updated REAL)"
        )
        with connection:
            yield connection
    finally:
        connection.close()


def _get(path, **kwargs):
    return request(GATEWAY + path, **kwargs)


def _clean(error):
    return str(getattr(error, "message", None) or f"{type(error).__name__}: {error}")[:300]


def _timestamp(text):
    return datetime.fromisoformat(text).timestamp()


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


# Argument checks


def _fields(args, required, optional=()):
    need(isinstance(args, dict), "Body must be a JSON object")
    unknown = sorted(set(args) - set(required) - set(optional))
    need(not unknown, f"Unknown field: {', '.join(unknown)}")
    missing = sorted(set(required) - set(args))
    need(not missing, f"Missing field: {', '.join(missing)}")


def _string(value, pattern, name):
    need(isinstance(value, str) and re.fullmatch(pattern, value), f"Invalid {name}")
    return value


def _integer(value, low, high, name):
    need(type(value) is int and low <= value <= high, f"{name} must be an integer from {low} to {high}")
    return value


def _flag(args, name):
    value = args.get(name, False)
    need(type(value) is bool, f"{name} must be true or false")
    return value


def _deadline(args, default_minutes, now):
    need(not ("deadline" in args and "within_minutes" in args), "Give deadline or within_minutes, not both")
    if "deadline" not in args:
        minutes = args.get("within_minutes", default_minutes)
        return now + 60 * _integer(minutes, 1, MAX_MINUTES, "within_minutes")
    try:
        when = datetime.fromisoformat(args["deadline"])
    except (TypeError, ValueError):
        when = None
    need(when is not None and when.tzinfo, "deadline must be ISO 8601 with a UTC offset")
    need(now < when.timestamp() <= now + MAX_MINUTES * 60, "deadline must be within the next 7 days")
    return when.timestamp()


OPTIONS = ("deadline", "within_minutes", "quiet_expiry")


def _add(kind, identity, spec, args, default_minutes):
    deadline = _deadline(args, default_minutes, time.time())
    return _store(kind, identity, spec, deadline, _flag(args, "quiet_expiry"))


def _store(kind, identity, spec, deadline, quiet):
    # Refuse a watch that could never be delivered.
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_USER", "TELEGRAM_THREAD"):
        env(name)
    now = time.time()
    key = json.dumps([kind, identity], sort_keys=True)
    with _lock, _db() as db:
        row = db.execute("SELECT * FROM watches WHERE key = ? AND status = 'active'", (key,)).fetchone()
        if row:
            watch_id = row["id"]
            db.execute(
                "UPDATE watches SET spec = ?, deadline = ?, quiet = ?, updated = ? WHERE id = ?",
                (json.dumps(spec), deadline, quiet, now, watch_id),
            )
        else:
            (active,) = db.execute(
                "SELECT count(*) FROM watches WHERE status IN ('active', 'notify', 'sending')"
            ).fetchone()
            need(active < MAX_ACTIVE, f"Already {MAX_ACTIVE} pending watches; cancel one first")
            watch_id = db.execute(
                "INSERT INTO watches (kind, key, spec, state, status, deadline, quiet, next_check, updated)"
                " VALUES (?, ?, ?, '{}', 'active', ?, ?, ?, ?)",
                (kind, key, json.dumps(spec), deadline, quiet, now, now),
            ).lastrowid
    return {"id": watch_id, "waiting_for": _what(kind, spec), "deadline": _iso(deadline), "existing": bool(row)}


def _what(kind, spec):
    if kind == "print":
        return f"{spec['file']} to finish on {spec['printer']}"
    if kind == "pr":
        return f"checks to go green on {spec['repo']}#{spec['pr']}"
    if kind == "entity":
        away = " with nobody home" if spec["nobody_home"] else ""
        return f"{spec['entity_id']} to stay {spec['state']!r} for {spec['for_minutes']} min{away}"
    if kind == "garage":
        return f"the time to close {everyday.GARAGE_DOORS[spec['door']][1]}"
    labels = ", ".join(f"{k}={v}" for k, v in sorted(spec["labels"].items()))
    name = f"{spec['alertname']} ({labels})" if labels else spec["alertname"]
    return f"alert {name} to {'fire again' if spec['on'] == 'fire' else 'resolve'}"


# Print finish


def _bambu_archive(printer_id, archive_id):
    for archive in _get(f"/bambuddy/api/v1/archives/?printer_id={int(printer_id)}&limit=50"):
        if archive["id"] == archive_id:
            return archive
    raise ApiError(502, "Bambuddy no longer lists that print")


def watch_print(args):
    _fields(args, ("printer",), ("photo", *OPTIONS))
    printer = args["printer"]
    need(printer in KLIPPER + BAMBU, f"printer must be one of {', '.join(KLIPPER + BAMBU)}")
    photo = _flag(args, "photo")
    need(not photo or printer == "trident", "Only trident has a camera")
    spec = {"printer": printer, "photo": photo}
    if printer in KLIPPER:
        jobs = _get(f"/{printer}/server/history/list?limit=1")["result"]["jobs"]
        need(jobs and jobs[0]["status"] == "in_progress", f"Nothing is printing on {printer}")
        spec.update(job=jobs[0]["job_id"], file=jobs[0]["filename"])
    else:
        found = [p["id"] for p in _get("/bambuddy/api/v1/printers/") if p["name"].lower() == printer]
        need(found, f"Bambuddy has no printer called {printer}")
        status = _get(f"/bambuddy/api/v1/printers/{int(found[0])}/status")
        job = status.get("current_archive_id")
        need(
            status.get("state") in ("RUNNING", "PAUSE", "PREPARE", "SLICING")
            and job
            and _bambu_archive(found[0], job)["status"] == "printing",
            f"Nothing Bambuddy is tracking is printing on {printer}",
        )
        spec.update(printer_id=found[0], job=job, file=status.get("subtask_name") or "the print")
    return _add("print", [printer, spec["job"]], spec, args, 4 * 24 * 60)


def _check_print(spec, state, now):
    printer = spec["printer"]
    if printer in KLIPPER:
        # The job's own history record, so a later print can't be mistaken for it.
        job = _get(f"/{printer}/server/history/job?uid={quote(spec['job'], safe='')}")["result"]["job"]
        status, running = job["status"], job["status"] == "in_progress"
    else:
        status = _bambu_archive(spec["printer_id"], spec["job"])["status"]
        running = status == "printing"
    if running:
        return None
    if status == "completed":
        return f"Print finished on {printer}: {spec['file']}"
    return f"Print on {printer} stopped without finishing ({status}): {spec['file']}"


# GitHub PR checks


def _pr_checks(repo, sha):
    commit = f"/github/repos/{repo}/commits/{quote(sha, safe='')}"
    runs = []
    for page in range(1, 6):
        body = _get(f"{commit}/check-runs?per_page=100&filter=latest&page={page}")
        runs += body["check_runs"]
        if len(runs) >= body["total_count"]:
            break
    else:
        raise ApiError(502, "Too many check runs to read")
    combined = _get(f"{commit}/status?per_page=100")
    total, overall, statuses = combined["total_count"], combined["state"], combined["statuses"]

    pending = [r["name"] for r in runs if r["status"] != "completed"]
    pending += [s["context"] for s in statuses if s["state"] == "pending"]
    failed = [
        r["name"]
        for r in runs
        if r["status"] == "completed" and r["conclusion"] not in ("success", "neutral", "skipped")
    ]
    failed += [s["context"] for s in statuses if s["state"] in ("failure", "error")]
    # The overall state also covers statuses past the first page. It says
    # "pending" when there are none at all.
    if total and overall == "pending" and not pending:
        pending = ["commit status"]
    if total and overall == "failure" and not failed:
        failed = ["commit status"]
    if pending:
        return "pending", pending
    if failed:
        return "failed", failed
    return ("green" if runs or total else "none"), []


def watch_pr(args):
    _fields(args, ("repo", "pr"), OPTIONS)
    repo = _string(args["repo"], r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}", "repo")
    number = _integer(args["pr"], 1, 10**9, "pr")
    pull = _get(f"/github/repos/{repo}/pulls/{number}")
    need(pull["state"] == "open", "That PR isn't open")
    # Fail now if the token can't read checks, not at the deadline.
    _pr_checks(repo, pull["head"]["sha"])
    return _add("pr", [repo.lower(), number], {"repo": repo, "pr": number}, args, 24 * 60)


def _check_pr(spec, state, now):
    repo, number = spec["repo"], spec["pr"]
    pull = _get(f"/github/repos/{repo}/pulls/{number}")
    sha = pull["head"]["sha"]
    verdict, names = _pr_checks(repo, sha)
    listed = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    link = f"https://github.com/{repo}/pull/{number}"
    if pull["state"] != "open":
        how = "merged" if pull.get("merged") else "closed"
        return f"{repo}#{number} was {how}. Checks on its last commit: {verdict}. {link}"
    # A failure isn't the end: a rerun or a new push can still go green.
    state["note"] = {
        "green": "Checks had only just turned green",
        "failed": f"Failing: {listed}",
        "pending": f"Still pending: {listed}",
        "none": "No checks have reported",
    }[verdict]
    if verdict != "green":
        state.pop("since", None)
        return None
    if state.get("sha") != sha or "since" not in state:
        state["sha"], state["since"] = sha, now
    if now - state["since"] < SETTLE:
        return None
    return f"Checks are green on {repo}#{number}: {link}"


# Home Assistant entity held in a state


def _check_entity(spec, state, now):
    entity_id = spec["entity_id"]
    if spec["nobody_home"]:
        states = {s["entity_id"]: s for s in _get("/hass/api/states")}
        entity = states.get(entity_id)
        if entity is None:
            raise ApiError(404, f"Home Assistant has no {entity_id}")
    else:
        entity = _get(f"/hass/api/states/{entity_id}")
    state["note"] = f"It's {entity['state']!r} now"
    if entity["state"] != spec["state"]:
        return None
    # Home Assistant's own timestamp, so a flap between checks restarts the clock.
    since = _timestamp(entity["last_changed"])
    if spec["nobody_home"]:
        zone = states.get("zone.home")
        people = [s for i, s in states.items() if i.startswith("person.")]
        if zone is None or not zone["state"].isdigit() or not people:
            raise ApiError(502, "Home Assistant can't say whether anyone is home")
        if zone["state"] != "0" or any(p["state"] == "home" for p in people):
            state["note"] += " and someone is home"
            return None
        if any(p["state"] in ("unknown", "unavailable") for p in people):
            raise ApiError(502, "Can't tell whether anyone is home: a person's location is unknown")
        since = max(since, _timestamp(zone["last_changed"]))
    held = now - since
    if held < spec["for_minutes"] * 60:
        return None
    away = " with nobody home" if spec["nobody_home"] else ""
    return f"{entity_id} has been {spec['state']!r} for {int(held // 60)} min{away}."


def watch_entity(args):
    _fields(args, ("entity_id", "state", "for_minutes"), ("nobody_home", *OPTIONS))
    spec = {
        "entity_id": _string(args["entity_id"], r"[a-z0-9_]+\.[a-z0-9_]+", "entity_id"),
        "state": _string(args["state"], r"[^\x00-\x1f]{1,255}", "state"),
        "for_minutes": _integer(args["for_minutes"], 0, 24 * 60, "for_minutes"),
        "nobody_home": _flag(args, "nobody_home"),
    }
    # Fail now if the entity doesn't exist.
    _check_entity(spec, {}, time.time())
    return _add("entity", spec, spec, args, 24 * 60)


# Alerts


def _matching_alerts(spec):
    alerts = _get("/alerts/api/v2/alerts")
    # Without the always-firing alert, an absent alert means nothing.
    if not any(a["labels"].get("alertname") == "Watchdog" for a in alerts):
        raise ApiError(502, "Watchdog isn't in Alertmanager, so alerting may be broken")
    wanted = {**spec["labels"], "alertname": spec["alertname"]}
    return [a for a in alerts if all(a["labels"].get(k) == v for k, v in wanted.items())]


def watch_alert(args):
    _fields(args, ("alertname", "on"), ("labels", "clear_minutes", *OPTIONS))
    on = args["on"]
    need(on in ("fire", "resolve"), "on must be fire or resolve")
    need(on == "resolve" or "clear_minutes" not in args, "clear_minutes only applies to resolve")
    labels = args.get("labels", {})
    need(isinstance(labels, dict) and len(labels) <= 10, "labels must be an object of at most 10 labels")
    for name, value in labels.items():
        _string(name, r"(?!alertname$)[A-Za-z_][A-Za-z0-9_]{0,127}", "label name")
        need(isinstance(value, str) and len(value) <= 512, f"Invalid value for label {name}")
    spec = {
        "alertname": _string(args["alertname"], r"[A-Za-z_][A-Za-z0-9_]{0,127}", "alertname"),
        "on": on,
        "labels": labels,
        "clear_minutes": _integer(args.get("clear_minutes", 10), 5, 120, "clear_minutes"),
    }
    firing = _matching_alerts(spec)
    if on == "fire":
        need(not firing, "That alert is firing right now")
    else:
        need(firing, "That alert isn't firing now")
    return _add("alert", spec, spec, args, 24 * 60)


def _check_alert(spec, state, now):
    matching = _matching_alerts(spec)
    name = spec["alertname"]
    if spec["on"] == "fire":
        if not matching:
            return None
        summary = matching[0].get("annotations", {}).get("summary", "")
        return f"Alert {name} is firing again ({len(matching)} instance(s)). {summary}".rstrip()
    if matching:
        state.pop("clear_since", None)
        state["note"] = "It's still firing"
        return None
    # "Clear for N minutes" only counts if it was being checked all along.
    if "clear_since" not in state or now - state.get("checked", 0) > 5 * INTERVAL["alert"]:
        state["clear_since"] = now
    clear = now - state["clear_since"]
    state["note"] = f"It has been clear for only {int(clear // 60)} min"
    if clear < spec["clear_minutes"] * 60:
        return None
    return (
        f"Alert {name} cleared: gone from Alertmanager for {int(clear // 60)} min while Watchdog kept firing. "
        "That isn't proof of a fix; a metric that disappears clears an alert too."
    )


CHECKS = {"print": _check_print, "pr": _check_pr, "entity": _check_entity, "alert": _check_alert}


# Garage doors


def garage_close(args):
    _fields(args, ("door", "in_minutes"))
    door = args["door"]
    need(
        isinstance(door, str) and door in everyday.GARAGE_DOORS,
        f"door must be one of {', '.join(everyday.GARAGE_DOORS)}",
    )
    minutes = _integer(args["in_minutes"], 0, 12 * 60, "in_minutes")
    entity_id, name = everyday.GARAGE_DOORS[door]
    state = everyday.garage_door_state(entity_id)
    if state != "open":
        raise ApiError(409, f"{name} is {state}, not open. No timer was set")
    timer = _store("garage", door, {"door": door}, time.time() + 60 * minutes, False)
    return {"id": timer["id"], "door": name, "closes_at": timer["deadline"], "rescheduled": timer["existing"]}


def _advance(row, status, state, next_check):
    """False if the timer was cancelled or moved since row was read."""
    with _db() as db:
        return db.execute(
            "UPDATE watches SET status = ?, state = ?, next_check = ?, updated = ?"
            " WHERE id = ? AND status = ? AND deadline = ?",
            (status, json.dumps(state), next_check, time.time(), row["id"], row["status"], row["deadline"]),
        ).rowcount


def _poll_garage(row):
    now, state = time.time(), json.loads(row["state"])
    entity_id, name = everyday.GARAGE_DOORS[json.loads(row["spec"])["door"]]
    closing, due = row["status"] == "closing", now >= row["deadline"]
    late = now - row["deadline"] >= GARAGE_LATE
    try:
        door = everyday.garage_door_state(entity_id, fresh=due and not closing)
        state.pop("error", None)
        state["checked"] = now
    except Exception as error:
        door, state["error"] = "not answering", _clean(error)
        print(f"watch {row['id']}: check failed: {state['error']}", file=sys.stderr, flush=True)

    message = None
    if closing:
        if door == "closed":
            message = f"Closed {name}."
        elif now - state["pressed"] >= GARAGE_TRAVEL:
            message = f"I told {name} to close, but it's {door}. I won't try again, so check on it."
    elif door == "closed":
        message = f"Somebody already closed {name}, so its timer is off."
    elif late:
        message = f"I didn't close {name}. It's {door}, and it's too long past the time you gave."
    elif due and door == "open":
        # Recorded before pressing, so a restart in between can't press twice.
        state["pressed"] = now
        if _advance(row, "closing", state, now + 15):
            try:
                everyday.press_garage_close(entity_id)
            except Exception as error:
                # It may have moved anyway. The checks that follow report what it did.
                print(f"watch {row['id']}: close failed: {_clean(error)}", file=sys.stderr, flush=True)
        return

    if message:
        state.update(message=message, fired=now)
        if _advance(row, "notify", state, now):
            _deliver(row["id"])
    else:
        # 15 seconds, or Home Assistant would ignore the next fresh request.
        wait = now + 15 if due else min(now + INTERVAL["garage"], row["deadline"])
        _advance(row, row["status"], state, wait)


# Delivery


def _send_photo(url, target, caption, jpeg):
    boundary = secrets.token_hex(16)
    body = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in {**target, "caption": caption}.items()
    )
    body += (
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="print.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode()
    body += jpeg + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    request(url, method="POST", headers=headers, data=body, timeout=30)


def _send(text, photo=None):
    api = f"https://api.telegram.org/bot{env('TELEGRAM_BOT_TOKEN')}/"
    target = {"chat_id": env("TELEGRAM_USER"), "message_thread_id": int(env("TELEGRAM_THREAD"))}
    if photo:
        try:
            _send_photo(api + "sendPhoto", target, text[:1024], photo)
            return
        except ApiError as error:
            if error.status != 400:
                raise
            text += "\n(Telegram refused the camera photo.)"
    request(api + "sendMessage", method="POST", data={**target, "text": text[:4096]}, timeout=20)


def _camera():
    """A still from trident, marked upside down (EXIF orientation 3).

    The camera is mounted that way and there's no image library here, so the
    pixels are left alone and the viewer turns them.
    """
    jpeg = _get("/trident/camera", raw=True)
    if not jpeg.startswith(b"\xff\xd8"):
        raise ApiError(502, "The camera didn't return a JPEG")
    exif = (
        b"Exif\0\0MM\0*\0\0\0\x08"  # big-endian TIFF, first directory at 8
        b"\0\x01\x01\x12\0\x03\0\0\0\x01\0\x03\0\0"  # one SHORT tag: Orientation = 3
        b"\0\0\0\0"
    )
    return b"\xff\xd8\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + jpeg[2:]


def _deliver(watch_id):
    now = time.time()
    # Claiming first means a cancel or a second pass can't send it too.
    with _db() as db:
        claimed = db.execute(
            "UPDATE watches SET status = 'sending', updated = ? WHERE id = ? AND status = 'notify'",
            (now, watch_id),
        ).rowcount
        if not claimed:
            return
        row = db.execute("SELECT spec, state, quiet, deadline FROM watches WHERE id = ?", (watch_id,)).fetchone()
    spec, state = json.loads(row["spec"]), json.loads(row["state"])
    text = state["message"]
    if state.get("maybe_sent"):
        text = f"(Possibly a repeat.) {text}"
    photo = None
    # A photo taken long after the print ended would show something else.
    if spec.get("photo") and now - state["fired"] < 15 * 60:
        try:
            photo = _camera()
        except Exception as error:
            text += f"\n(No camera photo: {_clean(error)})"
    status, next_check = "done", now
    # A quiet deadline is a cutoff for messages, late sends and retries included.
    if not (row["quiet"] and time.time() >= row["deadline"]):
        try:
            _send(text, photo)
        except Exception as error:
            state["error"] = _clean(error)
            state["attempts"] = state.get("attempts", 0) + 1
            # Only a 4xx says for sure that nothing was delivered.
            if not (isinstance(error, ApiError) and 400 <= error.status < 500):
                state["maybe_sent"] = True
            status = "undeliverable" if now - state["fired"] >= GIVE_UP_SENDING else "notify"
            next_check = now + min(30 * 2 ** state["attempts"], 30 * 60)
            print(f"watch {watch_id}: send failed: {state['error']}", file=sys.stderr, flush=True)
        else:
            state.pop("error", None)
    with _db() as db:
        db.execute(
            "UPDATE watches SET status = ?, state = ?, next_check = ?, updated = ? WHERE id = ?",
            (status, json.dumps(state), next_check, time.time(), watch_id),
        )


def _poll(row):
    now = time.time()
    watch_id, kind = row["id"], row["kind"]
    spec, state = json.loads(row["spec"]), json.loads(row["state"])
    message = None
    cutoff = row["deadline"] if row["quiet"] else float("inf")
    if now < cutoff:
        try:
            message = CHECKS[kind](spec, state, now)
            state.pop("error", None)
            state.pop("error_since", None)
            state["checked"] = now
        except Exception as error:
            state["error"] = _clean(error)
            state.setdefault("error_since", now)
            # Whatever had to hold continuously is no longer known to.
            state.pop("clear_since", None)
            state.pop("since", None)
            print(f"watch {watch_id}: check failed: {state['error']}", file=sys.stderr, flush=True)

    status = "active"
    # Read the clock again: a check can finish after a quiet cutoff it started before.
    if time.time() >= cutoff:
        status, message = "done", None
    elif message is None and now >= row["deadline"]:
        if "error" in state:
            message = (
                f"Watch {watch_id} hit its deadline, but I couldn't check it. "
                f"It was waiting for {_what(kind, spec)}. Last error: {state['error']}"
            )
        else:
            note = f" {state['note']}." if state.get("note") else ""
            message = f"Deadline passed while waiting for {_what(kind, spec)}.{note}"
    if message is not None:
        status = "notify"
        state.update(message=message, fired=now)
    elif status == "active" and not state.get("warned") and now - state.get("error_since", now) >= WARN_AFTER:
        try:
            _send(
                f"Watch {watch_id}, waiting for {_what(kind, spec)}, hasn't been able to check for "
                f"{int((now - state['error_since']) // 60)} min: {state['error']}. It's still trying."
            )
            state["warned"] = True
        except Exception as error:
            print(f"watch {watch_id}: warning failed: {_clean(error)}", file=sys.stderr, flush=True)

    with _db() as db:
        # Not if it was cancelled while being checked.
        updated = db.execute(
            "UPDATE watches SET status = ?, state = ?, next_check = ?, updated = ?"
            " WHERE id = ? AND status = 'active'",
            (status, json.dumps(state), now if status == "notify" else now + INTERVAL[kind], now, watch_id),
        ).rowcount
    if updated and status == "notify":
        _deliver(watch_id)


def _recover():
    """A send that was in flight when the process died may or may not have arrived."""
    with _db() as db:
        db.execute(
            "UPDATE watches SET status = 'notify', next_check = 0,"
            " state = json_set(state, '$.maybe_sent', json('true')) WHERE status = 'sending'"
        )


def _tick():
    now = time.time()
    with _db() as db:
        db.execute(
            "DELETE FROM watches WHERE status IN ('done', 'cancelled', 'undeliverable') AND updated < ?",
            (now - KEEP,),
        )
        due = db.execute(
            "SELECT * FROM watches WHERE status IN ('active', 'closing', 'notify') AND next_check <= ?"
            " ORDER BY next_check",
            (now,),
        ).fetchall()
    for row in due:
        try:
            if row["status"] == "notify":
                _deliver(row["id"])
            elif row["kind"] == "garage":
                _poll_garage(row)
            else:
                _poll(row)
        except Exception:
            print(f"watch {row['id']} failed:", file=sys.stderr, flush=True)
            traceback.print_exc()


def run():
    """Check due watches forever. Meant for one daemon thread."""
    recovered = False
    while True:
        try:
            if not recovered:
                _recover()
                recovered = True
            _tick()
        except Exception:
            traceback.print_exc()
        time.sleep(10)


# List and cancel


def watch_list(args):
    _fields(args, ())
    with _db() as db:
        rows = db.execute(
            "SELECT * FROM watches WHERE status IN ('active', 'closing', 'notify', 'sending', 'undeliverable')"
            " OR updated > ? ORDER BY id",
            (time.time() - 24 * 60 * 60,),
        ).fetchall()
    watches = []
    for row in rows:
        state = json.loads(row["state"])
        watches.append(
            {
                "id": row["id"],
                "waiting_for": _what(row["kind"], json.loads(row["spec"])),
                "status": row["status"],
                "deadline": _iso(row["deadline"]),
                "last_checked": _iso(state["checked"]) if "checked" in state else None,
                "error": state.get("error"),
                "message": state.get("message"),
            }
        )
    return {"watches": watches}


def watch_cancel(args):
    _fields(args, ("id",))
    watch_id = _integer(args["id"], 1, 2**62, "id")
    with _db() as db:
        cancelled = db.execute(
            "UPDATE watches SET status = 'cancelled', updated = ?"
            " WHERE id = ? AND status IN ('active', 'notify', 'undeliverable')",
            (time.time(), watch_id),
        ).rowcount
    need(cancelled, "No pending watch with that id")
    return {"cancelled": watch_id}


ACTIONS = {
    "watch_print": watch_print,
    "watch_pr": watch_pr,
    "watch_entity": watch_entity,
    "watch_alert": watch_alert,
    "garage_close": garage_close,
    "watch_list": watch_list,
    "watch_cancel": watch_cancel,
}
