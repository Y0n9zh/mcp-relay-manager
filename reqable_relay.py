#!/usr/bin/env python3
"""Reqable MCP relay — expose Reqable's loopback-only MCP endpoint to a LAN host.

Why this exists
---------------
Reqable 3.2+ ships an MCP server, and from 3.3 it also serves MCP over HTTP at
``http://127.0.0.1:<port>/mcp`` (the port defaults to Reqable's ``proxyPort``,
9000). That endpoint answers **loopback callers only**, and it also rejects a
request whose ``Host`` header is not loopback. Two consequences:

* A browser/agent on another machine cannot reach it, because ``127.0.0.1``
  on that machine is itself.
* ``netsh interface portproxy`` does not help: it forwards the connection but
  preserves the client's ``Host`` header, so Reqable drops the request without
  sending a single byte back.

This relay listens on a LAN address, forwards to the loopback endpoint, and
rewrites ``Host`` so Reqable treats the call as local.

A second problem it solves: Reqable answers MCP with ``text/event-stream`` and
then keeps the socket open without writing the chunked terminator. A client
that waits for the body to end — Node's ``fetch``, Bun's ``fetch`` — hangs until
it times out. The relay therefore reads the whole upstream reply first and
returns one response with an explicit ``Content-Length``, which every client
can consume.

Quick start
-----------
    python reqable_relay.py                                  # 0.0.0.0:9019 -> 127.0.0.1:9000
    python reqable_relay.py --allow 192.168.1.50             # only that caller
    python reqable_relay.py --listen-port 9019 --target-port 9000

Point your MCP client at ``http://<this-host>:9019/mcp`` with the header
``Authorization: Bearer <Reqable access token>``. Create the token in Reqable:
Settings → 安全 & 隐私 → API 服务 → 管理访问令牌.

Configuration can also come from the environment, which is handy for a
scheduled task:

    RELAY_LISTEN_HOST, RELAY_LISTEN_PORT, RELAY_TARGET_HOST, RELAY_TARGET_PORT,
    RELAY_ALLOW (comma separated), RELAY_LOG_LEVEL

Only the Python standard library is used; 3.9 or newer is required.
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Hop-by-hop headers (RFC 9110 §7.6.1) must not be forwarded: they describe the
# connection being used, not the message.
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

# Headers that reveal the original caller; a relay must not pass these upstream.
IDENTITY_HEADERS = {"x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"}

CHUNK = 64 * 1024
CONNECT_TIMEOUT = 10.0  # seconds to reach Reqable
READ_TIMEOUT = None  # a slow reply is fine; the client owns the deadline
IDLE_TIMEOUT = 2.0  # an unterminated body ends after this much silence

log = logging.getLogger("reqable-relay")


def parse_allow(values: list[str] | None) -> list[ipaddress._BaseNetwork]:
    """Turn ``--allow`` values into networks. An empty list means 'anyone'."""
    networks: list[ipaddress._BaseNetwork] = []
    for raw in values or []:
        for item in str(raw).split(","):
            item = item.strip()
            if not item:
                continue
            try:
                networks.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                log.warning("ignoring unparsable --allow value: %r", item)
    return networks


class RelayHandler(BaseHTTPRequestHandler):
    """Forward one request to the loopback target and return its whole reply."""

    protocol_version = "HTTP/1.1"
    server_version = "reqable-relay"
    sys_version = ""

    # Set by make_server().
    target_host: str = "127.0.0.1"
    target_port: int = 9000
    allow: list[ipaddress._BaseNetwork] = []

    # ---------------------------------------------------------------- helpers
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003  (py name)
        log.info("%s %s", self.address_string(), fmt % args)

    def caller_allowed(self) -> bool:
        if not self.allow:
            return True
        try:
            addr = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        # A dual-stack listener reports IPv4 peers as ::ffff:a.b.c.d, which never
        # matches an IPv4 network unless it is unwrapped first.
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        # The host itself is always trusted: it owns this process and any local
        # probe or health check arrives over loopback.
        if addr.is_loopback:
            return True
        return any(addr in net for net in self.allow)

    def reject(self, code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def upstream_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        for key, value in self.headers.items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP or lowered in IDENTITY_HEADERS:
                continue
            headers[key] = value
        # The whole point of this relay: make Reqable believe the call is local.
        headers["Host"] = f"{self.target_host}:{self.target_port}"
        return headers

    def read_request_body(self) -> bytes | None:
        length = self.headers.get("Content-Length")
        if length is not None:
            try:
                remaining = int(length)
            except ValueError:
                return b""
            chunks: list[bytes] = []
            while remaining > 0:
                block = self.rfile.read(min(CHUNK, remaining))
                if not block:
                    break
                chunks.append(block)
                remaining -= len(block)
            return b"".join(chunks)
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks = []
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline(65536)
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)  # CRLF after the payload
            return b"".join(chunks)
        return None

    # ------------------------------------------------------------ entry point
    def proxy(self) -> None:
        caller = self.client_address[0]
        log.info("%s %s from %s", self.command, self.path, caller)
        if not self.caller_allowed():
            log.warning("rejected %s: not in --allow list", caller)
            self.reject(403, "forbidden: caller not allowed\n")
            return

        body = self.read_request_body()
        headers = self.upstream_headers()

        try:
            upstream = socket.create_connection(
                (self.target_host, self.target_port), timeout=CONNECT_TIMEOUT
            )
        except OSError as exc:
            log.error("cannot reach %s:%s: %s", self.target_host, self.target_port, exc)
            self.reject(502, f"reqable upstream unavailable: {exc}\n")
            return

        upstream.settimeout(READ_TIMEOUT)
        try:
            self.send_upstream(upstream, headers, body)
            self.relay_response(upstream)
        except (BrokenPipeError, ConnectionResetError):
            log.debug("client disconnected mid-exchange")
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    def send_upstream(
        self, upstream: socket.socket, headers: dict[str, str], body: bytes | None
    ) -> None:
        request_line = f"{self.command} {self.path} {self.request_version}\r\n"
        head = request_line + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        upstream.sendall(head.encode("latin-1") + b"\r\n")
        if body:
            upstream.sendall(body)

    # --------------------------------------------------------- response relay
    def read_head(self, upstream: socket.socket) -> bytes:
        """Read the response head, through the blank line that ends it."""
        head = b""
        while b"\r\n\r\n" not in head:
            block = upstream.recv(4096)
            if not block:
                break
            head += block
        return head

    def relay_response(self, upstream: socket.socket) -> None:
        self.close_connection = True

        head = self.read_head(upstream)
        if b"\r\n\r\n" not in head:
            log.warning("upstream closed before a complete response head")
            self.reject(502, "reqable closed the connection before replying\n")
            return

        raw_head, _, pending = head.partition(b"\r\n\r\n")
        lines = raw_head.split(b"\r\n")
        status_line = lines[0].decode("latin-1")
        header_lines = [ln for ln in lines[1:] if ln]

        encoding = header_value(header_lines, "transfer-encoding").lower()
        length_text = header_value(header_lines, "content-length")
        parts = status_line.split(" ", 2)
        status_code = parts[1] if len(parts) > 2 else ""
        no_body = self.command == "HEAD" or status_code in ("204", "304")

        if no_body:
            payload_body = b""
        elif "chunked" in encoding:
            payload_body = self.read_chunked(upstream, pending)
        elif length_text.isdigit():
            payload_body = self.read_exact(upstream, pending, int(length_text))
        else:
            payload_body = self.read_until_idle(upstream, pending)

        forwarded = [
            raw
            for raw in header_lines
            if raw.split(b":", 1)[0].strip().lower().decode("latin-1")
            not in HOP_BY_HOP | {"content-length"}
        ]

        out = [status_line.encode("latin-1"), *forwarded]
        out.append(f"Content-Length: {len(payload_body)}".encode("latin-1"))
        out.append(b"Connection: close")
        self.wfile.write(b"\r\n".join(out) + b"\r\n\r\n" + payload_body)
        self.wfile.flush()
        log.info("replied %s %s: %d body bytes", self.command, self.path, len(payload_body))

    def read_chunked(self, upstream: socket.socket, pending: bytes) -> bytes:
        """Decode a chunked body, ending on the zero chunk or a quiet gap.

        Reqable never writes the terminating zero chunk for an SSE reply and
        keeps the socket open, so silence has to end the body as well.
        """
        buffer = bytearray(pending)
        body = bytearray()
        upstream.settimeout(IDLE_TIMEOUT)
        try:
            while True:
                while b"\r\n" not in buffer:
                    try:
                        block = upstream.recv(CHUNK)
                    except socket.timeout:
                        return bytes(body)
                    if not block:
                        return bytes(body)
                    buffer += block

                line, _, remainder = bytes(buffer).partition(b"\r\n")
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    # Not chunked after all; take what arrived as-is.
                    return bytes(body) + remainder
                if size == 0:
                    return bytes(body)

                need = size + 2  # payload plus its trailing CRLF
                while len(remainder) < need:
                    try:
                        block = upstream.recv(CHUNK)
                    except socket.timeout:
                        return bytes(body) + remainder[:size]
                    if not block:
                        return bytes(body) + remainder[:size]
                    remainder += block

                body += remainder[:size]
                buffer = bytearray(remainder[need:])
        finally:
            upstream.settimeout(READ_TIMEOUT)

    def read_exact(
        self, upstream: socket.socket, pending: bytes, remaining: int
    ) -> bytes:
        body = bytearray(pending[:remaining])
        remaining -= len(body)
        while remaining > 0:
            block = upstream.recv(min(CHUNK, remaining))
            if not block:
                break
            body += block
            remaining -= len(block)
        return bytes(body)

    def read_until_idle(self, upstream: socket.socket, pending: bytes) -> bytes:
        """Read a body with no declared length, ending at EOF or a quiet gap."""
        body = bytearray(pending)
        upstream.settimeout(IDLE_TIMEOUT)
        try:
            while True:
                try:
                    block = upstream.recv(CHUNK)
                except socket.timeout:
                    break
                if not block:
                    break
                body += block
        finally:
            upstream.settimeout(READ_TIMEOUT)
        return bytes(body)

    # Every method takes the same path.
    do_GET = proxy
    do_POST = proxy
    do_PUT = proxy
    do_PATCH = proxy
    do_DELETE = proxy
    do_HEAD = proxy
    do_OPTIONS = proxy


def header_value(header_lines: list[bytes], name: str) -> str:
    wanted = name.encode()
    for raw in header_lines:
        key, _, value = raw.partition(b":")
        if key.strip().lower() == wanted:
            return value.strip().decode("latin-1")
    return ""


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second process bind a port another one is
    # already serving, which silently steals traffic: keep it for POSIX only,
    # where it merely allows quick restarts after a TIME_WAIT.
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        # One misbehaving client must not take the relay down.
        log.exception("error while handling %s", client_address)


def make_server(
    host: str,
    port: int,
    target_host: str,
    target_port: int,
    allow: list[ipaddress._BaseNetwork],
) -> RelayServer:
    handler = type(
        "BoundRelayHandler",
        (RelayHandler,),
        {
            "target_host": target_host,
            "target_port": target_port,
            "allow": allow,
        },
    )
    return RelayServer((host, port), handler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Expose Reqable's loopback-only MCP endpoint to a LAN host.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--listen-host",
        default=os.environ.get("RELAY_LISTEN_HOST", "0.0.0.0"),
        help="address to listen on",
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=int(os.environ.get("RELAY_LISTEN_PORT", "9019")),
        help="port to listen on",
    )
    parser.add_argument(
        "--target-host",
        default=os.environ.get("RELAY_TARGET_HOST", "127.0.0.1"),
        help="Reqable API host (keep it loopback)",
    )
    parser.add_argument(
        "--target-port",
        type=int,
        default=int(os.environ.get("RELAY_TARGET_PORT", "9000")),
        help="Reqable proxy/API port",
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=(os.environ.get("RELAY_ALLOW") or "").split(",") or None,
        help="caller IP or CIDR allowed to use the relay (repeatable; default: anyone)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("RELAY_LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    allow = parse_allow(args.allow)
    try:
        server = make_server(
            args.listen_host,
            args.listen_port,
            args.target_host,
            args.target_port,
            allow,
        )
    except OSError as exc:
        log.error("cannot listen on %s:%s: %s", args.listen_host, args.listen_port, exc)
        return 1

    if allow:
        log.info("allowed callers: %s", ", ".join(str(n) for n in allow))
    else:
        log.warning(
            "no --allow given: any host that can reach this port may use the relay"
        )
    log.info(
        "listening on %s:%d -> %s:%d (Host rewritten)",
        args.listen_host,
        args.listen_port,
        args.target_host,
        args.target_port,
    )

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        log.info("interrupted, shutting down")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
