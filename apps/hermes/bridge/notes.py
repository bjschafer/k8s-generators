"""Search and read the allowed Obsidian folders, and add notes to Hermes Inbox.

The vault API (obsidian/server.py) enforces the folders.
"""

from common import need, request

# The Service in obsidian.ts.
BASE = "http://obsidian:8080"


def _args(args, required=(), optional=()):
    need(isinstance(args, dict), "arguments must be an object")
    need(set(required) <= args.keys(), "required: " + ", ".join(required))
    need(args.keys() <= {*required, *optional}, "unknown argument")
    return args


def _text(value, name, limit):
    need(isinstance(value, str) and value.strip() and len(value) <= limit, f"{name} must be 1-{limit} characters")
    return value


def _integer(value, name, low, high):
    need(type(value) is int and low <= value <= high, f"{name} must be an integer from {low} to {high}")
    return value


def _call(path, body):
    return request(BASE + path, method="POST", headers={"Content-Type": "application/json"}, data=body)


def notes_search(args):
    args = _args(args, ("query",), ("limit",))
    body = {"query": _text(args["query"], "query", 200)}
    if "limit" in args:
        body["limit"] = _integer(args["limit"], "limit", 1, 20)
    return _call("/search", body)


def notes_read(args):
    args = _args(args, ("path",), ("offset",))
    body = {"path": _text(args["path"], "path", 512)}
    if "offset" in args:
        body["offset"] = _integer(args["offset"], "offset", 0, 2 * 1024 * 1024)
    return _call("/read", body)


def notes_capture(args):
    args = _args(args, ("text",), ("title",))
    body = {"text": _text(args["text"], "text", 20_000)}
    if "title" in args:
        body["title"] = _text(args["title"], "title", 80)
    return _call("/capture", body)


ACTIONS = {
    "notes_search": notes_search,
    "notes_read": notes_read,
    "notes_capture": notes_capture,
}
