#!/usr/bin/env python3
"""
flow_upload_bridge.py — Temporary read-only localhost static file bridge for Google Flow uploads.

Binds strictly to 127.0.0.1:18765 (loopback only by default) and serves ONLY the specified
inputs/ directory with full CORS + Chrome Private Network Access (PNA) preflight support:
  - Access-Control-Allow-Origin: *
  - Access-Control-Allow-Private-Network: true
  - Clean OPTIONS 204 preflight handling
  - Read-only GET/HEAD/OPTIONS enforcement & strict path-traversal containment
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import sys
import urllib.parse
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List, Optional


ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".avif"}


class FlowReadOnlyBridgeHandler(BaseHTTPRequestHandler):
    server_version = "FlowUploadBridge/1.0"

    def __init__(self, *args, root_dir: Path, **kwargs):
        self.root_dir = root_dir.resolve()
        super().__init__(*args, **kwargs)

    def _send_cors_and_pna_headers(self) -> None:
        req_origin = self.headers.get("Origin")
        if req_origin:
            self.send_header("Access-Control-Allow-Origin", req_origin)
            self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")

        req_headers = self.headers.get("Access-Control-Request-Headers")
        allow_headers = req_headers if req_headers else "Content-Type, Range, Cache-Control, Accept"

        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", allow_headers)
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")

    def _send_json(self, status: int, payload: dict, head_only: bool = False) -> None:
        raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        self.send_response(status)
        self._send_cors_and_pna_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if not head_only:
            self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_and_pna_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        self._serve_read_only(head_only=True)

    def do_GET(self) -> None:
        self._serve_read_only(head_only=False)

    def do_POST(self) -> None:
        self._reject_mutation()

    def do_PUT(self) -> None:
        self._reject_mutation()

    def do_DELETE(self) -> None:
        self._reject_mutation()

    def do_PATCH(self) -> None:
        self._reject_mutation()

    def _reject_mutation(self) -> None:
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "Read-only bridge: mutating HTTP methods are disabled."},
        )

    def _serve_read_only(self, head_only: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        rel_raw = urllib.parse.unquote(parsed.path).lstrip("/")

        if rel_raw in ("", "manifest.json", "healthz"):
            files = sorted(
                p.name
                for p in self.root_dir.iterdir()
                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in ALLOWED_IMAGE_EXTS
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "root_dir": str(self.root_dir),
                    "files": files,
                },
                head_only=head_only,
            )
            return

        candidate = (self.root_dir / rel_raw).resolve()
        try:
            candidate.relative_to(self.root_dir)
        except ValueError:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Directory traversal outside inputs/ root is forbidden."},
                head_only=head_only,
            )
            return

        if not candidate.is_file() or candidate.name.startswith("."):
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": f"File not found in inputs/: {rel_raw}"},
                head_only=head_only,
            )
            return

        if candidate.suffix.lower() not in ALLOWED_IMAGE_EXTS:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": f"Extension not permitted by bridge: {candidate.suffix}"},
                head_only=head_only,
            )
            return

        ctype, _ = mimetypes.guess_type(str(candidate))
        if not ctype:
            ctype = "application/octet-stream"

        data = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self._send_cors_and_pna_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head_only:
            self.wfile.write(data)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start temporary read-only CORS + Private-Network-Access HTTP file bridge for Google Flow."
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path("inputs"),
        help="Read-only directory containing first-frame images (default: ./inputs)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback address to bind (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=18765,
        help="TCP port to bind (default: 18765)",
    )
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Override loopback-only safety check (not recommended)",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if not args.allow_non_loopback:
        try:
            addr = ipaddress.ip_address(args.host)
            is_loopback = addr.is_loopback
        except ValueError:
            is_loopback = args.host == "localhost"
        if not is_loopback:
            print(
                f"ERROR: Refusing to bind non-loopback host '{args.host}' without --allow-non-loopback.",
                file=sys.stderr,
            )
            return 1

    root_dir = args.dir.resolve()
    if not root_dir.is_dir():
        print(f"ERROR: Inputs directory does not exist: {root_dir}", file=sys.stderr)
        return 1

    mimetypes.add_type("image/webp", ".webp")
    mimetypes.add_type("image/avif", ".avif")

    handler_cls = partial(FlowReadOnlyBridgeHandler, root_dir=root_dir)
    httpd = ThreadingHTTPServer((args.host, args.port), handler_cls)

    print(
        f"[flow_upload_bridge] Serving read-only inputs from {root_dir} "
        f"at http://{args.host}:{args.port}/ (CORS + PNA enabled). Press Ctrl+C to stop.",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[flow_upload_bridge] Shutting down cleanly.", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
