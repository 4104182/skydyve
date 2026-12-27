"""Unit tests for idle-gated, time-bounded keyboard focus leases."""

from __future__ import annotations

import unittest
from typing import Any

from skydyve.focus_lease import FocusLeaseManager, LeaseDenied
from skydyve.user_guard import UserPriorityGuard


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _Provider:
    name = "fake"

    def __init__(self, *, available: bool = True, caps: dict[str, bool] | None = None) -> None:
        self.available_flag = available
        self.caps = caps if caps is not None else {"focus_no_raise": True, "restore_focus": True}
        self.focus_calls: list[tuple[str, int]] = []
        self.restore_calls: list[str] = []
        self.grant_result: tuple[bool, str] = (True, "gnome-focus-no-raise")
        self.raise_exc: Exception | None = None

    def available(self) -> bool:
        return self.available_flag

    def capabilities(self) -> dict[str, bool]:
        return dict(self.caps)

    def focus_no_raise(self, wm_id: str, ttl_ms: int = 0) -> tuple[bool, str]:
        self.focus_calls.append((wm_id, ttl_ms))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.grant_result

    def restore_focus(self, wm_id: str) -> bool:
        self.restore_calls.append(wm_id)
        return True


def _guard(idle_ms: int, *, active: bool = False) -> Any:
    # UserPriorityGuard with static idle reading; mark active by returning low idle.
    return UserPriorityGuard(
        idle_provider=lambda: idle_ms,
        clock=lambda: 100.0,
        sleeper=lambda _s: None,
        enabled=True,
        idle_threshold_ms=1500,
        yield_wait_seconds=0.0,
    ) if not active else _AlwaysActiveGuard()


class _AlwaysActiveGuard:
    def is_user_active(self) -> tuple[bool, int | None]:
        return True, 100

    def status(self) -> dict[str, Any]:
        return {"active": True}


class _StaticGuard:
    def __init__(self, active: bool, idle_ms: int | None) -> None:
        self.active = active
        self.idle_ms = idle_ms

    def is_user_active(self) -> tuple[bool, int | None]:
        return self.active, self.idle_ms


class TestFocusLease(unittest.TestCase):
    def test_available_capabilities(self) -> None:
        self.assertEqual(FocusLeaseManager(None, _StaticGuard(False, 9000)).available(), (False, "no-wm-provider"))
        prov = _Provider(available=False)
        self.assertEqual(FocusLeaseManager(prov, _StaticGuard(False, 9000)).available(), (False, "wm-provider-unavailable"))
        prov = _Provider(caps={"focus_no_raise": False})
        self.assertEqual(FocusLeaseManager(prov, _StaticGuard(False, 9000)).available(), (False, "focus_no_raise-unsupported"))
        prov = _Provider(caps={"focus_no_raise": True})
        self.assertEqual(FocusLeaseManager(prov, _StaticGuard(False, 9000)).available(), (True, "ok"))

    def test_acquire_denied_when_user_active_or_not_idle_enough(self) -> None:
        prov = _Provider()
        mgr = FocusLeaseManager(prov, _StaticGuard(True, 5000), idle_ms=1500, max_ms=3000)
        with self.assertRaises(LeaseDenied) as ctx:
            mgr.acquire("0x2")
        self.assertEqual(ctx.exception.code, "user_active")
        self.assertEqual(prov.focus_calls, [])

        mgr = FocusLeaseManager(prov, _StaticGuard(False, 500), idle_ms=1500, max_ms=3000)
        with self.assertRaises(LeaseDenied) as ctx2:
            mgr.acquire("0x2")
        self.assertEqual(ctx2.exception.code, "user_active")
        self.assertEqual(prov.focus_calls, [])

        # Unsupported provider
        prov2 = _Provider(caps={"focus_no_raise": False})
        with self.assertRaises(LeaseDenied) as ctx3:
            FocusLeaseManager(prov2, _StaticGuard(False, 9000)).acquire("0x2")
        self.assertEqual(ctx3.exception.code, "unsupported")

    def test_acquire_success_validate_ttl_and_user_abort(self) -> None:
        clock = _FakeClock()
        prov = _Provider()
        guard = _StaticGuard(False, 5000)
        mgr = FocusLeaseManager(prov, guard, idle_ms=1500, max_ms=3000, clock=clock)
        grant = mgr.acquire("0x2", previous="0x1")
        self.assertEqual(grant.target, "0x2")
        self.assertEqual(grant.previous, "0x1")
        self.assertEqual(grant.ttl_ms, 3000)
        self.assertEqual(grant.method, "gnome-focus-no-raise")
        self.assertEqual(prov.focus_calls, [("0x2", 3000)])
        self.assertTrue(mgr.validate(grant))
        self.assertTrue(mgr.status()["active"])
        self.assertEqual(mgr.status()["target"], "0x2")

        # User becomes active mid-sequence -> aborted
        guard.active = True
        guard.idle_ms = 20
        self.assertFalse(mgr.validate(grant))
        self.assertTrue(grant.aborted)

        # Fresh grant expires after TTL
        guard.active = False
        guard.idle_ms = 5000
        grant2 = mgr.acquire("0x3")
        clock.now += 3.0
        self.assertFalse(mgr.validate(grant2))
        self.assertTrue(grant2.aborted)

        # Release restores previous focus on the first release only
        grant3 = mgr.acquire("0x4", previous="0x2")
        self.assertTrue(mgr.release(grant3))
        self.assertEqual(prov.restore_calls, ["0x2"])
        self.assertFalse(mgr.release(grant3))
        self.assertFalse(grant3.released is False)
        # Release without previous does not call restore
        grant4 = mgr.acquire("0x5")
        self.assertFalse(mgr.release(grant4))
        self.assertEqual(prov.restore_calls, ["0x2"])
        # release(None) releases current (returns whether prior focus was restored)
        grant5 = mgr.acquire("0x6")
        self.assertFalse(mgr.release(grant5))
        self.assertTrue(grant5.released)
        self.assertFalse(mgr.status()["active"])
        self.assertFalse(mgr.release(None))

    def test_failed_provider_call_denies(self) -> None:
        prov = _Provider()
        prov.grant_result = (False, "focus_no_raise-failed")
        mgr = FocusLeaseManager(prov, _StaticGuard(False, 9000))
        with self.assertRaises(LeaseDenied) as ctx:
            mgr.acquire("0x2")
        self.assertEqual(ctx.exception.code, "focus_no_raise-failed")

        prov.raise_exc = RuntimeError("Wayland forbids focus")
        with self.assertRaises(LeaseDenied) as ctx2:
            mgr.acquire("0x2")
        self.assertEqual(ctx2.exception.code, "failed")

        # Guard error -> treated as active/denied
        class _BrokenGuard:
            def is_user_active(self):
                raise RuntimeError("no xprintidle")

        with self.assertRaises(LeaseDenied) as ctx3:
            FocusLeaseManager(_Provider(), _BrokenGuard()).acquire("0x2")
        self.assertEqual(ctx3.exception.code, "user_active")

    def test_max_lease_clamped(self) -> None:
        mgr = FocusLeaseManager(_Provider(), _StaticGuard(False, 9000), idle_ms=50, max_ms=99999)
        self.assertEqual(mgr.max_ms, 6000)
        self.assertEqual(mgr.idle_ms, 200)
        st = mgr.status()
        self.assertFalse(st["active"])
        self.assertIsNone(st["target"])
        self.assertEqual(st["reason"], "ok")


if __name__ == "__main__":
    unittest.main()
