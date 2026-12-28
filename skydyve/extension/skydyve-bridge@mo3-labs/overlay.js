// Skydyve HUD — sculpted top-right sci-fi telemetry widget, open-bay live dialogue feed & briefing.
// Security: only talks to the user-session daemon on org.skydyve.Overlay;
// actions are hard-coded whitelist values. No file I/O, network, eval, or
// focus/raise calls. Never reactive at the root and never takes keyboard focus.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {
  BAY_WIDTH,
  DEFAULT_HUD_STATE,
  HUD_WIDTH,
  STEM_LEFT,
  STEM_WIDTH,
  dictFromVariant,
  drawSkydyveLogo,
  normalizeHudState,
  traceHudShape,
  variantScalar,
} from './hud_core.js';

export {dictFromVariant, variantScalar};

const OVERLAY_BUS = 'org.skydyve.Overlay';
const OVERLAY_PATH = '/org/skydyve/Overlay';
const OVERLAY_IFACE = 'org.skydyve.Overlay';
const ALLOWED_ACTIONS = new Set(['mute', 'unmute', 'pushToTalk', 'replayGreeting', 'dismissGreeting']);
const MARGIN = 12;
const METER_WIDTH = 132;
const POLL_MS = 1500;
const TYPE_MS = 16;
const GREETING_HOLD_MS = 14000;
const LOGO_SIZE = 20;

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

function accentForState(online, muted, modelConnected, voiceState, voiceSpeaking) {
  if (!online) return [1.0, 0.38, 0.38, 0.85];
  if (voiceSpeaking || voiceState === 'speaking') return [0.21, 1.0, 0.72, 0.98];
  if (muted) return [1.0, 0.74, 0.27, 0.88];
  if (voiceState === 'capturing') return [1.0, 0.82, 0.42, 0.95];
  if (modelConnected) return [0.25, 0.95, 1.0, 0.92];
  return [0.25, 0.91, 1.0, 0.80];
}

