"""
Zentrale ZOs-Singleton-Regeln, Control-Factories, Event-Filter-Tabellen,
Public-API-Methoden-Präfixe und ESOUI-Wiki-Synchronisation.
"""

import json
import os
import re
import subprocess
import urllib.request
from collections import defaultdict

from src.esoui_config import (
    C,
    ESOUI_WIKI_EVENT_FILTERS_URL,
    ESOUI_WIKI_LGB_API_URL,
    ESOUI_WIKI_LGB_PROTOCOLS_URL,
    WIKI_EVENT_FILTERS_FILE,
    WIKI_LGB_IDS_TXT_FILE,
    resolve_config_file_path,
)
from src.esoui_ram_index import (
    ESOUI_EVENT_HAS_UNIT_TAG,
    ESOUI_RAM_DICTIONARY,
    ESOUI_UNDOCUMENTED_SET,
)


def _fetch_esoui_wiki_text(url, accept_header="text/html,application/json,*/*;q=0.8", timeout_sec=6):
    """Fetches a page/API response from the ESOUI Wiki via urllib with automatic curl fallback on HTTP 403."""
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept_header})
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except Exception:
        res = subprocess.run(
            ["curl", "-fsSL", "--max-time", str(timeout_sec + 2), "-A", ua, "-H", f"Accept: {accept_header}", url],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            check=True,
        )
        return res.stdout


# ==============================================================================
# ZOs SINGLETONS, CONTROL FACTORIES & OVERRIDE DETECTION
# ==============================================================================
ZOS_SINGLETON_RX = re.compile(
    r"^(?:WORLD_MAP_|ZO_WorldMap_Get|SYSTEMS\s*:\s*GetObject\b|SCENE_MANAGER\b|CHAT_ROUTER\b|CHAT_SYSTEM\b|"
    r"KEYBOARD_|GAMEPAD_|MAIN_MENU_|SMITHING\b|ENCHANTING\b|ALCHEMY\b|PROVISIONING\b|TRADING_HOUSE\b|"
    r"GUILD_|GROUP_|FRIENDS_LIST\b|MAIL_|INTERACTION\b|STORE_WINDOW\b|BANK_|INVENTORY_|CRAFTING_|"
    r"CHAMPION_|SKILLS_|COLLECTIONS_|ACHIEVEMENTS_|QUEST_JOURNAL_|NOTIFICATIONS\b|HELP_|TUTORIAL_|"
    r"MARKET_|CROWN_CRATES_|HOUSING_|ANTIQUITY_|TRIBUTE_|COMPANION_|ARMORY_|ENDLESS_DUNGEON_|SCRIBING_)"
)

ZOS_CONTROL_INSTANCE_CALL_RX = re.compile(
    r":\s*(?:Create[A-Za-z0-9_]*|GetChild|GetNamedChild|Subclass|New)\s*\("
)

ZOS_CLONE_FACTORY_RX = re.compile(
    r"^(?:ZO_DeepTableCopy|ZO_ShallowTableCopy|ZO_ComboBox_ObjectFromContainer)\s*\("
)


