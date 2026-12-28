// Skydyve HUD — top-right sci-fi stats widget + typewriter greeting.
// Security: only talks to the user-session daemon on org.skydyve.Overlay;
// actions are hard-coded whitelist values. No file I/O, network, eval, or
// focus/raise calls. Never reactive at the root and never takes keyboard focus.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const OVERLAY_BUS = 'org.skydyve.Overlay';
const OVERLAY_PATH = '/org/skydyve/Overlay';
const OVERLAY_IFACE = 'org.skydyve.Overlay';
const ALLOWED_ACTIONS = new Set(['mute', 'unmute', 'pushToTalk', 'replayGreeting', 'dismissGreeting']);
const HUD_WIDTH = 348;
const MARGIN = 12;
const METER_WIDTH = 132;
const POLL_MS = 1500;
const TYPE_MS = 16;
const GREETING_HOLD_MS = 14000;

function variantScalar(variant) {
  const t = variant.get_type_string();
  if (t === 'b') return variant.get_boolean();
  if (t === 's') return variant.get_string()[0];
  if (t === 'i') return variant.get_int32();
  if (t === 'u') return variant.get_uint32();
  if (t === 'x') return Number(variant.get_int64());
  if (t === 't') return Number(variant.get_uint64());
  if (t === 'd') return variant.get_double();
  if (t === 'as') return variant.deepUnpack();
  if (t === 'a{sv}') return dictFromVariant(variant);
  try {
    return variant.deepUnpack();
  } catch (_e) {
    return null;
  }
}

function dictFromVariant(variant) {
  const out = {};
  if (!variant) return out;
  try {
    const n = variant.n_children();
    for (let i = 0; i < n; i++) {
      const entry = variant.get_child_value(i);
      const key = entry.get_child_value(0).get_string()[0];
      const val = entry.get_child_value(1);
      out[key] = variantScalar(val);
    }
  } catch (_e) {
    // malformed reply: keep empty state, never throw into shell
  }
  return out;
}

function setLabelText(label, text) {
  const next = String(text === null || text === undefined ? '' : text);
  if (label.text !== next) label.text = next;
}

function setButtonLabel(button, text) {
  const next = String(text || '');
  if (button._skydyveLabel === next) return;
  button._skydyveLabel = next;
  try {
    if (typeof button.set_label === 'function') button.set_label(next);
    else button.label = next;
  } catch (_e) {
    button.label = next;
  }
}

function setActorWidth(actor, width) {
  const px = Math.max(0, Math.round(Number(width) || 0));
  try {
    if (typeof actor.set_width === 'function') actor.set_width(px);
    else actor.width = px;
  } catch (_e) {
    // width update is best-effort
  }
}

function clearSource(id) {
  if (!id) return 0;
  try {
    GLib.source_remove(id);
  } catch (_e) {
    // already removed
  }
  return 0;
}

export class SkydyveHud {
  constructor() {
    this._destroyed = false;
    this._root = null;
    this._signalId = 0;
    this._pollId = 0;
    this._typeTimer = 0;
    this._autoDismissTimer = 0;
    this._state = {
      online: false,
      overlayEnabled: true,
      greetingEnabled: true,
      greetingVisible: false,
      greetingSeq: '',
      greetingTitle: 'SKYDYVE // ONLINE',
      greetingLines: [],
      voiceState: 'offline',
      voiceListening: false,
      voiceAutoStart: true,
      voiceMode: 'agent',
      voicePoweredBy: 'model',
      voiceInbox: 0,
      voiceLevel: 0,
      wakeWord: '',
      agent: '',
      session: '',
      run: '',
      context: '',
      task: '',
      lastAction: '',
      target: '',
      targetApp: '',
      backgroundInput: 'ATSPI/CDP/XSEND',
      backgroundSafe: true,
      zOrderPolicy: 'background',
    };
    this._activeGreetingSeq = '';
    this._greetingFull = '';
    this._greetingShown = 0;
    this._mutedShown = null;
    this._layoutSignals = [];
    this._modeSignal = 0;
    this._refreshInFlight = false;
  }

