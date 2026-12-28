// Skydyve Bridge — GNOME Shell 45+/50 ESM extension.
// Exposes org.skydyve.Shell at /org/skydyve/Shell over the user session D-Bus.
// Security: user-session only; no eval, no file I/O, no network, no persistence;
// all ids validated; ttl clamped to 0..5000 ms.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {SkydyveHud} from './overlay.js';

const IFACE = `
<node>
  <interface name="org.skydyve.Shell">
    <method name="ListWindows">
      <arg type="a(a{sv})" direction="out" name="windows"/>
    </method>
    <method name="Lower">
      <arg type="t" direction="in" name="id"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
    <method name="RestoreFocus">
      <arg type="t" direction="in" name="id"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
    <method name="FocusNoRaise">
      <arg type="t" direction="in" name="id"/>
      <arg type="i" direction="in" name="ttlMs"/>
      <arg type="b" direction="out" name="ok"/>
      <arg type="s" direction="out" name="reason"/>
    </method>
    <method name="ArmBackgroundLaunch">
      <arg type="i" direction="in" name="pid"/>
      <arg type="i" direction="in" name="ttlMs"/>
      <arg type="t" direction="in" name="restoreFocusId"/>
      <arg type="s" direction="out" name="token"/>
    </method>
    <method name="WatchBelow">
      <arg type="at" direction="in" name="ids"/>
      <arg type="i" direction="in" name="ttlMs"/>
      <arg type="s" direction="out" name="token"/>
    </method>
    <method name="ReleaseBelow">
      <arg type="s" direction="in" name="token"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
    <method name="Cancel">
      <arg type="s" direction="in" name="token"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
    <signal name="Created">
      <arg type="a{sv}" name="window"/>
    </signal>
    <signal name="Closed">
      <arg type="t" name="id"/>
    </signal>
    <signal name="FocusChanged">
      <arg type="t" name="newId"/>
      <arg type="t" name="oldId"/>
    </signal>
    <signal name="Restacked"/>
    <signal name="TitleChanged">
      <arg type="t" name="id"/>
      <arg type="s" name="title"/>
    </signal>
    <signal name="DemandsAttention">
      <arg type="t" name="id"/>
    </signal>
  </interface>
</node>`;

const MAX_TTL_MS = 5000;
const CLAMP_TTL = (v) => Math.max(0, Math.min(MAX_TTL_MS, Number.isFinite(Number(v)) ? Math.trunc(Number(v)) : 0));
const VALID_ID = (v) => {
  try {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 && Number.isSafeInteger(n) ? n : null;
  } catch (_e) {
    return null;
  }
};

function windowToDict(win, stackIndex) {
  const rect = win.get_frame_rect ? win.get_frame_rect() : win.get_rect();
  const ws = win.get_workspace ? win.get_workspace() : null;
  const appId = (win.get_gtk_application_id && win.get_gtk_application_id())
    || (win.get_sandboxed_app_id && win.get_sandboxed_app_id())
    || (win.get_wm_class && win.get_wm_class())
    || '';
  let pid = 0;
  try {
    pid = win.get_pid ? win.get_pid() : 0;
  } catch (_e) {
    pid = 0;
  }
  let above = false;
  let below = false;
  try {
    above = !!(win.is_above && win.is_above());
    below = !!(win.is_below && win.is_below());
  } catch (_e) {
    above = false;
    below = false;
  }
  return {
    id: glibU64(win.get_stable_sequence()),
    metaId: glibU64(win.get_id()),
    pid: pid,
    appId: appId,
    title: String(win.get_title() || ''),
    stackIndex: stackIndex,
    focused: !!win.has_focus(),
    minimized: !!win.minimized,
    fullscreen: !!(win.fullscreen || (win.is_fullscreen && win.is_fullscreen())),
    rect: [rect.x, rect.y, rect.width, rect.height],
    workspace: ws && Number.isFinite(ws.index()) ? ws.index() : 0,
    above: above,
    below: below,
    windowType: String(win.get_window_type ? win.get_window_type() : ''),
  };
}

function glibU64(n) {
  const v = Number(n);
  return Number.isFinite(v) && v >= 0 ? v : 0;
}

