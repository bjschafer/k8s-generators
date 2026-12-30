"""Fastmail writes: drafts and events for Hermes, sending for approval.

ACTIONS emails nobody: drafts, and events without attendees on his calendar or
Shared, whose members do see them. PRIVILEGED sends mail or invitations and is
run by the approval bot alone, with its own credentials. Every value that
leaves the account is in `args`, apart from the fixed sender and calendar, so
what gets approved is what gets sent.

Fastmail has no draft-only token and no invite-free app password, so these
limits are enforced here. Calendars are CalDAV only; there is no JMAP API yet.
"""

import base64
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone

from common import ApiError, env, need, request

SESSION_URL = "https://api.fastmail.com/jmap/session"
CALDAV_PREFIX = "https://caldav.fastmail.com/dav/calendars/"
CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"

# An approval preview has to show all of this in chat.
MAX_SEND_BODY = 3000
MAX_DRAFT_BODY = 20000
MAX_INVITE_DESCRIPTION = 1500
MAX_RECIPIENTS = 20

ADDRESS = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z][A-Za-z0-9-]{0,61}[A-Za-z0-9]"
)
# Controls, and characters that hide or reorder text, so that a preview can't
# read differently from what is sent. Tab, newline and the emoji joiner stay.
HIDDEN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028-\u202e"
    "\u2060-\u2064\u2066-\u2069\ufeff\ud800-\udfff\U000e0000-\U000e007f]"
)
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})")


def _keys(args, required, optional=()):
    need(isinstance(args, dict), "Arguments must be a JSON object")
    missing = [key for key in required if key not in args]
    need(not missing, f"Missing: {', '.join(missing)}")
    unknown = sorted(set(args) - set(required) - set(optional))
    need(not unknown, f"Not accepted: {', '.join(unknown)}")


def _text(args, key, limit, *, multiline=False):
    value = args.get(key)
    need(isinstance(value, str) and value.strip(), f"{key} must be non-empty text")
    need(len(value) <= limit, f"{key} is limited to {limit} characters")
    need(not HIDDEN.search(value), f"{key} has control or invisible characters")
    need(multiline or ("\n" not in value and "\t" not in value), f"{key} must be one line")
    return value


def _addresses(args, key):
    value = args.get(key, [])
    need(isinstance(value, list), f"{key} must be a list of email addresses")
    need(len(value) <= MAX_RECIPIENTS, f"{key} is limited to {MAX_RECIPIENTS} addresses")
    for address in value:
        need(
            isinstance(address, str) and len(address) <= 254 and ADDRESS.fullmatch(address),
            f"{key} takes bare addresses like name@example.com",
        )
    need(len({a.lower() for a in value}) == len(value), f"{key} repeats an address")
    return value


def _message(args, body_limit):
    """The validated parts of an Email, and every recipient."""
    lists = {key: _addresses(args, key) for key in ("to", "cc", "bcc")}
    recipients = [address for value in lists.values() for address in value]
    need(len(recipients) <= MAX_RECIPIENTS, f"At most {MAX_RECIPIENTS} recipients")
    need(len({a.lower() for a in recipients}) == len(recipients), "A recipient is listed twice")
    email = {
        "from": [{"email": env("FASTMAIL_ADDRESS")}],
        "subject": _text(args, "subject", 200),
        "keywords": {"$draft": True, "$seen": True},
        "textBody": [{"partId": "body", "type": "text/plain"}],
        "bodyValues": {"body": {"value": _text(args, "body", body_limit, multiline=True)}},
    }
    for key, value in lists.items():
        if value:
            email[key] = [{"email": address} for address in value]
    return email, recipients


