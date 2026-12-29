// Skydyve HUD — flush top-right 50%-transparent B&W honeycomb cluster of 8 separate hexagons.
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
  DEFAULT_HUD_OPACITY,
  DEFAULT_HUD_STATE,
  HEX_CONTENT_W,
  HEX_CONTROLS_W,
  HUD_DRAG_THRESHOLD,
  HUD_HEIGHT,
  HUD_WIDTH,
  MARGIN_RIGHT,
  MARGIN_TOP,
  clampHudPosition,
  dictFromVariant,
  drawHexTile,
  drawSkydyveLogo,
  getHexLayout,
  interpolateHexFrame,
  isInteractiveTarget,
  normalizeHudState,
  pointInHex,
  traceHex,
  variantScalar,
} from './hud_core.js';

export {dictFromVariant, variantScalar};

const OVERLAY_BUS = 'org.skydyve.Overlay';
const OVERLAY_PATH = '/org/skydyve/Overlay';
const OVERLAY_IFACE = 'org.skydyve.Overlay';
const ALLOWED_ACTIONS = new Set(['mute', 'unmute', 'pushToTalk', 'replayGreeting', 'dismissGreeting']);
const POLL_MS = 1500;
const TYPE_MS = 16;
const GREETING_HOLD_MS = 12000;
const COLLAPSE_DURATION_MS = 260;
const COLLAPSE_FRAME_MS = 16;
const EQ_BARS = 7;

function setLabelText(label, text) {
  const next = String(text === null || text === undefined ? '' : text);
  if (label.text !== next) label.text = next;
}

