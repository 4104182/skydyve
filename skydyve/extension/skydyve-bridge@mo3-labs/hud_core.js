// Pure GJS honeycomb HUD helpers (zero GNOME Shell resource imports so standalone gjs tests work).
// Aesthetic: flush top-right floating cluster of 8 separate point-top hexagons at 50% black glass,
// strictly pure black & white borders/text/pills, zero background colors, zero gradients.

export const HEX_RADIUS = 68;
export const HEX_GAP = 8;
export const HEX_HALF_W = (Math.sqrt(3) / 2) * HEX_RADIUS; // ~58.89
export const HEX_DX = Math.sqrt(3) * HEX_RADIUS + HEX_GAP;  // ~125.78
export const HEX_DY = 1.5 * HEX_RADIUS + HEX_GAP * 0.866;   // ~108.93
export const DEFAULT_HUD_OPACITY = 0.50;
export const MARGIN_TOP = 0;
export const MARGIN_RIGHT = 0;

// Tight bounding box covering cols [-0.5 .. 2] and rows [0 .. 2]:
// right edge of col=2 sits flush at x = HUD_WIDTH - 1; top peak of row=0 sits flush at y = 1.
export const HUD_WIDTH = Math.ceil(2.5 * HEX_DX + 2 * HEX_HALF_W + 2);  // 434
export const HUD_HEIGHT = Math.ceil(2 * HEX_DY + 2 * HEX_RADIUS + 2);   // 356
export const HUD_DRAG_THRESHOLD = 4;
export const HEX_CONTENT_W = Math.round(HEX_RADIUS * 1.44);             // 98px safe inscribed width
export const HEX_CONTROLS_W = 112; // fits inside 2 * HEX_HALF_W (~117.8px) vertical walls so button text never clips

export const DEFAULT_HUD_STATE = Object.freeze({
  online: false,
  overlayEnabled: true,
  hudOpacity: DEFAULT_HUD_OPACITY,
  hudX: null,
  hudY: null,
  greetingEnabled: true,
  greetingVisible: false,
  greetingSeq: '',
  greetingTitle: 'SKYDYVE // ONLINE',
  greetingLines: [],
  voiceState: 'offline',
  voiceListening: false,
  voiceSpeaking: false,
  talkBackEnabled: true,
  voiceOutputMode: 'none',
  ttsEngine: '',
  voiceAvailable: false,
  voiceAutoStart: true,
  voiceMode: 'agent',
  voicePoweredBy: 'model',
  voiceInbox: 0,
  voiceLevel: 0,
  voiceError: '',
  wakeWord: '',
  modelConnected: false,
  connectedModel: '',
  agent: '',
  session: '',
  run: '',
  context: '',
  task: '',
  lastAction: '',
  target: '',
  targetApp: '',
  lastTranscript: '',
  lastIntent: '',
  lastReply: '',
  userDictation: '',
  skydyveReply: '',
  dialogueJson: '[]',
  dialogue: [],
  recentLogs: [],
  backgroundInput: 'ATSPI/CDP/XSEND',
  backgroundSafe: true,
  zOrderPolicy: 'background',
});

export function insetTriangle(pts, gap = 6.5) {
  const [p0, p1, p2] = pts;
  const cx = (p0[0] + p1[0] + p2[0]) / 3;
  const cy = (p0[1] + p1[1] + p2[1]) / 3;
  const edges = [[p0, p1], [p1, p2], [p2, p0]];
  const lines = edges.map(([a, b]) => {
    const dx = b[0] - a[0];
    const dy = b[1] - a[1];
    const len = Math.hypot(dx, dy) || 1;
    let nx = -dy / len;
    let ny = dx / len;
    if ((cx - (a[0] + b[0]) / 2) * nx + (cy - (a[1] + b[1]) / 2) * ny < 0) {
      nx = -nx;
      ny = -ny;
    }
    return {px: a[0] + nx * gap, py: a[1] + ny * gap, dx, dy};
  });
  const intersect = (l1, l2) => {
    const det = l1.dx * l2.dy - l1.dy * l2.dx;
    if (Math.abs(det) < 1e-6) return [l1.px, l1.py];
    const t = ((l2.px - l1.px) * l2.dy - (l2.py - l1.py) * l2.dx) / det;
    return [l1.px + t * l1.dx, l1.py + t * l1.dy];
  };
  return [intersect(lines[2], lines[0]), intersect(lines[0], lines[1]), intersect(lines[1], lines[2])];
}