def detect_zos_object_overrides(clean_code, code_no_str, raw_lines):
    """
    Detects direct method/callback overrides on mutable ZOs singletons/managers and uncopied ESO_Dialogs entries,
    while ignoring newly created UI controls (:CreateControl, :GetChild, :GetNamedChild) and deep-copied dialogs.
    Returns sorted list of (line_no, orig_line).
    """
    lines = code_no_str.splitlines()
    own_custom_dialogs = set()
    for dm_reg in re.finditer(r"""\bZO_Dialogs_RegisterCustomDialog\s*\(\s*["']([^"']+)["']""", clean_code):
        own_custom_dialogs.add(dm_reg.group(1))
    for dm_def in re.finditer(
        r"""\bESO_Dialogs\s*(?:\[\s*["']([^"']+)["']\s*\]|\.\s*([A-Za-z_][A-Za-z0-9_]*))\s*=(?!=)""", clean_code
    ):
        d_key = dm_def.group(1) or dm_def.group(2)
        if d_key:
            own_custom_dialogs.add(d_key)

    zos_obj_locals = set()
    zos_dialog_locals = set()
    control_instance_locals = set()
    zos_init_rx = re.compile(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\r\n;]+)")
    for zm in zos_init_rx.finditer(code_no_str):
        lhs_z, rhs_full = zm.group(1), zm.group(2).strip()
        if ZOS_CONTROL_INSTANCE_CALL_RX.search(rhs_full) or ZOS_CLONE_FACTORY_RX.match(rhs_full):
            control_instance_locals.add(lhs_z)
            continue
        rhs_head_m = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)", rhs_full)
        if not rhs_head_m:
            continue
        rhs_z = rhs_head_m.group(1)
        root_z = next(iter(rhs_z.split(".", 1)))
        if root_z == "ESO_Dialogs":
            orig_z_ln = raw_lines.__getitem__(code_no_str.count("\n", 0, zm.start())) if raw_lines else ""
            dlg_m = re.search(
                r"""\bESO_Dialogs\s*(?:\[\s*["']([^"']+)["']\s*\]|\.\s*([A-Za-z_][A-Za-z0-9_]*))""", orig_z_ln
            )
            dlg_name = (dlg_m.group(1) or dlg_m.group(2)) if dlg_m else None
            if dlg_name and dlg_name in own_custom_dialogs:
                continue
            zos_dialog_locals.add(lhs_z)
        elif ZOS_SINGLETON_RX.match(rhs_full):
            zos_obj_locals.add(lhs_z)

    zos_obj_locals -= control_instance_locals
    zos_direct_roots = {"ESO_Dialogs"} | zos_obj_locals | zos_dialog_locals
    zos_alt = "|".join(re.escape(z) for z in sorted(zos_direct_roots, key=len, reverse=True))
    zos_fn_rx = re.compile(
        rf"\bfunction\s+({zos_alt})(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*[.:]\s*([A-Za-z_][A-Za-z0-9_]*)\s*\("
    )
    zos_assign_fn_rx = re.compile(
        rf"(?<![A-Za-z0-9_.])({zos_alt})(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*function\s*\("
    )

    hits = []
    for idx, line in enumerate(lines, 1):
        m_zf = zos_fn_rx.search(line) or zos_assign_fn_rx.search(line)
        if not m_zf:
            continue
        root_hit, method_hit = m_zf.group(1), m_zf.group(2)
        orig = raw_lines.__getitem__(idx - 1).strip() if (idx - 1) < len(raw_lines) else ""
        if root_hit == "ESO_Dialogs":
            dlg_m = re.search(
                r"""\bESO_Dialogs\s*(?:\[\s*["']([^"']+)["']\s*\]|\.\s*([A-Za-z_][A-Za-z0-9_]*))""", orig
            )
            dlg_name = (dlg_m.group(1) or dlg_m.group(2)) if dlg_m else None
            if dlg_name and dlg_name in own_custom_dialogs:
                continue
        elif root_hit not in zos_dialog_locals:
            if method_hit not in ESOUI_RAM_DICTIONARY and method_hit not in ESOUI_UNDOCUMENTED_SET:
                continue
        hits.append((idx, orig))
    return hits
# ==============================================================================
# PUBLIC ADDON API METHOD PREFIXES
# ==============================================================================
_PUBLIC_API_FUNC_PREFIXES = (
    "get", "set", "is", "has", "can", "does", "should",
    "toggle", "enable", "disable", "register", "unregister",
    "add", "remove", "create", "delete", "clear", "reset",
    "refresh", "update", "open", "close", "show", "hide",
)

_NON_FUNC_RHS_TOKENS = {
    "nil", "true", "false", "and", "or", "not", "end",
    "function", "if", "then", "else", "elseif", "for", "while", "do", "return",
}


def _is_public_api_method_name(member_name):
    """Returns True if member_name starts with an API verb in CamelCase or snake_case (e.g. getData, GetData, get_data)."""
    if not member_name or len(member_name) < 3:
        return False
    low = member_name.lower()
    for pref in _PUBLIC_API_FUNC_PREFIXES:
        if low.startswith(pref) and len(member_name) > len(pref):
            next_ch = member_name.__getitem__(len(pref))
            if next_ch.isupper() or next_ch == "_":
                return True
    return False


# ==============================================================================
# ESO EVENT FILTER RULES & WIKI SYNC
# ==============================================================================
WIKI_EVENT_FILTERS_CACHE_FILE = WIKI_EVENT_FILTERS_FILE
_WIKI_EVENT_FILTER_SESSION_LOADED = False
_WIKI_DYNAMIC_EVENT_RULES = {}

