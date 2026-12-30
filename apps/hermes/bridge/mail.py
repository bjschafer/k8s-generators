"""Fastmail writes: drafts and events for Hermes, sending for approval.

ACTIONS emails nobody: drafts, events without attendees on his calendar or
Shared, whose members do see them, and changes to events made here. PRIVILEGED
sends mail or invitations, or changes any other event, and is run by the
approval bot alone. Every value that leaves the account is in `args`, apart
from the fixed sender and calendar, so what gets approved is what gets sent.
Events are changed by title and start rather than UID, so the approval names
something he can recognize.

Fastmail has no draft-only token and no invite-free app password, so these
limits are enforced here. Calendars are CalDAV only; there is no JMAP API yet.
"""

import base64
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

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
PROPERTY = re.compile(r'([\w-]+)((?:"[^"]*"|[^":])*):(.*)', re.DOTALL)
ICS_TIME = re.compile(r"(\d{4})(\d\d)(\d\d)(?:T(\d\d)(\d\d)(\d\d)(Z?))?")
EVENT_QUERY = """<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:prop><d:getetag/><c:calendar-data/></d:prop>
<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
<c:time-range start="{:%Y%m%d}T000000Z" end="{:%Y%m%d}T000000Z"/>
</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"""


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


def _moment(value):
    """A date for all-day events, otherwise a UTC datetime."""
    need(
        isinstance(value, str) and (DATE.fullmatch(value) or DATE_TIME.fullmatch(value)),
        "start and end must both be YYYY-MM-DD, or both like 2030-01-31T15:00-06:00",
    )
    try:
        if DATE.fullmatch(value):
            moment = date.fromisoformat(value)
        else:
            moment = datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ApiError(400, "start or end is not a real date") from None
    need(1900 <= moment.year < 2200, "start or end is not a plausible year")
    return moment


def _times(args):
    """The DTSTART and DTEND lines. All-day end dates are inclusive here."""
    first, last = _moment(args["start"]), _moment(args["end"])
    need(type(first) is type(last), "start and end must both be dates, or both have a time")
    if not isinstance(first, datetime):
        need(first <= last, "end is before start")
        after = last + timedelta(days=1)
        return [f"DTSTART;VALUE=DATE:{first:%Y%m%d}", f"DTEND;VALUE=DATE:{after:%Y%m%d}"]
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


def _details(args, description_limit):
    details = []
    if "title" in args:
        details.append(f"SUMMARY:{_escape(_text(args, 'title', 200))}")
    if "location" in args:
        details.append(f"LOCATION:{_escape(_text(args, 'location', 200))}")
    if "description" in args:
        description = _text(args, "description", description_limit, multiline=True)
        details.append(f"DESCRIPTION:{_escape(description)}")
    return details


def _calendar(shared, password_name):
    """The calendar's URL, and the header that authorizes requests to it."""
    key = "FASTMAIL_SHARED_CALENDAR_URL" if shared else "FASTMAIL_CALENDAR_URL"
    calendar = env(key)
    if not re.fullmatch(re.escape(CALDAV_PREFIX) + r"[^?#]+/", calendar) or "/../" in calendar:
        raise ApiError(503, f"{key} must be a Fastmail calendar URL ending in /")
    credentials = f"{env('FASTMAIL_ADDRESS')}:{env(password_name)}".encode()
    return calendar, {"Authorization": f"Basic {base64.b64encode(credentials).decode()}"}


def _ics(lines):
    return "".join(_fold(line) + "\r\n" for line in lines).encode()


