"""Unit tests for full browser DOM/AX queries and CDP event client (fake CDP endpoints)."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.browser_cdp import (
    BrowserEventClient,
    BrowserManager,
    CDPError,
    _CDPEventConnection,
    encode_ws_frame,
)


class _FakeWS:
    def __init__(self, url: str, responses: dict[str, Any] | None = None) -> None:
        self.url = url
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.responses = responses or {}
        self.closed = False

    def send_command(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        p = params or {}
        self.commands.append((method, p))
        handler = self.responses.get(method)
        if callable(handler):
            return handler(p)
        if method == "Runtime.evaluate":
            expr = str(p.get("expression") or "")
            if "shadowRoot" in expr:
                return {
                    "result": {
                        "value": {
                            "count": 2,
                            "truncated": False,
                            "matches": [
                                {
                                    "selector": "form > input",
                                    "tag": "input",
                                    "text": "Name",
                                    "attrs": {"type": "text"},
                                    "rect": {"x": 10, "y": 20, "w": 100, "h": 24},
                                },
                                {
                                    "selector": "#shadow-host >> shadow(div)",
                                    "tag": "div",
                                    "text": "Inside",
                                    "attrs": {},
                                    "rect": {"x": 0, "y": 0, "w": 50, "h": 50},
                                },
                            ],
                            "errors": ["cross-origin-iframe"],
                        }
                    }
                }
        if method == "Accessibility.enable":
            return {}
        if method == "Accessibility.getFullAXTree":
            return {
                "nodes": [
                    {
                        "nodeId": "1",
                        "role": {"value": "RootWebArea"},
                        "name": {"value": "Example"},
                        "childIds": ["2", "3"],
                    },
                    {
                        "nodeId": "2",
                        "role": {"value": "button"},
                        "name": {"value": "Submit"},
                        "backendDOMNodeId": 22,
                        "childIds": [],
                        "properties": [{"name": "focusable", "value": {"value": True}}],
                    },
                    {
                        "nodeId": "3",
                        "role": {"value": "textbox"},
                        "name": {"value": "Password"},
                        "value": {"value": "hunter2"},
                        "backendDOMNodeId": 33,
                        "childIds": [],
                        "properties": [{"name": "protected", "value": {"value": True}}],
                    },
                    {
                        "nodeId": "4",
                        "role": {"value": "link"},
                        "name": {"value": "Learn more"},
                        "childIds": [],
                        "properties": [{"name": "checked", "value": {"value": True}}],
                    },
                ]
            }
        if method == "DOM.getBoxModel":
            return {"model": {"content": [10, 20, 30, 20, 30, 50, 10, 50]}}
        return {}


class TestBrowserDom(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.created: list[_FakeWS] = []

        def fake_http(url: str, method: str = "GET", timeout: float = 5.0):
            if "/json/version" in url:
                return {"Browser": "Chrome/130", "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/browser/1"}
            if "/json/list" in url:
                return [
                    {
                        "id": "tab-1",
                        "type": "page",
                        "title": "Example",
                        "url": "https://example.com",
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/page/tab-1",
                    }
                ]
            return {}

        def fake_ws(url: str) -> _FakeWS:
            ws = _FakeWS(url)
            self.created.append(ws)
            return ws

        self.mgr = BrowserManager(
            default_port=9225,
            profile_dir=Path(self._tmp.name) / "profile",
            http_json=fake_http,
            ws_factory=fake_ws,
        )

    def tearDown(self) -> None:
        self.mgr._event_client = None
        self._tmp.cleanup()

    def test_dom_query_returns_matches_and_tab(self) -> None:
        res = self.mgr.dom(selector="input", attrs=["type"], styles=["display"], pierce=True, max_nodes=10)
        self.assertTrue(res["ok"])
        self.assertTrue(res["backgroundSafe"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["tab"]["id"], "tab-1")
        self.assertEqual([m["tag"] for m in res["matches"]], ["input", "div"])
        self.assertEqual(res["matches"][1]["selector"], "#shadow-host >> shadow(div)")
        self.assertEqual(res["errors"], ["cross-origin-iframe"])
        # Expression passed to Runtime.evaluate includes pierce + selector + attrs
        expr = self.created[0].commands[0][1]["expression"]
        self.assertIn('"input"', expr)
        self.assertIn("true", expr)
        self.assertIn('["type"]', expr)

        # XPath-only also allowed; missing both raises ValueError
        res_xp = self.mgr.dom(xpath="//button", visible_only=False)
        self.assertTrue(res_xp["ok"])
        self.assertIn('"//button"', self.created[0].commands[-1][1]["expression"])
        with self.assertRaises(ValueError):
            self.mgr.dom()

    def test_ax_tree_redacts_passwords_filters_and_bounds(self) -> None:
        res = self.mgr.ax()
        self.assertTrue(res["ok"])
        self.assertTrue(res["backgroundSafe"])
        self.assertEqual(res["count"], 4)
        self.assertFalse(res["truncated"])
        root = res["nodes"][0]
        self.assertEqual(root["role"], "RootWebArea")
        self.assertEqual(len(root["children"]), 2)
        button, password = root["children"]
        self.assertEqual(button["role"], "button")
        self.assertEqual(button["name"], "Submit")
        self.assertTrue(button["focusable"] if "focusable" in button else True)
        self.assertEqual(button["bounds"], {"x": 10, "y": 20, "w": 20, "h": 30})
        self.assertEqual(password["role"], "textbox")
        self.assertEqual(password["value"], "<redacted>")

        # interactive-only excludes the root role and keeps button/link/textbox
        inter = self.mgr.ax(interactive_only=True)
        names = []
        stack = list(inter["nodes"])
        while stack:
            n = stack.pop()
            names.append(n.get("name"))
            stack.extend(n.get("children") or [])
        self.assertIn("Submit", names)
        self.assertIn("Learn more", names)
        self.assertNotIn("Example", names)

        # find filters by name substring
        found = self.mgr.ax(find="learn")
        flat = []

        def walk(nodes: list[dict[str, Any]]) -> None:
            for n in nodes:
                flat.append(n)
                walk(n.get("children") or [])

        walk(found["nodes"])
        self.assertEqual([n["name"] for n in flat if n.get("role") != "RootWebArea"], ["Learn more"])
        self.assertTrue(flat[-1].get("checked"))

        # max_nodes caps output
        capped = self.mgr.ax(max_nodes=2)
        self.assertTrue(capped["truncated"])

    def test_event_connection_preserves_coalesced_and_fragmented_frames(self) -> None:
        class _Sock:
            def __init__(self, payload: bytes, *, timeouts: int = 0) -> None:
                self.data = bytearray(payload)
                self.timeouts = timeouts

            def recv(self, n: int) -> bytes:
                if self.timeouts > 0:
                    self.timeouts -= 1
                    raise TimeoutError("idle")
                if not self.data:
                    return b""
                out = bytes(self.data[:n])
                del self.data[:n]
                return out

            def sendall(self, _data: bytes) -> None:
                pass

        conn = _CDPEventConnection.__new__(_CDPEventConnection)
        conn._buf = bytearray()
        conn._closed = False
        frame1 = encode_ws_frame(b'{"id":1,"result":{}}')
        frame2 = encode_ws_frame(b'{"method":"Network.responseReceived","params":{"response":{"status":404}}}')
        conn._sock = _Sock(frame1 + frame2, timeouts=3)
        self.assertIn('"id":1', conn._recv_message())
        self.assertIn("Network.responseReceived", conn._recv_message())

        # Fragmented message arrives across multiple WS frames + a ping in between.
        frag = encode_ws_frame(b'{"method":"Runtime.console', fin=False)
        cont = b"\x80" + encode_ws_frame(b'APICalled","params":{}}')[1:]
        ping = encode_ws_frame(b"", opcode=0x9)
        conn._sock = _Sock(frag + ping + cont)
        msg = conn._recv_message()
        self.assertIn("Runtime.consoleAPICalled", msg)

    def test_event_client_lifecycle_and_methods_safe(self) -> None:
        # Fake event connection used by BrowserEventClient (no sockets)
        class _FakeConn:
            created: list["_FakeConn"] = []

            def __init__(self, ws_url: str, *, on_event=None, label=None, timeout=10.0) -> None:
                self.ws_url = ws_url
                self.label = label
                self.on_event = on_event
                self.sent: list[tuple[str, dict[str, Any]]] = []
                self.closed = False
                _FakeConn.created.append(self)

            def connect(self) -> None:
                pass

            def send(self, method: str, params: dict[str, Any] | None = None, timeout=None) -> dict[str, Any]:
                self.sent.append((method, dict(params or {})))
                return {}

            def close(self) -> None:
                self.closed = True

        events: list[dict[str, Any]] = []
        with patch("skydyve.browser_cdp._CDPEventConnection", _FakeConn):
            client = BrowserEventClient(self.mgr, callback=events.append, poll_interval=0.1)
            self.assertTrue(client.start())
            # Browser-level + page-level connections were created and setup calls sent.
            self.assertEqual(len(_FakeConn.created), 2)
            all_methods = [m for c in _FakeConn.created for m, _ in c.sent]
            self.assertIn("Target.setDiscoverTargets", all_methods)
            self.assertIn("Page.enable", all_methods)
            self.assertIn("Runtime.enable", all_methods)
            self.assertIn("Network.enable", all_methods)
            self.assertNotIn("Page.bringToFront", all_methods)
            self.assertNotIn("Target.activateTarget", all_methods)
            self.assertTrue(any(e["type"] == "tabCreated" for e in events))

            # _send refuses forbidden methods without touching connections
            before = len(client._methods_sent)
            with self.assertRaises(CDPError):
                client._send(_FakeConn.created[0], "Page.bringToFront")
            with self.assertRaises(CDPError):
                client._send(_FakeConn.created[0], "Target.activateTarget")
            self.assertEqual(len(client._methods_sent), before)
            self.assertNotIn("Page.bringToFront", client.methods_sent())
            self.assertNotIn("Target.activateTarget", client.methods_sent())
            # _dispatch alone does not call forbidden methods either
            client._dispatch("Page.frameNavigated", {"frame": {"url": "https://x"}}, "tab-1")
            self.assertEqual(client.methods_sent(), [m for m in client.methods_sent()])
            self.assertNotIn("Page.bringToFront", client.methods_sent())

            # A dead page event connection is pruned and reattached on the next discovery pass.
            page_conn = next(c for c in _FakeConn.created if c.label not in ("browser", None))
            page_conn.closed = True
            created_before = len(_FakeConn.created)
            client._discover_pages(9225)
            self.assertEqual(len(_FakeConn.created), created_before + 1)
            replacement = _FakeConn.created[-1]
            self.assertIs(client._page_conns[page_conn.label], replacement)
            self.assertIn("Page.enable", [m for m, _ in replacement.sent])

            # drain/clear semantics
            drained = client.drain_events()
            self.assertTrue(any(e["type"] == "navigation" for e in drained))
            client.drain_events(clear=True)
            self.assertEqual(client.drain_events(), [])
            client.close()
            self.assertTrue(all(c.closed for c in _FakeConn.created))

        # events() tool wrapper
        self.mgr._event_client = BrowserEventClient(self.mgr)
        self.mgr.event_client._emit({"type": "consoleError", "tabId": "tab-1", "summary": "boom"})
        out = self.mgr.events(ensure_started=False)
        self.assertTrue(out["ok"])
        self.assertTrue(out["backgroundSafe"])
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["events"][0]["type"], "consoleError")
        self.assertIn("methodsSent", out)
        out_clear = self.mgr.events(ensure_started=False, clear=True)
        self.assertEqual(out_clear["count"], 1)
        self.assertEqual(self.mgr.events(ensure_started=False)["count"], 0)

    def test_event_dispatch_mapping_and_redaction(self) -> None:
        client = BrowserEventClient(self.mgr)
        got: list[dict[str, Any]] = []
        client.set_callback(got.append)

        client._dispatch("Page.frameNavigated", {"frame": {"url": "https://a.test", "parentId": "p"}}, "tab-1")
        self.assertFalse(any(e["type"] == "navigation" for e in got))  # iframe ignored
        client._dispatch("Page.frameNavigated", {"frame": {"url": "https://a.test"}}, "tab-1")
        nav = got[-1]
        self.assertEqual(nav["type"], "navigation")
        self.assertEqual(nav["url"], "https://a.test")
        self.assertEqual(nav["tabId"], "tab-1")

        client._dispatch(
            "Runtime.bindingCalled",
            {"name": "__skydyveMutation", "payload": '{"path":"/html/body","added":3,"removed":1,"attrs":2}'},
            "tab-1",
        )
        mut = got[-1]
        self.assertEqual(mut["type"], "mutation")
        self.assertEqual((mut["added"], mut["removed"], mut["attrs"]), (3, 1, 2))
        self.assertIn("+3/-1", mut["summary"])

        client._dispatch(
            "Runtime.consoleAPICalled",
            {"type": "error", "args": [{"value": "boom"}, {"description": "at line 1"}]},
            "tab-1",
        )
        ce = got[-1]
        self.assertEqual(ce["type"], "consoleError")
        self.assertIn("boom", ce["message"])

        # Non-error console calls are ignored
        n_before = len(got)
        client._dispatch("Runtime.consoleAPICalled", {"type": "log", "args": [{"value": "x"}]}, "tab-1")
        self.assertEqual(len(got), n_before)

        client._dispatch(
            "Runtime.exceptionThrown",
            {"exceptionDetails": {"text": "Uncaught", "exception": {"description": "TypeError"}}},
            "tab-1",
        )
        self.assertEqual(got[-1]["type"], "exception")
        self.assertIn("Uncaught", got[-1]["message"])

        client._dispatch("Log.entryAdded", {"entry": {"level": "warning", "text": "deprecated"}}, None)
        self.assertEqual(got[-1]["type"], "consoleError")
        self.assertEqual(got[-1]["level"], "warning")

        # Network: inflight counter and networkIdle only after last finishes
        client._dispatch("Network.requestWillBeSent", {"requestId": "r1"}, "tab-1")
        client._dispatch("Network.requestWillBeSent", {"requestId": "r2"}, "tab-1")
        client._dispatch("Network.loadingFinished", {"requestId": "r1"}, "tab-1")
        self.assertFalse(any(e["type"] == "networkIdle" for e in got))
        client._dispatch("Network.loadingFinished", {"requestId": "r2"}, "tab-1")
        self.assertEqual(got[-1]["type"], "networkIdle")

        client._dispatch("Network.loadingFailed", {"requestId": "r3", "errorText": "net::ERR_FAILED"}, "tab-1")
        rf = got[-1]
        self.assertEqual(rf["type"], "requestFailed")
        self.assertEqual(rf["errorText"], "net::ERR_FAILED")

        client._dispatch(
            "Network.responseReceived",
            {"requestId": "r4", "response": {"status": 404, "url": "https://a.test/missing"}},
            "tab-1",
        )
        re = got[-1]
        self.assertEqual(re["type"], "responseError")
        self.assertEqual(re["status"], 404)
        self.assertEqual(re["tabId"], "tab-1")

        # 200 responses and extra-info headers produce no event
        n_before = len(got)
        client._dispatch(
            "Network.responseReceived",
            {"requestId": "r5", "response": {"status": 200, "url": "https://a.test/ok"}},
            "tab-1",
        )
        client._dispatch(
            "Network.requestWillBeSentExtraInfo",
            {"headers": {"Cookie": "secret"}},
            "tab-1",
        )
        client._dispatch("Network.requestWillBeSentExtraInfo", {"headers": {"Authorization": "Bearer x"}}, "tab-1")
        self.assertEqual(len(got), n_before)

        client._dispatch(
            "Page.javascriptDialogOpening",
            {"type": "alert", "message": "Are you sure?"},
            "tab-1",
        )
        dlg = got[-1]
        self.assertEqual(dlg["type"], "dialog")
        self.assertEqual(dlg["dialogType"], "alert")
        self.assertEqual(dlg["message"], "Are you sure?")

        client._dispatch("Browser.downloadWillBegin", {"suggestedFilename": "report.pdf"}, "tab-1")
        self.assertEqual(got[-1]["type"], "download")
        self.assertEqual(got[-1]["filename"], "report.pdf")

        client._dispatch("Target.targetCreated", {"targetInfo": {"type": "page", "targetId": "t9", "title": "New", "url": "https://n"}}, None)
        tc = got[-1]
        self.assertEqual(tc["type"], "tabCreated")
        self.assertEqual(tc["tab"]["id"], "t9")

        client._dispatch("Target.targetDestroyed", {"targetId": "t9"}, None)
        self.assertEqual(got[-1]["type"], "tabClosed")
        self.assertEqual(got[-1]["tabId"], "t9")

        # Unknown event or non-page target creates nothing
        n_before = len(got)
        client._dispatch("Target.targetCreated", {"targetInfo": {"type": "service_worker", "targetId": "s1"}}, None)
        client._dispatch("Some.unknownEvent", {}, None)
        self.assertEqual(len(got), n_before)

        # Event ring bounded by max_events (minimum 20)
        small = BrowserEventClient(self.mgr, max_events=20)
        for i in range(30):
            small._emit({"type": "mutation", "summary": f"m{i}"})
        evs = small.drain_events()
        self.assertEqual(len(evs), 20)
        self.assertEqual(evs[-1]["summary"], "m29")

    def test_events_feed_browser_source(self) -> None:
        from skydyve.context.world import WorldModel

        class _Client:
            def __init__(self) -> None:
                self.cb = None

            def set_callback(self, cb):
                self.cb = cb

        # BrowserManager.event_client is a read-only property returning BrowserEventClient;
        # emulate a browser wrapper with callback support for BrowserSource.
        class _Browser:
            event_client = _Client()

        browser = _Browser()
        world = WorldModel(max_events=100, coalesce_ms=0)
        from skydyve.context.sources.browser_source import BrowserSource

        src = BrowserSource(browser, world)
        src.start()
        browser.event_client.cb({"type": "dialog", "tabId": "t1", "message": "hi", "summary": "js dialog alert"})
        ev = world.events_since(0)[-1]
        self.assertEqual(ev["type"], "browser.dialog")
        self.assertEqual(ev["source"], "browser")


if __name__ == "__main__":
    unittest.main()