// Honeycomb layout of 8 completely separate point-top hexagons anchored flush top-right.
export function getHexLayout(width = HUD_WIDTH) {
  const W = Number(width) || HUD_WIDTH;
  const x0 = W - HEX_HALF_W - 1 - 2 * HEX_DX; // col=2 right vertical edge sits flush at x = W - 1
  const y0 = HEX_RADIUS + 1;                  // row=0 top peak sits flush at y = 1
  const at = (id, col, row) => ({
    id,
    col,
    row,
    cx: x0 + col * HEX_DX,
    cy: y0 + row * HEX_DY,
    r: HEX_RADIUS,
  });
  return [
    // Row 0 — all flush top, identity flush top-right
    at('target', 0, 0),
    at('model', 1, 0),
    at('identity', 2, 0),
    // Row 1 — interlocked honeycomb half-step left
    at('you', -0.5, 1),
    at('mic', 0.5, 1),
    at('controls', 1.5, 1),
    // Row 2 — aligned under model & identity (action flush right)
    at('skydyve', 1, 2),
    at('action', 2, 2),
  ];
}

export const COLLAPSED_STACK_OFFSETS = Object.freeze([
  Object.freeze({dx: -12, dy: 14.0, borderAlpha: 0.36, fillScale: 0.10}),
  Object.freeze({dx: -8, dy: 9.5, borderAlpha: 0.54, fillScale: 0.14}),
  Object.freeze({dx: -4, dy: 4.8, borderAlpha: 0.72, fillScale: 0.18}),
]);

export function easeInOutCubic(t) {
  const x = Math.max(0, Math.min(1, Number(t) || 0));
  return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
}

// Exact point-in-point-top-hexagon hit test (so clicking hex corners/gaps behaves cleanly).
export function pointInHex(px, py, cx, cy, r) {
  const ax = Math.abs(px - cx);
  const ay = Math.abs(py - cy);
  const halfW = (Math.sqrt(3) / 2) * r;
  if (ax > halfW || ay > r) return false;
  return (r - ay) * Math.sqrt(3) >= ax || ay <= r * 0.5;
}

// Clamp a dragged HUD position so the full HUD stays inside the monitor work area.
export function clampHudPosition(x, y, area, width = HUD_WIDTH, height = HUD_HEIGHT) {
  const w = Math.max(0, Number(width) || HUD_WIDTH);
  const h = Math.max(0, Number(height) || HUD_HEIGHT);
  const aw = Number(area && area.width) || 0;
  const ah = Number(area && area.height) || 0;
  const ax = Number(area && area.x) || 0;
  const ay = Number(area && area.y) || 0;
  const maxX = ax + Math.max(0, aw - w);
  const maxY = ay + Math.max(0, ah - h);
  const nx = Number.isFinite(Number(x)) ? Number(x) : ax;
  const ny = Number.isFinite(Number(y)) ? Number(y) : ay;
  return {
    x: Math.round(Math.min(maxX, Math.max(ax, nx))),
    y: Math.round(Math.min(maxY, Math.max(ay, ny))),
  };
}

export function isInteractiveTarget(actor) {
  let cur = actor;
  let depth = 0;
  while (cur && depth < 16) {
    if (cur._skydyveInteractive === true || cur._skydyveNoCollapse === true) {
      return true;
    }
    const cls = typeof cur.style_class === 'string' ? cur.style_class : '';
    if (cls && /(?:^|\s)skydyve-hex-btn(?:\s|$)/.test(cls)) {
      return true;
    }
    const ctorName = cur.constructor && cur.constructor.name ? String(cur.constructor.name) : '';
    if (ctorName === 'StButton' || ctorName === 'St_Button') {
      return true;
    }
    cur = typeof cur.get_parent === 'function' ? cur.get_parent() : (cur.parent || null);
    depth++;
  }
  return false;
}

