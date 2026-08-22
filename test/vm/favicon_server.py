#!/usr/bin/env python3
"""Tiny http server for paxmod tests: pages with deterministic, saturated favicons.

Routes:
  /site/<i>/     -> HTML page titled "site <i>" linking /icon/<i>.png
  /icon/<i>.png  -> 16x16 solid-color PNG, hue = i * 137.508 deg (golden angle),
                    s=1, v=1 (fully saturated -- passes iconcolor.js's s>=0.2/v>=0.2 filter)

stdlib only (no PIL). Colors are reproducible so the driver can predict them.
"""
import colorsys
import re
import struct
import sys
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8017
GOLDEN_ANGLE = 137.508


def site_color(i):
    """RGB tuple for site index i (same formula the driver uses)."""
    hue = (i * GOLDEN_ANGLE) % 360.0
    r, g, b = colorsys.hsv_to_rgb(hue / 360.0, 1.0, 1.0)
    return (round(r * 255), round(g * 255), round(b * 255))


def png_solid(rgb, size=16):
    """Minimal solid-color RGB PNG."""
    def chunk(typ, data):
        out = struct.pack('>I', len(data)) + typ + data
        return out + struct.pack('>I', zlib.crc32(typ + data) & 0xffffffff)
    ihdr = struct.pack('>IIBBBBB', size, size, 8, 2, 0, 0, 0)  # 8-bit RGB
    raw = b''.join(b'\x00' + bytes(rgb) * size for _ in range(size))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep stdout clean
        pass

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        m = re.match(r'^/site/(\d+)/?$', self.path)
        if m:
            i = int(m.group(1))
            html = ('<!doctype html><html><head><meta charset="utf-8">'
                    f'<title>site {i}</title>'
                    f'<link rel="icon" type="image/png" href="/icon/{i}.png">'
                    f'</head><body><h1>site {i}</h1></body></html>').encode()
            self._send(200, 'text/html; charset=utf-8', html)
            return
        m = re.match(r'^/icon/(\d+)\.png$', self.path)
        if m:
            self._send(200, 'image/png', png_solid(site_color(int(m.group(1)))))
            return
        self._send(404, 'text/plain', b'not found')


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()
