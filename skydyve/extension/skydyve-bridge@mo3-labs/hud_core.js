// Pure GJS HUD helpers (zero GNOME Shell resource imports so standalone gjs tests work).

export const HUD_WIDTH = 456;
export const STEM_WIDTH = 192;
export const BAY_WIDTH = 232;
export const STEM_LEFT = HUD_WIDTH - STEM_WIDTH; // 264
export const WING_BOTTOM_PAD = 36; // keeps top-wing content safely above the sculpted wave cutout

export const DEFAULT_HUD_STATE = Object.freeze({
  online: false,
  overlayEnabled: true,
  greetingEnabled: true,
  greetingVisible: false,
  greetingSeq: '',
  greetingTitle: 'SKYDYVE // ONLINE',
  greetingLines: [],
  voiceState: 'offline',
  voiceListening: false,
  voiceSpeaking: false,
  talkBackEnabled: true,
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
  backgroundInput: 'ATSPI/CDP/XSEND',
  backgroundSafe: true,
  zOrderPolicy: 'background',
});

export function variantScalar(variant) {
  if (variant === null || variant === undefined) return null;
  let v = variant;
  let guard = 0;
  // Unwrap boxed 'v' variants returned by GLib.Variant.get_child_value(1) on a{sv} maps.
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
    if (u) {
      clean.push({ id: 'u-last', role: 'user', text: u, model: '', live: false, speaking: false });
    }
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
  const merged = { ...DEFAULT_HUD_STATE, ...(prevState || {}), ...(partial || {}) };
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
  return {
    online: asBool(merged.online, false),
    overlayEnabled: asBool(merged.overlayEnabled, true),
    greetingEnabled: asBool(merged.greetingEnabled, true),
    greetingVisible: asBool(merged.greetingVisible, false),
    greetingSeq: asStr(merged.greetingSeq, ''),
    greetingTitle: asStr(merged.greetingTitle, 'SKYDYVE // ONLINE'),
    greetingLines,
    voiceState: asStr(merged.voiceState, 'offline').toLowerCase() || 'offline',
    voiceListening: asBool(merged.voiceListening, false),
    voiceSpeaking,
    talkBackEnabled: asBool(merged.talkBackEnabled, true),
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
    backgroundInput: asStr(merged.backgroundInput, 'ATSPI/CDP/XSEND') || 'ATSPI/CDP/XSEND',
    backgroundSafe: asBool(merged.backgroundSafe, true),
    zOrderPolicy: asStr(merged.zOrderPolicy, 'background') || 'background',
  };
}