function setButtonLabel(button, text) {
  const next = String(text || '');
  if (button._skydyveLabel === next) return;
  button._skydyveLabel = next;
  if (button._skydyveLabelActor) {
    setLabelText(button._skydyveLabelActor, next);
    return;
  }
  try {
    if (typeof button.set_label === 'function') button.set_label(next);
    else button.label = next;
  } catch (_e) {
    button.label = next;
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

function shortVoiceMode(mode, ttsEngine) {
  const m = String(mode || '').toLowerCase();
  if (m === 'mcp-audio') return 'MCP AUDIO';
  if (m.startsWith('ai-')) return m.replace('ai-', '').toUpperCase();
  if (m === 'custom') return 'AI BRIDGE';
  if (m === 'edge-tts') return 'NEURAL';
  if (m === 'offline-fallback') return 'OFFLINE';
  if (ttsEngine) return String(ttsEngine).toUpperCase().slice(0, 10);
  return 'AI NATIVE';
}

export class SkydyveHud {
  constructor() {
    this._destroyed = false;
    this._root = null;
    this._canvas = null;
    this._layout = getHexLayout(HUD_WIDTH);
    this._hexMap = Object.fromEntries(this._layout.map((h) => [h.id, h]));
    this._signalId = 0;
    this._pollId = 0;
    this._typeTimer = 0;
    this._autoDismissTimer = 0;
    this._state = {...DEFAULT_HUD_STATE};
    this._activeGreetingSeq = '';
    this._greetingFull = '';
    this._greetingShown = 0;
    this._mutedShown = null;
    this._layoutSignals = [];
    this._modeSignal = 0;
    this._refreshInFlight = false;
    this._eqPhase = 0;
    this._lastPaintSig = '';
    this._collapsed = false;
    this._collapseProgress = 0.0;
    this._animTimer = 0;
    this._hexSlots = [];
    this._interactiveButtons = [];
    this._collapsedBox = null;
    this._collapsedLogLabel = null;
    this._hudPos = null;
    this._hudX = 0;
    this._hudY = 0;
    this._drag = null;
    this._stageCaptureId = 0;
  }

  enable() {
    this._destroyed = false;
    this._buildWidget();
    this._connectDbus();
    this._connectLayout();
    this._connectDrag();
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
    this._animTimer = clearSource(this._animTimer);
    this._drag = null;
    if (this._stageCaptureId) {
      try {
        global.stage.disconnect(this._stageCaptureId);
      } catch (_e) { /* ignore */ }
      this._stageCaptureId = 0;
    }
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
      this._canvas = null;
    }
  }

  _queueRepaint() {
    if (this._destroyed || !this._canvas) return;
    try { this._canvas.queue_repaint(); } catch (_e) { /* ignore */ }
  }

  _toggleCollapse() {
    if (this._destroyed) return;
    this._collapsed = !this._collapsed;
    this._animTimer = clearSource(this._animTimer);
    const startP = this._collapseProgress;
    const endP = this._collapsed ? 1.0 : 0.0;
    const startMs = Date.now();

    const step = () => {
      this._animTimer = 0;
      if (this._destroyed) return GLib.SOURCE_REMOVE;
      const elapsed = Date.now() - startMs;
      const u = Math.min(1.0, elapsed / COLLAPSE_DURATION_MS);
      this._collapseProgress = startP + (endP - startP) * u;
      this._syncCollapseOpacity();
      this._queueRepaint();
      if (u < 1.0) {
        this._animTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, COLLAPSE_FRAME_MS, step);
      } else {
        this._collapseProgress = endP;
        this._syncCollapseOpacity();
        this._queueRepaint();
      }
      return GLib.SOURCE_REMOVE;
    };
    this._animTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, COLLAPSE_FRAME_MS, step);
  }

  _eventInHex(event, hex) {
    if (!event || !this._root || !hex) return true;
    try {
      if (typeof event.get_coords !== 'function' || typeof this._root.transform_stage_point !== 'function') {
        return true;
      }
      const [sx, sy] = event.get_coords();
      const [ok, lx, ly] = this._root.transform_stage_point(sx, sy);
      if (ok === true) return pointInHex(lx, ly, hex.cx, hex.cy, hex.r);
    } catch (_e) { /* fall back to box bounds */ }
    return true;
  }

  _syncCollapseOpacity() {
    const p = this._collapseProgress;
    const expandedAlpha = Math.round(255 * Math.max(0, 1.0 - p * 2.1));
    const collapsedAlpha = Math.round(255 * Math.max(0, (p - 0.45) * 1.85));
    const isFullyCollapsed = p >= 0.99;

    for (const slot of this._hexSlots) {
      try {
        slot.opacity = expandedAlpha;
        slot.visible = !isFullyCollapsed;
        slot.reactive = !isFullyCollapsed && Boolean(slot._skydyveCollapsible);
      } catch (_e) { /* ignore */ }
    }
    for (const btn of this._interactiveButtons) {
      try {
        btn.reactive = !isFullyCollapsed;
      } catch (_e) { /* ignore */ }
    }
    if (this._collapsedBox) {
      try {
        this._collapsedBox.visible = p > 0.35;
        this._collapsedBox.opacity = collapsedAlpha;
        this._collapsedBox.reactive = p >= 0.5;
      } catch (_e) { /* ignore */ }
    }
  }

  _paintHexagons(area) {
    try {
      const [width, height] = area.get_surface_size();
      if (!width || !height || width <= 0 || height <= 0) return;
      const cr = area.get_context();
      cr.setOperator(0); // CAIRO_OPERATOR_CLEAR
      cr.paint();
      cr.setOperator(2); // CAIRO_OPERATOR_OVER

      const opacity = Math.max(0.15, Math.min(1.0, this._state.hudOpacity || DEFAULT_HUD_OPACITY));
      const p = this._collapseProgress;
      const speaking = Boolean(this._state.voiceSpeaking || this._state.voiceState === 'speaking');
      const capturing = this._state.voiceState === 'capturing' || this._state.voiceState === 'processing';
      const muted = this._state.voiceAutoStart === false || this._state.voiceState === 'muted';
      const level = this._state.online && !muted ? Math.max(0.08, speaking ? Math.max(this._state.voiceLevel, 0.72) : this._state.voiceLevel) : 0.08;

      const frames = interpolateHexFrame(this._layout, p, opacity);
      for (const h of frames) {
        if (!h.isAnchor && h.fillAlpha <= 0.005 && h.borderAlpha <= 0.005) continue;
        if (h.id === 'identity') {
          drawHexTile(cr, h.cx, h.cy, h.r, {opacity: h.fillAlpha, borderWidth: 2.0, borderAlpha: 1.0});
          if (p <= 0.5) {
            cr.save();
            cr.translate(h.cx - 18, h.cy - 42);
            drawSkydyveLogo(cr, 36);
            cr.restore();
          } else {
            // Collapsed face header: mini plain B&W 6-triangle logo + hairline + mini vector hex icon
            cr.save();
            cr.translate(h.cx - 32, h.cy - 47);
            drawSkydyveLogo(cr, 16);
            cr.restore();
            cr.newPath();
            cr.moveTo(h.cx - 38, h.cy - 26);
            cr.lineTo(h.cx + 38, h.cy - 26);
            cr.setSourceRGBA(1.0, 1.0, 1.0, 0.45);
            cr.setLineWidth(0.9);
            cr.stroke();
            // Crisp Cairo mini hexagon next to "8 STACKED" (zero missing-glyph tofu box)
            traceHex(cr, h.cx - 28, h.cy + 46, 4.5);
            cr.setSourceRGBA(1.0, 1.0, 1.0, 0.90);
            cr.setLineWidth(1.0);
            cr.stroke();
          }
        } else if (h.id === 'you') {
          drawHexTile(cr, h.cx, h.cy, h.r, {
            opacity: h.fillAlpha,
            borderWidth: capturing ? 1.9 : 1.4,
            borderAlpha: p > 0.2 ? h.borderAlpha : (capturing ? 1.0 : 0.88),
            dashed: p < 0.35,
          });
        } else if (h.id === 'skydyve') {
          drawHexTile(cr, h.cx, h.cy, h.r, {
            opacity: h.fillAlpha,
            borderWidth: speaking ? 2.1 : 1.6,
            borderAlpha: p > 0.2 ? h.borderAlpha : 1.0,
            doubleBorder: p < 0.35,
          });
        } else if (h.id === 'mic') {
          drawHexTile(cr, h.cx, h.cy, h.r, {opacity: h.fillAlpha, borderWidth: 1.4, borderAlpha: h.borderAlpha});
          if (p < 0.35) {
            const barW = 6;
            const gap = 4;
            const totalW = EQ_BARS * barW + (EQ_BARS - 1) * gap;
            const baseY = h.cy + 12;
            const weights = [0.35, 0.65, 0.90, 1.0, 0.75, 0.88, 0.42];
            for (let i = 0; i < EQ_BARS; i++) {
              const wobble = speaking || capturing ? (0.72 + 0.28 * Math.sin(this._eqPhase + i * 1.1)) : 1.0;
              const bh = Math.max(3, Math.round(30 * level * weights[i] * wobble));
              const bx = h.cx - totalW / 2 + i * (barW + gap);
              cr.newPath();
              cr.rectangle(bx, baseY - bh, barW, bh);
              cr.setSourceRGBA(1.0, 1.0, 1.0, muted ? 0.35 : 0.94);
              cr.fill();
            }
          }
        } else {
          drawHexTile(cr, h.cx, h.cy, h.r, {opacity: h.fillAlpha, borderWidth: 1.4, borderAlpha: h.borderAlpha});
        }
      }

      cr.$dispose();
    } catch (_e) {
      // Never throw inside a GNOME Shell repaint handler.
    }
  }

  _makeHexSlot(hexId, extraClass = '', {collapsible = true, width = HEX_CONTENT_W} = {}) {
    const h = this._hexMap[hexId];
    const box = new St.BoxLayout({
      vertical: true,
      style_class: extraClass ? `skydyve-hex-slot ${extraClass}` : 'skydyve-hex-slot',
      width,
      x_align: Clutter.ActorAlign.CENTER,
      y_align: Clutter.ActorAlign.CENTER,
      reactive: Boolean(collapsible),
      can_focus: false,
    });
    box._skydyveCollapsible = Boolean(collapsible);
    box._skydyveNoCollapse = !collapsible;
    const px = Math.round(h.cx - width / 2);
    const py = Math.round(h.cy - 48);
    if (typeof box.set_position === 'function') box.set_position(px, py);
    else {
      box.x = px;
      box.y = py;
    }
    if (collapsible) {
      this._attachDragPress(box, h);
    }
    this._hexSlots.push(box);
    return box;
  }

  _attachDragPress(box, hex) {
    try {
      box.connect('button-press-event', (_actor, event) => {
        const src = event && typeof event.get_source === 'function' ? event.get_source() : null;
        if (isInteractiveTarget(src)) {
          return Clutter.EVENT_PROPAGATE;
        }
        const btn = event && typeof event.get_button === 'function' ? event.get_button() : 1;
        if (btn !== 1 || !this._eventInHex(event, hex)) {
          return Clutter.EVENT_PROPAGATE;
        }
        return this._beginDrag(event);
      });
    } catch (_e) { /* ignore */ }
  }

  _connectDrag() {
    try {
      this._stageCaptureId = global.stage.connect('captured-event', (_actor, event) => {
        if (this._destroyed || !this._drag) return Clutter.EVENT_PROPAGATE;
        return this._handleDragEvent(event);
      });
    } catch (_e) {
      this._stageCaptureId = 0;
    }
  }

  _eventCoords(event) {
    try {
      if (event && typeof event.get_coords === 'function') {
        const coords = event.get_coords();
        if (coords && coords.length >= 2) return [Number(coords[0]), Number(coords[1])];
      }
    } catch (_e) { /* ignore */ }
    try {
      const ptr = global.get_pointer();
      if (ptr && ptr.length >= 2) return [Number(ptr[0]), Number(ptr[1])];
    } catch (_e) { /* ignore */ }
    return null;
  }

  _beginDrag(event) {
    const coords = this._eventCoords(event);
    if (!coords) return Clutter.EVENT_PROPAGATE;
    this._drag = {
      startX: coords[0],
      startY: coords[1],
      offsetX: coords[0] - this._hudX,
      offsetY: coords[1] - this._hudY,
      moved: false,
    };
    return Clutter.EVENT_STOP;
  }

  _handleDragEvent(event) {
    const drag = this._drag;
    if (!drag) return Clutter.EVENT_PROPAGATE;
    let etype = null;
    try {
      etype = event && typeof event.type === 'function' ? event.type() : null;
    } catch (_e) { /* ignore */ }
    if (etype === Clutter.EventType.BUTTON_RELEASE || etype === Clutter.EventType.TOUCH_END) {
      this._drag = null;
      if (drag.moved) {
        this._sendSetPosition(this._hudX, this._hudY);
      } else {
        this._toggleCollapse();
      }
      return Clutter.EVENT_STOP;
    }
    if (etype === Clutter.EventType.BUTTON_PRESS && event && typeof event.get_button === 'function' && event.get_button() !== 1) {
      return Clutter.EVENT_STOP;
    }
    const coords = this._eventCoords(event);
    if (!coords) return Clutter.EVENT_PROPAGATE;
    const dx = coords[0] - drag.startX;
    const dy = coords[1] - drag.startY;
    if (!drag.moved && Math.hypot(dx, dy) < HUD_DRAG_THRESHOLD) {
      return Clutter.EVENT_STOP;
    }
    drag.moved = true;
    const area = this._getWorkArea();
    let nextX = Math.round(coords[0] - drag.offsetX);
    let nextY = Math.round(coords[1] - drag.offsetY);
    if (area) {
      const clamped = clampHudPosition(nextX, nextY, area, HUD_WIDTH, HUD_HEIGHT);
      nextX = clamped.x;
      nextY = clamped.y;
    }
    this._hudPos = {x: nextX, y: nextY};
    this._setRootPosition(nextX, nextY);
    return Clutter.EVENT_STOP;
  }

  _sendSetPosition(x, y) {
    if (!Gio.DBus.session) return;
    try {
      Gio.DBus.session.call(
        OVERLAY_BUS,
        OVERLAY_PATH,
        OVERLAY_IFACE,
        'SetPosition',
        new GLib.Variant('(ii)', [Math.round(x), Math.round(y)]),
        new GLib.VariantType('(a{sv})'),
        Gio.DBusCallFlags.NONE,
        2000,
        null,
        (conn, res) => {
          if (this._destroyed) return;
          try {
            conn.call_finish(res);
          } catch (_e) { /* daemon may be offline */ }
        }
      );
    } catch (_e) { /* ignore */ }
  }

  _makeLabel(text, styleClass, {wrap = false} = {}) {
    const label = new St.Label({
      text,
      style_class: styleClass,
      x_align: Clutter.ActorAlign.CENTER,
      reactive: false,
    });
    try {
      const ct = label.clutter_text;
      if (ct) {
        ct.line_wrap = Boolean(wrap);
        ct.line_wrap_mode = wrap ? Pango.WrapMode.WORD_CHAR : Pango.WrapMode.WORD;
        ct.ellipsize = wrap ? Pango.EllipsizeMode.NONE : Pango.EllipsizeMode.END;
      }
    } catch (_e) {
      // ignore
    }
    return label;
  }

  _makeButton(label, onClick, styleClass = 'skydyve-hex-btn') {
    const labelActor = new St.Label({
      text: label,
      style_class: 'skydyve-hex-btn-label',
      x_align: Clutter.ActorAlign.CENTER,
      y_align: Clutter.ActorAlign.CENTER,
      reactive: false,
    });
    try {
      const ct = labelActor.clutter_text;
      if (ct) {
        ct.ellipsize = Pango.EllipsizeMode.NONE;
        ct.line_wrap = false;
        ct.single_line_mode = true;
      }
    } catch (_e) {
      // ignore
    }
    labelActor._skydyveInteractive = true;
    labelActor._skydyveNoCollapse = true;

    const button = new St.Button({
      child: labelActor,
      style_class: styleClass,
      x_align: Clutter.ActorAlign.CENTER,
      y_align: Clutter.ActorAlign.CENTER,
      x_expand: false,
      reactive: true,
      track_hover: true,
      can_focus: false,
    });
    button._skydyveLabel = label;
    button._skydyveLabelActor = labelActor;
    button._skydyveInteractive = true;
    button._skydyveNoCollapse = true;
    try {
      if (typeof button.set_can_focus === 'function') button.set_can_focus(false);
    } catch (_e) {
      // ignore
    }
    button.connect('clicked', () => {
      if (!this._destroyed) onClick();
    });
    this._interactiveButtons.push(button);
    return button;
  }

  _buildWidget() {
    const root = new St.Widget({
      layout_manager: new Clutter.BinLayout(),
      style_class: 'skydyve-hex-hud',
      width: HUD_WIDTH,
      height: HUD_HEIGHT,
      reactive: false,
      track_hover: false,
    });
    try { root.can_focus = false; } catch (_e) { /* ignore */ }

    // Layer 0: purely painted 50%-transparent B&W hexagons + logo + mic bars
    this._canvas = new St.DrawingArea({
      style_class: 'skydyve-hex-canvas',
      width: HUD_WIDTH,
      height: HUD_HEIGHT,
      reactive: false,
    });
    this._canvas.connect('repaint', (area) => this._paintHexagons(area));
    root.add_child(this._canvas);

    // Layer 1: fixed-positioned label & button groups strictly centered inside each hexagon
    const layer = new St.Widget({
      layout_manager: new Clutter.FixedLayout(),
      style_class: 'skydyve-hex-layer',
      width: HUD_WIDTH,
      height: HUD_HEIGHT,
      reactive: false,
    });

    // Hex 1: TARGET / TASK
    const targetBox = this._makeHexSlot('target');
    targetBox.add_child(this._makeLabel('TARGET', 'skydyve-hex-key'));
    this._targetValue = this._makeLabel('--', 'skydyve-hex-val');
    targetBox.add_child(this._targetValue);
    targetBox.add_child(this._makeLabel('TASK', 'skydyve-hex-key skydyve-hex-sp'));
    this._taskValue = this._makeLabel('idle', 'skydyve-hex-val');
    targetBox.add_child(this._taskValue);
    this._bgValue = this._makeLabel('BG-SAFE', 'skydyve-hex-meta skydyve-hex-sp');
    targetBox.add_child(this._bgValue);
    layer.add_child(targetBox);

    // Hex 2: MODEL / VOICE IO
    const modelBox = this._makeHexSlot('model');
    modelBox.add_child(this._makeLabel('MODEL', 'skydyve-hex-key'));
    this._modelValue = this._makeLabel('STANDBY', 'skydyve-hex-val');
    modelBox.add_child(this._modelValue);
    modelBox.add_child(this._makeLabel('VOICE IO', 'skydyve-hex-key skydyve-hex-sp'));
    this._voiceIoValue = this._makeLabel('AI NATIVE', 'skydyve-hex-val');
    modelBox.add_child(this._voiceIoValue);
    this._linkValue = this._makeLabel('○ STANDBY', 'skydyve-hex-meta skydyve-hex-sp');
    modelBox.add_child(this._linkValue);
    layer.add_child(modelBox);

    // Hex 3: IDENTITY / STATE (top-right flush anchor; logo painted above text)
    const idBox = this._makeHexSlot('identity', 'skydyve-hex-identity');
    const logoSpacer = new St.Widget({height: 36, reactive: false});
    idBox.add_child(logoSpacer);
    idBox.add_child(this._makeLabel('SKYDYVE', 'skydyve-hex-brand'));
    this._statePill = this._makeLabel('● BOOT', 'skydyve-hex-pill-inv');
    idBox.add_child(this._statePill);
    layer.add_child(idBox);

    // Hex 4: YOU ▸ DICTATION
    const youBox = this._makeHexSlot('you');
    youBox.add_child(this._makeLabel('YOU ▸', 'skydyve-hex-key-strong'));
    this._youText = this._makeLabel('Say "Skydyve..." or TALK.', 'skydyve-hex-dlg', {wrap: true});
    youBox.add_child(this._youText);
    this._youStatus = this._makeLabel('READY', 'skydyve-hex-meta');
    youBox.add_child(this._youStatus);
    layer.add_child(youBox);

    // Hex 5: MIC LIVE / WAKE (equalizer painted in center)
    const micBox = this._makeHexSlot('mic');
    micBox.add_child(this._makeLabel('MIC LIVE', 'skydyve-hex-key'));
    const eqSpacer = new St.Widget({height: 36, reactive: false});
    micBox.add_child(eqSpacer);
    this._wakeValue = this._makeLabel('WAKE --', 'skydyve-hex-meta-strong');
    micBox.add_child(this._wakeValue);
    this._queueValue = this._makeLabel('QUEUE 0', 'skydyve-hex-meta');
    micBox.add_child(this._queueValue);
    layer.add_child(micBox);

    // Hex 6: CONTROLS (non-collapsible container; St.Button pills remain reactive and never collapse the HUD)
    const ctrlBox = this._makeHexSlot('controls', 'skydyve-hex-controls', {
      collapsible: false,
      width: HEX_CONTROLS_W,
    });
    this._toggleBtn = this._makeButton('MUTE', () => this._sendAction(this._mutedShown ? 'unmute' : 'mute'));
    this._talkBtn = this._makeButton('TALK', () => this._sendAction('pushToTalk'), 'skydyve-hex-btn skydyve-hex-btn-inv');
    this._replayBtn = this._makeButton('REPLAY', () => this._sendAction('replayGreeting'));
    ctrlBox.add_child(this._toggleBtn);
    ctrlBox.add_child(this._talkBtn);
    ctrlBox.add_child(this._replayBtn);
    layer.add_child(ctrlBox);

    // Hex 7: SKYDYVE ◂ TALK-BACK
    const skyBox = this._makeHexSlot('skydyve');
    skyBox.add_child(this._makeLabel('SKYDYVE ◂', 'skydyve-hex-pill-inv skydyve-hex-pill-sm'));
    this._skyText = this._makeLabel('AI voice ready.', 'skydyve-hex-dlg', {wrap: true});
    skyBox.add_child(this._skyText);
    this._skyStatus = this._makeLabel('READY', 'skydyve-hex-meta');
    skyBox.add_child(this._skyStatus);
    layer.add_child(skyBox);

    // Hex 8: LAST ACTION / MODE / GLASS
    const actBox = this._makeHexSlot('action');
    actBox.add_child(this._makeLabel('LAST', 'skydyve-hex-key'));
    this._lastValue = this._makeLabel('none', 'skydyve-hex-val');
    actBox.add_child(this._lastValue);
    actBox.add_child(this._makeLabel('MODE', 'skydyve-hex-key skydyve-hex-sp'));
    this._modeValue = this._makeLabel('AGENT', 'skydyve-hex-val');
    actBox.add_child(this._modeValue);
    this._glassValue = this._makeLabel('50% GLASS', 'skydyve-hex-meta skydyve-hex-sp');
    actBox.add_child(this._glassValue);
    layer.add_child(actBox);

    // Collapsed stacked-hexagon face overlay (shows live Skydyve logs, click expands back out)
    const idH = this._hexMap.identity;
    const collapsedBox = new St.BoxLayout({
      vertical: true,
      style_class: 'skydyve-hex-slot skydyve-hex-collapsed-face',
      width: HEX_CONTENT_W,
      x_align: Clutter.ActorAlign.CENTER,
      y_align: Clutter.ActorAlign.START,
      reactive: false,
      visible: false,
      can_focus: false,
    });
    const cpx = Math.round(idH.cx - HEX_CONTENT_W / 2);
    const cpy = Math.round(idH.cy - 46);
    if (typeof collapsedBox.set_position === 'function') collapsedBox.set_position(cpx, cpy);
    else {
      collapsedBox.x = cpx;
      collapsedBox.y = cpy;
    }
    collapsedBox.add_child(this._makeLabel('     SKYDYVE', 'skydyve-hex-brand-sm'));
    collapsedBox.add_child(new St.Widget({height: 8, reactive: false}));
    this._collapsedLogLabel = this._makeLabel('▸ idle', 'skydyve-hex-logs', {wrap: true});
    collapsedBox.add_child(this._collapsedLogLabel);
    collapsedBox.add_child(new St.Widget({height: 4, reactive: false}));
    collapsedBox.add_child(this._makeLabel('  8 STACKED', 'skydyve-hex-meta-strong'));
    try {
      collapsedBox.connect('button-press-event', (_actor, event) => {
        const src = event && typeof event.get_source === 'function' ? event.get_source() : null;
        if (isInteractiveTarget(src)) {
          return Clutter.EVENT_PROPAGATE;
        }
        const btn = event && typeof event.get_button === 'function' ? event.get_button() : 1;
        if (btn !== 1 || !this._eventInHex(event, idH)) {
          return Clutter.EVENT_PROPAGATE;
        }
        return this._beginDrag(event);
      });
    } catch (_e) { /* ignore */ }
    this._collapsedBox = collapsedBox;
    layer.add_child(collapsedBox);

    root.add_child(layer);
    this._root = root;

    const add = Main.layoutManager.addTopChrome
      ? Main.layoutManager.addTopChrome.bind(Main.layoutManager)
      : Main.layoutManager.addChrome.bind(Main.layoutManager);
    add(root, {affectsStruts: false, trackFullscreen: false});
  }

  _connectLayout() {
    try {
      const sig = Main.layoutManager.connect('monitors-changed', () => {
        this._reposition();
        this._queueRepaint();
      });
      this._layoutSignals.push([Main.layoutManager, sig]);
    } catch (_e) { /* ignore */ }
    try {
      const sig = global.display.connect('workareas-changed', () => this._reposition());
      this._layoutSignals.push([global.display, sig]);
    } catch (_e) { /* ignore */ }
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
          } catch (_e) { /* ignore malformed signal */ }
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
    } catch (_e) { /* ignore */ }
    try {
      if (Main.screenShield && Main.screenShield.locked) return true;
    } catch (_e) { /* ignore */ }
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

  _getWorkArea() {
    try {
      const mon = Main.layoutManager.primaryMonitor;
      let area = mon || null;
      const idx = typeof Main.layoutManager.primaryIndex === 'number'
        ? Main.layoutManager.primaryIndex
        : 0;
      const wa = Main.layoutManager.getWorkAreaForMonitor(idx);
      if (wa && wa.width > 0 && wa.height > 0) area = wa;
      if (!area || !area.width || !area.height) return null;
      return {x: Number(area.x) || 0, y: Number(area.y) || 0, width: Number(area.width), height: Number(area.height)};
    } catch (_e) {
      return null;
    }
  }

  _setRootPosition(x, y) {
    if (!this._root) return;
    this._hudX = Math.round(x);
    this._hudY = Math.round(y);
    if (typeof this._root.set_position === 'function') this._root.set_position(this._hudX, this._hudY);
    else {
      this._root.x = this._hudX;
      this._root.y = this._hudY;
    }
  }

  // Default: flush to the top-right corner of the work area. After a drag: clamped user position.
  _reposition() {
    if (!this._root || this._destroyed) return;
    try {
      const area = this._getWorkArea();
      if (!area) return;
      let x = Math.round(area.x + area.width - HUD_WIDTH - MARGIN_RIGHT);
      let y = Math.round(area.y + MARGIN_TOP);
      if (this._hudPos) {
        const clamped = clampHudPosition(this._hudPos.x, this._hudPos.y, area, HUD_WIDTH, HUD_HEIGHT);
        this._hudPos = {x: clamped.x, y: clamped.y};
        x = clamped.x;
        y = clamped.y;
      }
      this._setRootPosition(x, y);
    } catch (_e) { /* best-effort */ }
  }

  _applyState(partial) {
    if (this._destroyed || !this._root) return;
    const merged = normalizeHudState(this._state, partial);
    this._state = merged;

    const online = merged.online;
    const vstateRaw = merged.voiceState;
    const speaking = merged.voiceSpeaking || vstateRaw === 'speaking';
    const capturing = vstateRaw === 'capturing' || vstateRaw === 'processing';
    const muted = !merged.voiceAutoStart || vstateRaw === 'muted';
    this._mutedShown = muted;

    const vstate = !online ? 'OFFLINE' : (speaking ? 'SPEAKING' : vstateRaw.toUpperCase());
    setLabelText(this._statePill, online ? `● ${vstate}` : '○ OFFLINE');

    const targetParts = [merged.targetApp, merged.target].filter((x) => x);
    setLabelText(this._targetValue, online ? (targetParts.join(' · ') || 'none') : '--');
    setLabelText(this._taskValue, online ? (merged.task || 'idle') : '--');
    setLabelText(this._bgValue, online ? (merged.backgroundSafe ? 'BG-SAFE' : 'CHECK') : 'OFFLINE');

    setLabelText(this._modelValue, online ? (merged.connectedModel ? merged.connectedModel.toUpperCase() : 'STANDBY') : '--');
    setLabelText(this._voiceIoValue, online ? shortVoiceMode(merged.voiceOutputMode, merged.ttsEngine) : '--');
    setLabelText(this._linkValue, online && merged.modelConnected ? '● LINKED' : '○ STANDBY');

    setLabelText(this._wakeValue, `WAKE ${(merged.wakeWord || '--').toUpperCase()}`);
    setLabelText(this._queueValue, `QUEUE ${merged.voiceInbox}`);

    setLabelText(this._lastValue, online ? (merged.lastAction || 'none') : '--');
    setLabelText(this._modeValue, online ? merged.voiceMode.toUpperCase() : '--');
    setLabelText(this._glassValue, `${Math.round(merged.hudOpacity * 100)}% GLASS`);
    setButtonLabel(this._toggleBtn, muted ? 'UNMUTE' : 'MUTE');

    if (this._collapsedLogLabel) {
      const logArr = Array.isArray(merged.recentLogs) && merged.recentLogs.length > 0
        ? merged.recentLogs.slice(-4)
        : [online ? (merged.lastAction || (speaking ? 'speaking...' : 'listening...')) : 'offline'];
      setLabelText(this._collapsedLogLabel, logArr.map((l) => `▸ ${l}`).join('\n'));
    }

    // Differentiated dialogue inside YOU and SKYDYVE hexagons
    const dlg = Array.isArray(merged.dialogue) ? merged.dialogue : [];
    const lastUser = [...dlg].reverse().find((d) => d.role === 'user');
    const lastSky = [...dlg].reverse().find((d) => d.role === 'skydyve');

    setLabelText(this._youText, lastUser ? lastUser.text : 'Say "Skydyve..." or TALK.');
    setLabelText(this._youStatus, (capturing || (lastUser && lastUser.live)) ? 'DICTATING...' : 'READY');

    // When visual greeting is active, display typewriter text inside the SKYDYVE hex briefly
    const showGreeting = online && merged.greetingVisible && merged.greetingEnabled;
    if (showGreeting) {
      if (merged.greetingSeq !== this._activeGreetingSeq) {
        this._startGreeting(merged.greetingSeq, merged.greetingTitle, merged.greetingLines);
      }
      setLabelText(this._skyStatus, 'BRIEFING');
    } else {
      this._activeGreetingSeq = '';
      this._typeTimer = clearSource(this._typeTimer);
      this._autoDismissTimer = clearSource(this._autoDismissTimer);
      setLabelText(this._skyText, lastSky ? lastSky.text : 'AI voice ready.');
      const outTag = shortVoiceMode(merged.voiceOutputMode, merged.ttsEngine);
      setLabelText(this._skyStatus, speaking ? `SPEAKING · ${outTag}` : 'READY');
    }

    // Persisted drag position from the daemon (null resets to flush top-right).
    if (!this._drag) {
      const persisted = (merged.hudX !== null && merged.hudX !== undefined && merged.hudY !== null && merged.hudY !== undefined)
        ? {x: merged.hudX, y: merged.hudY}
        : null;
      if (persisted && (!this._hudPos || this._hudPos.x !== persisted.x || this._hudPos.y !== persisted.y)) {
        this._hudPos = persisted;
      }
    }

    const paintSig = `${merged.hudOpacity}|${vstateRaw}|${speaking}|${muted}|${Math.round(merged.voiceLevel * 20)}`;
    if (paintSig !== this._lastPaintSig) {
      this._lastPaintSig = paintSig;
      this._eqPhase += 0.9;
      this._queueRepaint();
    }
    this._applyVisibility();
  }

  _startGreeting(seq, title, lines) {
    this._activeGreetingSeq = seq;
    this._typeTimer = clearSource(this._typeTimer);
    this._autoDismissTimer = clearSource(this._autoDismissTimer);
    const first = (Array.isArray(lines) && lines.length > 0) ? String(lines[0]) : 'AI voice & HUD online.';
    this._greetingFull = `${title}: ${first}`;
    this._greetingShown = 0;
    setLabelText(this._skyText, '');
    const tick = () => {
      this._typeTimer = 0;
      if (this._destroyed) return GLib.SOURCE_REMOVE;
      this._greetingShown = Math.min(this._greetingFull.length, this._greetingShown + 2);
      setLabelText(this._skyText, this._greetingFull.slice(0, this._greetingShown));
      if (this._greetingShown < this._greetingFull.length) {
        this._typeTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, TYPE_MS, tick);
        return GLib.SOURCE_REMOVE;
      }
      this._autoDismissTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, GREETING_HOLD_MS, () => {
        this._autoDismissTimer = 0;
        if (this._destroyed) return GLib.SOURCE_REMOVE;
        this._sendAction('dismissGreeting');
        return GLib.SOURCE_REMOVE;
      });
      return GLib.SOURCE_REMOVE;
    };
    this._typeTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 120, tick);
  }
}
