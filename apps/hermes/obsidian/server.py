"""Scoped search and read of the synced vaults, and new notes in Hermes Inbox.

Runs beside the sync clients but never sees their login. The vaults are mounted
read-only here apart from the Inbox (obsidian.ts).
"""

import datetime
import heapq
import json
import os
import re
import secrets
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VAULT = "/vault"
# Comma separated, from OpenBao. Read on every request, so edits apply live.
FOLDERS_FILE = "/folders/FOLDERS"
# Written by sync.sh once the sync client is set up.
READY_FILE = "/status/ready"
INBOX = "Hermes Inbox"
# A second vault, readable whole. Its paths start with SHARED.
SHARED_VAULT = "/shared"
SHARED = "Shared vault"
SHARED_READY_FILE = "/status/shared-ready"

MAX_BODY = 256 * 1024
MAX_NOTE = 2 * 1024 * 1024
READ_CHUNK = 20_000
MAX_CAPTURE = 20_000

# A captured note is rendered on his own devices, where HTML and some plugins run
# what's in it. Hermes reads mail and web pages, so keep those out.
ACTIVE_MARKUP = re.compile(
    r"<%|<\s*(?:script|iframe|img|object|embed)\b|`\s*\$=|(?:```|~~~)[ \t]*(?:dataview|js-engine|meta-bind)",
    re.IGNORECASE,
)


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def arguments(body, required, optional=()):
    if not set(required) <= body.keys() <= {*required, *optional}:
        raise Refused(400, "Expected " + ", ".join([*required, *(f"{name} (optional)" for name in optional)]))