// Interpolate all 8 hexagons between expanded honeycomb (progress=0) and collapsed stacked deck (progress=1).
// Returns back-to-front draw order with the flush top-right 'identity' anchor ALWAYS last on top.
// The first 3 non-anchor hexagons form the subtle peeking stack; the other 4 glide cleanly in and fade out
// so the stacked hexagon stays genuinely 50%-transparent glass (never compounding into solid black).
export function interpolateHexFrame(layout, progress = 0, opacity = DEFAULT_HUD_OPACITY) {
  const t = easeInOutCubic(progress);
  const anchor = layout.find((h) => h.id === 'identity') || layout[layout.length - 1];
  const baseOpacity = Math.max(0.15, Math.min(1.0, Number(opacity) || DEFAULT_HUD_OPACITY));
  const out = [];
  let nonAnchorIdx = 0;
  for (const h of layout) {
    if (h.id === anchor.id) continue;
    const isStackLayer = nonAnchorIdx < COLLAPSED_STACK_OFFSETS.length;
    const slot = COLLAPSED_STACK_OFFSETS[nonAnchorIdx % COLLAPSED_STACK_OFFSETS.length];
    const targetCx = anchor.cx + slot.dx;
    const targetCy = anchor.cy + slot.dy;
    const targetBorder = isStackLayer ? slot.borderAlpha : 0.0;
    const targetFill = isStackLayer ? baseOpacity * slot.fillScale : 0.0;
    out.push({
      id: h.id,
      cx: h.cx + (targetCx - h.cx) * t,
      cy: h.cy + (targetCy - h.cy) * t,
      r: h.r,
      borderAlpha: 0.84 + (targetBorder - 0.84) * t,
      fillAlpha: baseOpacity + (targetFill - baseOpacity) * t,
      isAnchor: false,
      stackOrder: nonAnchorIdx,
    });
    nonAnchorIdx++;
  }
  out.push({
    id: anchor.id,
    cx: anchor.cx,
    cy: anchor.cy,
    r: anchor.r,
    borderAlpha: 1.0,
    fillAlpha: baseOpacity,
    isAnchor: true,
    stackOrder: 99,
  });
  return out;
}

export function traceHex(cr, cx, cy, r) {
  cr.newPath();
  for (let i = 0; i < 6; i++) {
    const angle = (Math.PI / 180) * (60 * i - 90); // point-top
    const x = cx + r * Math.cos(angle);
    const y = cy + r * Math.sin(angle);
    if (i === 0) cr.moveTo(x, y);
    else cr.lineTo(x, y);
  }
  cr.closePath();
}

// Pure 50%-transparent black hexagon — zero background colors, zero gradients, zero colored glows.
export function drawHexTile(cr, cx, cy, r, opts = {}) {
  const rawOpacity = opts.opacity === undefined || opts.opacity === null ? DEFAULT_HUD_OPACITY : Number(opts.opacity);
  const opacity = Number.isFinite(rawOpacity) ? Math.max(0.0, Math.min(1.0, rawOpacity)) : DEFAULT_HUD_OPACITY;
  const borderWidth = Number(opts.borderWidth ?? 1.4);
  const borderAlpha = Math.max(0.0, Math.min(1.0, Number(opts.borderAlpha ?? 0.85)));
  const dashed = Boolean(opts.dashed);
  const doubleBorder = Boolean(opts.doubleBorder);
  if (opacity <= 0.004 && borderAlpha <= 0.004) return;
  cr.save();
  traceHex(cr, cx, cy, r);
  cr.setSourceRGBA(0.0, 0.0, 0.0, opacity);
  cr.fillPreserve();
  if (dashed) cr.setDash([6, 4], 0);
  cr.setSourceRGBA(1.0, 1.0, 1.0, borderAlpha);
  cr.setLineWidth(borderWidth);
  cr.stroke();
  if (doubleBorder) {
    cr.setDash([], 0);
    traceHex(cr, cx, cy, r - 4);
    cr.setSourceRGBA(1.0, 1.0, 1.0, 0.72);
    cr.setLineWidth(1.0);
    cr.stroke();
  }
  cr.restore();
}

// Plain B&W 6-triangle hexagon logo (STRICTLY #000000 and #ffffff — zero gradients, zero gray shades).
export function drawSkydyveLogo(cr, size) {
  const s = Math.max(12, Number(size) || 36);
  const k = s / 256.0;
  const verts = [
    [128, 22],
    [220, 75],
    [220, 181],
    [128, 234],
    [36, 181],
    [36, 75],
  ];
  cr.save();
  cr.scale(k, k);
  cr.newPath();
  cr.moveTo(verts[0][0], verts[0][1]);
  for (let i = 1; i < 6; i++) cr.lineTo(verts[i][0], verts[i][1]);
  cr.closePath();
  cr.setSourceRGBA(0, 0, 0, 1);
  cr.fillPreserve();
  cr.setSourceRGBA(1, 1, 1, 1);
  cr.setLineWidth(5);
  cr.stroke();
  for (let i = 0; i < 6; i++) {
    const tri = insetTriangle([verts[i], verts[(i + 1) % 6], [128, 128]], 6.5);
    cr.newPath();
    cr.moveTo(tri[0][0], tri[0][1]);
    cr.lineTo(tri[1][0], tri[1][1]);
    cr.lineTo(tri[2][0], tri[2][1]);
    cr.closePath();
    cr.setSourceRGBA(1, 1, 1, 1);
    cr.fill();
  }
  cr.newPath();
  cr.arc(128, 128, 13, 0, Math.PI * 2);
  cr.setSourceRGBA(0, 0, 0, 1);
  cr.fill();
  cr.restore();
}