function toVariantDict(obj) {
  const out = {};
  for (const [k, v] of Object.entries(obj)) {
    if (k === 'id' || k === 'metaId') out[k] = new GLib.Variant('x', Math.trunc(Number(v) || 0));
    else if (k === 'pid' || k === 'stackIndex' || k === 'workspace') out[k] = new GLib.Variant('i', Math.trunc(Number(v) || 0));
    else if (typeof v === 'boolean') out[k] = new GLib.Variant('b', v);
    else if (Array.isArray(v) && v.length === 4) out[k] = new GLib.Variant('(iiii)', v.map((x) => Math.trunc(Number(x) || 0)));
    else if (typeof v === 'number') out[k] = new GLib.Variant('i', Math.trunc(v));
    else out[k] = new GLib.Variant('s', String(v === null || v === undefined ? '' : v));
  }
  return out;
}

const SkydyveBridge = GObject.registerClass(
class SkydyveBridge extends GObject.Object {
  _init() {
    super._init();
    this._dbus = null;
    this._tokens = new Map();
    this._tokenSeq = 1;
    this._lastFocused = 0;
    this._signals = [];
    this._focusNoRaiseOk = true;
    this._stackOf = new Map();
    this._connectSignals();
    this._export();
  }

  _connectSignals() {
    const display = global.display;
    this._signals.push([display, display.connect('window-created', (_d, win) => this._onCreated(win))]);
    this._signals.push([display, display.connect('notify::focus-window', () => this._onFocusChanged())]);
    this._signals.push([display, display.connect('restacked', () => {
      this._emit('Restacked', null);
      this._guardWatched();
    })]);
    this._signals.push([display, display.connect('window-demands-attention', (_d, win) => {
      this._emit('DemandsAttention', new GLib.Variant('(t)', [glibU64(win.get_stable_sequence())]));
    })]);

    for (const win of global.display.list_all_windows ? global.display.list_all_windows() : []) {
      try {
        this._signals.push([win, win.connect('unmanaged', () => this._onUnmanaged(win))]);
        this._signals.push([win, win.connect('notify::title', () => {
          this._emit('TitleChanged', new GLib.Variant('(ts)', [glibU64(win.get_stable_sequence()), String(win.get_title() || '')]));
        })]);
      } catch (_e) {
        // ignore transient windows
      }
    }
  }

  _connectWindow(win) {
    try {
      this._signals.push([win, win.connect('unmanaged', () => this._onUnmanaged(win))]);
      this._signals.push([win, win.connect('notify::title', () => {
        this._emit('TitleChanged', new GLib.Variant('(ts)', [glibU64(win.get_stable_sequence()), String(win.get_title() || '')]));
      })]);
    } catch (_e) {
      // ignore
    }
  }

  _onCreated(win) {
    this._connectWindow(win);
    const id = glibU64(win.get_stable_sequence());
    const pid = (() => { try { return win.get_pid ? win.get_pid() : 0; } catch (_e) { return 0; } })();
    this._emit('Created', new GLib.Variant('(a{sv})', [toVariantDict(windowToDict(win, null))]));
    // Arm-background-launch tokens for this pid
    for (const [token, entry] of Array.from(this._tokens.entries())) {
      if (entry.kind === 'arm' && entry.pid === pid) {
        entry.createdIds.add(id);
        this._lowerAndRestore(win, entry.restoreId, entry);
        this._tokens.delete(token);
      }
    }
    GLib.timeout_add(GLib.PRIORITY_DEFAULT, 120, () => {
      this._guardWatched();
      return GLib.SOURCE_REMOVE;
    });
  }

  _onUnmanaged(win) {
    const id = glibU64(win.get_stable_sequence());
    this._emit('Closed', new GLib.Variant('(t)', [id]));
  }

  _onFocusChanged() {
    const focused = global.display.focus_window;
    const id = focused ? glibU64(focused.get_stable_sequence()) : 0;
    const old = this._lastFocused;
    if (id !== old) {
      this._lastFocused = id;
      this._emit('FocusChanged', new GLib.Variant('(tt)', [id, old]));
    }
  }

  _emit(name, variant) {
    try {
      this._dbus.emit_signal(name, variant);
    } catch (_e) {
      // best-effort signal emission
    }
  }

  _allWindows() {
    const wins = global.display.list_all_windows ? global.display.list_all_windows() : [];
    return wins.filter((w) => !w.is_skip_taskbar || !w.is_skip_taskbar());
  }

  _byId(id) {
    const wanted = VALID_ID(id);
    if (wanted === null) return null;
    for (const w of this._allWindows()) {
      if (glibU64(w.get_stable_sequence()) === wanted) return w;
    }
    return null;
  }

  _stack() {
    try {
      const wins = this._allWindows();
      const sorted = typeof global.display.sort_windows_by_stacking === 'function'
        ? global.display.sort_windows_by_stacking(wins)
        : wins;
      // Meta sorts bottom-to-top; stackIndex 0 = topmost.
      return sorted.slice().reverse();
    } catch (_e) {
      return [];
    }
  }

  _stackOrder() {
    return this._stack().map((w) => glibU64(w.get_stable_sequence()));
  }

  _lowerAndRestore(win, restoreId, entry) {
    try {
      win.lower();
    } catch (_e) {
      // ignore
    }
    const rid = VALID_ID(restoreId);
    if (rid !== null) {
      const prev = this._byId(rid);
      if (prev && !prev.has_focus()) {
        try {
          prev.focus(global.get_current_time());
          if (!prev.has_focus() && prev.activate) prev.activate(global.get_current_time());
        } catch (_e) {
          // ignore
        }
      }
    }
    if (entry) entry.lowered = true;
  }

  _guardWatched() {
    const now = Date.now();
    for (const [token, entry] of Array.from(this._tokens.entries())) {
      if (entry.kind !== 'watch') continue;
      if (entry.expires <= now) {
        this._tokens.delete(token);
        continue;
      }
      const focused = global.display.focus_window;
      if (!focused) continue;
      const fid = glibU64(focused.get_stable_sequence());
      if (entry.ids.has(fid)) {
        // Watched background window got focus (e.g. self-activation): lower and restore user's window.
        try {
          focused.lower();
        } catch (_e) {
          // ignore
        }
        const prev = this._byId(entry.userFocus);
        if (prev && !entry.idSet(prev)) {
          try {
            prev.focus(global.get_current_time());
            if (!prev.has_focus() && prev.activate) prev.activate(global.get_current_time());
          } catch (_e) {
            // ignore
          }
        }
      } else if (entry.ids.size > 0) {
        entry.userFocus = fid;
      }
    }
  }

  _export() {
    this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
    this._dbus.export(Gio.DBus.session, '/org/skydyve/Shell');
    this._busOwnerId = Gio.bus_own_name(
      Gio.BusType.SESSION,
      'org.skydyve.Shell',
      Gio.BusNameOwnerFlags.NONE,
      null,
      null,
      null
    );
  }

  // ---------------------------------------------------------------- D-Bus methods
  ListWindows() {
    const stack = this._stack();
    const index = new Map();
    stack.forEach((w, i) => index.set(glibU64(w.get_stable_sequence()), i));
    const all = this._allWindows();
    all.sort((a, b) => {
      const ai = index.has(glibU64(a.get_stable_sequence())) ? index.get(glibU64(a.get_stable_sequence())) : 9999;
      const bi = index.has(glibU64(b.get_stable_sequence())) ? index.get(glibU64(b.get_stable_sequence())) : 9999;
      return ai - bi;
    });
    return all.map((w) => toVariantDict(windowToDict(w, index.has(glibU64(w.get_stable_sequence())) ? index.get(glibU64(w.get_stable_sequence())) : -1)));
  }

  Lower(id) {
    const win = this._byId(id);
    if (!win) return false;
    try {
      win.lower();
      return true;
    } catch (_e) {
      return false;
    }
  }

  RestoreFocus(id) {
    const win = this._byId(id);
    if (!win) return false;
    try {
      win.focus(global.get_current_time());
      if (!win.has_focus()) {
        if (typeof win.activate === 'function') win.activate(global.get_current_time());
      }
      return !!win.has_focus();
    } catch (_e) {
      return false;
    }
  }

  FocusNoRaise(id, ttlMs) {
    if (!this._focusNoRaiseOk) return [false, 'unsupported'];
    const win = this._byId(id);
    if (!win) return [false, 'not-found'];
    const ttl = CLAMP_TTL(ttlMs);
    if (ttl <= 0) return [false, 'bad-ttl'];
    const beforeStack = this._stackOrder();
    const beforeFocus = global.display.focus_window ? glibU64(global.display.focus_window.get_stable_sequence()) : 0;
    try {
      win.focus(global.get_current_time());
    } catch (_e) {
      return [false, 'failed'];
    }
    const afterStack = this._stackOrder();
    const targetId = glibU64(win.get_stable_sequence());
    // Contract invariant: focusing must not change stack order of other windows.
    const othersBefore = beforeStack.filter((x) => x !== targetId);
    const othersAfter = afterStack.filter((x) => x !== targetId);
    if (othersBefore.join(',') !== othersAfter.join(',') || beforeStack.join(',') !== afterStack.join(',')) {
      // focus() raised the window: revert stack/focus and disable the capability.
      try {
        win.lower();
        const prev = this._byId(beforeFocus);
        if (prev && prev !== win) {
          prev.focus(global.get_current_time());
          if (!prev.has_focus() && prev.activate) prev.activate(global.get_current_time());
        }
      } catch (_e) {
        // ignore
      }
      this._focusNoRaiseOk = false;
      return [false, 'unsupported'];
    }
    return [true, 'gnome-focus'];
  }

  ArmBackgroundLaunch(pid, ttlMs, restoreFocusId) {
    const p = Number(pid);
    if (!Number.isFinite(p) || p <= 0) return '';
    const token = `arm-${this._tokenSeq++}`;
    const ttl = Math.max(100, CLAMP_TTL(ttlMs || 3000));
    const entry = {
      kind: 'arm',
      pid: Math.trunc(p),
      restoreId: VALID_ID(restoreFocusId) || 0,
      expires: Date.now() + ttl,
      lowered: false,
      createdIds: new Set(),
    };
    this._tokens.set(token, entry);
    GLib.timeout_add(GLib.PRIORITY_DEFAULT, ttl, () => {
      this._tokens.delete(token);
      return GLib.SOURCE_REMOVE;
    });
    return token;
  }

  WatchBelow(ids, ttlMs) {
    const clean = (ids || []).map(VALID_ID).filter((v) => v !== null);
    const token = `watch-${this._tokenSeq++}`;
    const ttl = CLAMP_TTL(ttlMs || 0);
    const focused = global.display.focus_window;
    const idSet = new Set(clean);
    const entry = {
      kind: 'watch',
      ids: idSet,
      idSet: (w) => idSet.has(glibU64(w.get_stable_sequence())),
      userFocus: focused ? glibU64(focused.get_stable_sequence()) : 0,
      expires: ttl > 0 ? Date.now() + ttl : Date.now() + 24 * 3600 * 1000,
    };
    this._tokens.set(token, entry);
    for (const wid of clean) {
      const w = this._byId(wid);
      if (w) {
        try {
          w.lower();
        } catch (_e) {
          // ignore
        }
      }
    }
    if (ttl > 0) {
      GLib.timeout_add(GLib.PRIORITY_DEFAULT, ttl, () => {
        this._tokens.delete(token);
        return GLib.SOURCE_REMOVE;
      });
    }
    return token;
  }

  ReleaseBelow(token) {
    return this._tokens.delete(String(token || ''));
  }

  Cancel(token) {
    return this._tokens.delete(String(token || ''));
  }
});

export default class SkydyveBridgeExtension extends Extension {
  enable() {
    this._bridge = new SkydyveBridge();
    try {
      this._hud = new SkydyveHud();
      this._hud.enable();
    } catch (_e) {
      this._hud = null;
    }
  }

  disable() {
    if (this._hud) {
      try {
        this._hud.disable();
      } catch (_e) {
        // ignore
      }
      this._hud = null;
    }
    if (this._bridge) {
      try {
        for (const [obj, id] of this._bridge._signals) {
          try { obj.disconnect(id); } catch (_e) { /* ignore */ }
        }
        if (this._bridge._dbus) {
          this._bridge._dbus.unexport();
        }
        if (this._bridge._busOwnerId) {
          Gio.bus_unown_name(this._bridge._busOwnerId);
          this._bridge._busOwnerId = 0;
        }
      } catch (_e) {
        // ignore
      }
      this._bridge = null;
    }
  }
}
