"""The bridge never forwards Telegram-supplied headers, upstream errors or redirects."""

import json
import os
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def need(condition, message):
    if not condition:
        raise ApiError(400, message)


def env(name):
    value = os.environ.get(name, '').strip()
    if not value or value == 'unset':
        raise ApiError(503, f'{name} is not configured')
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_client = build_opener(NoRedirect())
_MAX_BYTES = 16 * 1024 * 1024


def request(url, *, method='GET', headers=None, data=None, timeout=12, raw=False):
    headers = dict(headers or {})
    if isinstance(data, (dict, list)):
        headers.setdefault('Content-Type', 'application/json')
        data = json.dumps(data, allow_nan=False).encode()
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with _client.open(req, timeout=timeout) as response:
            body = response.read(_MAX_BYTES + 1)
        if len(body) > _MAX_BYTES:
            raise ApiError(502, 'Upstream response too large')
        if raw:
            return body
        return json.loads(body) if body.strip() else None
    except HTTPError as exc:
        exc.close()
        raise ApiError(exc.code if 400 <= exc.code <= 599 else 502,
                       f'Upstream HTTP {exc.code}') from None
    except (OSError, HTTPException, ValueError, RecursionError):
        raise ApiError(502, 'Upstream unavailable or invalid response; check state before retrying') from None