class _Jmap:
    def __init__(self, token, capability):
        self.headers = {"Authorization": f"Bearer {token}"}
        session = request(SESSION_URL, headers=self.headers)
        self.url = session["apiUrl"]
        need_upstream(
            re.match(r"https://(?:[a-z0-9-]+\.)?api\.fastmail\.com/", self.url),
            "Fastmail returned an unexpected API address",
        )
        accounts = session.get("primaryAccounts", {})
        need_upstream(
            capability in accounts,
            f"The Fastmail token lacks the {capability.rsplit(':', 1)[-1]} scope",
            503,
        )
        self.account = accounts[capability]
        self.using = [CORE, MAIL] if capability == MAIL else [CORE, MAIL, SUBMISSION]

    def call(self, *calls):
        """Run (method, arguments) pairs, returning the responses by method."""
        body = {
            "using": self.using,
            "methodCalls": [
                [name, {"accountId": self.account, **arguments}, str(index)]
                for index, (name, arguments) in enumerate(calls)
            ],
        }
        reply = request(self.url, method="POST", headers=self.headers, data=body, timeout=30)
        results = {}
        for name, result, _ in reply["methodResponses"]:
            need_upstream(name != "error", f"Fastmail refused the call: {result.get('type')}")
            # onSuccessUpdateEmail adds an Email/set after the first one.
            results.setdefault(name, result)
        return results

    def mailboxes(self):
        found = self.call(("Mailbox/get", {"ids": None, "properties": ["role"]}))
        return {box["role"]: box["id"] for box in found["Mailbox/get"]["list"] if box.get("role")}


def need_upstream(condition, message, status=502):
    if not condition:
        raise ApiError(status, message)


def _created(results, method, key):
    result = results.get(method, {})
    created = (result.get("created") or {}).get(key)
    if created is None:
        error = (result.get("notCreated") or {}).get(key, {})
        raise ApiError(502, f"{method} failed: {error.get('type', 'no result')}")
    return created


def create_email_draft(args):
    _keys(args, ("subject", "body"), ("to", "cc", "bcc"))
    email, recipients = _message(args, MAX_DRAFT_BODY)
    jmap = _Jmap(env("FASTMAIL_DRAFT_TOKEN"), MAIL)
    drafts = jmap.mailboxes().get("drafts")
    need_upstream(drafts, "No Drafts mailbox")
    email["mailboxIds"] = {drafts: True}
    results = jmap.call(("Email/set", {"create": {"draft": email}}))
    created = _created(results, "Email/set", "draft")
    return {"drafted": True, "sent": False, "id": created["id"], "recipients": recipients}


def send_email(args):
    _keys(args, ("to", "subject", "body"), ("cc", "bcc"))
    email, recipients = _message(args, MAX_SEND_BODY)
    need(args["to"], "to needs at least one address")
    sender = email["from"][0]["email"]
    jmap = _Jmap(env("FASTMAIL_SEND_TOKEN"), SUBMISSION)
    boxes = jmap.mailboxes()
    need_upstream("drafts" in boxes and "sent" in boxes, "No Drafts or Sent mailbox")
    identities = jmap.call(("Identity/get", {"ids": None}))["Identity/get"]["list"]
    wildcard = "*@" + sender.rsplit("@", 1)[-1]
    matches = {identity["email"].lower(): identity["id"] for identity in identities}
    identity = matches.get(sender.lower()) or matches.get(wildcard.lower())
    need_upstream(identity, "No sending identity for FASTMAIL_ADDRESS", 503)

    email["mailboxIds"] = {boxes["drafts"]: True}
    results = jmap.call(
        ("Email/set", {"create": {"draft": email}}),
        (
            "EmailSubmission/set",
            {
                "create": {
                    "send": {
                        "identityId": identity,
                        "emailId": "#draft",
                        # Explicit, so only the approved addresses get it.
                        "envelope": {
                            "mailFrom": {"email": sender},
                            "rcptTo": [{"email": address} for address in recipients],
                        },
                    }
                },
                "onSuccessUpdateEmail": {
                    "#send": {
                        f"mailboxIds/{boxes['drafts']}": None,
                        f"mailboxIds/{boxes['sent']}": True,
                        "keywords/$draft": None,
                    }
                },
            },
        ),
    )
    _created(results, "Email/set", "draft")
    submission = _created(results, "EmailSubmission/set", "send")
    return {"sent": True, "submission_id": submission["id"], "recipients": recipients}


def _times(args):
    """The DTSTART and DTEND lines. All-day end dates are inclusive here."""
    start, end = args["start"], args["end"]
    need(isinstance(start, str) and isinstance(end, str), "start and end must be text")
    try:
        if DATE.fullmatch(start) and DATE.fullmatch(end):
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            need(first <= last, "end is before start")
            after = last + timedelta(days=1)
            return [f"DTSTART;VALUE=DATE:{first:%Y%m%d}", f"DTEND;VALUE=DATE:{after:%Y%m%d}"]
        need(
            DATE_TIME.fullmatch(start) and DATE_TIME.fullmatch(end),
            "start and end must both be YYYY-MM-DD, or both like 2030-01-31T15:00-06:00",
        )
        first = datetime.fromisoformat(start).astimezone(timezone.utc)
        last = datetime.fromisoformat(end).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ApiError(400, "start or end is not a real date") from None
    need(first < last, "end must be after start")
    return [f"DTSTART:{first:%Y%m%dT%H%M%SZ}", f"DTEND:{last:%Y%m%dT%H%M%SZ}"]


