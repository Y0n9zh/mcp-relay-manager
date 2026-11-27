#!/usr/bin/env python3
"""MCP Relay Manager — run several loopback-only MCP servers side by side.

Why this exists
---------------
Reqable and Yakit (and most desktop tools) expose their MCP endpoint on
``127.0.0.1`` only. A console or agent on another machine cannot reach it,
because ``127.0.0.1`` on that machine is itself, and ``netsh portproxy`` does not
help: it forwards the connection but keeps the client's ``Host`` header, which
these servers reject — silently, without sending a byte back.

This tool runs one relay per configured MCP server:

    LAN client ──► 0.0.0.0:<listen_port> ──► 127.0.0.1:<target_port>

Each relay rewrites ``Host`` to the loopback target, strips hop-by-hop headers,
and reads the whole upstream reply before answering, so that a client which
waits for a body boundary still gets one (Reqable answers MCP over SSE and then
leaves the socket open without the chunked terminator).

The GUI lets you keep several of them running at once, each with its own listen
address, port and caller allow-list. Configuration lives in ``relays.json`` next
to this script.

Requirements: Python 3.9+ with Tkinter (bundled with the python.org installer).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

try:  # the tray helper is Windows-only; the GUI works without it
    from tray import TrayIcon
except Exception:  # noqa: BLE001
    TrayIcon = None

APP_TITLE = "MCP Relay Manager"
CONFIG_NAME = "relays.json"
LOG_NAME = "relays.log"
LOG_MAX_BYTES = 2 * 1024 * 1024  # rotate relays.log past this size
AUTO_CHECK_MS = 20_000  # how often the status columns refresh on their own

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
IDENTITY_HEADERS = {"x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"}

CHUNK = 64 * 1024
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = None
IDLE_TIMEOUT = 2.0

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, CONFIG_NAME)
LOG_PATH = os.path.join(BASE_DIR, LOG_NAME)

DEFAULT_RELAYS = [
    {
        "name": "Reqable",
        "listen_host": "0.0.0.0",
        "listen_port": 9019,
        "target_host": "127.0.0.1",
        "target_port": 9000,
        "allow": "",
    },
    {
        "name": "Yakit",
        "listen_host": "0.0.0.0",
        "listen_port": 9020,
        "target_host": "127.0.0.1",
        "target_port": 11432,
        "allow": "",
    },
]

log_queue: "queue.Queue[tuple[str, str, float]]" = queue.Queue()
ui_queue: "queue.Queue[tuple[str, dict]]" = queue.Queue()


def log_line(name: str, text: str) -> None:
    log_queue.put((name, text, time.time()))


def post_check(name: str, result: dict) -> None:
    ui_queue.put((name, result))


LOG_REPEAT_WINDOW = 5.0  # identical requests closer than this are folded into one line
_repeat_lock = threading.Lock()
_repeat_state: dict[tuple, list] = {}


def log_request_log(relay: str, method: str, path: str, code: int,
                    size: int, caller: str) -> None:
    """Log a forwarded request, folding bursts of identical ones.

    An SSE client that sees its stream end immediately reconnects in a tight
    loop; without folding, one such client can write thousands of identical
    lines an hour and bury everything else.
    """
    key = (relay, method, path, code, caller)
    now = time.time()
    with _repeat_lock:
        state = _repeat_state.get(key)
        if state and now - state[0] < LOG_REPEAT_WINDOW:
            state[1] += 1
            return
        suppressed = state[1] if state else 0
        _repeat_state[key] = [now, 0]
        if len(_repeat_state) > 500:
            _repeat_state.clear()
            _repeat_state[key] = [now, 0]

    text = f"{method} {path} → {code} ({size}B, 来自 {caller})"
    if suppressed:
        text += f"，另有 {suppressed} 次相同请求（已折叠）"
    log_line(relay, text)


# --------------------------------------------------------------------------- core
class RelayHandler(BaseHTTPRequestHandler):
    """Forward one request to the loopback target and return its whole reply."""

    protocol_version = "HTTP/1.1"
    server_version = "mcp-relay"
    sys_version = ""

    target_host = "127.0.0.1"
    target_port = 9000
    allow: list[ipaddress._BaseNetwork] = []
    relay_name = "relay"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # request logging is done explicitly in proxy()

    # ---- helpers
    def caller_allowed(self) -> bool:
        if not self.allow:
            return True
        try:
            addr = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        # Dual-stack listeners report IPv4 peers as ::ffff:a.b.c.d.
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        # The host itself is always trusted: it owns this process, and the
        # built-in handshake probe connects over loopback.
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
        headers["Host"] = f"{self.target_host}:{self.target_port}"
        return headers

    def read_request_body(self) -> bytes | None:
        length = self.headers.get("Content-Length")
        if length is not None:
            try:
                remaining = int(length)
            except ValueError:
                return b""
            out: list[bytes] = []
            while remaining > 0:
                block = self.rfile.read(min(CHUNK, remaining))
                if not block:
                    break
                out.append(block)
                remaining -= len(block)
            return b"".join(out)
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = []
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
                out.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(out)
        return None

    # ---- request path
    def proxy(self) -> None:
        caller = self.client_address[0]
        if not self.caller_allowed():
            log_line(self.relay_name, f"拒绝 {caller}：不在允许列表")
            self.reject(403, "forbidden: caller not allowed\n")
            return

        body = self.read_request_body()
        headers = self.upstream_headers()
        try:
            upstream = socket.create_connection(
                (self.target_host, self.target_port), timeout=CONNECT_TIMEOUT
            )
        except OSError as exc:
            log_line(self.relay_name, f"无法连接目标 {self.target_host}:{self.target_port} — {exc}")
            self.reject(502, f"upstream unavailable: {exc}\n")
            return

        upstream.settimeout(READ_TIMEOUT)
        try:
            req = f"{self.command} {self.path} {self.request_version}\r\n"
            req += "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
            upstream.sendall(req.encode("latin-1"))
            if body:
                upstream.sendall(body)
            self.relay_response(upstream)
        except (BrokenPipeError, ConnectionResetError):
            log_line(self.relay_name, "客户端提前断开")
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    # ---- response path
    def read_head(self, upstream: socket.socket) -> bytes:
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
            log_line(self.relay_name, "目标在返回响应头前关闭了连接")
            self.reject(502, "upstream closed before replying\n")
            return

        raw_head, _, pending = head.partition(b"\r\n\r\n")
        lines = raw_head.split(b"\r\n")
        status_line = lines[0].decode("latin-1")
        header_lines = [ln for ln in lines[1:] if ln]

        encoding = header_value(header_lines, "transfer-encoding").lower()
        length_text = header_value(header_lines, "content-length")
        parts = status_line.split(" ", 2)
        code = parts[1] if len(parts) > 2 else ""
        no_body = self.command == "HEAD" or code in ("204", "304")

        if no_body:
            payload = b""
        elif "chunked" in encoding:
            payload = self.read_chunked(upstream, pending)
        elif length_text.isdigit():
            payload = self.read_exact(upstream, pending, int(length_text))
        else:
            payload = self.read_until_idle(upstream, pending)

        forwarded = [
            raw
            for raw in header_lines
            if raw.split(b":", 1)[0].strip().lower().decode("latin-1")
            not in HOP_BY_HOP | {"content-length"}
        ]
        out = [status_line.encode("latin-1"), *forwarded]
        out.append(f"Content-Length: {len(payload)}".encode("latin-1"))
        out.append(b"Connection: close")
        self.wfile.write(b"\r\n".join(out) + b"\r\n\r\n" + payload)
        self.wfile.flush()
        log_request_log(self.relay_name, self.command, self.path, code, len(payload), caller_text(self.client_address[0]))

    def read_chunked(self, upstream: socket.socket, pending: bytes) -> bytes:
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
                    return bytes(body) + remainder
                if size == 0:
                    return bytes(body)
                need = size + 2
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

    def read_exact(self, upstream: socket.socket, pending: bytes, remaining: int) -> bytes:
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


def caller_text(raw: str) -> str:
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return str(addr.ipv4_mapped)
    return raw


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second process bind a port another one is
    # already serving, which silently steals traffic: keep it for POSIX only,
    # where it merely allows quick restarts after a TIME_WAIT.
    allow_reuse_address = os.name != "nt"


class RelayInstance:
    """One configured relay, startable and stoppable at runtime."""

    def __init__(self, config: dict):
        self.config = config
        self.server: RelayServer | None = None
        self.thread: threading.Thread | None = None
        self.error: str | None = None

    # -- config accessors
    @property
    def name(self) -> str:
        return self.config.get("name") or "relay"

    @property
    def listen_port(self) -> int:
        return int(self.config.get("listen_port") or 0)

    @property
    def running(self) -> bool:
        return self.server is not None and self.thread is not None and self.thread.is_alive()

    def describe_listen(self) -> str:
        return f"{self.config.get('listen_host', '0.0.0.0')}:{self.listen_port}"

    def describe_target(self) -> str:
        return f"{self.config.get('target_host', '127.0.0.1')}:{self.config.get('target_port')}"

    def describe_allow(self) -> str:
        allow = (self.config.get("allow") or "").strip()
        return allow or "任何人"

    # -- lifecycle
    def start(self) -> bool:
        if self.running:
            return True
        self.error = None
        listen_host = self.config.get("listen_host", "0.0.0.0")
        if not listen_port_free(listen_host, self.listen_port):
            owner = port_owner(self.listen_port)
            self.error = f"端口 {self.listen_port} 已被占用" + (f"（{owner}）" if owner else "")
            log_line(self.name, self.error)
            return False
        allow = parse_allow(self.config.get("allow") or "")
        handler = type(
            "BoundHandler",
            (RelayHandler,),
            {
                "target_host": self.config.get("target_host", "127.0.0.1"),
                "target_port": int(self.config.get("target_port") or 0),
                "allow": allow,
                "relay_name": self.name,
            },
        )
        try:
            server = RelayServer(
                (self.config.get("listen_host", "0.0.0.0"), self.listen_port), handler
            )
        except OSError as exc:
            self.error = str(exc)
            log_line(self.name, f"启动失败：{exc}")
            return False

        server.timeout = 0.5
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        log_line(
            self.name,
            f"已启动 {self.describe_listen()} → {self.describe_target()}"
            f"（允许：{self.describe_allow()}）",
        )
        return True

    def stop(self) -> None:
        server, thread = self.server, self.thread
        self.server = None
        self.thread = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001 - shutdown must never raise
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        log_line(self.name, "已停止")


def parse_allow(raw: str) -> list[ipaddress._BaseNetwork]:
    networks: list[ipaddress._BaseNetwork] = []
    for item in str(raw or "").replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        networks.append(ipaddress.ip_network(item, strict=False))
    return networks


# ------------------------------------------------------------------ diagnostics
def listen_port_free(host: str, port: int) -> bool:
    """True when nothing already serves ``host:port`` on this machine.

    Binding alone is not enough on Windows: a process bound to 127.0.0.1 only
    still lets a wildcard bind succeed, so the loopback address is probed too.
    """
    family = socket.AF_INET
    probe_host = host or "0.0.0.0"
    if probe_host in ("::", "[::]"):
        family = socket.AF_INET6
        probe_host = "::"
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        # Windows: SO_REUSEADDR would let us bind a port in use, so never set it.
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((probe_host, port))
    except OSError:
        return False
    finally:
        sock.close()

    # Wildcard/other-interface bind succeeded; a loopback-only listener may
    # still own the port, which is exactly how Reqable and Yakit bind.
    for candidate in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((candidate, port), timeout=0.4):
                return False
        except OSError:
            continue
    return True


def port_owner(port: int) -> str:
    """Best-effort 'pid name' of the process listening on ``port``."""
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=6
            ).stdout
            pid = None
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
                    pid = parts[4]
                    break
            if not pid:
                return ""
            tasks = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=6,
            ).stdout.strip()
            name = tasks.split('","')[0].strip('"') if tasks else ""
            return f"{name} (PID {pid})".strip()
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=6).stdout
        for line in out.splitlines():
            if re.search(rf":{port}\s", line) and "users:" in line:
                match = re.search(r'users:\(\("([^"]+)"', line)
                return match.group(1) if match else "未知进程"
        return ""
    except Exception:  # noqa: BLE001 - diagnostics must never break the UI
        return ""


def check_listen(host: str, port: int) -> tuple[bool, str]:
    if not 1 <= int(port) <= 65535:
        return False, "端口非法"
    if listen_port_free(host, port):
        return True, "空闲"
    owner = port_owner(int(port))
    return False, f"占用：{owner}" if owner else "占用"


def check_target(host: str, port: int, timeout: float = 2.5) -> tuple[bool, str]:
    if not host:
        return False, "未填写"
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, "可达"
    except socket.timeout:
        return False, "超时"
    except socket.gaierror:
        return False, "域名解析失败"
    except ConnectionRefusedError:
        return False, "拒绝连接"
    except OSError as exc:
        return False, f"不可达（{exc.errno or exc}）"


# ------------------------------------------------------------------ firewall
FIREWALL_RULE_PREFIX = "MCP Relay Manager"


def firewall_state() -> str:
    """Return "on", "off" or "unknown" for the host firewall.

    Checking rules on a machine whose firewall is switched off is pointless
    noise, so the state is read first.
    """
    if os.name != "nt":
        return "unknown"
    try:
        raw = subprocess.run(
            ["netsh", "advfirewall", "show", "allprofiles", "state"],
            capture_output=True,
            timeout=8,
        ).stdout
    except Exception:  # noqa: BLE001
        return "unknown"
    text = (raw or b"").decode("utf-8", "replace")

    states: list[str] = []
    for line in text.splitlines():
        stripped = line.replace("\u3000", " ").strip()
        if not stripped:
            continue
        if ":" in stripped:
            key, _, value = stripped.partition(":")
        else:
            # "State                                 OFF" has no colon, unlike the
            # rule listing, so fall back to splitting on the first run of spaces.
            parts = stripped.split(None, 1)
            if len(parts) < 2:
                continue
            key, value = parts[0], parts[1]
        if key.strip().lower() not in ("state", "状态"):
            continue
        states.append(value.strip().lower().replace(" ", ""))

    if not states:
        return "unknown"
    if all(value in ("off", "关闭", "停用") for value in states):
        return "off"
    if any(value in ("on", "启用", "开启") for value in states):
        return "on"
    return "unknown"


class FirewallCoverage:
    """Which local ports have an enabled inbound allow rule."""

    def __init__(self, ok: bool = True):
        self.ok = ok
        self.any_port = False
        self.ports: set[int] = set()
        self.ranges: list[tuple[int, int]] = []

    def covers(self, port: int) -> bool:
        if not self.ok:
            return False
        if self.any_port or port in self.ports:
            return True
        return any(start <= port <= end for start, end in self.ranges)


def _parse_netsh_rules(text: str) -> FirewallCoverage:
    """Parse ``netsh advfirewall ... show rule`` output.

    The field labels follow the system UI language — an English console prints
    "Enabled/LocalPort/Action" while a localized host prints "已启用/本地端口/操作" —
    so both spellings are matched. Values may also carry full-width spaces.
    """

    def norm(value: str) -> str:
        return value.replace("\u3000", " ").strip()

    def field_name(raw: str) -> str | None:
        key = norm(raw).lower()
        if key in ("enabled", "已启用"):
            return "enabled"
        if key in ("action", "操作"):
            return "action"
        if key in ("localport", "本地端口"):
            return "localport"
        return None

    rules: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        stripped = norm(line)
        if not stripped:
            continue
        if stripped.startswith("Rule Name") or stripped.startswith("规则名称"):
            if current:
                rules.append(current)
            current = {}
            continue
        if set(stripped) <= {"-"}:
            continue
        if ":" in stripped:
            key, _, value = stripped.partition(":")
            name = field_name(key)
            if name:
                current[name] = norm(value)
    if current:
        rules.append(current)

    coverage = FirewallCoverage(ok=True)
    for rule in rules:
        if rule.get("enabled", "").lower() not in ("yes", "是", "true"):
            continue
        if rule.get("action", "").lower() not in ("allow", "允许"):
            continue
        raw = rule.get("localport", "")
        for part in (norm(p) for p in raw.split(",")):
            if not part:
                continue
            low = part.lower()
            if low in ("any", "任何"):
                coverage.any_port = True
            elif part.isdigit():
                coverage.ports.add(int(part))
            elif "-" in part:
                left, _, right = part.partition("-")
                if left.strip().isdigit() and right.strip().isdigit():
                    coverage.ranges.append((int(left), int(right)))
                else:
                    coverage.any_port = True
    return coverage


def scan_inbound_firewall(timeout: float = 8.0) -> FirewallCoverage:
    """Read enabled inbound allow rules so the GUI can warn about blocked ports.

    ``netsh`` lists every rule in well under a second; the PowerShell
    firewall cmdlets take minutes because each port filter triggers another
    rule lookup, so they are deliberately avoided here.
    """
    if os.name != "nt":
        return FirewallCoverage(ok=False)
    try:
        result = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=all", "dir=in"],
            capture_output=True,
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001
        return FirewallCoverage(ok=False)
    text = (result.stdout or b"").decode("utf-8", "replace")
    if not text.strip():
        return FirewallCoverage(ok=False)
    return _parse_netsh_rules(text)


def open_firewall_ports(ports: list[int], verbose: bool = False) -> tuple[bool, str]:
    """Create inbound allow rules for ``ports``, elevating through UAC.

    Returns (launched, message). The rules are named after this program so a
    later scan can tell them apart from the machine's own rules.
    """
    if os.name != "nt" or not ports:
        return False, "没有需要放行的端口"
    commands = [
        f"New-NetFirewallRule -DisplayName '{FIREWALL_RULE_PREFIX} {port}' "
        f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {port} "
        f"-RemoteAddress Any -Profile Any -ErrorAction SilentlyContinue | Out-Null"
        for port in ports
    ]
    script = "; ".join(commands)
    inner = "-NoProfile -NonInteractive -WindowStyle Hidden -Command \"" + script + "\""
    try:
        import ctypes

        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe", inner, None, 0)
        if rc > 32:
            return True, f"已请求管理员权限，为 {', '.join(str(p) for p in ports)} 建立放行规则"
        return False, "已被取消或无法提升权限（需要管理员确认）"
    except Exception as exc:  # noqa: BLE001
        return False, f"调用失败：{exc}"


def strip_bearer(token: str) -> str:
    """Return just the credential: the Bearer scheme is added automatically."""
    value = (token or "").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return value


def _mcp_call(host: str, port: int, payload: dict, session: str | None,
              token: str, timeout: float) -> tuple[int, dict | None, str | None, str]:
    """POST one JSON-RPC message and return (status, json, session, raw)."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    token = strip_bearer(token)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session:
        headers["mcp-session-id"] = session
    conn = HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("POST", "/mcp", body=json.dumps(payload), headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        status = resp.status
        new_session = resp.getheader("mcp-session-id")
    finally:
        conn.close()

    data = None
    for line in raw.splitlines():
        if line.startswith("data:"):
            try:
                data = json.loads(line[5:].strip())
                break
            except Exception:  # noqa: BLE001
                continue
    if data is None and raw.strip():
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            data = None
    return status, data, new_session, raw


def self_test(listen_host: str, listen_port: int, token: str = "",
              timeout: float = 15.0) -> dict:
    """Run a full MCP session through the relay.

    initialize alone only proves the port answers; a server that needs a token
    still fails afterwards. Listing the tools is the cheapest proof that the
    relay really carries usable traffic, so that is what "usable" means here.
    """
    host = "127.0.0.1" if listen_host in ("0.0.0.0", "", "::") else listen_host
    result = {"ok": False, "stage": "连接", "detail": "", "tools": 0, "server": ""}
    session = None
    try:
        status, data, session, _ = _mcp_call(
            host, listen_port,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "relay-gui", "version": "1"}}},
            None, token, timeout)
        if status == 401:
            result.update(stage="鉴权", detail="401 需要令牌（可在此行填测试令牌）")
            return result
        if status != 200 or not data:
            result.update(stage="握手", detail=f"HTTP {status}")
            return result
        info = (data.get("result") or {}).get("serverInfo") or {}
        result["server"] = " ".join(
            str(x) for x in (info.get("name"), info.get("version")) if x
        )

        result["stage"] = "初始化"
        status, _, session2, _ = _mcp_call(
            host, listen_port,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session, token, timeout)
        session = session2 or session
        if status not in (200, 202, 204):
            result["detail"] = f"notifications/initialized 返回 HTTP {status}"
            return result

        result["stage"] = "列工具"
        status, data, _, _ = _mcp_call(
            host, listen_port,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session, token, timeout + 10)
        if status != 200 or not data:
            result["detail"] = f"tools/list 返回 HTTP {status}"
            return result
        tools = (data.get("result") or {}).get("tools") or []
        result["tools"] = len(tools)
        result.update(ok=True, stage="完成", detail=f"{len(tools)} 个工具")
        return result
    except Exception as exc:  # noqa: BLE001 - a failed self-test is a result, not a crash
        result["detail"] = str(exc)
        return result
    finally:
        if session:
            try:
                # Close the session the way the spec expects (DELETE), so the
                # server does not log a malformed request against us.
                headers = {"mcp-session-id": session}
                token_value = strip_bearer(token)
                if token_value:
                    headers["Authorization"] = f"Bearer {token_value}"
                conn = HTTPConnection(host, listen_port, timeout=3.0)
                try:
                    conn.request("DELETE", "/mcp", headers=headers)
                    conn.getresponse().read()
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- GUI
class RelayDialog(tk.Toplevel):
    """Add or edit one relay."""

    def __init__(self, master, initial: dict | None = None, taken_ports: set[int] | None = None):
        super().__init__(master)
        self.title("编辑中继" if initial else "添加中继")
        self.resizable(False, False)
        self.transient(master)
        self.result: dict | None = None
        self.taken_ports = taken_ports or set()

        data = dict(initial or {})
        self.vars = {
            "name": tk.StringVar(value=data.get("name", "")),
            "listen_host": tk.StringVar(value=data.get("listen_host", "0.0.0.0")),
            "listen_port": tk.StringVar(value=str(data.get("listen_port", ""))),
            "target_host": tk.StringVar(value=data.get("target_host", "127.0.0.1")),
            "target_port": tk.StringVar(value=str(data.get("target_port", ""))),
            "allow": tk.StringVar(value=data.get("allow", "")),
            "probe_token": tk.StringVar(value=data.get("probe_token", "")),
        }

        rows = [
            ("名称", "name", "例如 Reqable / Yakit，只用于显示"),
            ("对外地址", "listen_host", "局域网客户端连这个地址，0.0.0.0 = 所有网卡"),
            ("对外端口", "listen_port", "局域网客户端连这个端口"),
            ("MCP 地址", "target_host", "工具自己监听的地址，通常是 127.0.0.1"),
            ("MCP 端口", "target_port", "Reqable 9000 / Yakit 11432"),
            ("访问来源", "allow", "允许哪些 IP 访问，逗号分隔；留空 = 任何人，本机始终放行"),
            ("测试令牌", "probe_token", "只填令牌本身，Bearer 会自动补上；可选，仅用于自检"),
        ]
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        self._entries = {}
        for index, (label, key, hint) in enumerate(rows):
            ttk.Label(body, text=label).grid(row=index, column=0, sticky="w", pady=4)
            entry = ttk.Entry(
                body,
                textvariable=self.vars[key],
                width=26,
                # A token is a credential: hide it by default, with an explicit
                # reveal for when the user needs to check what was pasted.
                show="*" if key == "probe_token" else "",
            )
            entry.grid(row=index, column=1, sticky="ew", pady=4, padx=(8, 8))
            self._entries[key] = entry
            ttk.Label(body, text=hint, foreground="#777").grid(row=index, column=2, sticky="w")
            if key == "probe_token":
                reveal = tk.BooleanVar(value=False)
                ttk.Checkbutton(
                    body,
                    text="显示",
                    variable=reveal,
                    command=lambda e=entry, v=reveal: e.configure(show="" if v.get() else "*"),
                ).grid(row=index, column=3, sticky="w")
        body.columnconfigure(1, weight=1)

        buttons = ttk.Frame(body)
        buttons.grid(row=len(rows), column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="确定", command=self.on_ok).pack(side="right", padx=(0, 8))
        self.bind("<Return>", lambda _event: self.on_ok())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.grab_set()

    def on_ok(self) -> None:
        name = self.vars["name"].get().strip() or f"relay-{self.vars['listen_port'].get().strip()}"
        try:
            listen_port = int(self.vars["listen_port"].get().strip())
            target_port = int(self.vars["target_port"].get().strip())
        except ValueError:
            messagebox.showerror("参数错误", "端口必须是数字", parent=self)
            return
        if not 1 <= listen_port <= 65535 or not 1 <= target_port <= 65535:
            messagebox.showerror("参数错误", "端口必须在 1-65535 之间", parent=self)
            return
        if listen_port in self.taken_ports:
            messagebox.showerror("参数错误", f"监听端口 {listen_port} 已被其它中继占用", parent=self)
            return
        allow_raw = self.vars["allow"].get().strip()
        try:
            parse_allow(allow_raw)
        except ValueError as exc:
            messagebox.showerror("参数错误", f"允许来源格式不对：{exc}", parent=self)
            return
        host = self.vars["target_host"].get().strip() or "127.0.0.1"
        self.result = {
            "name": name,
            "listen_host": self.vars["listen_host"].get().strip() or "0.0.0.0",
            "listen_port": listen_port,
            "target_host": host,
            "target_port": target_port,
            "allow": allow_raw,
            "probe_token": strip_bearer(self.vars["probe_token"].get()),
        }
        self.destroy()