EVENT_FILTER_RULES = {
    "EVENT_ABILITY_COOLDOWN_UPDATED": {
        "filters": {"REGISTER_FILTER_ABILITY_ID"},
        "rule_title": "Use event filters for ability cooldowns instead of checking code slower in lua",
    },
    "EVENT_COMBAT_EVENT": {
        "filters": {
            "REGISTER_FILTER_ABILITY_ID",
            "REGISTER_FILTER_COMBAT_RESULT",
            "REGISTER_FILTER_IS_ERROR",
            "REGISTER_FILTER_POWER_TYPE",
            "REGISTER_FILTER_SOURCE_COMBAT_UNIT_TYPE",
            "REGISTER_FILTER_TARGET_COMBAT_UNIT_TYPE",
            "REGISTER_FILTER_VIBRATION_FILTER",
        },
        "rule_title": "Use event filters for combat instead of checking code slower in lua",
    },
    "EVENT_EFFECT_CHANGED": {
        "filters": {
            "REGISTER_FILTER_ABILITY_ID",
            "REGISTER_FILTER_SOURCE_COMBAT_UNIT_TYPE",
            "REGISTER_FILTER_UNIT_TAG",
            "REGISTER_FILTER_UNIT_TAG_PREFIX",
        },
        "rule_title": "Use event filters for effect changes instead of checking code slower in lua",
    },
    "EVENT_INVENTORY_SINGLE_SLOT_UPDATE": {
        "filters": {
            "REGISTER_FILTER_BAG_ID",
            "REGISTER_FILTER_INVENTORY_UPDATE_REASON",
            "REGISTER_FILTER_IS_NEW_ITEM",
        },
        "rule_title": "Use event filters for inventory items instead of checking code slower in lua",
    },
    "EVENT_POWER_UPDATE": {
        "filters": {
            "REGISTER_FILTER_POWER_TYPE",
            "REGISTER_FILTER_UNIT_TAG",
            "REGISTER_FILTER_UNIT_TAG_PREFIX",
        },
        "rule_title": "Use event filters for power updates instead of checking code slower in lua",
    },
    "EVENT_INTERFACE_SETTING_CHANGED": {
        "filters": {"REGISTER_FILTER_SETTING_SYSTEM_TYPE"},
        "rule_title": "Use event filters for interface settings instead of checking code slower in lua",
    },
}