  enable() {
    this._destroyed = false;
    this._buildWidget();
    this._connectDbus();
    this._connectLayout();
    this._applyState(this._state);
    this._refreshState();
    this._pollId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, POLL_MS, () => {
      if (this._destroyed) return GLib.SOURCE_REMOVE;
      this._refreshState();
      if (this._root) this._applyVisibility();
      return GLib.SOURCE_CONTINUE;
    });
  }

  disable() {
    this._destroyed = true;
    this._pollId = clearSource(this._pollId);
    this._typeTimer = clearSource(this._typeTimer);
    this._autoDismissTimer = clearSource(this._autoDismissTimer);
    if (this._signalId && Gio.DBus.session) {
      try {
        Gio.DBus.session.signal_unsubscribe(this._signalId);
      } catch (_e) {
        // ignore
      }
    }
    this._signalId = 0;
    for (const [obj, id] of this._layoutSignals) {
      try {
        obj.disconnect(id);
      } catch (_e) {
        // ignore
      }
    }
    this._layoutSignals = [];
    if (this._modeSignal) {
      try {
        Main.sessionMode.disconnect(this._modeSignal);
      } catch (_e) {
        // ignore
      }
      this._modeSignal = 0;
    }
    if (this._root) {
      try {
        const remove = Main.layoutManager.removeChrome
          ? Main.layoutManager.removeChrome.bind(Main.layoutManager)
          : null;
        if (remove) remove(this._root);
        else this._root.destroy();
      } catch (_e) {
        try { this._root.destroy(); } catch (_e2) { /* ignore */ }
      }
      this._root = null;
    }
  }

  _buildWidget() {
    const root = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hud',
      reactive: false,
      track_hover: false,
    });
    try { root.can_focus = false; } catch (_e) { /* ignore */ }

    // Header: status dot, title, state badge.
    const header = new St.BoxLayout({ style_class: 'skydyve-hud-header', reactive: false });
    this._statusDot = new St.Widget({ style_class: 'skydyve-hud-dot', y_align: Clutter.ActorAlign.CENTER });
    this._title = new St.Label({
      text: 'SKYDYVE // HUD',
      style_class: 'skydyve-hud-title',
      x_expand: true,
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._stateLabel = new St.Label({
      text: 'BOOT',
      style_class: 'skydyve-hud-state',
      y_align: Clutter.ActorAlign.CENTER,
    });
    header.add_child(this._statusDot);
    header.add_child(this._title);
    header.add_child(this._stateLabel);
    root.add_child(header);

    // Voice + audio meter line.
    const voiceRow = this._makeRow('VOICE');
    this._voiceValue = voiceRow.value;
    root.add_child(voiceRow.box);

    const meterRow = new St.BoxLayout({ style_class: 'skydyve-hud-row', reactive: false });
    const meterLabel = new St.Label({ text: 'MIC', style_class: 'skydyve-hud-key' });
    const meterTrack = new St.BoxLayout({ style_class: 'skydyve-meter', reactive: false });
    this._meterFill = new St.Widget({ style_class: 'skydyve-meter-fill' });
    setActorWidth(this._meterFill, 2);
    meterTrack.add_child(this._meterFill);
    const wakeLabel = new St.Label({ text: 'WAKE --', style_class: 'skydyve-hud-mini' });
    meterRow.add_child(meterLabel);
    meterRow.add_child(meterTrack);
    meterRow.add_child(wakeLabel);
    this._wakeValue = wakeLabel;
    root.add_child(meterRow);

    // Compact stats rows.
    this._engineValue = this._addRow(root, 'ENGINE');
    this._contextValue = this._addRow(root, 'CTX');
    this._targetValue = this._addRow(root, 'TARGET');
    this._taskValue = this._addRow(root, 'TASK');
    this._lastValue = this._addRow(root, 'LAST');
    this._queueValue = this._addRow(root, 'QUEUE');
    this._inputValue = this._addRow(root, 'INPUT');

    // Controls: mute/unmute, push-to-talk, replay greeting.
    const controls = new St.BoxLayout({ style_class: 'skydyve-hud-controls', reactive: false });
    this._toggleBtn = this._makeButton('MUTE', () => {
      this._sendAction(this._mutedShown ? 'unmute' : 'mute');
    });
    this._talkBtn = this._makeButton('TALK', () => this._sendAction('pushToTalk'));
    this._replayBtn = this._makeButton('REPLAY', () => this._sendAction('replayGreeting'));
    controls.add_child(this._toggleBtn);
    controls.add_child(this._talkBtn);
    controls.add_child(this._replayBtn);
    root.add_child(controls);

    // Greeting panel (same widget; typewriter reveal, then auto-collapses).
    this._greeting = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hud-greeting',
      reactive: false,
      visible: false,
    });
    const greetingHead = new St.BoxLayout({ style_class: 'skydyve-hud-greeting-head', reactive: false });
    const greetingTitle = new St.Label({
      text: '// BRIEFING',
      style_class: 'skydyve-hud-greeting-title',
      x_expand: true,
    });
    this._greetingClose = this._makeButton('HIDE', () => this._sendAction('dismissGreeting'), 'skydyve-hud-btn-small');
    greetingHead.add_child(greetingTitle);
    greetingHead.add_child(this._greetingClose);
    this._greetingLabel = new St.Label({
      text: '',
      style_class: 'skydyve-hud-greeting-text',
      reactive: false,
    });
    try {
      const ct = this._greetingLabel.clutter_text;
      if (ct) {
        ct.line_wrap = true;
        ct.line_wrap_mode = Pango.WrapMode.WORDCHAR;
        ct.ellipsize = Pango.EllipsizeMode.NONE;
      }
    } catch (_e) {
      // fall back to default label behavior
    }
    this._greeting.add_child(greetingHead);
    this._greeting.add_child(this._greetingLabel);
    root.add_child(this._greeting);

    this._root = root;
    try {
      root.connect('notify::width', () => this._reposition());
    } catch (_e) {
      // ignore
    }
    const add = Main.layoutManager.addTopChrome
      ? Main.layoutManager.addTopChrome.bind(Main.layoutManager)
      : Main.layoutManager.addChrome.bind(Main.layoutManager);
    add(root, { affectsStruts: false, trackFullscreen: false });
  }

  _makeRow(key) {
    const box = new St.BoxLayout({ style_class: 'skydyve-hud-row', reactive: false });
    const keyLabel = new St.Label({ text: key, style_class: 'skydyve-hud-key' });
    const value = new St.Label({
      text: '--',
      style_class: 'skydyve-hud-value',
      x_expand: true,
    });
    try {
      const ct = value.clutter_text;
      if (ct) {
        ct.ellipsize = Pango.EllipsizeMode.END;
        ct.line_wrap = false;
      }
    } catch (_e) {
      // ignore
    }
    box.add_child(keyLabel);
    box.add_child(value);
    return { box, value };
  }

  _addRow(root, key) {
    const row = this._makeRow(key);
    root.add_child(row.box);
    return row.value;
  }

  _makeButton(label, onClick, extraClass = '') {
    const button = new St.Button({
      label,
      style_class: extraClass ? `skydyve-hud-btn ${extraClass}` : 'skydyve-hud-btn',
      reactive: true,
      track_hover: true,
      can_focus: false,
    });
    button._skydyveLabel = label;
    try {
      if (typeof button.set_can_focus === 'function') button.set_can_focus(false);
    } catch (_e) {
      // ignore
    }
    button.connect('clicked', () => {
      if (!this._destroyed) onClick();
    });
    return button;
  }

  _connectLayout() {
    try {
      const sig = Main.layoutManager.connect('monitors-changed', () => this._reposition());
      this._layoutSignals.push([Main.layoutManager, sig]);
    } catch (_e) {
      // ignore
    }
    try {
      const sig = global.display.connect('workareas-changed', () => this._reposition());
      this._layoutSignals.push([global.display, sig]);
    } catch (_e) {
      // ignore
    }
    try {
      this._modeSignal = Main.sessionMode.connect('updated', () => this._applyVisibility());
    } catch (_e) {
      this._modeSignal = 0;
    }
  }

  _connectDbus() {
    if (!Gio.DBus.session) return;
    try {
      this._signalId = Gio.DBus.session.signal_subscribe(
        OVERLAY_BUS,
        OVERLAY_IFACE,
        'StateChanged',
        OVERLAY_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn, _sender, _path, _iface, _signal, params) => {
          if (this._destroyed) return;
          try {
            const state = dictFromVariant(params.get_child_value(0));
            this._applyState(state);
          } catch (_e) {
            // ignore malformed signal
          }
        }
      );
    } catch (_e) {
      this._signalId = 0;
    }
  }

  _call(method, params, onReply) {
    if (!Gio.DBus.session) return;
    try {
      Gio.DBus.session.call(
        OVERLAY_BUS,
        OVERLAY_PATH,
        OVERLAY_IFACE,
        method,
        params,
        new GLib.VariantType('(a{sv})'),
        Gio.DBusCallFlags.NONE,
        2000,
        null,
        (conn, res) => {
          if (this._destroyed) return;
          try {
            const reply = conn.call_finish(res);
            const dict = dictFromVariant(reply.get_child_value(0));
            if (onReply) onReply(dict);
          } catch (_e) {
            if (method === 'GetState') this._markOffline();
          }
        }
      );
    } catch (_e) {
      if (method === 'GetState') this._markOffline();
    }
  }

  _refreshState() {
    if (this._refreshInFlight) return;
    this._refreshInFlight = true;
    this._call('GetState', null, (state) => {
      this._refreshInFlight = false;
      if (!state || Object.keys(state).length === 0) {
        this._markOffline();
        return;
      }
      this._applyState(state);
    });
    // Release the in-flight flag even if no callback arrives.
    GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2500, () => {
      this._refreshInFlight = false;
      return GLib.SOURCE_REMOVE;
    });
  }

  _markOffline() {
    if (this._destroyed) return;
    this._refreshInFlight = false;
    this._applyState({ ...this._state, online: false, voiceState: 'offline', voiceLevel: 0 });
  }

  _sendAction(action) {
    if (!ALLOWED_ACTIONS.has(action)) return;
    const params = new GLib.Variant('(s)', [action]);
    this._call('Action', params, () => this._refreshState());
  }

  _isLocked() {
    try {
      if (Main.sessionMode && (Main.sessionMode.isLocked || Main.sessionMode.currentMode === 'unlock-dialog')) return true;
    } catch (_e) {
      // ignore
    }
    try {
      if (Main.screenShield && Main.screenShield.locked) return true;
    } catch (_e) {
      // ignore
    }
    return false;
  }

  _applyVisibility() {
    if (!this._root) return;
    const show = !this._isLocked() && this._state.overlayEnabled !== false;
    if (show) {
      this._root.show();
      this._reposition();
    } else {
      this._root.hide();
    }
  }

  _reposition() {
    if (!this._root || this._destroyed) return;
    try {
      const mon = Main.layoutManager.primaryMonitor;
      if (!mon) return;
      let area = mon;
      const idx = typeof Main.layoutManager.primaryIndex === 'number'
        ? Main.layoutManager.primaryIndex
        : 0;
      const wa = Main.layoutManager.getWorkAreaForMonitor(idx);
      if (wa && wa.width > 0 && wa.height > 0) area = wa;
      let width = HUD_WIDTH;
      try {
        if (typeof this._root.get_width === 'function') width = this._root.get_width();
      } catch (_e) {
        width = HUD_WIDTH;
      }
      if (!width || width <= 0) width = HUD_WIDTH;
      const x = Math.round(area.x + area.width - width - MARGIN);
      const y = Math.round(area.y + MARGIN);
      if (typeof this._root.set_position === 'function') this._root.set_position(x, y);
      else {
        this._root.x = x;
        this._root.y = y;
      }
    } catch (_e) {
      // positioning is best-effort
    }
  }

  _applyState(partial) {
    if (this._destroyed || !this._root) return;
    const merged = { ...this._state, ...(partial || {}) };
    this._state = merged;

    const online = merged.online !== false;
    const vstateRaw = String(merged.voiceState || (online ? 'ready' : 'offline')).toLowerCase();
    const vstate = vstateRaw.toUpperCase();
    const muted = merged.voiceAutoStart === false || vstateRaw === 'muted';
    const level = Math.max(0, Math.min(1, Number(merged.voiceLevel) || 0));

    // Header state badge + dot.
    setLabelText(this._stateLabel, online ? vstate : 'OFFLINE');
    try {
      if (this._mutedShown !== muted || this._onlineShown !== online) {
        this._mutedShown = muted;
        this._onlineShown = online;
        let rootClass = 'skydyve-hud';
        if (!online) rootClass += ' skydyve-hud-offline';
        else if (muted) rootClass += ' skydyve-hud-muted';
        this._root.style_class = rootClass;
        this._stateLabel.style_class = 'skydyve-hud-state';
      }
    } catch (_e) {
      // ignore style errors
    }

    const mode = String(merged.voiceMode || 'agent').toUpperCase();
    const poweredBy = String(merged.voicePoweredBy || 'model').toLowerCase();
    const engineLabel = poweredBy === 'model'
      ? 'CONSUMING MODEL'
      : (poweredBy === 'model+local' ? 'MODEL + OPTIONAL LOCAL' : 'LOCAL STT');
    const voiceSummary = online
      ? `${vstate} · ${mode}${merged.voiceError ? ' · ERR' : ''}`
      : 'OFFLINE';
    setLabelText(this._voiceValue, voiceSummary);
    setLabelText(this._engineValue, online ? engineLabel : '--');
    setLabelText(this._wakeValue, `WAKE ${merged.wakeWord ? merged.wakeWord.toUpperCase() : '--'}`);

    // Audio level meter fill.
    const px = online && !muted ? Math.max(2, Math.round(level * METER_WIDTH)) : 2;
    setActorWidth(this._meterFill, px);

    const ctxParts = [merged.agent, merged.session, merged.run].filter((x) => x);
    const ctxText = ctxParts.length ? ctxParts.join(' / ') : (merged.context || 'default');
    setLabelText(this._contextValue, online ? ctxText : '--');
    const targetParts = [merged.targetApp, merged.target].filter((x) => x);
    setLabelText(this._targetValue, online ? (targetParts.join(' — ') || 'none') : '--');
    setLabelText(this._taskValue, online ? (merged.task || 'idle') : '--');
    setLabelText(this._lastValue, online ? (merged.lastAction || 'none') : '--');
    const inbox = Number(merged.voiceInbox) || 0;
    setLabelText(this._queueValue, online ? `${inbox} pending` : '--');
    const inputText = online
      ? `${merged.backgroundInput || 'ATSPI/CDP/XSEND'} · ${merged.backgroundSafe === false ? 'CHECK' : 'BG-SAFE'}`
      : 'OFFLINE';
    setLabelText(this._inputValue, inputText);

    setButtonLabel(this._toggleBtn, muted ? 'UNMUTE' : 'MUTE');

    // Greeting typewriter / compact collapse.
    const showGreeting = online && merged.greetingVisible === true && merged.greetingEnabled !== false;
    if (showGreeting) {
      if (merged.greetingSeq !== this._activeGreetingSeq) {
        this._startGreeting(
          String(merged.greetingSeq || ''),
          String(merged.greetingTitle || 'SKYDYVE // ONLINE'),
          Array.isArray(merged.greetingLines) ? merged.greetingLines : []
        );
      }
      this._greeting.show();
    } else {
      this._activeGreetingSeq = '';
      this._typeTimer = clearSource(this._typeTimer);
      this._autoDismissTimer = clearSource(this._autoDismissTimer);
      this._greeting.hide();
    }

    this._applyVisibility();
  }

  _startGreeting(seq, title, lines) {
    this._activeGreetingSeq = seq;
    this._typeTimer = clearSource(this._typeTimer);
    this._autoDismissTimer = clearSource(this._autoDismissTimer);
    const cleanLines = lines.map((l) => String(l || '')).filter((l) => l.length > 0);
    this._greetingFull = `${title}\n${cleanLines.map((l) => `▸ ${l}`).join('\n')}`;
    this._greetingShown = 0;
    this._greetingLabel.text = '';
    this._greeting.show();
    const tick = () => {
      this._typeTimer = 0;
      if (this._destroyed) return GLib.SOURCE_REMOVE;
      this._greetingShown = Math.min(this._greetingFull.length, this._greetingShown + 2);
      this._greetingLabel.text = this._greetingFull.slice(0, this._greetingShown);
      this._reposition();
      if (this._greetingShown < this._greetingFull.length) {
        this._typeTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, TYPE_MS, tick);
        return GLib.SOURCE_REMOVE;
      }
      this._autoDismissTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, GREETING_HOLD_MS, () => {
        this._autoDismissTimer = 0;
        if (this._destroyed) return GLib.SOURCE_REMOVE;
        this._greeting.hide();
        this._sendAction('dismissGreeting');
        return GLib.SOURCE_REMOVE;
      });
      return GLib.SOURCE_REMOVE;
    };
    this._typeTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 140, tick);
  }
}
