"""A tiny HTTP service used to exercise localvm (Python standard library only)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get('PORT', '9010'))


def route(path: str) -> tuple[int, dict]:
    url = urlparse(path)
    if url.path == '/health':
        return 200, {'status': 'ok'}
    if url.path == '/hello':
        name = parse_qs(url.query).get('name', ['world'])[0][:64]
        return 200, {'message': f'Hello, {name}!'}
    return 404, {'error': 'not found'}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = route(self.path)
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