export class SkydyveHud {
  constructor() {
    this._destroyed = false;
    this._root = null;
    this._bg = null;
    this._logoArea = null;
    this._topWing = null;
    this._dialogueBay = null;
    this._dialogueFeed = null;
    this._commsPill = null;
    this._dialogueSig = '';
    this._stem = null;
    this._signalId = 0;
    this._pollId = 0;
    this._typeTimer = 0;
    this._autoDismissTimer = 0;
    this._state = { ...DEFAULT_HUD_STATE };
    this._activeGreetingSeq = '';
    this._greetingFull = '';
    this._greetingShown = 0;
    this._mutedShown = null;
    this._onlineShown = null;
    this._modelShown = null;
    this._speakingShown = null;
    this._voiceStateShown = '';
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
      this._bg = null;
      this._logoArea = null;
      this._topWing = null;
      this._dialogueBay = null;
      this._dialogueFeed = null;
      this._commsPill = null;
      this._stem = null;
    }
  }

  _queueRepaint() {
    if (this._destroyed) return;
    if (this._bg) {
      try { this._bg.queue_repaint(); } catch (_e) { /* ignore */ }
    }
    if (this._logoArea) {
      try { this._logoArea.queue_repaint(); } catch (_e) { /* ignore */ }
    }
  }

  _paintBackdrop(area) {
    try {
      const [width, height] = area.get_surface_size();
      if (!width || !height || width <= 0 || height <= 0) return;
      const cr = area.get_context();
      let capH = 110;
      if (this._topWing) {
        try {
          const [, natH] = this._topWing.get_preferred_height(HUD_WIDTH);
          const actual = this._topWing.get_height();
          capH = Math.max(96, Math.round(Math.max(actual || 0, natH || 0)));
        } catch (_e) {
          capH = 110;
        }
      }
      const muted = this._state.voiceAutoStart === false || this._state.voiceState === 'muted';
      const [ar, ag, ab, aa] = accentForState(
        this._state.online,
        muted,
        this._state.modelConnected,
        this._state.voiceState,
        this._state.voiceSpeaking
      );

      // Clear transparent canvas
      cr.setOperator(0); // CAIRO_OPERATOR_CLEAR
      cr.paint();
      cr.setOperator(2); // CAIRO_OPERATOR_OVER

      // Subtle translucent dark backing tint inside the open bottom-left dialogue bay
      // so the YOU/SKYDYVE text stays crisp without hiding the sculpted silhouette cutout.
      cr.newPath();
      cr.moveTo(6, capH + 14);
      cr.lineTo(width - 10, capH + 14);
      cr.lineTo(width - 10, height - 6);
      cr.lineTo(6, height - 6);
      cr.closePath();
      cr.setSourceRGBA(0.012, 0.032, 0.052, 0.10);
      cr.fill();

      // Delicate bottom-left hairline framing ticks defining the total W x H dialogue frame
      cr.newPath();
      cr.moveTo(6, height - 22);
      cr.lineTo(6, height - 5);
      cr.lineTo(28, height - 5);
      cr.moveTo(6, capH + 18);
      cr.lineTo(6, capH + 34);
      cr.setSourceRGBA(ar, ag, ab, 0.42);
      cr.setLineWidth(1.1);
      cr.stroke();

      // Soft outer glow halo around the sculpted silhouette
      traceHudShape(cr, width, height, capH);
      cr.setSourceRGBA(ar, ag, ab, 0.18);
      cr.setLineWidth(5.5);
      cr.stroke();

      // Deep translucent obsidian fill + crisp glowing perimeter
      traceHudShape(cr, width, height, capH);
      cr.setSourceRGBA(0.016, 0.044, 0.068, 0.92);
      cr.fillPreserve();
      cr.setSourceRGBA(ar, ag, ab, aa);
      cr.setLineWidth(1.45);
      cr.stroke();

      // Subtle technical divider inside top-right stem shoulder
      cr.newPath();
      cr.moveTo(STEM_LEFT + 22, capH + 6);
      cr.lineTo(width - 14, capH + 6);
      cr.setSourceRGBA(ar, ag, ab, 0.28);
      cr.setLineWidth(1.0);
      cr.stroke();

      // Crisp corner brackets at top-right & bottom-right
      cr.newPath();
      cr.moveTo(width - 26, 5);
      cr.lineTo(width - 5, 5);
      cr.lineTo(width - 5, 26);
      cr.moveTo(width - 26, height - 5);
      cr.lineTo(width - 5, height - 5);
      cr.lineTo(width - 5, height - 26);
      cr.setSourceRGBA(0.21, 1.0, 0.69, 0.78);
      cr.setLineWidth(1.5);
      cr.stroke();

      cr.$dispose();
    } catch (_e) {
      // Never throw inside a GNOME Shell repaint handler.
    }
  }

  _paintLogo(area) {
    try {
      const [width, height] = area.get_surface_size();
      const size = Math.min(width || LOGO_SIZE, height || LOGO_SIZE);
      if (size <= 0) return;
      const cr = area.get_context();
      cr.setOperator(0); // CLEAR
      cr.paint();
      cr.setOperator(2); // OVER
      drawSkydyveLogo(cr, size);
      cr.$dispose();
    } catch (_e) {
      // Never throw inside repaint.
    }
  }

  _buildWidget() {
    const root = new St.Widget({
      layout_manager: new Clutter.BinLayout(),
      style_class: 'skydyve-hud',
      reactive: false,
      track_hover: false,
    });
    try { root.can_focus = false; } catch (_e) { /* ignore */ }

    // Layer 0: Custom sculpted Cairo silhouette + subtle frame ticks for the open bay.
    this._bg = new St.DrawingArea({
      style_class: 'skydyve-hud-canvas',
      x_expand: true,
      y_expand: true,
      reactive: false,
    });
    this._bg.connect('repaint', (area) => this._paintBackdrop(area));
    root.add_child(this._bg);

    // Layer 1: Transparent content grid (top wing + horizontal [dialogue bay | right stem]).
    const content = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hud-content',
      x_expand: true,
      y_expand: true,
      reactive: false,
    });

    // ---- Top Wing ----
    const topWing = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hud-wing',
      x_expand: true,
      reactive: false,
    });

    const header = new St.BoxLayout({ style_class: 'skydyve-hud-header', reactive: false });
    this._logoArea = new St.DrawingArea({
      style_class: 'skydyve-hud-logo',
      width: LOGO_SIZE,
      height: LOGO_SIZE,
      y_align: Clutter.ActorAlign.CENTER,
      reactive: false,
    });
    this._logoArea.connect('repaint', (area) => this._paintLogo(area));
    this._statusDot = new St.Widget({
      style_class: 'skydyve-hud-dot',
      y_align: Clutter.ActorAlign.CENTER,
    });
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
    header.add_child(this._logoArea);
    header.add_child(this._statusDot);
    header.add_child(this._title);
    header.add_child(this._stateLabel);
    topWing.add_child(header);

    // Mic bar + wake word + live model link badge inside wing.
    const meterRow = new St.BoxLayout({ style_class: 'skydyve-hud-meter-row', reactive: false });
    const meterLabel = new St.Label({
      text: 'MIC',
      style_class: 'skydyve-hud-key-tight',
      y_align: Clutter.ActorAlign.CENTER,
    });
    const meterTrack = new St.BoxLayout({
      style_class: 'skydyve-meter',
      y_align: Clutter.ActorAlign.CENTER,
      reactive: false,
    });
    this._meterFill = new St.Widget({ style_class: 'skydyve-meter-fill' });
    setActorWidth(this._meterFill, 2);
    meterTrack.add_child(this._meterFill);
    this._wakeValue = new St.Label({
      text: 'WAKE --',
      style_class: 'skydyve-hud-mini',
      x_expand: true,
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._modelBadge = new St.Label({
      text: 'LINK: --',
      style_class: 'skydyve-hud-model-badge',
      y_align: Clutter.ActorAlign.CENTER,
    });
    meterRow.add_child(meterLabel);
    meterRow.add_child(meterTrack);
    meterRow.add_child(this._wakeValue);
    meterRow.add_child(this._modelBadge);
    topWing.add_child(meterRow);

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
    topWing.add_child(controls);

    // Collapsible briefing drawer inside top wing.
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
        ct.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
        ct.ellipsize = Pango.EllipsizeMode.NONE;
      }
    } catch (_e) {
      // fall back to default label behavior
    }
    this._greeting.add_child(greetingHead);
    this._greeting.add_child(this._greetingLabel);
    topWing.add_child(this._greeting);

    this._topWing = topWing;
    content.add_child(topWing);

    // ---- Lower Body: [Open-Bay Live Dialogue | Right Telemetry Stem] ----
    const body = new St.BoxLayout({
      vertical: false,
      style_class: 'skydyve-hud-body',
      x_expand: true,
      y_expand: true,
      reactive: false,
    });

    // Left: Open-bay dialogue feed (empty space within W x H under the wing waves & left of the stem fin).
    const bay = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hud-dialogue-bay',
      width: BAY_WIDTH,
      x_expand: true,
      y_align: Clutter.ActorAlign.FILL,
      reactive: false,
    });
    const bayHead = new St.BoxLayout({ style_class: 'skydyve-comms-head', reactive: false });
    const bayTitle = new St.Label({
      text: '// COMMS',
      style_class: 'skydyve-comms-title',
      x_expand: true,
    });
    this._commsPill = new St.Label({
      text: '○ STANDBY',
      style_class: 'skydyve-comms-pill',
    });
    bayHead.add_child(bayTitle);
    bayHead.add_child(this._commsPill);
    bay.add_child(bayHead);

    this._dialogueFeed = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-dlg-feed',
      x_expand: true,
      reactive: false,
    });
    bay.add_child(this._dialogueFeed);
    this._dialogueBay = bay;
    body.add_child(bay);

    // Right: Telemetry stem strictly inside the sculpted vertical wing.
    const stem = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hud-stem',
      width: STEM_WIDTH,
      x_align: Clutter.ActorAlign.END,
      y_align: Clutter.ActorAlign.START,
      reactive: false,
    });
    this._voiceValue = this._addRow(stem, 'VOICE');
    this._engineValue = this._addRow(stem, 'MODEL');
    this._ttsValue = this._addRow(stem, 'TTS');
    this._targetValue = this._addRow(stem, 'TARGET');
    this._taskValue = this._addRow(stem, 'TASK');
    this._lastValue = this._addRow(stem, 'LAST');
    this._queueValue = this._addRow(stem, 'QUEUE');
    this._inputValue = this._addRow(stem, 'INPUT');
    this._stem = stem;
    body.add_child(stem);

    content.add_child(body);
    root.add_child(content);
    this._root = root;

    try {
      root.connect('notify::width', () => { this._reposition(); this._queueRepaint(); });
      root.connect('notify::height', () => this._queueRepaint());
      topWing.connect('notify::height', () => this._queueRepaint());
    } catch (_e) {
      // ignore
    }

    const add = Main.layoutManager.addTopChrome
      ? Main.layoutManager.addTopChrome.bind(Main.layoutManager)
      : Main.layoutManager.addChrome.bind(Main.layoutManager);
    add(root, { affectsStruts: false, trackFullscreen: false });
  }

  _makeDialogueCard(entry) {
    const isSkydyve = entry.role === 'skydyve';
    const card = new St.BoxLayout({
      vertical: true,
      style_class: isSkydyve
        ? `skydyve-dlg-item skydyve-dlg-skydyve${entry.speaking ? ' skydyve-dlg-active-speak' : ''}`
        : `skydyve-dlg-item skydyve-dlg-user${entry.live ? ' skydyve-dlg-active-user' : ''}`,
      x_expand: true,
      reactive: false,
    });
    let tagText;
    if (isSkydyve) {
      const m = entry.model ? entry.model.toUpperCase() : '';
      if (entry.speaking) tagText = m ? `SKYDYVE ◂ SPEAKING · ${m}` : 'SKYDYVE ◂ SPEAKING';
      else tagText = m ? `SKYDYVE ◂ ${m}` : 'SKYDYVE ◂';
    } else {
      tagText = entry.live ? 'YOU ▸ DICTATING...' : 'YOU ▸';
    }
    const roleLabel = new St.Label({
      text: tagText,
      style_class: isSkydyve ? 'skydyve-dlg-role-skydyve' : 'skydyve-dlg-role-user',
      reactive: false,
    });
    const textLabel = new St.Label({
      text: entry.text,
      style_class: isSkydyve ? 'skydyve-dlg-text-skydyve' : 'skydyve-dlg-text-user',
      x_expand: true,
      reactive: false,
    });
    try {
      const ct = textLabel.clutter_text;
      if (ct) {
        ct.line_wrap = true;
        ct.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
        ct.ellipsize = Pango.EllipsizeMode.NONE;
      }
    } catch (_e) {
      // ignore
    }
    card.add_child(roleLabel);
    card.add_child(textLabel);
    return card;
  }

  _renderDialogue(merged) {
    if (!this._dialogueFeed) return;
    const entries = Array.isArray(merged.dialogue) ? merged.dialogue : [];
    const sig = JSON.stringify({
      online: merged.online,
      entries: entries.map((e) => [e.role, e.text, e.live, e.speaking, e.model]),
    });
    if (sig === this._dialogueSig) return;
    this._dialogueSig = sig;
    try {
      if (typeof this._dialogueFeed.destroy_all_children === 'function') {
        this._dialogueFeed.destroy_all_children();
      } else {
        const children = this._dialogueFeed.get_children ? this._dialogueFeed.get_children() : [];
        for (const c of children) c.destroy();
      }
    } catch (_e) {
      // ignore
    }
    if (!merged.online || entries.length === 0) {
      this._dialogueFeed.add_child(
        this._makeDialogueCard({
          role: 'user',
          text: merged.online ? 'Say "Skydyve..." or press TALK to dictate.' : 'Daemon offline — waiting for Skydyve.',
          live: false,
          speaking: false,
          model: '',
        })
      );
      this._dialogueFeed.add_child(
        this._makeDialogueCard({
          role: 'skydyve',
          text: merged.online ? 'Model-powered replies appear & speak here.' : 'Talk-back standing by.',
          live: false,
          speaking: false,
          model: merged.connectedModel || '',
        })
      );
    } else {
      for (const entry of entries.slice(-4)) {
        this._dialogueFeed.add_child(this._makeDialogueCard(entry));
      }
    }
    this._reposition();
    this._queueRepaint();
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

  _addRow(parent, key) {
    const row = this._makeRow(key);
    parent.add_child(row.box);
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
      const sig = Main.layoutManager.connect('monitors-changed', () => {
        this._reposition();
        this._queueRepaint();
      });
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
    GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2500, () => {
      this._refreshInFlight = false;
      return GLib.SOURCE_REMOVE;
    });
  }

  _markOffline() {
    if (this._destroyed) return;
    this._refreshInFlight = false;
    this._applyState({
      online: false,
      voiceState: 'offline',
      voiceSpeaking: false,
      voiceLevel: 0,
      modelConnected: false,
      connectedModel: '',
    });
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
      this._queueRepaint();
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
    const merged = normalizeHudState(this._state, partial);
    this._state = merged;

    const online = merged.online;
    const vstateRaw = merged.voiceState;
    const speaking = merged.voiceSpeaking || vstateRaw === 'speaking';
    const vstate = speaking ? 'SPEAKING' : vstateRaw.toUpperCase();
    const muted = !merged.voiceAutoStart || vstateRaw === 'muted';
    const level = merged.voiceLevel;
    const modelConnected = merged.modelConnected;

    setLabelText(this._stateLabel, online ? vstate : 'OFFLINE');
    if (
      this._mutedShown !== muted ||
      this._onlineShown !== online ||
      this._modelShown !== modelConnected ||
      this._speakingShown !== speaking ||
      this._voiceStateShown !== vstateRaw
    ) {
      this._mutedShown = muted;
      this._onlineShown = online;
      this._modelShown = modelConnected;
      this._speakingShown = speaking;
      this._voiceStateShown = vstateRaw;
      let rootClass = 'skydyve-hud';
      if (!online) rootClass += ' skydyve-hud-offline';
      else if (speaking) rootClass += ' skydyve-hud-speaking';
      else if (muted) rootClass += ' skydyve-hud-muted';
      else if (vstateRaw === 'capturing') rootClass += ' skydyve-hud-capturing';
      try {
        this._root.style_class = rootClass;
      } catch (_e) {
        // ignore style errors
      }
      this._queueRepaint();
    }

    const wakeText = merged.wakeWord ? merged.wakeWord.toUpperCase() : '--';
    setLabelText(this._wakeValue, `WAKE ${wakeText}`);
    const modelLabel = !online
      ? 'LINK: --'
      : (modelConnected ? `LINK: ${(merged.connectedModel || 'MODEL').toUpperCase()}` : 'LINK: STANDBY');
    setLabelText(this._modelBadge, modelLabel);

    const px = online && !muted ? Math.max(2, Math.round((speaking ? Math.max(level, 0.72) : level) * METER_WIDTH)) : 2;
    setActorWidth(this._meterFill, px);

    // Live comms pill in open dialogue bay
    if (this._commsPill) {
      let pillText = '○ STANDBY';
      let pillClass = 'skydyve-comms-pill';
      if (!online) {
        pillText = '○ OFFLINE';
      } else if (speaking) {
        pillText = '● SPEAKING';
        pillClass += ' skydyve-comms-pill-speak';
      } else if (vstateRaw === 'capturing' || vstateRaw === 'processing') {
        pillText = '● DICTATING';
        pillClass += ' skydyve-comms-pill-user';
      } else if (modelConnected) {
        pillText = '● LINKED';
        pillClass += ' skydyve-comms-pill-link';
      }
      setLabelText(this._commsPill, pillText);
      try {
        this._commsPill.style_class = pillClass;
      } catch (_e) {
        // ignore
      }
    }

    // Stem telemetry rows
    const mode = merged.voiceMode.toUpperCase();
    setLabelText(this._voiceValue, online ? `${vstate} · ${mode}${merged.voiceError ? ' · ERR' : ''}` : 'OFFLINE');
    const engineLabel = modelConnected
      ? (merged.connectedModel || 'CONNECTED')
      : (merged.voicePoweredBy === 'model' ? 'STANDBY' : merged.voicePoweredBy.toUpperCase());
    setLabelText(this._engineValue, online ? engineLabel : '--');
    const ttsLabel = !online
      ? '--'
      : (merged.talkBackEnabled ? (merged.ttsEngine || 'READY').toUpperCase() : 'OFF');
    setLabelText(this._ttsValue, ttsLabel);
    const targetParts = [merged.targetApp, merged.target].filter((x) => x);
    setLabelText(this._targetValue, online ? (targetParts.join(' · ') || 'none') : '--');
    setLabelText(this._taskValue, online ? (merged.task || 'idle') : '--');
    setLabelText(this._lastValue, online ? (merged.lastAction || 'none') : '--');
    setLabelText(this._queueValue, online ? `${merged.voiceInbox} pending` : '--');
    setLabelText(
      this._inputValue,
      online ? (merged.backgroundSafe ? 'BG-SAFE' : 'CHECK') : 'OFFLINE'
    );

    setButtonLabel(this._toggleBtn, muted ? 'UNMUTE' : 'MUTE');

    // Render live YOU vs SKYDYVE dialogue bay inside open frame space
    this._renderDialogue(merged);

    // Briefing drawer inside top wing
    const showGreeting = online && merged.greetingVisible && merged.greetingEnabled;
    if (showGreeting) {
      if (merged.greetingSeq !== this._activeGreetingSeq) {
        this._startGreeting(merged.greetingSeq, merged.greetingTitle, merged.greetingLines);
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
    const cleanLines = (Array.isArray(lines) ? lines : []).map((l) => String(l || '')).filter((l) => l.length > 0);
    this._greetingFull = `${title}\n${cleanLines.map((l) => `▸ ${l}`).join('\n')}`;
    this._greetingShown = 0;
    this._greetingLabel.text = '';
    this._greeting.show();
    this._queueRepaint();
    const tick = () => {
      this._typeTimer = 0;
      if (this._destroyed) return GLib.SOURCE_REMOVE;
      this._greetingShown = Math.min(this._greetingFull.length, this._greetingShown + 3);
      this._greetingLabel.text = this._greetingFull.slice(0, this._greetingShown);
      this._reposition();
      this._queueRepaint();
      if (this._greetingShown < this._greetingFull.length) {
        this._typeTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, TYPE_MS, tick);
        return GLib.SOURCE_REMOVE;
      }
      this._autoDismissTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, GREETING_HOLD_MS, () => {
        this._autoDismissTimer = 0;
        if (this._destroyed) return GLib.SOURCE_REMOVE;
        this._greeting.hide();
        this._queueRepaint();
        this._sendAction('dismissGreeting');
        return GLib.SOURCE_REMOVE;
      });
      return GLib.SOURCE_REMOVE;
    };
    this._typeTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 140, tick);
  }
}