export function variantScalar(variant) {
  if (variant === null || variant === undefined) return null;
  let v = variant;
  let guard = 0;
  while (v && typeof v.get_type_string === 'function' && v.get_type_string() === 'v' && guard < 8) {
    try {
      v = v.get_variant();
    } catch (_e) {
      return null;
    }
    guard++;
  }
  if (v === null || v === undefined) return null;
  if (typeof v.get_type_string !== 'function') return v;
  const t = v.get_type_string();
  try {
    if (t === 'b') return Boolean(v.get_boolean());
    if (t === 's') return String(v.get_string()[0] || '');
    if (t === 'i') return Number(v.get_int32());
    if (t === 'u') return Number(v.get_uint32());
    if (t === 'x') return Number(v.get_int64());
    if (t === 't') return Number(v.get_uint64());
    if (t === 'd') return Number(v.get_double());
    if (t === 'as') return typeof v.get_strv === 'function' ? v.get_strv() : v.deepUnpack();
    if (t === 'a{sv}') return dictFromVariant(v);
    if (typeof v.recursiveUnpack === 'function') return v.recursiveUnpack();
    if (typeof v.deepUnpack === 'function') return v.deepUnpack();
  } catch (_e) {
    return null;
  }
  return null;
}

export function dictFromVariant(variant) {
  const out = {};
  if (!variant || typeof variant.n_children !== 'function') return out;
  try {
    let container = variant;
    while (container && typeof container.get_type_string === 'function' && container.get_type_string() === 'v') {
      container = container.get_variant();
    }
    const n = container.n_children();
    for (let i = 0; i < n; i++) {
      const entry = container.get_child_value(i);
      const keyVar = entry.get_child_value(0);
      const valVar = entry.get_child_value(1);
      const key = typeof keyVar.get_string === 'function' ? keyVar.get_string()[0] : String(keyVar);
      out[key] = variantScalar(valVar);
    }
  } catch (_e) {
    // Malformed reply: keep safe empty object, never throw into GNOME Shell.
  }
  return out;
}

function asStr(val, fallback = '') {
  if (val === null || val === undefined) return fallback;
  if (typeof val === 'string') return val;
  if (typeof val === 'number' || typeof val === 'boolean') return String(val);
  return fallback;
}

function asBool(val, fallback = false) {
  if (typeof val === 'boolean') return val;
  if (val === null || val === undefined) return fallback;
  if (typeof val === 'number') return val !== 0;
  if (typeof val === 'string') return val.toLowerCase() === 'true' || val === '1';
  return fallback;
}

function asNum(val, fallback = 0) {
  const n = Number(val);
  return Number.isFinite(n) ? n : fallback;
}

function normalizeDialogueList(rawJson, fallbackUser, fallbackReply, connectedModel, voiceSpeaking) {
  let parsed = [];
  if (Array.isArray(rawJson)) {
    parsed = rawJson;
  } else if (typeof rawJson === 'string' && rawJson.trim().startsWith('[')) {
    try {
      const maybe = JSON.parse(rawJson);
      if (Array.isArray(maybe)) parsed = maybe;
    } catch (_e) {
      parsed = [];
    }
  }
  const clean = [];
  for (const item of parsed) {
    if (!item || typeof item !== 'object') continue;
    const text = asStr(item.text, '').trim();
    if (!text) continue;
    clean.push({
      id: asStr(item.id, ''),
      role: asStr(item.role, 'user').toLowerCase() === 'skydyve' ? 'skydyve' : 'user',
      text,
      model: asStr(item.model, ''),
      live: asBool(item.live, false),
      speaking: asBool(item.speaking, false),
    });
  }
  if (clean.length === 0) {
    const u = asStr(fallbackUser, '').trim();
    const s = asStr(fallbackReply, '').trim();
    if (u) clean.push({id: 'u-last', role: 'user', text: u, model: '', live: false, speaking: false});
    if (s) {
      clean.push({
        id: 's-last',
        role: 'skydyve',
        text: s,
        model: asStr(connectedModel, ''),
        live: false,
        speaking: Boolean(voiceSpeaking),
      });
    }
  }
  return clean.slice(-4);
}