class App(tk.Tk):
    def __init__(self, autostart: bool = False, firewall_check: bool = True):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1060x620")
        self.minsize(940, 480)

        self.firewall_check = firewall_check
        self.instances: dict[str, RelayInstance] = {}
        self.configs: list[dict] = load_configs()
        self.checks: dict[str, dict] = {}
        self._checking = False

        self._build_ui()
        self._rebuild_rows()
        self.after(200, self._drain_log)
        self.after(400, self.check_all)
        self.after(AUTO_CHECK_MS, self._schedule_auto_check)
        if autostart:
            self.after(700, self.start_all)
        if self.firewall_check:
            self.after(1200, self.check_firewall)
        self._init_tray()

    # -- layout
    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self, padding=(10, 8))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="添加", command=self.add_relay).pack(side="left")
        ttk.Button(toolbar, text="编辑", command=self.edit_relay).pack(side="left", padx=6)
        ttk.Button(toolbar, text="删除", command=self.delete_relay).pack(side="left")
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(toolbar, text="启动", command=self.start_selected).pack(side="left")
        ttk.Button(toolbar, text="停止", command=self.stop_selected).pack(side="left", padx=6)
        ttk.Button(toolbar, text="重新检测", command=self.recheck_all).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="开放防火墙", command=self.open_firewall).pack(side="left", padx=(6, 0))
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(toolbar, text="全部启动", command=self.start_all).pack(side="left")
        ttk.Button(toolbar, text="全部停止", command=self.stop_all).pack(side="left", padx=6)

        columns = ("name", "listen", "target", "target_state", "allow", "self_test", "state")
        self.tree = ttk.Treeview(self, columns=columns, show="headings", height=8)
        headings = {
            "name": ("名称", 96),
            "listen": ("对外地址", 150),
            "target": ("MCP 地址", 150),
            "target_state": ("MCP 状态", 96),
            "allow": ("访问来源", 120),
            "self_test": ("自检", 140),
            "state": ("状态", 90),
        }
        for key, (label, width) in headings.items():
            self.tree.heading(key, text=label, anchor="center")
            self.tree.column(key, width=width, anchor="center")
        self.tree.pack(fill="x", padx=10)
        self.tree.bind("<Double-1>", lambda _e: self.edit_relay())
        self.tree.bind("<Delete>", lambda _e: self.delete_relay())

        log_frame = ttk.LabelFrame(self, text="运行日志", padding=8)
        log_frame.pack(fill="both", expand=True, padx=10, pady=(10, 6))
        self.log = ScrolledText(log_frame, height=12, state="disabled", wrap="none")
        self.log.pack(fill="both", expand=True)
        for tag, colour in (("info", "#1a7f37"), ("warn", "#a15c00"), ("err", "#b42318")):
            self.log.tag_config(tag, foreground=colour)

        status = ttk.Frame(self, padding=(10, 0, 10, 8))
        status.pack(fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(status, textvariable=self.status_var, foreground="#555").pack(side="left")
        ttk.Label(status, text=f"配置：{CONFIG_PATH}", foreground="#999").pack(side="right")

    # -- helpers
    def selected_index(self) -> int | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return int(selection[0])

    def append_log(self, name: str, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.configure(state="normal")
        tag = "err" if "失败" in text or "无法" in text else "info"
        self.log.insert("end", f"[{stamp}] {name}: {text}\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain_log(self) -> None:
        try:
            while True:
                name, text, _ts = log_queue.get_nowait()
                self.append_log(name, text)
                try:
                    _rotate_log()
                    with open(LOG_PATH, "a", encoding="utf-8") as handle:
                        handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{name}] {text}\n")
                except OSError:
                    pass
        except queue.Empty:
            pass
        try:
            while True:
                name, result = ui_queue.get_nowait()
                if name == "__done__":
                    self._checking = False
                else:
                    self._apply_check(name, result)
        except queue.Empty:
            pass
        self._refresh_states()
        self.after(300, self._drain_log)

    def _row_values(self, cfg: dict) -> tuple:
        instance = self.instances.get(cfg["name"])
        check = self.checks.get(cfg["name"]) or {}
        if instance and instance.running:
            state = "运行中"
        elif check.get("listen_ok") is False:
            # A port held by another process is the one conflict worth surfacing
            # now that the port no longer has a column of its own.
            state = "端口被占用"
        else:
            state = "已停止"
        target_text = check.get("target_text") or "未检查"
        test_text = check.get("self_test") or "—"
        return (
            cfg["name"],
            f"{cfg['listen_host']}:{cfg['listen_port']}",
            f"{cfg['target_host']}:{cfg['target_port']}",
            target_text,
            cfg["allow"] or "任何人",
            test_text,
            state,
        )

    def _rebuild_rows(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for index, cfg in enumerate(self.configs):
            self.tree.insert("", "end", iid=str(index), values=self._row_values(cfg))
        save_configs(self.configs)
        self.check_all()

    def _refresh_states(self) -> None:
        for index, cfg in enumerate(self.configs):
            iid = str(index)
            if not self.tree.exists(iid):
                continue
            values = self._row_values(cfg)
            if tuple(self.tree.item(iid, "values")) != tuple(str(v) for v in values):
                self.tree.item(iid, values=values)
        running = sum(1 for cfg in self.configs if self.instances.get(cfg["name"]) and self.instances[cfg["name"]].running)
        pending = "  · 检测中…" if self._checking else ""
        self.status_var.set(f"运行中 {running} / 共 {len(self.configs)} 个中继{pending}")

    # -- diagnostics
    def check_all(self) -> None:
        """Probe every listen port and target in the background."""
        if self._checking or not self.configs:
            return
        self._checking = True
        snapshot = [dict(cfg) for cfg in self.configs]

        def worker() -> None:
            for cfg in snapshot:
                name = cfg["name"]
                running = self.instances.get(name)
                occupied_by_self = bool(running and running.running)
                free = True if occupied_by_self else listen_port_free(
                    cfg.get("listen_host", "0.0.0.0"), int(cfg["listen_port"])
                )
                if occupied_by_self:
                    listen_text = "本程序占用（运行中）"
                elif free:
                    listen_text = "空闲"
                else:
                    owner = port_owner(int(cfg["listen_port"]))
                    listen_text = f"占用：{owner}" if owner else "占用"
                ok, detail = check_target(cfg.get("target_host", "127.0.0.1"), int(cfg["target_port"]))
                post_check(
                    name,
                    {
                        "listen_ok": free or occupied_by_self,
                        "listen_text": listen_text,
                        "target_ok": ok,
                        "target_text": "可达" if ok else detail,
                    },
                )
            post_check("__done__", {})

        threading.Thread(target=worker, daemon=True).start()

    def check_selected(self) -> None:
        index = self.selected_index()
        if index is None:
            messagebox.showinfo("提示", "先选中一行")
            return
        self._check_one(self.configs[index])

    def _check_one(self, cfg: dict) -> None:
        def worker() -> None:
            instance = self.instances.get(cfg["name"])
            if instance and instance.running:
                listen_ok, listen_text = True, "本程序占用（运行中）"
            else:
                free = listen_port_free(cfg.get("listen_host", "0.0.0.0"), int(cfg["listen_port"]))
                owner = "" if free else port_owner(int(cfg["listen_port"]))
                listen_ok = free
                listen_text = "空闲" if free else (f"占用：{owner}" if owner else "占用")
            ok, detail = check_target(cfg.get("target_host", "127.0.0.1"), int(cfg["target_port"]))
            post_check(
                cfg["name"],
                {
                    "listen_ok": listen_ok,
                    "listen_text": listen_text,
                    "target_ok": ok,
                    "target_text": "可达" if ok else detail,
                },
            )
            post_check("__done__", {})

        self._checking = True
        threading.Thread(target=worker, daemon=True).start()

    def _apply_check(self, name: str, result: dict) -> None:
        # Merge instead of replacing: the self-test writes its own field and the
        # two arrive independently, so a plain assignment would drop whichever
        # finished first.
        before = dict(self.checks.get(name) or {})
        merged = dict(before)
        merged.update(result)
        self.checks[name] = merged
        # Only report a change. The check now runs on a timer, so logging every
        # round would bury the log in repeated warnings.
        if not result.get("target_ok") and before.get("target_ok") is not False:
            log_line(name, f"MCP 地址 {self._target_of(name)} 不可达：{result.get('target_text')}")
        elif result.get("target_ok") and before.get("target_ok") is False:
            log_line(name, f"MCP 地址 {self._target_of(name)} 已恢复可达")
        if not result.get("listen_ok") and before.get("listen_ok") is not False:
            log_line(name, f"对外端口被占用：{result.get('listen_text')}")

    def recheck_all(self) -> None:
        """Refresh every relay's state, then re-run the self-test on the live ones."""
        self.check_all()
        for cfg in self.configs:
            instance = self.instances.get(cfg["name"])
            if instance and instance.running:
                self._run_self_test(cfg)

    def _schedule_auto_check(self) -> None:
        self.check_all()
        self.after(AUTO_CHECK_MS, self._schedule_auto_check)

    def _target_of(self, name: str) -> str:
        for cfg in self.configs:
            if cfg["name"] == name:
                return f"{cfg['target_host']}:{cfg['target_port']}"
        return "?"

    # -- actions
    def add_relay(self) -> None:
        taken = {cfg["listen_port"] for cfg in self.configs}
        dialog = RelayDialog(self, None, taken)
        self.wait_window(dialog)
        if not dialog.result:
            return
        self.configs.append(dialog.result)
        self._rebuild_rows()

    def edit_relay(self) -> None:
        index = self.selected_index()
        if index is None:
            messagebox.showinfo("提示", "先选中一行")
            return
        cfg = self.configs[index]
        instance = self.instances.get(cfg["name"])
        was_running = bool(instance and instance.running)
        taken = {c["listen_port"] for i, c in enumerate(self.configs) if i != index}
        dialog = RelayDialog(self, cfg, taken)
        self.wait_window(dialog)
        if not dialog.result:
            return
        if was_running and instance:
            instance.stop()
        self.instances.pop(cfg["name"], None)
        self.configs[index] = dialog.result
        self._rebuild_rows()
        # Editing a running relay is allowed: apply the new settings straight
        # away instead of forcing the user to stop, edit and start by hand.
        if was_running:
            log_line(dialog.result["name"], "配置已更新，自动重启中")
            self._start(self.configs[index])

    def delete_relay(self) -> None:
        index = self.selected_index()
        if index is None:
            messagebox.showinfo("提示", "先选中一行")
            return
        cfg = self.configs[index]
        instance = self.instances.get(cfg["name"])
        if instance and instance.running:
            messagebox.showinfo("提示", "请先停止这个中继再删除")
            return
        if not messagebox.askyesno("确认", f"删除中继「{cfg['name']}」？"):
            return
        self.instances.pop(cfg["name"], None)
        del self.configs[index]
        self._rebuild_rows()

    def start_selected(self) -> None:
        index = self.selected_index()
        if index is None:
            messagebox.showinfo("提示", "先选中一行")
            return
        self._start(self.configs[index])

    def stop_selected(self) -> None:
        index = self.selected_index()
        if index is None:
            messagebox.showinfo("提示", "先选中一行")
            return
        name = self.configs[index]["name"]
        instance = self.instances.get(name)
        if instance:
            instance.stop()
            # The old self-test no longer describes anything once it stops.
            (self.checks.get(name) or {}).pop("self_test", None)

    def start_all(self) -> None:
        for cfg in self.configs:
            self._start(cfg)

    def stop_all(self) -> None:
        for instance in list(self.instances.values()):
            instance.stop()

    def _start(self, cfg: dict) -> None:
        name = cfg["name"]
        instance = self.instances.get(name)
        if instance is None:
            instance = RelayInstance(cfg)
            self.instances[name] = instance
        if instance.start():
            target_ok, target_detail = check_target(cfg["target_host"], cfg["target_port"])
            if not target_ok:
                log_line(name, f"MCP 地址 {cfg['target_host']}:{cfg['target_port']} 当前不可达（{target_detail}）")
            # A relay that listens is not yet a relay that works: run a real
            # MCP session so the state column reflects actual usability.
            self._run_self_test(cfg)
        else:
            messagebox.showerror("启动失败", instance.error or "未知错误")
        self._check_one(cfg)
        self._refresh_states()

    def _run_self_test(self, cfg: dict) -> None:
        name = cfg["name"]
        self.checks.setdefault(name, {})["self_test"] = "检测中…"
        token = (cfg.get("probe_token") or "").strip()

        def worker() -> None:
            result = self_test(cfg["listen_host"], int(cfg["listen_port"]), token)
            if result["ok"]:
                detail = f"✔ {result['tools']} 个工具"
                log_line(name, f"自检通过：{result['server'] or 'MCP 服务'}，{result['tools']} 个工具，链路可用")
            elif result["stage"] == "鉴权" and not token:
                detail = "— 需令牌"
                log_line(name, "自检跳过：服务要求鉴权，填「测试令牌」后可验证（不影响正常转发）")
            elif result["stage"] == "鉴权":
                detail = "✘ 令牌无效"
                log_line(name, "自检失败：令牌被拒绝，请检查「测试令牌」")
            else:
                detail = "✘ " + (result["detail"] or result["stage"])
                log_line(name, f"自检失败（{result['stage']}）：{result['detail']}")
            self.checks.setdefault(name, {})["self_test"] = detail

        threading.Thread(target=worker, daemon=True).start()

    # -- firewall ------------------------------------------------------
    def check_firewall(self) -> None:
        """Warn when a listening port has no inbound allow rule."""
        if os.name != "nt" or not self.firewall_check:
            return
        ports = [int(cfg["listen_port"]) for cfg in list(self.configs)]

        def worker() -> None:
            state = firewall_state()
            if state == "off":
                log_line("防火墙", "系统防火墙已关闭，无需端口放行检查")
                return
            coverage = scan_inbound_firewall()
            self._firewall_coverage = coverage
            if not coverage.ok:
                log_line("防火墙", "读不到防火墙规则，跳过检查（不影响中继本身）")
                return
            missing = [p for p in ports if not coverage.covers(p)]
            if missing:
                listed = "、".join(str(p) for p in missing)
                log_line(
                    "防火墙",
                    f"这些端口没有入站放行规则：{listed}；本机测试正常但别人可能连不上，可点「开放防火墙」",
                )
            else:
                log_line("防火墙", "监听端口均已有入站放行规则")

        threading.Thread(target=worker, daemon=True).start()

    def open_firewall(self) -> None:
        if os.name != "nt":
            messagebox.showinfo("防火墙", "只有 Windows 需要这一步")
            return
        if firewall_state() == "off":
            messagebox.showinfo("防火墙", "系统防火墙当前是关闭状态，不需要放行规则。", parent=self)
            return
        coverage = getattr(self, "_firewall_coverage", None)
        if coverage is None or not coverage.ok:
            coverage = scan_inbound_firewall()
        missing = sorted(
            {int(cfg["listen_port"]) for cfg in self.configs if not coverage.covers(int(cfg["listen_port"]))}
        )
        if not missing:
            messagebox.showinfo("防火墙", "监听端口都已有入站放行规则，无需操作")
            return
        if not messagebox.askyesno(
            "开放防火墙端口",
            "将为这些端口建立入站放行规则（允许任何来源）：\n\n"
            + "、".join(str(p) for p in missing)
            + "\n\n会弹一次管理员权限确认。",
            parent=self,
        ):
            return
        launched, message = open_firewall_ports(missing)
        log_line("防火墙", message)
        if launched:
            self.after(5000, self.check_firewall)

    # -- tray ----------------------------------------------------------
    def _init_tray(self) -> None:
        self.tray = None
        if TrayIcon is None or not TrayIcon.available():
            return
        tray = TrayIcon(
            APP_TITLE,
            on_show=self.show_window,
            on_exit=self._really_quit,
            on_start_all=self.start_all,
            on_stop_all=self.stop_all,
        )
        if tray.add():
            self.tray = tray
            log_line("管理器", "已放入系统托盘：双击图标显示窗口，右键菜单可退出")
        else:
            log_line("管理器", "托盘图标创建失败，关闭窗口时按普通窗口处理")

    def hide_to_tray(self) -> None:
        self.withdraw()
        if self.tray:
            self.tray.notify(APP_TITLE, "中继仍在运行，双击托盘图标可重新打开窗口")

    def show_window(self) -> None:
        self.deiconify()
        self.lift()
        try:
            self.focus_force()
        except Exception:  # noqa: BLE001
            pass

    # -- close handling ------------------------------------------------
    def on_close(self) -> None:
        running = [name for name, inst in self.instances.items() if inst.running]
        if self.tray is not None:
            # A tray icon keeps the relays reachable; closing only hides the window.
            self.hide_to_tray()
            return
        if running:
            answer = messagebox.askyesnocancel(
                "中继仍在运行",
                f"当前有 {len(running)} 个中继在运行：{'、'.join(running)}\n\n"
                "是：最小化到任务栏，中继继续运行\n"
                "否：退出并停止全部中继\n"
                "取消：什么都不做",
                parent=self,
            )
            if answer is None:  # 取消
                return
            if answer:  # 最小化，保持服务
                self.iconify()
                log_line("管理器", "窗口已最小化，中继继续运行")
                return
        self._really_quit()

    def _really_quit(self) -> None:
        if getattr(self, "tray", None) is not None:
            self.tray.remove()
            self.tray = None
        self.stop_all()
        try:
            save_configs(self.configs)
        except Exception:  # noqa: BLE001
            pass
        # The log is a debugging aid for the current session only, so it does
        # not linger on disk after the window closes.
        _clear_logs()
        self.destroy()


def load_configs() -> list[dict]:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict) and item.get("name")]
        except (OSError, json.JSONDecodeError):
            pass
    return [dict(item) for item in DEFAULT_RELAYS]


def save_configs(configs: list[dict]) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
            json.dump(configs, handle, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _clear_logs() -> None:
    """Remove the session log and its rotated backup on exit."""
    for path in (LOG_PATH, LOG_PATH + ".1"):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


def _rotate_log() -> None:
    """Keep relays.log from growing forever: one backup, the oldest dropped."""
    try:
        if os.path.getsize(LOG_PATH) < LOG_MAX_BYTES:
            return
        backup = LOG_PATH + ".1"
        if os.path.exists(backup):
            os.remove(backup)
        os.replace(LOG_PATH, backup)
    except OSError:
        pass


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    args = sys.argv[1:]
    app = App(
        autostart="--autostart" in args,
        firewall_check="--no-firewall-check" not in args,
    )
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