FILTER_TYPE_PARAM_INDEX = {
    ("EVENT_INVENTORY_SINGLE_SLOT_UPDATE", "REGISTER_FILTER_BAG_ID"): 1,
    ("EVENT_INVENTORY_SINGLE_SLOT_UPDATE", "REGISTER_FILTER_IS_NEW_ITEM"): 3,
    ("EVENT_INVENTORY_SINGLE_SLOT_UPDATE", "REGISTER_FILTER_INVENTORY_UPDATE_REASON"): 5,
    ("EVENT_COMBAT_EVENT", "REGISTER_FILTER_COMBAT_RESULT"): 1,
    ("EVENT_COMBAT_EVENT", "REGISTER_FILTER_IS_ERROR"): 2,
    ("EVENT_COMBAT_EVENT", "REGISTER_FILTER_POWER_TYPE"): 11,
    ("EVENT_COMBAT_EVENT", "REGISTER_FILTER_SOURCE_COMBAT_UNIT_TYPE"): 7,
    ("EVENT_COMBAT_EVENT", "REGISTER_FILTER_TARGET_COMBAT_UNIT_TYPE"): 10,
    ("EVENT_COMBAT_EVENT", "REGISTER_FILTER_ABILITY_ID"): 16,
    ("EVENT_EFFECT_CHANGED", "REGISTER_FILTER_UNIT_TAG"): 6,
    ("EVENT_EFFECT_CHANGED", "REGISTER_FILTER_UNIT_TAG_PREFIX"): 6,
    ("EVENT_EFFECT_CHANGED", "REGISTER_FILTER_SOURCE_COMBAT_UNIT_TYPE"): 13,
    ("EVENT_EFFECT_CHANGED", "REGISTER_FILTER_ABILITY_ID"): 15,
    ("EVENT_POWER_UPDATE", "REGISTER_FILTER_UNIT_TAG"): 1,
    ("EVENT_POWER_UPDATE", "REGISTER_FILTER_UNIT_TAG_PREFIX"): 1,
    ("EVENT_POWER_UPDATE", "REGISTER_FILTER_POWER_TYPE"): 3,
    ("EVENT_ABILITY_COOLDOWN_UPDATED", "REGISTER_FILTER_ABILITY_ID"): 1,
    ("EVENT_INTERFACE_SETTING_CHANGED", "REGISTER_FILTER_SETTING_SYSTEM_TYPE"): 1,
}
def _parse_wiki_event_filter_html(html_text):
    """Parst REGISTER_FILTER_* -> EVENT_* Zuordnungen aus der ESOUI-Wiki-Tabelle."""
    parsed = defaultdict(set)
    for row_html in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html_text, flags=re.DOTALL | re.IGNORECASE):
        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row_html, flags=re.DOTALL | re.IGNORECASE)
        if len(cells) < 2:
            continue
        col1 = re.sub(r"<[^>]+>", " ", cells.__getitem__(0)).strip()
        col2 = re.sub(r"<[^>]+>", " ", cells.__getitem__(1)).strip()
        f_match = re.search(r"\b(REGISTER_FILTER_[A-Z0-9_]+)\b", col1)
        if not f_match:
            continue
        filter_const = f_match.group(1)
        if filter_const in ("REGISTER_FILTER_INVALID", "REGISTER_FILTER_IS_IN_GAMEPAD_PREFERRED_MODE"):
            continue
        for ev_name in re.findall(r"\b(EVENT_[A-Z0-9_]+)\b", col2):
            parsed[ev_name].add(filter_const)
    return {ev: sorted(flts) for ev, flts in parsed.items()}


def _sync_wiki_event_filters_once():
    """Lädt die ESOUI-Wiki-Filtertabelle 1x pro Session (mit lokalem Disk-Fallback)."""
    global _WIKI_EVENT_FILTER_SESSION_LOADED
    if _WIKI_EVENT_FILTER_SESSION_LOADED:
        return
    _WIKI_EVENT_FILTER_SESSION_LOADED = True

    fetch_url = next(iter(ESOUI_WIKI_EVENT_FILTERS_URL.split("#", 1)))
    mapping = {}
    try:
        html_body = _fetch_esoui_wiki_text(
            fetch_url, accept_header="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", timeout_sec=5
        )
        mapping = _parse_wiki_event_filter_html(html_body)
        if mapping:
            try:
                os.makedirs(os.path.dirname(WIKI_EVENT_FILTERS_CACHE_FILE), exist_ok=True)
                with open(WIKI_EVENT_FILTERS_CACHE_FILE, "w", encoding="utf-8") as cf:
                    json.dump(mapping, cf, indent=2, sort_keys=True)
            except OSError:
                pass
    except Exception:
        if os.path.isfile(WIKI_EVENT_FILTERS_CACHE_FILE):
            try:
                with open(WIKI_EVENT_FILTERS_CACHE_FILE, "r", encoding="utf-8") as cf:
                    loaded = json.load(cf)
                if isinstance(loaded, dict):
                    mapping = loaded
            except Exception:
                pass

    for ev_name, flt_list in mapping.items():
        if not isinstance(flt_list, list) or not flt_list:
            continue
        cleaned_flts = [
            f for f in flt_list
            if f not in ("REGISTER_FILTER_INVALID", "REGISTER_FILTER_IS_IN_GAMEPAD_PREFERRED_MODE")
        ]
        if not cleaned_flts:
            continue
        if ev_name in EVENT_FILTER_RULES:
            EVENT_FILTER_RULES[ev_name]["filters"].update(cleaned_flts)
        else:
            topic = ev_name.removeprefix("EVENT_").replace("_", " ").lower()
            _WIKI_DYNAMIC_EVENT_RULES[ev_name] = {
                "filters": set(cleaned_flts),
                "rule_title": f"Use event filters for {topic} instead of checking code slower in lua",
            }