def _put_event(args, password_name, description_limit, attendees, *, shared=False):
    times = _times(args)
    details = _details(args, description_limit)

    calendar, authorization = _calendar(shared, password_name)
    if attendees:
        # Fastmail emails the invitations itself when this is saved (RFC 6638).
        details.append(f"ORGANIZER:mailto:{env('FASTMAIL_ADDRESS')}")
        details += [
            f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}"
            for attendee in attendees
        ]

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
    try:
        request(
            f"{calendar}{uid}.ics",
            method="PUT",
            headers={
                **authorization,
                "Content-Type": "text/calendar; charset=utf-8",
                "If-None-Match": "*",
            },
            data=_ics(lines),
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


def _event_properties(lines):
    """(name, parameters, value, line number) of the event's own properties, not its alarms'."""
    path = []
    for number, line in enumerate(lines):
        match = PROPERTY.fullmatch(line)
        if not match:
            continue
        name, parameters, value = match[1].upper(), match[2], match[3]
        if name == "BEGIN":
            path.append(value.upper())
        elif name == "END":
            path.pop()
        elif path == ["VCALENDAR", "VEVENT"]:
            yield name, parameters, value, number


def _ics_moment(parameters, value):
    """Like _moment, or None if the time zone isn't one that can be looked up."""
    match = ICS_TIME.fullmatch(value)
    if not match:
        return None
    *parts, utc = match.groups()
    if parts[3] is None:
        return date(*map(int, parts[:3]))
    zone = re.search(r';TZID="?([^;"]+)', parameters, re.IGNORECASE)
    try:
        tzinfo = timezone.utc if utc else ZoneInfo(zone[1]) if zone else None
    except (KeyError, ValueError, OSError):
        return None
    if tzinfo is None:
        return None
    return datetime(*map(int, parts), tzinfo=tzinfo).astimezone(timezone.utc)


def _find_event(args, *, own):
    """The one event with this title and start: its URL, headers for changing it, and lines."""
    name, title, start = args["calendar"], args["title"], _moment(args["start"])
    need(name in ("Calendar", "Shared"), "calendar must be Calendar or Shared")
    need(isinstance(title, str) and title.strip(), "title must be the event's current title")
    calendar, authorization = _calendar(name == "Shared", "FASTMAIL_CALDAV_PASSWORD")
    # Wide enough that no time zone puts the event outside it.
    window = start - timedelta(days=1), start + timedelta(days=2)
    found = request(
        calendar,
        method="REPORT",
        headers={**authorization, "Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
        data=EVENT_QUERY.format(*window).encode(),
        timeout=30,
        raw=True,
    )
    try:
        responses = ElementTree.fromstring(found).findall("{DAV:}response")
    except ElementTree.ParseError:
        raise ApiError(502, "Fastmail returned an unreadable calendar") from None

    matches, unsupported = [], None
    for response in responses:
        data = response.findtext(".//{urn:ietf:params:xml:ns:caldav}calendar-data") or ""
        lines = [line for line in re.split(r"\r?\n", re.sub(r"\r?\n[ \t]", "", data)) if line]
        event = {key: (parameters, value) for key, parameters, value, _ in _event_properties(lines)}
        summary = re.sub(
            r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], event.get("SUMMARY", ("", ""))[1]
        )
        if summary.strip() != title.strip():
            continue
        if event.keys() & {"RRULE", "RDATE", "RECURRENCE-ID"} or lines.count("BEGIN:VEVENT") != 1:
            unsupported = "That event repeats, so it has to be changed in Fastmail"
            continue
        moment = _ics_moment(*event["DTSTART"])
        if moment is None:
            unsupported = "That event's time zone isn't readable, so change it in Fastmail"
        elif moment == start:
            matches.append((response, lines, event))
    if len(matches) > 1:
        raise ApiError(409, "More than one event has that title and start; change it in Fastmail")
    if not matches:
        raise ApiError(
            409 if unsupported else 404,
            unsupported or f"No event on {name} has exactly that title and start",
        )

    response, lines, event = matches[0]
    # Fastmail would email them about the change.
    if event.keys() & {"ATTENDEE", "ORGANIZER"}:
        raise ApiError(409, "That event has guests, so it has to be changed in Fastmail")
    file = response.findtext("{DAV:}href", "").strip().rsplit("/", 1)[-1]
    etag = response.findtext(".//{DAV:}getetag", "").strip()
    need_upstream(file and etag, "Fastmail didn't identify the event")
    uid = event["UID"][1]
    if own and not (re.fullmatch(r"hermes-[0-9a-f]{40}", uid) and file == f"{uid}.ics"):
        raise ApiError(
            409, "Hermes didn't create that event; update_event and delete_event need approval"
        )
    return calendar + file, {**authorization, "If-Match": etag}, lines


def _write_event(url, **kwargs):
    try:
        request(url, timeout=30, raw=True, **kwargs)
    except ApiError as error:
        if error.status != 412:
            raise
        raise ApiError(409, "The event changed in the meantime; look at it again") from None


def _update_event(args, *, own):
    _keys(args, ("calendar", "title", "start", "changes"))
    changes = args["changes"]
    _keys(changes, (), ("title", "start", "end", "location", "description"))
    need(changes, "changes is empty")
    need(("start" in changes) == ("end" in changes), "Moving an event needs both start and end")
    cleared = {key for key in ("location", "description") if key in changes and changes[key] is None}
    added = _details({k: v for k, v in changes.items() if k not in cleared}, MAX_DRAFT_BODY)
    # Includes the other forms of a value that clients would keep showing.
    replaced = {"DTSTAMP", "LAST-MODIFIED", "SEQUENCE"}
    if "title" in changes:
        replaced.add("SUMMARY")
    if "start" in changes:
        added += _times(changes)
        replaced |= {"DTSTART", "DTEND", "DURATION"}
    if "location" in changes:
        replaced |= {"LOCATION", "GEO", "X-APPLE-STRUCTURED-LOCATION"}
    if "description" in changes:
        replaced |= {"DESCRIPTION", "STYLED-DESCRIPTION", "X-ALT-DESC"}

    url, headers, lines = _find_event(args, own=own)
    dropped, sequence = set(), 0
    for name, _, value, number in _event_properties(lines):
        if name == "SEQUENCE":
            sequence = int(value)
        if name in replaced:
            dropped.add(number)
    now = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    added += [f"DTSTAMP:{now}", f"LAST-MODIFIED:{now}", f"SEQUENCE:{sequence + 1}"]
    kept = [line for number, line in enumerate(lines) if number not in dropped]
    top = kept.index("BEGIN:VEVENT") + 1
    _write_event(
        url,
        method="PUT",
        headers={**headers, "Content-Type": "text/calendar; charset=utf-8"},
        data=_ics([*kept[:top], *added, *kept[top:]]),
    )
    return {"updated": True, "calendar": args["calendar"], "changed": sorted(changes)}


def _delete_event(args, *, own):
    _keys(args, ("calendar", "title", "start"))
    url, headers, _ = _find_event(args, own=own)
    _write_event(url, method="DELETE", headers=headers)
    return {"deleted": True, "calendar": args["calendar"], "title": args["title"]}


def update_own_event(args):
    return _update_event(args, own=True)


def delete_own_event(args):
    return _delete_event(args, own=True)


def update_event(args):
    return _update_event(args, own=False)


def delete_event(args):
    return _delete_event(args, own=False)


ACTIONS = {
    "create_email_draft": create_email_draft,
    "create_private_event": create_private_event,
    "create_shared_event": create_shared_event,
    "update_own_event": update_own_event,
    "delete_own_event": delete_own_event,
}
PRIVILEGED = {
    "send_email": send_email,
    "create_invite_event": create_invite_event,
    "create_shared_invite_event": create_shared_invite_event,
    "update_event": update_event,
    "delete_event": delete_event,
}