def text_argument(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise Refused(400, f"{name} must be 1-{limit} characters")
    try:
        value.encode()
    except UnicodeEncodeError:
        raise Refused(400, f"{name} must be valid Unicode") from None
    return value


def integer_argument(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise Refused(400, f"{name} must be an integer from {low} to {high}")
    return value


def split_path(path):
    """A relative vault path as its parts, or None. No '..', hidden or empty parts."""
    if "\\" in path or "\0" in path:
        return None
    parts = path.split("/")
    if any(not part or part.startswith(".") for part in parts):
        return None
    return parts


def allowed_folders():
    try:
        with open(FOLDERS_FILE, encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        raw = ""
    names = [name.strip().strip("/") for name in raw.split(",")]
    folders = [split_path(name) for name in names if name and name != "unset"]
    if not folders:
        raise Refused(503, "No vault folders are allowed yet")
    if None in folders:
        raise Refused(503, "The folder allowlist has an invalid entry")
    # Drop folders inside another listed one, so search doesn't repeat them.
    kept = []
    for parts in sorted(folders):
        if not any(parts[: len(other)] == other for other in kept):
            kept.append(parts)
    return [*kept, [SHARED]]


def open_beneath(parts, flags):
    """Open a path inside a vault, refusing a symlink at any step."""
    root = VAULT
    if parts[0] == SHARED:
        root, parts = SHARED_VAULT, parts[1:] or ["."]
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(parts[-1], flags | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)


def load_note(descriptor):
    """(text, mtime) of an open regular file. Closes the descriptor."""
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise Refused(404, "No such note")
        if info.st_size > MAX_NOTE:
            raise Refused(413, "That note is too large to read")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read(MAX_NOTE).decode("utf-8", "replace"), info.st_mtime
    finally:
        os.close(descriptor)


def modified(mtime):
    return datetime.datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")


def read(body):
    arguments(body, ("path",), ("offset",))
    path = text_argument(body["path"], "path", 512)
    offset = integer_argument(body.get("offset", 0), "offset", 0, MAX_NOTE)
    parts = split_path(path)
    if parts is None or not parts[-1].lower().endswith(".md"):
        raise Refused(400, "path must be a .md path inside the vault")
    if not any(len(parts) > len(folder) and parts[: len(folder)] == folder for folder in allowed_folders()):
        raise Refused(403, "That note is outside the allowed folders")
    if parts[0] == SHARED and not os.path.exists(SHARED_READY_FILE):
        raise Refused(503, "The Shared vault isn't synced yet")
    try:
        descriptor = open_beneath(parts, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        raise Refused(404, "No such note") from None
    content, mtime = load_note(descriptor)
    end = offset + READ_CHUNK
    return {
        "path": path,
        "modified": modified(mtime),
        "content": content[offset:end],
        "next_offset": end if end < len(content) else None,
    }


def snippet(content, words):
    for number, line in enumerate(content.splitlines(), 1):
        folded = line.casefold()
        if any(word in folded for word in words):
            return number, line.strip()[:200]
    return None, ""


def search(body):
    arguments(body, ("query",), ("limit",))
    words = text_argument(body["query"], "query", 200).casefold().split()
    limit = integer_argument(body.get("limit", 10), "limit", 1, 20)
    hits = []
    total = 0
    for folder in allowed_folders():
        try:
            top = open_beneath(folder, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        try:
            # fwalk doesn't descend into symlinked directories.
            for root, directories, files, directory in os.fwalk(".", dir_fd=top):
                directories[:] = [name for name in directories if not name.startswith(".")]
                prefix = folder + root.split("/")[1:]
                for name in files:
                    if name.startswith(".") or not name.lower().endswith(".md"):
                        continue
                    try:
                        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                        content, mtime = load_note(descriptor)
                    except (OSError, Refused):
                        continue
                    path = "/".join([*prefix, name])
                    haystack = f"{path}\n{content}".casefold()
                    if all(word in haystack for word in words):
                        total += 1
                        if len(hits) < limit or mtime > hits[0][0]:
                            hit = (mtime, path, *snippet(content, words))
                            if len(hits) < limit:
                                heapq.heappush(hits, hit)
                            else:
                                heapq.heapreplace(hits, hit)
        finally:
            os.close(top)
    hits.sort(key=lambda hit: hit[0], reverse=True)
    results = []
    for mtime, path, line, excerpt in hits:
        results.append({"path": path, "modified": modified(mtime), "line": line, "snippet": excerpt})
    answer = {"results": results, "total": total}
    if not os.path.exists(SHARED_READY_FILE):
        answer["unavailable"] = "The Shared vault isn't synced yet"
    return answer


def capture(body):
    arguments(body, ("text",), ("title",))
    content = text_argument(body["text"], "text", MAX_CAPTURE).strip()
    title = text_argument(body["title"], "title", 80) if "title" in body else ""
    if ACTIVE_MARKUP.search(content):
        raise Refused(400, "A captured note can't contain HTML tags or plugin code")
    if not os.path.exists(READY_FILE):
        raise Refused(503, "Obsidian sync isn't set up yet")

    # Characters Obsidian rejects in file names or reads as link syntax.
    title = "".join(c for c in title if c.isprintable() and c not in '\\/:*?"<>|#^[]').strip(" .")
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H%M%S")
    base = f"{stamp} {title}".encode()[:200].decode(errors="ignore").strip(" .")

    try:
        inbox = open_beneath([INBOX], os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Written under a hidden name, which sync ignores, then linked into
            # place: the note appears whole and link() never overwrites.
            temporary = f".capture-{secrets.token_hex(8)}"
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640, dir_fd=inbox)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(content + "\n")
                for attempt in range(1, 100):
                    name = f"{base}.md" if attempt == 1 else f"{base} {attempt}.md"
                    try:
                        os.link(temporary, name, src_dir_fd=inbox, dst_dir_fd=inbox)
                    except FileExistsError:
                        continue
                    return {"path": f"{INBOX}/{name}"}
                raise Refused(409, "Too many notes with that title")
            finally:
                os.unlink(temporary, dir_fd=inbox)
        finally:
            os.close(inbox)
    except OSError:
        # Deleting or renaming the folder on another device detaches the mount.
        raise Refused(503, f"Can't write to {INBOX}; the obsidian deployment may need a restart") from None


ROUTES = {"/search": search, "/read": read, "/capture": capture}


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def reply(self, status, value):
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/healthz":
            self.reply(200, {"ok": True})
        else:
            self.reply(404, {"error": "Not found"})

    def do_POST(self):
        try:
            self.reply(200, self.route())
        except Refused as error:
            self.reply(error.status, {"error": str(error)})

    def route(self):
        handler = ROUTES.get(self.path)
        if handler is None:
            raise Refused(404, "Not found")
        if not os.path.exists(READY_FILE):
            raise Refused(503, "Obsidian sync isn't set up yet")
        if self.headers.get_content_type() != "application/json":
            raise Refused(415, "Send application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Refused(411, "Content-Length is required") from None
        if not 0 < length <= MAX_BODY:
            raise Refused(413, "Body is empty or too large")
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise Refused(400, "Body must be a JSON object")
        return handler(body)

    def log_request(self, code="-", size="-"):
        # Probes would drown the log. Bodies are never logged.
        if self.path != "/healthz":
            super().log_request(code, size)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