export function normalizeHudState(prevState, partial) {
  const merged = {...DEFAULT_HUD_STATE, ...(prevState || {}), ...(partial || {})};
  const rawLines = merged.greetingLines;
  const greetingLines = Array.isArray(rawLines)
    ? rawLines.map((l) => asStr(l, '')).filter((l) => l.length > 0)
    : [];
  const voiceSpeaking = asBool(merged.voiceSpeaking, false) || asStr(merged.voiceState, '').toLowerCase() === 'speaking';
  const userDictation = asStr(merged.userDictation, '') || asStr(merged.lastTranscript, '');
  const skydyveReply = asStr(merged.skydyveReply, '') || asStr(merged.lastReply, '');
  const connectedModel = asStr(merged.connectedModel, '');
  const dialogueJson = asStr(merged.dialogueJson, '[]');
  const rawDialogueSource = (partial && Object.prototype.hasOwnProperty.call(partial, 'dialogueJson'))
    ? partial.dialogueJson
    : (Array.isArray(partial && partial.dialogue) ? partial.dialogue : dialogueJson);
  const dialogue = normalizeDialogueList(
    rawDialogueSource,
    userDictation,
    skydyveReply,
    connectedModel,
    voiceSpeaking
  );
  const rawLogs = merged.recentLogs;
  const recentLogs = Array.isArray(rawLogs)
    ? rawLogs.map((l) => asStr(l, '').trim()).filter((l) => l.length > 0).slice(-4)
    : [];
  const rawOpacity = asNum(merged.hudOpacity, DEFAULT_HUD_OPACITY);
  const hudOpacity = Math.max(0.15, Math.min(1.0, rawOpacity));
  const parseHudCoord = (val) => {
    if (val === null || val === undefined || val === '') return null;
    const n = Number(val);
    return Number.isFinite(n) ? Math.round(n) : null;
  };
  const hudX = parseHudCoord(merged.hudX);
  const hudY = parseHudCoord(merged.hudY);
  return {
    online: asBool(merged.online, false),
    overlayEnabled: asBool(merged.overlayEnabled, true),
    hudOpacity,
    hudX,
    hudY,
    greetingEnabled: asBool(merged.greetingEnabled, true),
    greetingVisible: asBool(merged.greetingVisible, false),
    greetingSeq: asStr(merged.greetingSeq, ''),
    greetingTitle: asStr(merged.greetingTitle, 'SKYDYVE // ONLINE'),
    greetingLines,
    voiceState: asStr(merged.voiceState, 'offline').toLowerCase() || 'offline',
    voiceListening: asBool(merged.voiceListening, false),
    voiceSpeaking,
    talkBackEnabled: asBool(merged.talkBackEnabled, true),
    voiceOutputMode: asStr(merged.voiceOutputMode, 'none').toLowerCase() || 'none',
    ttsEngine: asStr(merged.ttsEngine, ''),
    voiceAvailable: asBool(merged.voiceAvailable, false),
    voiceAutoStart: asBool(merged.voiceAutoStart, true),
    voiceMode: asStr(merged.voiceMode, 'agent').toLowerCase() || 'agent',
    voicePoweredBy: asStr(merged.voicePoweredBy, 'model').toLowerCase() || 'model',
    voiceInbox: Math.max(0, Math.trunc(asNum(merged.voiceInbox, 0))),
    voiceLevel: Math.max(0, Math.min(1, asNum(merged.voiceLevel, 0))),
    voiceError: asStr(merged.voiceError, ''),
    wakeWord: asStr(merged.wakeWord, ''),
    modelConnected: asBool(merged.modelConnected, false),
    connectedModel,
    agent: asStr(merged.agent, ''),
    session: asStr(merged.session, ''),
    run: asStr(merged.run, ''),
    context: asStr(merged.context, ''),
    task: asStr(merged.task, ''),
    lastAction: asStr(merged.lastAction, ''),
    target: asStr(merged.target, ''),
    targetApp: asStr(merged.targetApp, ''),
    lastTranscript: asStr(merged.lastTranscript, ''),
    lastIntent: asStr(merged.lastIntent, ''),
    lastReply: asStr(merged.lastReply, ''),
    userDictation,
    skydyveReply,
    dialogueJson,
    dialogue,
    recentLogs,
    backgroundInput: asStr(merged.backgroundInput, 'ATSPI/CDP/XSEND') || 'ATSPI/CDP/XSEND',
    backgroundSafe: asBool(merged.backgroundSafe, true),
    zOrderPolicy: asStr(merged.zOrderPolicy, 'background') || 'background',
  };
}