def _get_event_filter_spec(event_name):
    """Returns (allowed_filter_types_set, rule_title) for filterable ESO events or (None, None)."""
    _sync_wiki_event_filters_once()
    if event_name in EVENT_FILTER_RULES:
        spec = EVENT_FILTER_RULES[event_name]
        return set(spec["filters"]), spec["rule_title"]
    if event_name in _WIKI_DYNAMIC_EVENT_RULES:
        spec = _WIKI_DYNAMIC_EVENT_RULES[event_name]
        return set(spec["filters"]), spec["rule_title"]

    if event_name in ESOUI_EVENT_HAS_UNIT_TAG:
        return (
            {"REGISTER_FILTER_UNIT_TAG", "REGISTER_FILTER_UNIT_TAG_PREFIX"},
            "Use event filters for unit tags instead of checking code slower in lua",
        )
    return None, None
# ==============================================================================
# LIBGROUPBROADCAST WIKI PROTOCOL & EVENT IDS
# ==============================================================================
WIKI_LGB_IDS_RAW_TXT_FILE = WIKI_LGB_IDS_TXT_FILE
_WIKI_LGB_SESSION_LOADED = False
_WIKI_LGB_CACHE = {"protocols": {}, "events": {}}
_WIKI_LGB_FETCH_ERROR = None


def get_wiki_lgb_fetch_error():
    """Returns '[Error] Access to ESOUI Wiki LibGroupBroadcast failed' if live wiki fetch failed, else None."""
    return _WIKI_LGB_FETCH_ERROR


def _parse_wiki_lgb_ids_html(html_text):
    """Parst Protocols- und Events-Tabellen (id -> addon/reservation, inkl. ID-Ranges) von LibGroupBroadcast_IDs."""
    protocols = {}
    events = {}
    current_kind = None
    for token in re.findall(r"(<h[1-6]\b[^>]*>.*?</h[1-6]>|<tr\b[^>]*>.*?</tr>)", html_text, flags=re.DOTALL | re.IGNORECASE):
        if token.lower().startswith("<h"):
            plain_h = re.sub(r"<[^>]+>", " ", token).strip().lower()
            if "protocol" in plain_h:
                current_kind = "protocols"
            elif "event" in plain_h:
                current_kind = "events"
            continue
        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", token, flags=re.DOTALL | re.IGNORECASE)
        if not cells:
            continue
        cleaned_cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in cells]
        col0 = cleaned_cells.__getitem__(0)
        id_range = []
        addon_info = ""

        range_col0_m = re.match(r"^(\d+)\s*-\s*(\d+)$", col0)
        inline_range_m = re.match(r"^(\d+)\s*-\s*(\d+)\s+(.+)$", col0)
        inline_single_m = re.match(r"^(\d+)\s+(.+)$", col0)

        if col0.isdigit():
            id_range = [int(col0)]
            if len(cleaned_cells) >= 4 and cleaned_cells.__getitem__(3):
                addon_info = cleaned_cells.__getitem__(3)
            elif len(cleaned_cells) >= 2 and cleaned_cells.__getitem__(1):
                addon_info = cleaned_cells.__getitem__(1)
        elif range_col0_m:
            lo, hi = int(range_col0_m.group(1)), int(range_col0_m.group(2))
            if 0 <= lo <= hi <= 2048:
                id_range = list(range(lo, hi + 1))
            if len(cleaned_cells) >= 4 and cleaned_cells.__getitem__(3):
                addon_info = cleaned_cells.__getitem__(3)
            elif len(cleaned_cells) >= 2 and cleaned_cells.__getitem__(1):
                addon_info = cleaned_cells.__getitem__(1)
        elif inline_range_m:
            lo, hi = int(inline_range_m.group(1)), int(inline_range_m.group(2))
            if 0 <= lo <= hi <= 2048:
                id_range = list(range(lo, hi + 1))
            addon_info = inline_range_m.group(3).strip()
        elif inline_single_m:
            id_range = [int(inline_single_m.group(1))]
            addon_info = inline_single_m.group(2).strip()

        if not id_range or not addon_info:
            continue

        target_map = events if current_kind == "events" else protocols
        for nid in id_range:
            if current_kind in ("protocols", "events"):
                target_map[nid] = addon_info
            else:
                if nid not in protocols:
                    protocols[nid] = addon_info
                else:
                    events[nid] = addon_info
    return {"protocols": protocols, "events": events}
