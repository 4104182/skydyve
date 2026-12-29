"""Tests for the zero-dependency full-screen, mouse-interactive Skydyve TUI."""

from __future__ import annotations

import os
import pty
import select
import threading
import time
import unittest

from skydyve.tui import (
    ALT_ENTER,
    ALT_EXIT,
    MOUSE_OFF,
    MOUSE_ON,
    FullScreenTerm,
    HitRegion,
    InstallApp,
    InstallOptions,
    UninstallApp,
    parse_input_events,
)


def _sgr_mouse(btn: int, x: int, y: int, *, release: bool = False) -> bytes:
    suffix = "m" if release else "M"
    return f"\x1b[<{btn};{x};{y}{suffix}".encode("ascii")


class _PtyHarness:
    """Pseudo-terminal with a continuous background reader so writes never block."""

    def __init__(self) -> None:
        self.master, self.slave = pty.openpty()
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._reader = threading.Thread(target=self._drain_loop, daemon=True)
        self._reader.start()

    def _drain_loop(self) -> None:
        while not self._stop.is_set():
            try:
                r, _, _ = select.select([self.master], [], [], 0.02)
            except (OSError, ValueError):
                break
            if not r:
                continue
            try:
                chunk = os.read(self.master, 16384)
            except OSError:
                break
            if not chunk:
                break
            with self._lock:
                self._buf.extend(chunk)

    def output(self) -> str:
        with self._lock:
            return self._buf.decode("utf-8", errors="ignore")

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def wait_for(self, pred, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    def close(self) -> None:
        self._stop.set()
        self._reader.join(timeout=1.0)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


class TestInputParsingAndHitTest(unittest.TestCase):
    def test_sgr_mouse_hover_click_and_wheel(self) -> None:
        raw = (
            _sgr_mouse(35, 12, 5)
            + _sgr_mouse(0, 14, 6)
            + _sgr_mouse(0, 14, 6, release=True)
            + _sgr_mouse(64, 60, 10)
            + _sgr_mouse(65, 60, 10)
        )
        events, rest = parse_input_events(raw)
        self.assertEqual(rest, b"")
        self.assertEqual(
            [(e.kind, e.x, e.y) for e in events],
            [
                ("mouse_move", 12, 5),
                ("mouse_down", 14, 6),
                ("mouse_up", 14, 6),
                ("wheel_up", 60, 10),
                ("wheel_down", 60, 10),
            ],
        )

    def test_keyboard_and_incomplete_sgr_buffering(self) -> None:
        events, rest = parse_input_events(b"\x1b[A\x1b[B\t\x1b[Z \rq\x1b[<0;12;")
        self.assertEqual(
            [e.value for e in events],
            ["up", "down", "tab", "shift_tab", "space", "enter", "q"],
        )
        self.assertEqual(rest, b"\x1b[<0;12;")

    def test_hit_region_contains(self) -> None:
        r = HitRegion("btn:install", 4, 20, 22, 20, "button")
        self.assertTrue(r.contains(4, 20))
        self.assertTrue(r.contains(22, 20))
        self.assertFalse(r.contains(3, 20))
        self.assertFalse(r.contains(10, 19))


class TestFullScreenAppsInPty(unittest.TestCase):
    def test_install_app_mouse_toggle_and_cancel_restores_term(self) -> None:
        pty_h = _PtyHarness()
        app_thread: threading.Thread | None = None
        try:
            term = FullScreenTerm(in_fd=pty_h.slave, out_fd=pty_h.slave, cols=100, rows=28)
            app = InstallApp(options=InstallOptions(), yes=False, session_type="wayland", term=term)
            res_holder: dict = {}

            app_thread = threading.Thread(
                target=lambda: res_holder.update(res=app.run(lambda _o, _u: {"shouldNotRun": True})),
                daemon=True,
            )
            app_thread.start()
            self.assertTrue(pty_h.wait_for(lambda: any(h.region_id == "opt:ocr" for h in app._hits)))
            self.assertIn(ALT_ENTER, pty_h.output())
            self.assertIn(MOUSE_ON, pty_h.output())

            ocr_hit = next(h for h in app._hits if h.region_id == "opt:ocr")
            cancel_hit = next(h for h in app._hits if h.region_id == "btn:cancel")
            pty_h.send(_sgr_mouse(35, ocr_hit.x1 + 2, ocr_hit.y1))
            pty_h.send(_sgr_mouse(0, ocr_hit.x1 + 2, ocr_hit.y1))
            self.assertTrue(pty_h.wait_for(lambda: not app.options.include_ocr))
            pty_h.send(_sgr_mouse(0, cancel_hit.x1 + 2, cancel_hit.y1))
            app_thread.join(timeout=3.0)
            self.assertFalse(app_thread.is_alive())
            self.assertTrue(res_holder["res"].get("cancelled"))
            self.assertTrue(pty_h.wait_for(lambda: ALT_EXIT in pty_h.output() and MOUSE_OFF in pty_h.output()))
        finally:
            if app_thread is not None and app_thread.is_alive():
                app.term._interrupted = True
                app_thread.join(timeout=2.0)
            pty_h.close()

    def test_install_app_mouse_click_install_scroll_and_exit(self) -> None:
        pty_h = _PtyHarness()
        app_thread: threading.Thread | None = None
        try:
            term = FullScreenTerm(in_fd=pty_h.slave, out_fd=pty_h.slave, cols=100, rows=28)
            app = InstallApp(options=InstallOptions(), yes=False, session_type="wayland", term=term)
            res_holder: dict = {}

            def _fake_install(opts: InstallOptions, ui: InstallApp) -> dict:
                ui.update("deps", "done", "all ready")
                ui.update("launcher", "done", "/tmp/skydyve")
                return {"ok": True, "launcher": "/tmp/skydyve", "configuredAgents": opts.agents}

            app_thread = threading.Thread(
                target=lambda: res_holder.update(app.run(_fake_install)),
                daemon=True,
            )
            app_thread.start()
            self.assertTrue(pty_h.wait_for(lambda: any(h.region_id == "btn:install" for h in app._hits)))
            install_hit = next(h for h in app._hits if h.region_id == "btn:install")
            pty_h.send(_sgr_mouse(0, install_hit.x1 + 2, install_hit.y1))
            self.assertTrue(pty_h.wait_for(lambda: app._phase == "done" and any(h.region_id == "btn:exit" for h in app._hits)))
            pty_h.send(_sgr_mouse(64, 75, 10) + _sgr_mouse(65, 75, 10))
            time.sleep(0.08)
            exit_hit = next(h for h in app._hits if h.region_id == "btn:exit")
            pty_h.send(_sgr_mouse(0, exit_hit.x1 + 2, exit_hit.y1))
            app_thread.join(timeout=3.0)
            self.assertFalse(app_thread.is_alive())
            self.assertTrue(res_holder.get("ok"))
        finally:
            if app_thread is not None and app_thread.is_alive():
                app.term._interrupted = True
                app_thread.join(timeout=2.0)
            pty_h.close()

    def test_uninstall_app_keep_and_confirm_buttons(self) -> None:
        # 1. Click KEEP -> cancelled, worker never called
        p1 = _PtyHarness()
        t1: threading.Thread | None = None
        try:
            called: list[bool] = []
            app = UninstallApp(yes=False, term=FullScreenTerm(in_fd=p1.slave, out_fd=p1.slave, cols=100, rows=26))
            out: dict = {}
            t1 = threading.Thread(
                target=lambda: out.update(app.run(lambda _ui: (called.append(True), {"ok": True})[1])),
                daemon=True,
            )
            t1.start()
            self.assertTrue(p1.wait_for(lambda: any(h.region_id == "btn:keep" for h in app._hits)))
            keep_hit = next(h for h in app._hits if h.region_id == "btn:keep")
            p1.send(_sgr_mouse(0, keep_hit.x1 + 2, keep_hit.y1))
            t1.join(timeout=3.0)
            self.assertFalse(t1.is_alive())
            self.assertTrue(out.get("cancelled"))
            self.assertEqual(called, [])
        finally:
            if t1 is not None and t1.is_alive():
                app.term._interrupted = True
                t1.join(timeout=2.0)
            p1.close()

        # 2. Click CONFIRM UNINSTALL -> runs worker and exits via EXIT button
        p2 = _PtyHarness()
        t2: threading.Thread | None = None
        try:
            app2 = UninstallApp(yes=False, term=FullScreenTerm(in_fd=p2.slave, out_fd=p2.slave, cols=100, rows=26))
            out2: dict = {}
            t2 = threading.Thread(
                target=lambda: out2.update(app2.run(lambda ui: (ui.update("cleanup", "done", "removed"), {"ok": True})[1])),
                daemon=True,
            )
            t2.start()
            self.assertTrue(p2.wait_for(lambda: any(h.region_id == "btn:confirm" for h in app2._hits)))
            go_hit = next(h for h in app2._hits if h.region_id == "btn:confirm")
            p2.send(_sgr_mouse(0, go_hit.x1 + 2, go_hit.y1))
            self.assertTrue(p2.wait_for(lambda: app2._phase == "done" and any(h.region_id == "btn:exit" for h in app2._hits)))
            ex_hit = next(h for h in app2._hits if h.region_id == "btn:exit")
            p2.send(_sgr_mouse(0, ex_hit.x1 + 2, ex_hit.y1))
            t2.join(timeout=3.0)
            self.assertFalse(t2.is_alive())
            self.assertTrue(out2.get("ok"))
        finally:
            if t2 is not None and t2.is_alive():
                app2.term._interrupted = True
                t2.join(timeout=2.0)
            p2.close()

    def test_differential_render_and_agent_shortcuts_and_suspend(self) -> None:
        p = _PtyHarness()
        t: threading.Thread | None = None
        try:
            term = FullScreenTerm(in_fd=p.slave, out_fd=p.slave, cols=100, rows=28)
            term.enter()
            frame = ["╭" + "─" * 98 + "╮", "│ hello" + " " * 92 + "│"]
            term.render(frame)
            time.sleep(0.05)
            size_after_first = len(p.output())
            # Identical frame should produce zero extra bytes (row-level diff!)
            term.render(frame)
            time.sleep(0.05)
            self.assertEqual(len(p.output()), size_after_first)
            # Suspend & resume round-trip safely
            term.suspend()
            term.resume()
            term.exit()

            # Keyboard 'n' clears all agents, 'a' selects all agents
            app = InstallApp(options=InstallOptions(), yes=False, term=FullScreenTerm(in_fd=p.slave, out_fd=p.slave, cols=100, rows=28))
            res: dict = {}
            t = threading.Thread(target=lambda: res.update(app.run(lambda _o, _u: {"ok": True})), daemon=True)
            t.start()
            self.assertTrue(p.wait_for(lambda: len(app._hits) > 0))
            p.send(b"n")
            self.assertTrue(p.wait_for(lambda: len(app.options.agents) == 0))
            p.send(b"a")
            self.assertTrue(p.wait_for(lambda: len(app.options.agents) == 5))
            p.send(b"q")
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive())
            self.assertTrue(res.get("cancelled"))
        finally:
            if t is not None and t.is_alive():
                app.term._interrupted = True
                t.join(timeout=2.0)
            p.close()

    def test_80_col_fit_no_black_button_bg_and_yes_auto_exit(self) -> None:
        from skydyve.tui import _format_button

        # Unselected buttons must NOT hardcode black background ';40'
        btn_plain = _format_button("INSTALL SKYDYVE", focused=False, hovered=False, primary=True, danger=False, color=True)
        self.assertNotIn(";40", btn_plain)
        btn_danger = _format_button("CANCEL", focused=False, hovered=False, primary=False, danger=True, color=True)
        self.assertNotIn(";40", btn_danger)

        # At 80x24, every toggle label must appear completely unclipped
        app = InstallApp(options=InstallOptions(), yes=False, term=FullScreenTerm(cols=80, rows=24))
        app.term.color = False
        lines, _ = app._build_frame(80, 24)
        joined = "\n".join(lines)
        for _id, label, _checked in app._toggle_items():
            self.assertIn(label, joined)

        # yes=True with auto_exit_on_yes=True exits cleanly without hanging
        p = _PtyHarness()
        t: threading.Thread | None = None
        try:
            app_y = InstallApp(options=InstallOptions(), yes=True, term=FullScreenTerm(in_fd=p.slave, out_fd=p.slave, cols=80, rows=24))
            out: dict = {}
            t = threading.Thread(
                target=lambda: out.update(app_y.run(lambda _o, _u: {"ok": True}, auto_exit_on_yes=True)),
                daemon=True,
            )
            t.start()
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive())
            self.assertTrue(out.get("ok"))
        finally:
            if t is not None and t.is_alive():
                app_y.term._interrupted = True
                t.join(timeout=2.0)
            p.close()


if __name__ == "__main__":
    unittest.main()
