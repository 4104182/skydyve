"""Key combo parsing and X11/Wayland keysym resolution."""

from __future__ import annotations

try:
    import gi

    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk
except Exception:  # pragma: no cover - fallback if Gdk isn't loaded
    Gdk = None


MODIFIER_ALIASES: dict[str, str] = {
    "ctrl": "Control_L",
    "control": "Control_L",
    "control_l": "Control_L",
    "control_r": "Control_R",
    "controlormeta": "Control_L",
    "alt": "Alt_L",
    "alt_l": "Alt_L",
    "alt_r": "Alt_R",
    "option": "Alt_L",
    "shift": "Shift_L",
    "shift_l": "Shift_L",
    "shift_r": "Shift_R",
    "super": "Super_L",
    "super_l": "Super_L",
    "super_r": "Super_R",
    "meta": "Super_L",
    "meta_l": "Super_L",
    "meta_r": "Super_R",
    "cmd": "Super_L",
    "command": "Super_L",
    "win": "Super_L",
}

KEY_ALIASES: dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "backtab": "ISO_Left_Tab",
    "backspace": "BackSpace",
    "del": "Delete",
    "delete": "Delete",
    "ins": "Insert",
    "insert": "Insert",
    "space": "space",
    " ": "space",
    "arrowup": "Up",
    "up": "Up",
    "arrowdown": "Down",
    "down": "Down",
    "arrowleft": "Left",
    "left": "Left",
    "arrowright": "Right",
    "right": "Right",
    "pageup": "Page_Up",
    "pgup": "Page_Up",
    "page_up": "Page_Up",
    "pagedown": "Page_Down",
    "pgdn": "Page_Down",
    "page_down": "Page_Down",
    "home": "Home",
    "end": "End",
    "capslock": "Caps_Lock",
    "caps_lock": "Caps_Lock",
    "numlock": "Num_Lock",
    "printscreen": "Print",
    "print": "Print",
    "plus": "plus",
    "+": "plus",
    "minus": "minus",
    "-": "minus",
    "equal": "equal",
    "=": "equal",
    "slash": "slash",
    "/": "slash",
    "backslash": "backslash",
    "\\": "backslash",
    "comma": "comma",
    ",": "comma",
    "period": "period",
    ".": "period",
    "semicolon": "semicolon",
    ";": "semicolon",
    "apostrophe": "apostrophe",
    "'": "apostrophe",
    "grave": "grave",
    "`": "grave",
    "bracketleft": "bracketleft",
    "[": "bracketleft",
    "bracketright": "bracketright",
    "]": "bracketright",
    "menu": "Menu",
}

# Fallback keysyms for environments where Gdk is unavailable
_FALLBACK_KEYSYMS: dict[str, int] = {
    "Return": 0xFF0D,
    "Escape": 0xFF1B,
    "Tab": 0xFF09,
    "ISO_Left_Tab": 0xFE20,
    "BackSpace": 0xFF08,
    "Delete": 0xFFFF,
    "Insert": 0xFF63,
    "space": 0x0020,
    "Up": 0xFF52,
    "Down": 0xFF54,
    "Left": 0xFF51,
    "Right": 0xFF53,
    "Page_Up": 0xFF55,
    "Page_Down": 0xFF56,
    "Home": 0xFF50,
    "End": 0xFF57,
    "Control_L": 0xFFE3,
    "Control_R": 0xFFE4,
    "Shift_L": 0xFFE1,
    "Shift_R": 0xFFE2,
    "Alt_L": 0xFFE9,
    "Alt_R": 0xFFEA,
    "Super_L": 0xFFEB,
    "Super_R": 0xFFEC,
    "Caps_Lock": 0xFFE5,
    "Num_Lock": 0xFF7F,
    "Print": 0xFF61,
    "Menu": 0xFF67,
    "plus": 0x002B,
    "minus": 0x002D,
}
for _n in range(1, 13):
    _FALLBACK_KEYSYMS[f"F{_n}"] = 0xFFBD + _n


def _normalize_single_key(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Empty key name")
    low = stripped.lower()
    if low in MODIFIER_ALIASES:
        return MODIFIER_ALIASES[low]
    if low in KEY_ALIASES:
        return KEY_ALIASES[low]
    if low.startswith("f") and low[1:].isdigit():
        num = int(low[1:])
        if 1 <= num <= 24:
            return f"F{num}"
    if len(stripped) == 1:
        return stripped
    return stripped


def parse_key_combo(combo: str) -> tuple[list[str], str]:
    """Parse a combo string like 'Control+Shift+T' or 'Control++' into (modifiers, key)."""
    if not combo or not combo.strip():
        raise ValueError("Empty key combo")
    text = combo.strip()
    if text == "+":
        return [], "plus"

    # Handle trailing literal '+' such as "Control++" or "Control+Shift++"
    trailing_plus = False
    if text.endswith("++"):
        trailing_plus = True
        text = text[:-2]

    parts = [p.strip() for p in text.split("+") if p.strip()]
    if trailing_plus:
        parts.append("plus")

    if not parts:
        return [], "plus"

    if len(parts) == 1:
        return [], _normalize_single_key(parts[0])

    modifiers: list[str] = []
    for raw_mod in parts[:-1]:
        norm = _normalize_single_key(raw_mod)
        if norm not in modifiers:
            modifiers.append(norm)
    main_key = _normalize_single_key(parts[-1])
    return modifiers, main_key


def resolve_keysym(key_name: str) -> int:
    """Resolve a normalized or readable key name to an X11/Wayland keysym integer."""
    norm = _normalize_single_key(key_name)
    if Gdk is not None:
        val = int(Gdk.keyval_from_name(norm))
        if val != 0:
            return val
        if len(norm) == 1:
            uval = int(Gdk.unicode_to_keyval(ord(norm)))
            if uval != 0:
                return uval
    if norm in _FALLBACK_KEYSYMS:
        return _FALLBACK_KEYSYMS[norm]
    if len(norm) == 1:
        code = ord(norm)
        if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
            return code
        return 0x01000000 | code
    raise ValueError(f"Unknown key name: {key_name!r}")


def char_to_keysym(ch: str) -> int:
    """Convert a single character (including newline/tab/unicode) to a keysym."""
    if ch == "\n" or ch == "\r":
        return resolve_keysym("Return")
    if ch == "\t":
        return resolve_keysym("Tab")
    if ch == " ":
        return resolve_keysym("space")
    if Gdk is not None:
        uval = int(Gdk.unicode_to_keyval(ord(ch)))
        if uval != 0:
            return uval
    code = ord(ch)
    if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
        return code
    return 0x01000000 | code


_XDOTOOL_MOD_MAP = {
    "Control_L": "ctrl",
    "Control_R": "ctrl",
    "Alt_L": "alt",
    "Alt_R": "alt",
    "Shift_L": "shift",
    "Shift_R": "shift",
    "Super_L": "super",
    "Super_R": "super",
}


def to_xdotool_combo(combo: str) -> str:
    """Convert a readable key combo into xdotool key syntax."""
    modifiers, key = parse_key_combo(combo)
    x_mods = [_XDOTOOL_MOD_MAP.get(m, m) for m in modifiers]
    x_key = _XDOTOOL_MOD_MAP.get(key, key)
    return "+".join([*x_mods, x_key])