def _parse_wiki_lgb_ids_wikitext(wikitext):
    """Parst MediaWiki-Wikitext von LibGroupBroadcast_IDs zeilenweise (CRLF-sicher, inkl. colspan & ID-Ranges)."""
    protocols = {}
    events = {}
    current_kind = None
    cells = []

    def _pick_addon_from_cells(cell_list):
        c3 = next(iter(cell_list[3:4]), "")
        c1 = next(iter(cell_list[1:2]), "")
        if c3 and c3 != "-" and c3.lower() != "work in progress":
            return c3
        if c1 and c1 != "-":
            return c1
        return ""

    def _flush_row(row_cells, kind):
        if not row_cells or kind not in ("protocols", "events"):
            return
        col0 = next(iter(row_cells), "")
        id_range = []
        addon_info = ""

        range_col0_m = re.match(r"^(\d+)\s*-\s*(\d+)$", col0)
        inline_range_m = re.match(r"^(\d+)\s*-\s*(\d+)\s+(.+)$", col0)
        inline_single_m = re.match(r"^(\d+)\s+(.+)$", col0)

        if col0.isdigit():
            id_range = [int(col0)]
            addon_info = _pick_addon_from_cells(row_cells)
        elif range_col0_m:
            lo, hi = int(range_col0_m.group(1)), int(range_col0_m.group(2))
            if 0 <= lo <= hi <= 2048:
                id_range = list(range(lo, hi + 1))
            addon_info = _pick_addon_from_cells(row_cells)
        elif inline_range_m:
            lo, hi = int(inline_range_m.group(1)), int(inline_range_m.group(2))
            if 0 <= lo <= hi <= 2048:
                id_range = list(range(lo, hi + 1))
            addon_info = inline_range_m.group(3).strip()
        elif inline_single_m:
            id_range = [int(inline_single_m.group(1))]
            addon_info = inline_single_m.group(2).strip()

        if not id_range or not addon_info or addon_info == "-":
            return

        target_map = events if kind == "events" else protocols
        for nid in id_range:
            target_map[nid] = addon_info

    for raw_ln in wikitext.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        hm = re.match(r"^==+\s*([^=]+?)\s*==+", s)
        if hm:
            _flush_row(cells, current_kind)
            cells = []
            h_low = hm.group(1).strip().lower()
            if "handler" in h_low:
                current_kind = None
            elif "protocol" in h_low:
                current_kind = "protocols"
            elif "event" in h_low:
                current_kind = "events"
            continue

        if s.startswith("|-") or s.startswith("|}") or s.startswith("{|"):
            _flush_row(cells, current_kind)
            cells = []
            continue

        if current_kind not in ("protocols", "events") or not s.startswith("|"):
            continue

        row_body = s[1:]
        for part in row_body.split("||"):
            if "|" in part and re.match(r"^\s*(?:colspan|rowspan|style|class|align)\b", part, flags=re.IGNORECASE):
                part = part.split("|", 1).__getitem__(-1)
            clean_cell = re.sub(r"'{2,}", "", part)
            clean_cell = re.sub(r"\[\[[^|\]]+\|([^\]]+)\]\]", r"\1", clean_cell)
            clean_cell = re.sub(r"\[\[([^\]]+)\]\]", r"\1", clean_cell)
            clean_cell = re.sub(r"<[^>]+>", " ", clean_cell)
            clean_cell = re.sub(r"\s+", " ", clean_cell).strip()
            cells.append(clean_cell)

    _flush_row(cells, current_kind)
    return {"protocols": protocols, "events": events}


