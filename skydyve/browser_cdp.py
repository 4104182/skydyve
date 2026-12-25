"""Zero-dependency Chrome DevTools Protocol (CDP) background browser controller for Skydyve."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from skydyve.config import BROWSER_PROFILE_DIR, SCREENSHOTS_DIR, ensure_dirs

DEFAULT_CDP_PORT = 9225
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_BROWSER_CANDIDATES = (
    "google-chrome",
    "brave-browser",
    "chromium",
    "chromium-browser",
)


class CDPError(RuntimeError):
    """Raised when CDP connection, WebSocket framing, or browser command execution fails."""


def encode_ws_frame(
    payload: bytes | str,
    opcode: int = 0x1,
    *,
    mask: bytes | None = None,
    fin: bool = True,
) -> bytes:
    """Encode a single RFC 6455 client-to-server WebSocket frame (masked by default)."""
    data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(data)
    header = bytearray([first])

    if mask is None:
        mask = os.urandom(4)
    elif len(mask) != 4:
        raise ValueError("WebSocket mask must be exactly 4 bytes")
    mask_bit = 0x80 if mask else 0x00

    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return bytes(header) + masked


def decode_ws_frame(data: bytes) -> tuple[int, bool, bytes, int]:
    """Decode one RFC 6455 WebSocket frame from a bytes buffer.

    Returns (opcode, fin, payload, bytes_consumed). Raises CDPError if truncated.
    """
    if len(data) < 2:
        raise CDPError("Incomplete WebSocket frame header")
    b0, b1 = data[0], data[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    offset = 2

    if length == 126:
        if len(data) < offset + 2:
            raise CDPError("Incomplete 16-bit WebSocket payload length")
        length = struct.unpack("!H", data[offset : offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(data) < offset + 8:
            raise CDPError("Incomplete 64-bit WebSocket payload length")
        length = struct.unpack("!Q", data[offset : offset + 8])[0]
        offset += 8

    mask_key = b""
    if masked:
        if len(data) < offset + 4:
            raise CDPError("Incomplete WebSocket mask key")
        mask_key = data[offset : offset + 4]
        offset += 4

    if len(data) < offset + length:
        raise CDPError("Incomplete WebSocket payload")
    payload = data[offset : offset + length]
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload, offset + length


def read_ws_frame(recv_exact: Callable[[int], bytes]) -> tuple[int, bool, bytes]:
    """Read a single RFC 6455 WebSocket frame using `recv_exact(n)`."""
    head = recv_exact(2)
    b0, b1 = head[0], head[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F

    if length == 126:
        length = struct.unpack("!H", recv_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(8))[0]

    mask_key = recv_exact(4) if masked else b""
    payload = recv_exact(length) if length > 0 else b""
    if masked and payload:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload


class _CDPWebSocket:
    """Minimal pure-stdlib RFC 6455 WebSocket client for localhost CDP endpoints."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._next_id = 1
        self._lock = threading.Lock()
        self._connect(ws_url, timeout)

    def _connect(self, ws_url: str, timeout: float) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise CDPError(f"Only ws:// CDP endpoints are supported, got: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        sock.sendall(req.encode("ascii"))

        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise CDPError("CDP WebSocket handshake closed unexpectedly")
            resp.extend(chunk)
            if len(resp) > 65536:
                sock.close()
                raise CDPError("CDP WebSocket handshake header too large")

        header_end = resp.index(b"\r\n\r\n") + 4
        header_text = bytes(resp[:header_end]).decode("latin-1")
        self._buf = bytearray(resp[header_end:])

        lines = header_text.split("\r\n")
        if not lines or " 101" not in lines[0]:
            sock.close()
            raise CDPError(f"CDP WebSocket upgrade failed: {lines[0] if lines else 'empty'}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            sock.close()
            raise CDPError("Invalid Sec-WebSocket-Accept from CDP endpoint")

        self._sock = sock

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CDPError("CDP WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _recv_message(self) -> str:
        assert self._sock is not None
        chunks: list[bytes] = []
        while True:
            opcode, fin, payload = read_ws_frame(self._recv_exact)
            if opcode == 0x8:  # Close
                raise CDPError("CDP WebSocket closed by browser")
            if opcode == 0x9:  # Ping -> Pong
                self._sock.sendall(encode_ws_frame(payload, opcode=0xA))
                continue
            if opcode == 0xA:  # Pong
                continue
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._sock is None:
                raise CDPError("CDP WebSocket is not connected")
            if timeout is not None:
                self._sock.settimeout(timeout)
            msg_id = self._next_id
            self._next_id += 1
            payload = {"id": msg_id, "method": method, "params": params or {}}
            self._sock.sendall(encode_ws_frame(json.dumps(payload), opcode=0x1))

            while True:
                raw = self._recv_message()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") != msg_id:
                    continue
                if "error" in msg:
                    err = msg["error"]
                    detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise CDPError(f"CDP {method} failed: {detail}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    def close(self) -> None:
        with self._lock:
            sock = self._sock
            self._sock = None
            if sock is not None:
                try:
                    sock.sendall(encode_ws_frame(b"", opcode=0x8))
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass


def find_browser_binary(preferred: str | None = None) -> str | None:
    """Locate an installed Chromium-based browser binary."""
    if preferred:
        if os.path.isfile(preferred) and os.access(preferred, os.X_OK):
            return preferred
        found = shutil.which(preferred)
        if found:
            return found
    for name in _BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    return None


def _default_http_json(url: str, *, method: str = "GET", timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw


_SNAPSHOT_JS = r"""
((interactiveOnly, findQuery, maxItems) => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width >= 2 && rect.height >= 2;
  };
  const isInteractive = (el) => {
    const tag = el.tagName.toLowerCase();
    if (['a', 'button', 'input', 'select', 'textarea', 'summary', 'option'].includes(tag)) return true;
    const role = (el.getAttribute('role') || '').toLowerCase();
    if (['button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio', 'switch', 'tab', 'menuitem', 'combobox', 'option', 'slider'].includes(role)) return true;
    if (el.isContentEditable) return true;
    const ti = el.getAttribute('tabindex');
    if (ti !== null && parseInt(ti, 10) >= 0) return true;
    return false;
  };
  const labelFor = (el) => {
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (aria) return aria;
    const ph = (el.getAttribute('placeholder') || '').trim();
    if (ph) return ph;
    const title = (el.getAttribute('title') || '').trim();
    const txt = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
    if (el.tagName.toLowerCase() === 'input' && (el.type || '').toLowerCase() === 'password') {
      return ph || 'password';
    }
    return (txt || title || '').slice(0, 80);
  };
  const selector = interactiveOnly
    ? 'a, button, input, select, textarea, summary, [role], [contenteditable="true"], [tabindex]'
    : 'h1, h2, h3, h4, p, li, a, button, input, select, textarea, summary, label, [role], [contenteditable="true"], [tabindex]';
  document.querySelectorAll('[data-skydyve-ref]').forEach((n) => n.removeAttribute('data-skydyve-ref'));
  const needle = (findQuery || '').toLowerCase();
  const nodes = Array.from(document.querySelectorAll(selector));
  const lines = [];
  const refs = [];
  let idx = 1;
  let truncated = false;
  for (const el of nodes) {
    if (!isVisible(el)) continue;
    const inter = isInteractive(el);
    if (interactiveOnly && !inter) continue;
    const tag = el.tagName.toLowerCase();
    const role = (el.getAttribute('role') || tag).toLowerCase();
    const lbl = labelFor(el);
    if (!lbl && !inter) continue;
    if (needle && !(`${role} ${lbl} ${el.getAttribute('href') || ''}`.toLowerCase().includes(needle))) continue;
    if (lines.length >= maxItems) {
      truncated = true;
      break;
    }
    const rect = el.getBoundingClientRect();
    const cx = Math.round(rect.left + rect.width / 2);
    const cy = Math.round(rect.top + rect.height / 2);
    const ref = `b${idx++}`;
    el.setAttribute('data-skydyve-ref', ref);
    refs.push(ref);
    const extras = [];
    if (tag === 'input') extras.push(`type="${(el.type || 'text').toLowerCase()}"`);
    if (tag === 'a' && el.getAttribute('href')) extras.push(`href="${el.getAttribute('href').slice(0, 60)}"`);
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if ((el.type || '').toLowerCase() === 'password') {
        if (el.value) extras.push('value="<redacted>"');
      } else if (el.value) {
        extras.push(`value="${String(el.value).slice(0, 40).replace(/"/g, "'")}"`);
      }
    }
    const extraStr = extras.length ? ' ' + extras.join(' ') : '';
    const safeLbl = lbl.replace(/"/g, "'");
    lines.push(`  ${role} "${safeLbl}"${extraStr} [ref=${ref} x=${cx} y=${cy}]`);
  }
  return {
    title: document.title || '',
    url: location.href || '',
    lines,
    refs,
    count: refs.length,
    truncated,
  };
})
"""

_KEY_MAP: dict[str, tuple[str, str, int]] = {
    "enter": ("Enter", "Enter", 13),
    "return": ("Enter", "Enter", 13),
    "tab": ("Tab", "Tab", 9),
    "escape": ("Escape", "Escape", 27),
    "esc": ("Escape", "Escape", 27),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46),
    "space": (" ", "Space", 32),
    "arrowup": ("ArrowUp", "ArrowUp", 38),
    "up": ("ArrowUp", "ArrowUp", 38),
    "arrowdown": ("ArrowDown", "ArrowDown", 40),
    "down": ("ArrowDown", "ArrowDown", 40),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37),
    "left": ("ArrowLeft", "ArrowLeft", 37),
    "arrowright": ("ArrowRight", "ArrowRight", 39),
    "right": ("ArrowRight", "ArrowRight", 39),
    "home": ("Home", "Home", 36),
    "end": ("End", "End", 35),
    "pageup": ("PageUp", "PageUp", 33),
    "pagedown": ("PageDown", "PageDown", 34),
}


def _parse_key_combo(combo: str) -> tuple[str, str, int, int, str]:
    """Parse key combo like 'Control+Enter' into (key, code, vk, modifiers, text)."""
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("Empty key combo")
    modifiers = 0
    for mod in parts[:-1]:
        low = mod.lower()
        if low in ("alt", "option"):
            modifiers |= 1
        elif low in ("ctrl", "control"):
            modifiers |= 2
        elif low in ("meta", "super", "cmd", "command"):
            modifiers |= 4
        elif low == "shift":
            modifiers |= 8
    raw_key = parts[-1]
    mapped = _KEY_MAP.get(raw_key.lower())
    if mapped:
        key, code, vk = mapped
        text = "\r" if key == "Enter" else (" " if key == " " else "")
        return key, code, vk, modifiers, text
    if len(raw_key) == 1:
        ch = raw_key
        vk = ord(ch.upper())
        code = f"Key{ch.upper()}" if ch.isalpha() else (f"Digit{ch}" if ch.isdigit() else ch)
        text = ch if (modifiers & (1 | 2 | 4)) == 0 else ""
        return ch, code, vk, modifiers, text
    return raw_key, raw_key, 0, modifiers, ""


class BrowserManager:
    """Manages a background Chromium-based browser over pure-stdlib CDP."""

    def __init__(
        self,
        default_port: int = DEFAULT_CDP_PORT,
        profile_dir: Path | None = None,
        *,
        http_json: Callable[..., Any] | None = None,
        ws_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.default_port = int(default_port)
        self.profile_dir = Path(profile_dir) if profile_dir is not None else BROWSER_PROFILE_DIR
        self._http_json = http_json or _default_http_json
        self._ws_factory = ws_factory or (lambda url: _CDPWebSocket(url))
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[Any] | None = None
        self._owned = False
        self._port: int | None = None
        self._headless = True
        self._binary: str | None = None
        self._active_tab_id: str | None = None
        self._ws_pool: dict[str, Any] = {}

    def _base_url(self, port: int | None = None) -> str:
        p = port if port is not None else (self._port or self.default_port)
        return f"http://127.0.0.1:{p}"

    def _is_cdp_alive(self, port: int) -> bool:
        try:
            ver = self._http_json(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
            return isinstance(ver, dict) and bool(ver.get("Browser") or ver.get("webSocketDebuggerUrl"))
        except Exception:
            return False

    def _wait_for_cdp(self, port: int, timeout: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                ver = self._http_json(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
                if isinstance(ver, dict) and (ver.get("Browser") or ver.get("webSocketDebuggerUrl")):
                    return ver
            except Exception as exc:
                last_err = exc
            time.sleep(0.15)
        raise CDPError(f"CDP endpoint on port {port} did not become ready within {timeout}s ({last_err})")

    def start(
        self,
        *,
        port: int | None = None,
        headless: bool = True,
        binary: str | None = None,
        url: str | None = None,
        wait_seconds: float = 10.0,
    ) -> dict[str, Any]:
        with self._lock:
            target_port = int(port or self._port or self.default_port)
            if self._is_cdp_alive(target_port):
                self._port = target_port
                if url:
                    self.navigate(url)
                return {**self.status(), "alreadyRunning": True}

            exe = find_browser_binary(binary)
            if not exe:
                raise CDPError(
                    "No Chromium-based browser found (tried google-chrome, brave-browser, chromium, chromium-browser)."
                )

            self.profile_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                exe,
                f"--remote-debugging-port={target_port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
            ]
            if headless:
                cmd.append("--headless=new")
            cmd.append(url or "about:blank")

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._proc = proc
            self._owned = True
            self._port = target_port
            self._headless = bool(headless)
            self._binary = exe
            self._active_tab_id = None

            try:
                self._wait_for_cdp(target_port, timeout=wait_seconds)
            except Exception:
                self.stop()
                raise

            return {**self.status(), "started": True}

    def connect(self, port: int | None = None) -> dict[str, Any]:
        with self._lock:
            target_port = int(port or self.default_port)
            ver = self._wait_for_cdp(target_port, timeout=3.0)
            self._port = target_port
            self._owned = False
            self._proc = None
            self._headless = False
            return {
                **self.status(),
                "browser": ver.get("Browser"),
                "attached": True,
            }

    def _close_pooled_ws(self, tab_id: str | None = None) -> None:
        if tab_id is not None:
            ws = self._ws_pool.pop(tab_id, None)
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            return
        for ws in list(self._ws_pool.values()):
            try:
                ws.close()
            except Exception:
                pass
        self._ws_pool.clear()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._close_pooled_ws()
            proc = self._proc
            owned = self._owned
            self._proc = None
            self._owned = False
            self._port = None
            self._active_tab_id = None
            if proc is not None and owned:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
                return {"ok": True, "stopped": True, "owned": True, "backgroundSafe": True}
            return {"ok": True, "stopped": False, "detached": True, "backgroundSafe": True}

    def status(self) -> dict[str, Any]:
        with self._lock:
            port = self._port or self.default_port
            alive = self._port is not None and self._is_cdp_alive(self._port)
            tabs_count = 0
            if alive:
                try:
                    tabs_count = len(self._raw_pages())
                except Exception:
                    tabs_count = 0
            return {
                "ok": True,
                "backgroundSafe": True,
                "running": alive,
                "connected": alive,
                "owned": self._owned if alive else False,
                "headless": self._headless if alive else None,
                "port": port if alive else None,
                "defaultPort": self.default_port,
                "pid": self._proc.pid if (self._proc and self._proc.poll() is None and alive) else None,
                "binary": self._binary or find_browser_binary(),
                "profileDir": str(self.profile_dir),
                "tabsCount": tabs_count,
                "activeTabId": self._active_tab_id,
            }

    def _ensure_connected(self) -> int:
        if self._port is not None and self._is_cdp_alive(self._port):
            return self._port
        if self._is_cdp_alive(self.default_port):
            self._port = self.default_port
            return self._port
        raise CDPError("No CDP browser running. Call browser { action: 'start' } or navigate to a URL first.")

    def _raw_pages(self) -> list[dict[str, Any]]:
        port = self._ensure_connected()
        data = self._http_json(f"http://127.0.0.1:{port}/json/list", timeout=5.0)
        if not isinstance(data, list):
            return []
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]

    def tabs(self) -> dict[str, Any]:
        with self._lock:
            pages = self._raw_pages()
            active_id = self._active_tab_id
            if not active_id and pages:
                active_id = pages[0].get("id")
                self._active_tab_id = active_id
            out = [
                {
                    "id": p.get("id"),
                    "title": p.get("title", ""),
                    "url": p.get("url", ""),
                    "active": p.get("id") == active_id,
                }
                for p in pages
            ]
            return {"ok": True, "backgroundSafe": True, "tabs": out}

    def _resolve_page(self, tab_id: str | None = None) -> dict[str, Any]:
        pages = self._raw_pages()
        if not pages:
            created = self.open_tab("about:blank")
            pages = self._raw_pages()
            if not pages:
                raise CDPError(f"No open browser pages available (open_tab returned {created})")
        if tab_id:
            for p in pages:
                if p.get("id") == tab_id:
                    self._active_tab_id = tab_id
                    return p
            raise CDPError(f"Browser tab not found: {tab_id!r}")
        if self._active_tab_id:
            for p in pages:
                if p.get("id") == self._active_tab_id:
                    return p
        self._active_tab_id = pages[0].get("id")
        return pages[0]

    def _with_page_ws(self, tab_id: str | None, fn: Callable[[Any, dict[str, Any]], Any]) -> Any:
        page = self._resolve_page(tab_id)
        tid = str(page.get("id") or "")
        ws_url = page.get("webSocketDebuggerUrl")
        if not ws_url:
            raise CDPError(f"Tab {tid!r} does not expose a webSocketDebuggerUrl")
        last_exc: Exception | None = None
        for attempt in range(2):
            ws = self._ws_pool.get(tid) if tid else None
            reused = ws is not None
            if ws is None:
                ws = self._ws_factory(ws_url)
                if tid:
                    self._ws_pool[tid] = ws
            try:
                return fn(ws, page)
            except (CDPError, OSError) as exc:
                last_exc = exc
                self._close_pooled_ws(tid)
                if not reused or attempt == 1:
                    raise
        raise last_exc or CDPError("CDP WebSocket command failed")

    def _compact_tab(self, page: dict[str, Any], *, title: str | None = None, url: str | None = None) -> dict[str, Any]:
        return {
            "id": page.get("id"),
            "title": title if title is not None else page.get("title", ""),
            "url": url if url is not None else page.get("url", ""),
        }

    def open_tab(self, url: str = "about:blank") -> dict[str, Any]:
        with self._lock:
            port = self._ensure_connected()
            encoded = urllib.parse.quote(url, safe=":/?&=#%+")
            endpoint = f"http://127.0.0.1:{port}/json/new?{encoded}"
            try:
                created = self._http_json(endpoint, method="PUT", timeout=5.0)
            except urllib.error.HTTPError:
                created = self._http_json(endpoint, method="GET", timeout=5.0)
            if not isinstance(created, dict) or not created.get("id"):
                raise CDPError(f"Unexpected response opening tab: {created!r}")
            self._active_tab_id = created["id"]
            return {
                "ok": True,
                "backgroundSafe": True,
                "tab": self._compact_tab(created),
            }

    def close_tab(self, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            port = self._ensure_connected()
            page = self._resolve_page(tab_id)
            tid = str(page["id"])
            self._close_pooled_ws(tid)
            self._http_json(f"http://127.0.0.1:{port}/json/close/{tid}", timeout=5.0)
            if self._active_tab_id == tid:
                self._active_tab_id = None
            return {"ok": True, "backgroundSafe": True, "closedTabId": tid}

    def navigate(
        self,
        url: str,
        *,
        tab_id: str | None = None,
        wait_seconds: float = 10.0,
    ) -> dict[str, Any]:
        with self._lock:
            if not url:
                raise ValueError("Provide a non-empty `url`.")
            if self._port is None or not self._is_cdp_alive(self._port):
                if not self._is_cdp_alive(self.default_port):
                    self.start(headless=True)
                else:
                    self._port = self.default_port

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                ws.send_command("Page.enable")
                ws.send_command("Page.navigate", {"url": url})
                deadline = time.monotonic() + max(0.5, wait_seconds)
                title = page.get("title", "")
                final_url = url
                while time.monotonic() < deadline:
                    try:
                        ev = ws.send_command(
                            "Runtime.evaluate",
                            {
                                "expression": "({ready: document.readyState, title: document.title, url: location.href})",
                                "returnByValue": True,
                            },
                            timeout=3.0,
                        )
                        val = (ev.get("result") or {}).get("value") or {}
                        if isinstance(val, dict):
                            title = val.get("title", title)
                            final_url = val.get("url", final_url)
                            if val.get("ready") in ("interactive", "complete") and final_url != "about:blank":
                                break
                    except Exception:
                        pass
                    time.sleep(0.15)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page, title=title, url=final_url),
                }

            return self._with_page_ws(tab_id, _do)

    def _eval_value(self, ws: Any, expression: str, *, await_promise: bool = True) -> Any:
        res = ws.send_command(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if res.get("exceptionDetails"):
            exc = res["exceptionDetails"]
            msg = exc.get("text") or str(exc)
            raise CDPError(f"JS evaluation error: {msg}")
        return (res.get("result") or {}).get("value")

    def snapshot(
        self,
        *,
        tab_id: str | None = None,
        interactive: bool = True,
        find: str | None = None,
        max_items: int = 100,
    ) -> dict[str, Any]:
        with self._lock:
            expr = f"{_SNAPSHOT_JS}({json.dumps(bool(interactive))}, {json.dumps(find or '')}, {int(max_items)})"

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                data = self._eval_value(ws, expr)
                if not isinstance(data, dict):
                    raise CDPError("Unexpected snapshot result from CDP")
                title = data.get("title", "")
                url = data.get("url", "")
                lines = data.get("lines") or []
                header = f'page "{title}" url="{url}" [tab={page.get("id")} source=cdp]'
                text = "\n".join([header, *lines]) if lines else header + "\n  (no matching elements)"
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page, title=title, url=url),
                    "text": text,
                    "refs": data.get("refs") or [],
                    "count": int(data.get("count", 0)),
                    "truncated": bool(data.get("truncated", False)),
                }

            return self._with_page_ws(tab_id, _do)

    def _locate_js_selector(self, ref: str | None, selector: str | None) -> str:
        if ref:
            return f'[data-skydyve-ref={json.dumps(str(ref))}]'
        if selector:
            return str(selector)
        raise ValueError("Provide `ref`, `selector`, or (`x`, `y`).")

    def click(
        self,
        *,
        ref: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
        tab_id: str | None = None,
        button: str = "left",
        double: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            btn = button.lower() if button.lower() in ("left", "right", "middle") else "left"
            click_count = 2 if double else 1

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                tx, ty = x, y
                if tx is None or ty is None:
                    css = self._locate_js_selector(ref, selector)
                    js = (
                        f"(() => {{"
                        f"  const el = document.querySelector({json.dumps(css)});"
                        f"  if (!el) return null;"
                        f"  el.scrollIntoView({{block: 'center', inline: 'center'}});"
                        f"  const r = el.getBoundingClientRect();"
                        f"  if (r.width === 0 && r.height === 0) {{ el.click(); return {{direct: true}}; }}"
                        f"  return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};"
                        f"}})()"
                    )
                    pos = self._eval_value(ws, js)
                    if not isinstance(pos, dict):
                        raise CDPError(f"Element not found: {ref or selector!r}")
                    if pos.get("direct"):
                        return {
                            "ok": True,
                            "backgroundSafe": True,
                            "method": "cdp-dom-click",
                            "tab": self._compact_tab(page),
                            "ref": ref,
                        }
                    tx, ty = float(pos["x"]), float(pos["y"])

                ws.send_command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tx, "y": ty})
                ws.send_command(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": tx, "y": ty, "button": btn, "clickCount": click_count},
                )
                ws.send_command(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": tx, "y": ty, "button": btn, "clickCount": click_count},
                )
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "method": "cdp-mouse",
                    "tab": self._compact_tab(page),
                    "ref": ref,
                    "x": round(tx, 1),
                    "y": round(ty, 1),
                }

            return self._with_page_ws(tab_id, _do)

    def fill(
        self,
        *,
        ref: str | None = None,
        selector: str | None = None,
        text: str = "",
        clear: bool = True,
        tab_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            css = self._locate_js_selector(ref, selector)
            js = (
                f"(() => {{"
                f"  const el = document.querySelector({json.dumps(css)});"
                f"  if (!el) return {{ok: false}};"
                f"  el.scrollIntoView({{block: 'center'}});"
                f"  el.focus();"
                f"  const val = {json.dumps(str(text))};"
                f"  const shouldClear = {json.dumps(bool(clear))};"
                f"  if (el.isContentEditable) {{"
                f"    el.textContent = shouldClear ? val : (el.textContent || '') + val;"
                f"  }} else {{"
                f"    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
                f"    const desc = Object.getOwnPropertyDescriptor(proto, 'value');"
                f"    const nextVal = shouldClear ? val : String(el.value || '') + val;"
                f"    if (desc && desc.set) desc.set.call(el, nextVal); else el.value = nextVal;"
                f"  }}"
                f"  el.dispatchEvent(new Event('input', {{bubbles: true}}));"
                f"  el.dispatchEvent(new Event('change', {{bubbles: true}}));"
                f"  return {{ok: true, tag: el.tagName.toLowerCase()}};"
                f"}})()"
            )

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                res = self._eval_value(ws, js)
                if not isinstance(res, dict) or not res.get("ok"):
                    raise CDPError(f"Input element not found: {ref or selector!r}")
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "method": "cdp-fill",
                    "tab": self._compact_tab(page),
                    "ref": ref,
                    "length": len(text),
                }

            return self._with_page_ws(tab_id, _do)

    def press(self, key: str, *, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            k, code, vk, modifiers, text = _parse_key_combo(key)

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                down_params: dict[str, Any] = {
                    "type": "keyDown",
                    "key": k,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                    "modifiers": modifiers,
                }
                if text:
                    down_params["text"] = text
                ws.send_command("Input.dispatchKeyEvent", down_params)
                ws.send_command(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                        "modifiers": modifiers,
                    },
                )
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "key": key,
                    "tab": self._compact_tab(page),
                }

            return self._with_page_ws(tab_id, _do)

    def scroll(self, *, dx: float = 0.0, dy: float = 600.0, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            js = f"(() => {{ window.scrollBy({float(dx)}, {float(dy)}); return {{x: window.scrollX, y: window.scrollY}}; }})()"

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                pos = self._eval_value(ws, js)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page),
                    "position": pos,
                }

            return self._with_page_ws(tab_id, _do)

    def text(self, *, tab_id: str | None = None, max_chars: int = 8000) -> dict[str, Any]:
        with self._lock:
            js = (
                f"(() => {{"
                f"  const t = (document.body && document.body.innerText) ? document.body.innerText.trim() : '';"
                f"  return {{title: document.title || '', url: location.href || '', total: t.length, text: t.slice(0, {int(max_chars)})}};"
                f"}})()"
            )

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                res = self._eval_value(ws, js)
                if not isinstance(res, dict):
                    raise CDPError("Unexpected text result from CDP")
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page, title=res.get("title"), url=res.get("url")),
                    "text": res.get("text", ""),
                    "totalChars": int(res.get("total", 0)),
                    "truncated": int(res.get("total", 0)) > int(max_chars),
                }

            return self._with_page_ws(tab_id, _do)

    def eval(self, expression: str, *, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if not expression:
                raise ValueError("Provide a non-empty `expression`.")

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                val = self._eval_value(ws, expression, await_promise=True)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page),
                    "value": val,
                }

            return self._with_page_ws(tab_id, _do)

    def screenshot(self, *, tab_id: str | None = None, output_path: Path | None = None) -> dict[str, Any]:
        with self._lock:
            ensure_dirs()
            target = (
                Path(output_path)
                if output_path is not None
                else SCREENSHOTS_DIR / f"browser-{int(time.time() * 1000)}.png"
            )
            target.parent.mkdir(parents=True, exist_ok=True)

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                ws.send_command("Page.enable")
                res = ws.send_command("Page.captureScreenshot", {"format": "png"}, timeout=15.0)
                b64 = res.get("data")
                if not isinstance(b64, str) or not b64:
                    raise CDPError("CDP Page.captureScreenshot returned empty data")
                raw = base64.b64decode(b64)
                target.write_bytes(raw)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "path": str(target),
                    "bytes": len(raw),
                    "tab": self._compact_tab(page),
                }

            return self._with_page_ws(tab_id, _do)