// Trace the sculpted top-right HUD silhouette faithfully inspired by the user's sketch:
// - Straight flat top wing edge & straight right edge anchored to top-right screen corner
// - Slightly angled left outer wing edge descending to a crisp bottom-left tip
// - Two flowing organic sci-fi waves along the underside of the top wing
// - Upper-stem recessed shelf curving down-left into a sharp jagged mid-stem fin / barb
// - Graceful curve down the lower stem to a short flat horizontal bottom foot
// Open bay (empty space inside W x H below the wing waves & left of the stem) hosts the live dialogue feed.
export function traceHudShape(cr, width, height, capHeight) {
  const W = Math.max(300, Number(width) || HUD_WIDTH);
  const H = Math.max(240, Number(height) || 320);
  const capH = Math.max(92, Math.min(H - 120, Number(capHeight) || 112));
  const stemL = Math.max(180, W - STEM_WIDTH); // right stem left anchor (~264)
  const wingBase = capH - 12; // top-wing content safely above wave troughs
  const r = 1.0;

  // Key silhouette landmarks matching the uploaded sketch
  const leftTipX = 16;
  const leftTipY = wingBase + 10;
  const wave1PeakX = 104;
  const wave1TroughX = 152;
  const shelfDropX = stemL - 44; // step-down corner before upper stem lobe
  const upperLobeX = stemL + 10;
  const finTipX = stemL - 20; // signature sharp down-left mid-stem fin tip (clears open-bay cards cleanly)
  const finTipY = capH + Math.round((H - capH) * 0.56);
  const footLeftX = stemL + 50;

  cr.newPath();
  // 1. Flat top edge -> sharp top-right corner
  cr.moveTo(4, r);
  cr.lineTo(W - r, r);
  // 2. Straight vertical right edge down to bottom-right
  cr.lineTo(W - r, H - r);
  // 3. Short flat horizontal bottom foot
  cr.lineTo(footLeftX, H - r);
  // 4. Lower stem sweeping up-left and back right below the fin
  cr.curveTo(footLeftX - 24, H - 16, stemL + 18, H - 46, stemL + 22, finTipY + 26);
  cr.curveTo(stemL + 24, finTipY + 2, stemL + 14, finTipY - 12, finTipX, finTipY);
  // 5. Sharp jagged diagonal climbing from fin tip up-right to upper-stem lobe
  cr.curveTo(finTipX + 20, finTipY - 26, upperLobeX + 26, capH + 34, upperLobeX + 8, capH + 14);
  // 6. Recessed upper-stem shelf stepping up-left into top wing underside
  cr.curveTo(stemL - 12, capH + 4, shelfDropX + 12, capH + 22, shelfDropX - 8, capH + 6);
  cr.curveTo(shelfDropX - 18, capH - 4, shelfDropX - 2, wingBase - 2, shelfDropX - 28, wingBase + 4);
  // 7. Two expressive organic waves sweeping left across the wing underside
  cr.curveTo(wave1TroughX + 22, wingBase + 10, wave1TroughX + 4, wingBase + 22, wave1TroughX - 20, wingBase + 12);
  cr.curveTo(wave1PeakX + 12, wingBase + 2, wave1PeakX - 16, wingBase + 2, wave1PeakX - 36, wingBase + 12);
  cr.curveTo(58, wingBase + 22, 28, wingBase + 22, leftTipX, leftTipY);
  // 8. Slightly angled outer left wing edge rising back to top-left
  cr.curveTo(10, capH * 0.55, 6, capH * 0.22, 4, r);
  cr.closePath();
}

// Draw the Skydyve logo: a pure B&W monochrome point-top hexagon made of 6 faceted triangles.
export function drawSkydyveLogo(cr, size, _accentRgba) {
  const s = Math.max(12, Number(size) || 20);
  const k = s / 256.0;

  const cx = 128;
  const cy = 128;
  const verts = [
    [128, 24],
    [218, 76],
    [218, 180],
    [128, 232],
    [38, 180],
    [38, 76],
  ];
  const facets = [
    [0.96, 0.96, 0.96, 1.0], // top-right pure bright white-gray
    [0.67, 0.67, 0.67, 1.0], // right light gray
    [0.24, 0.24, 0.24, 1.0], // bottom-right charcoal
    [0.10, 0.10, 0.10, 1.0], // bottom-left near-black
    [0.43, 0.43, 0.43, 1.0], // left mid gray
    [0.86, 0.86, 0.86, 1.0], // top-left silver
  ];

  cr.save();
  cr.scale(k, k);

  for (let i = 0; i < 6; i++) {
    const a = verts[i];
    const b = verts[(i + 1) % 6];
    const [fr, fg, fb, fa] = facets[i];
    cr.newPath();
    cr.moveTo(a[0], a[1]);
    cr.lineTo(b[0], b[1]);
    cr.lineTo(cx, cy);
    cr.closePath();
    cr.setSourceRGBA(fr, fg, fb, fa);
    cr.fillPreserve();
    cr.setSourceRGBA(0.0, 0.0, 0.0, 1.0);
    cr.setLineWidth(6);
    cr.stroke();
  }

  // Crisp pure white outer hex edge + monochrome center nexus
  cr.newPath();
  cr.moveTo(verts[0][0], verts[0][1]);
  for (let i = 1; i < 6; i++) cr.lineTo(verts[i][0], verts[i][1]);
  cr.closePath();
  cr.setSourceRGBA(1.0, 1.0, 1.0, 0.90);
  cr.setLineWidth(5);
  cr.stroke();

  cr.newPath();
  cr.arc(cx, cy, 12, 0, Math.PI * 2);
  cr.setSourceRGBA(0.0, 0.0, 0.0, 1.0);
  cr.fill();
  cr.newPath();
  cr.arc(cx, cy, 6, 0, Math.PI * 2);
  cr.setSourceRGBA(1.0, 1.0, 1.0, 1.0);
  cr.fill();

  cr.restore();
}