def _parse_wiki_lgb_ids_plain_table(raw_text):
    """Parst kopierte Wiki-Tabellen (Tab-getrennt oder '200 reserved for ...') als Fallback."""
    protocols = {}
    events = {}
    current_kind = None
    for raw_ln in raw_text.splitlines():
        line = raw_ln.strip()
        if not line:
            continue
        low = line.lower()
        if "protocol" in low and not line.isdigit():
            current_kind = "protocols"
            continue
        if ("custom event" in low or "event id" in low or low == "events") and not line.isdigit():
            current_kind = "events"
            continue

        parts = [p.strip() for p in line.split("\t") if p.strip()]
        col0 = parts.__getitem__(0) if parts else line
        id_range = []
        addon_info = ""

        range_m = re.match(r"^(\d+)\s*-\s*(\d+)$", col0)
        inline_range_m = re.match(r"^(\d+)\s*-\s*(\d+)\s+(.+)$", line)
        inline_single_m = re.match(r"^(\d+)\s+(.+)$", line)

        if col0.isdigit():
            id_range = [int(col0)]
            if len(parts) >= 4 and parts.__getitem__(3) != "-":
                addon_info = parts.__getitem__(3)
            elif len(parts) >= 2 and parts.__getitem__(1) != "-":
                addon_info = parts.__getitem__(1)
        elif range_m:
            lo, hi = int(range_m.group(1)), int(range_m.group(2))
            if 0 <= lo <= hi <= 2048:
                id_range = list(range(lo, hi + 1))
            if len(parts) >= 4 and parts.__getitem__(3) != "-":
                addon_info = parts.__getitem__(3)
            elif len(parts) >= 2 and parts.__getitem__(1) != "-":
                addon_info = parts.__getitem__(1)
        elif inline_range_m:
            lo, hi = int(inline_range_m.group(1)), int(inline_range_m.group(2))
            if 0 <= lo <= hi <= 2048:
                id_range = list(range(lo, hi + 1))
            addon_info = inline_range_m.group(3).strip()
        elif inline_single_m:
            id_range = [int(inline_single_m.group(1))]
            addon_info = inline_single_m.group(2).strip()

        if not id_range or not addon_info or addon_info == "-":
            continue

        target_map = events if current_kind == "events" else protocols
        for nid in id_range:
            if current_kind in ("protocols", "events"):
                target_map[nid] = addon_info
            else:
                if nid not in protocols:
                    protocols[nid] = addon_info
                else:
                    events[nid] = addon_info

    return {"protocols": protocols, "events": events}


def _sync_wiki_lgb_ids_once():
    """Lädt LibGroupBroadcast Protocol- & Event-IDs 1x pro Session mit Fallback auf WIKI_LGB_IDS_TXT_FILE."""
    global _WIKI_LGB_SESSION_LOADED, _WIKI_LGB_FETCH_ERROR
    if _WIKI_LGB_SESSION_LOADED:
        return
    _WIKI_LGB_SESSION_LOADED = True

    base_page_url = next(iter(ESOUI_WIKI_LGB_PROTOCOLS_URL.split("#", 1)))
    parsed_data = {}
    try:
        raw_json = _fetch_esoui_wiki_text(ESOUI_WIKI_LGB_API_URL, accept_header="application/json,*/*;q=0.8", timeout_sec=6)
        payload = json.loads(raw_json)
        wikitext = ((payload.get("parse") or {}).get("wikitext") or {}).get("*") or ""
        if wikitext:
            parsed_data = _parse_wiki_lgb_ids_wikitext(wikitext)
    except Exception:
        pass

    if not parsed_data.get("protocols") and not parsed_data.get("events"):
        try:
            html_body = _fetch_esoui_wiki_text(
                base_page_url, accept_header="text/html,application/xhtml+xml,*/*;q=0.8", timeout_sec=6
            )
            parsed_data = _parse_wiki_lgb_ids_html(html_body)
        except Exception:
            pass

    if parsed_data.get("protocols") or parsed_data.get("events"):
        _WIKI_LGB_FETCH_ERROR = None
    else:
        _WIKI_LGB_FETCH_ERROR = "[Error] Access to ESOUI Wiki LibGroupBroadcast failed"
        print(f"    │     {C.RED}{_WIKI_LGB_FETCH_ERROR}{C.RESET}")

        txt_path = resolve_config_file_path(WIKI_LGB_IDS_RAW_TXT_FILE) or WIKI_LGB_IDS_RAW_TXT_FILE
        if os.path.isfile(txt_path):
            try:
                with open(txt_path, "r", encoding="utf-8", errors="ignore") as tf:
                    local_txt = tf.read()
                parsed_data = _parse_wiki_lgb_ids_wikitext(local_txt)
                if not parsed_data.get("protocols") and not parsed_data.get("events"):
                    parsed_data = _parse_wiki_lgb_ids_plain_table(local_txt)
            except Exception:
                pass

    _WIKI_LGB_CACHE["protocols"] = dict(parsed_data.get("protocols") or {})
    _WIKI_LGB_CACHE["events"] = dict(parsed_data.get("events") or {})

