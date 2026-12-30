"""Loopback only. No credential-bearing proxy or generic upstream request route."""

import json
import logging
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import approvals
import energy
import everyday
import library_api
import mail
import notes
import privileged
import tasks
import watches
from common import ApiError, need

ACTIONS = {}
for module in (energy, everyday, library_api, mail, notes, tasks, watches):
    if module.ACTIONS.keys() & (ACTIONS.keys() | privileged.ACTIONS.keys()):
        raise RuntimeError('Conflicting bridge action')
    ACTIONS.update(module.ACTIONS)


def dispatch(path, body):
    action = path.removeprefix('/do/')
    if not path.startswith('/do/') or (action not in ACTIONS and action not in privileged.ACTIONS):
        raise ApiError(403, 'Unknown action')
    try:
        args = json.loads(body.decode('utf-8'))
        # Reject non-finite numbers and unpaired surrogates before an upstream call.
        json.dumps(args, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise ApiError(400, 'Expected UTF-8 JSON') from None
    need(isinstance(args, dict), 'Expected a JSON object')
    if action in privileged.ACTIONS:
        return 202, approvals.propose(action, args)
    return 200, ACTIONS[action](args)


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        # Don't record raw request lines or headers. Caddy has status and timing.
        pass

    def reply(self, status, result):
        body = json.dumps(result, allow_nan=False).encode() + b'\n'
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/healthz':
            self.reply(200, {'status': 'ok'})
        else:
            self.reply(403, {'error': 'POST required'})

    def do_POST(self):
        try:
            size = self.headers.get('Content-Length', '')
            need(self.headers.get_content_type() == 'application/json', 'JSON required')
            need(not self.headers.get('Transfer-Encoding') and size.isdecimal() and len(size) <= 5
                 and 0 < int(size) <= 65536, 'Expected a body of up to 64 KiB')
            body = self.rfile.read(int(size))
            need(len(body) == int(size), 'Incomplete request')
            status, result = dispatch(self.path, body)
        except ApiError as error:
            status, result = error.status, {'error': error.message}
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as error:
            logging.error('Unexpected upstream data: %s', type(error).__name__)
            status, result = 502, {'error': 'Unexpected upstream response. Check before retrying.'}
        self.reply(status, result)


if __name__ == '__main__':
    # As PID 1 the default SIGTERM disposition doesn't stop this process.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = ThreadingHTTPServer(('127.0.0.1', 8091), Handler)
    for worker in (approvals, watches):
        threading.Thread(target=worker.run, daemon=True).start()
    server.serve_forever()