def _escape(value):
    for raw, escaped in (("\\", "\\\\"), (";", "\\;"), (",", "\\,"), ("\n", "\\n")):
        value = value.replace(raw, escaped)
    return value


def _fold(line):
    """RFC 5545 limits a line to 75 octets without splitting a character."""
    parts, part, size = [], "", 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            parts.append(part)
            part, size = " ", 1
        part += char
        size += width
    parts.append(part)
    return "\r\n".join(parts)


def _put_event(args, password_name, description_limit, attendees, *, shared=False):
    title = _text(args, "title", 200)
    times = _times(args)
    details = [f"SUMMARY:{_escape(title)}"]
    if "location" in args:
        details.append(f"LOCATION:{_escape(_text(args, 'location', 200))}")
    if "description" in args:
        description = _text(args, "description", description_limit, multiline=True)
        details.append(f"DESCRIPTION:{_escape(description)}")

    address = env("FASTMAIL_ADDRESS")
    if attendees:
        # Fastmail emails the invitations itself when this is saved (RFC 6638).
        details.append(f"ORGANIZER:mailto:{address}")
        details += [
            f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}"
            for attendee in attendees
        ]

    calendar_key = "FASTMAIL_SHARED_CALENDAR_URL" if shared else "FASTMAIL_CALENDAR_URL"
    calendar = env(calendar_key)
    if not re.fullmatch(re.escape(CALDAV_PREFIX) + r"[^?#]+/", calendar) or "/../" in calendar:
        raise ApiError(503, f"{calendar_key} must be a Fastmail calendar URL ending in /")

    # Derived from the arguments, so a retry can't add or invite twice.
    payload = json.dumps(args, sort_keys=True).encode()
    uid = "hermes-" + hashlib.sha256(b"shared:" + payload if shared else payload).hexdigest()[:40]
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//hermes//bridge//EN",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}",
        *times,
        *details,
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    credentials = base64.b64encode(f"{address}:{env(password_name)}".encode()).decode()
    try:
        request(
            f"{calendar}{uid}.ics",
            method="PUT",
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "text/calendar; charset=utf-8",
                "If-None-Match": "*",
            },
            data="".join(_fold(line) + "\r\n" for line in lines).encode(),
            timeout=30,
        )
    except ApiError as error:
        if error.status != 412:
            raise
        return {"created": False, "already_exists": True, "uid": uid}
    return {"created": True, "uid": uid}


def create_private_event(args):
    _keys(args, ("title", "start", "end"), ("location", "description"))
    return _put_event(args, "FASTMAIL_CALDAV_PASSWORD", MAX_DRAFT_BODY, [])


def create_invite_event(args):
    _keys(args, ("title", "start", "end", "attendees"), ("location", "description"))
    attendees = _addresses(args, "attendees")
    need(attendees, "attendees needs at least one address")
    result = _put_event(args, "FASTMAIL_INVITE_CALDAV_PASSWORD", MAX_INVITE_DESCRIPTION, attendees)
    return {**result, "attendees": attendees}


def create_shared_event(args):
    _keys(args, ("title", "start", "end"), ("location", "description"))
    result = _put_event(args, "FASTMAIL_CALDAV_PASSWORD", MAX_DRAFT_BODY, [], shared=True)
    return {**result, "calendar": "Shared"}


def create_shared_invite_event(args):
    _keys(args, ("title", "start", "end", "attendees"), ("location", "description"))
    attendees = _addresses(args, "attendees")
    need(attendees, "attendees needs at least one address")
    result = _put_event(
        args, "FASTMAIL_INVITE_CALDAV_PASSWORD", MAX_INVITE_DESCRIPTION, attendees, shared=True
    )
    return {**result, "calendar": "Shared", "attendees": attendees}


ACTIONS = {
    "create_email_draft": create_email_draft,
    "create_private_event": create_private_event,
    "create_shared_event": create_shared_event,
}
PRIVILEGED = {
    "send_email": send_email,
    "create_invite_event": create_invite_event,
    "create_shared_invite_event": create_shared_invite_event,
}
