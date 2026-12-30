"""Read, finish and reschedule tasks. Capture stays on the gateway's POST /tasks/items.

The Worker holds this token to the same routes and fields, and has no way for it
to drop or reword a task.
"""

import datetime
import re
from urllib.parse import urlencode

from common import env, need, request

BASE = "https://tasks.cmdcentral.net/api/v1"
TIME_ZONE = "America/Chicago"
VIEWS = ("now", "backlog", "looks", "done")
FIELDS = (
    "id",
    "title",
    "note",
    "state",
    "is_look",
    "size",
    "due_at",
    "found",
    "completed_at",
    "drop_reason",
    "resurface",
)


def _call(method, path, body=None):
    headers = {
        "CF-Access-Client-Id": env("TASKS_CLIENT_ID"),
        "CF-Access-Client-Secret": env("TASKS_CLIENT_SECRET"),
        # Cloudflare's browser check refuses urllib's own.
        "User-Agent": "hermes-gateway",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    return request(BASE + path, method=method, headers=headers, data=body)


def _args(args, required=(), optional=()):
    need(isinstance(args, dict), "arguments must be an object")
    need(set(required) <= args.keys(), "required: " + ", ".join(required))
    need(args.keys() <= {*required, *optional}, "unknown argument")
    return args


def _text(value, name, limit):
    need(isinstance(value, str) and 0 < len(value.strip()) <= limit, f"{name} must be 1-{limit} characters")
    return value.strip()


def _id(value):
    need(isinstance(value, str) and re.fullmatch(r"[0-9A-Z]{26}", value), "id must be a task id")
    return value


def _date(value):
    need(isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value), "date must be YYYY-MM-DD")
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        need(False, "date must be a real day")
    return value


def _item(item):
    return {key: item[key] for key in FIELDS if item.get(key) not in (None, "")}


def tasks_list(args):
    view = _args(args, ("view",))["view"]
    need(isinstance(view, str) and view in VIEWS, "view must be one of " + ", ".join(VIEWS))
    return {"items": [_item(i) for i in _call("GET", "/items?" + urlencode({"view": view}))["items"]]}


def tasks_search(args):
    query = _text(_args(args, ("query",))["query"], "query", 200)
    return {"items": [_item(i) for i in _call("GET", "/items?" + urlencode({"q": query}))["items"]]}


def tasks_get(args):
    item_id = _id(_args(args, ("id",))["id"])
    return _item(_call("GET", f"/items/{item_id}"))


def tasks_attention(args):
    _args(args)
    found = _call("GET", "/attention?" + urlencode({"time_zone": TIME_ZONE}))
    return {"due": found["due"], "returning": [_item(i) for i in found["returning"]]}


def tasks_complete(args):
    args = _args(args, ("id",), ("found",))
    item_id = _id(args["id"])
    body = {"found": _text(args["found"], "found", 4000)} if "found" in args else {}
    return _item(_call("POST", f"/items/{item_id}/complete", body))


def tasks_set_due(args):
    args = _args(args, ("id", "date"))
    item_id = _id(args["id"])
    return _item(_call("PATCH", f"/items/{item_id}", {"due_at": _date(args["date"])}))


def tasks_bring_back(args):
    args = _args(args, ("id", "date"))
    item_id = _id(args["id"])
    body = {"date": _date(args["date"]), "time_zone": TIME_ZONE}
    return _item(_call("POST", f"/items/{item_id}/resurface", body))


ACTIONS = {
    "tasks_list": tasks_list,
    "tasks_search": tasks_search,
    "tasks_get": tasks_get,
    "tasks_attention": tasks_attention,
    "tasks_complete": tasks_complete,
    "tasks_set_due": tasks_set_due,
    "tasks_bring_back": tasks_bring_back,
}
