"""
Statische Python-Codeanalyse für ESO Lua-, Manifest- (.addon/.txt) und XML-Dateien.
"""

import json
import os
import re
import subprocess
import urllib.request
from collections import defaultdict
from datetime import datetime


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


from src.esoui_config import (
    C,
    ESOUI_WIKI_EVENT_FILTERS_URL,
    ESOUI_WIKI_LGB_API_URL,
    ESOUI_WIKI_LGB_EVENTS_URL,
    ESOUI_WIKI_LGB_PROTOCOLS_URL,
    ESO_BINDINGS_SCHEMA_FILE,
    ESO_XML_SCHEMA_FILE,
    EXTRACT_FOLDER,
    LIBSTUB_EXCLUDED_FUNCTIONS,
    LUA_KEYWORDS,
    LUA_STD_LIBS,
    WIKI_EVENT_FILTERS_FILE,
    WIKI_LGB_IDS_TXT_FILE,
    extract_addon_anchor_tokens,
    matches_addon_acronym_or_anchor,
    print_wrapped_tree_item,
    resolve_config_file_path,
)


from src.esoui_ram_index import (
    ESOUI_EVENT_HAS_UNIT_TAG,
    ESOUI_EVENT_PARAM_TYPES,
    ESOUI_GLOBAL_DEFINES,
    ESOUI_RAM_DICTIONARY,
    ESOUI_UNDOCUMENTED_SET,
    build_esoui_index_once,
    collect_dependency_globals,
    extract_resolved_xml_control_names,
    extract_virtual_controls_from_lua,
    get_current_api_version,
    is_index_built,
)

# Optional lxml dependency for XSD validation helpers
try:
    from lxml import etree as lxml_etree
    LXML_AVAILABLE = True
except ImportError:
    LXML_AVAILABLE = False
    lxml_etree = None

# Session caches for compiled XML schemas, AI queue trackers, and ESOUI Wiki event filter rules
XML_SCHEMA_CACHE = {}
XML_SCHEMA_WARNED = set()

BATCH_LEAK_TRACKER = defaultdict(list)
BATCH_BEST_PRACTICE_TRACKER = defaultdict(list)

WIKI_EVENT_FILTERS_CACHE_FILE = WIKI_EVENT_FILTERS_FILE
_WIKI_EVENT_FILTER_SESSION_LOADED = False
_WIKI_DYNAMIC_EVENT_RULES = {}
# ==============================================================================
# WARTUNGSHINWEIS / HOW TO ADD NEW ESO EVENT FILTERS
# ==============================================================================
# 1. AUTOMATISCHER WIKI-SYNC (1x pro Session):
#    Beim ersten Lua-Check einer Session ruft `_sync_wiki_event_filters_once()`
#    einmalig `ESOUI_WIKI_EVENT_FILTERS_URL` (aus `src/esoui_config.py`) ab,
#    parst die Tabelle `Filter Types` (Spalte 1: REGISTER_FILTER_*, Spalte 2:
#    EVENT_*) und merkt sich neue Zuordnungen für die gesamte Session (sowie
#    als Backup in `Cache/wiki_event_filters_cache.json` für Offline-Läufe).
#
# 2. MANUELLE ERGÄNZUNG (Fallback & präzise Callback-Parameter-Prüfung):
#    Falls ein neues Event im Wiki noch nicht dokumentiert ist oder du eine
#    eigene BBCode-Überschrift (`rule_title`) festlegen möchtest:
#    a) Trage das Event in `EVENT_FILTER_RULES` ein:
#       "<EVENT_NAME>": {
#           "filters": {"<REGISTER_FILTER_1>", "<REGISTER_FILTER_2>"},
#           "rule_title": "Use event filters for <thema> instead of checking code slower in lua",
#       }
#    b) Falls geprüft werden soll, ob der Callback denselben Parameter trotz
#       aktivem Filter noch einmal per `if param == ...` im Lua-Code prüft:
#       Trage in `FILTER_TYPE_PARAM_INDEX` das Tupel
#       ("<EVENT_NAME>", "<REGISTER_FILTER_X>"): <1-basierter Parameter-Index>
#       ein. Den exakten Index findest du in `ESOUIDocumentation.txt` bei der
#       Signatur des Events (Parameter 1 nach `eventCode` = Index 1, z. B. bei
#       `EVENT_INVENTORY_SINGLE_SLOT_UPDATE(eventCode, bagId, slotIndex, ...)`
#       ist `bagId` = 1, `isNewItem` = 3, `inventoryUpdateReason` = 5).
#    c) Hinweis zu generischen Wiki-Regeln:
#       - "Any event with a unitTag argument" -> wird automatisch über
#         `ESOUI_EVENT_HAS_UNIT_TAG` aus `ESOUIDocumentation.txt` erkannt.
#       - "Any" (`REGISTER_FILTER_IS_IN_GAMEPAD_PREFERRED_MODE`) -> wird über
#         `ESOUI_EVENT_HAS_GAMEPAD_MODE` aus `ESOUIDocumentation.txt` erkannt.
# ==============================================================================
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

# Maps (EVENT_NAME, REGISTER_FILTER_*) to the 1-based callback argument index after eventCode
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
        html_body = _fetch_esoui_wiki_text(fetch_url, accept_header="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", timeout_sec=5)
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


# Session cache and fetch status for ESOUI Wiki LibGroupBroadcast protocol/event IDs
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
                part = part.split("|", 1)[-1]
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
            html_body = _fetch_esoui_wiki_text(base_page_url, accept_header="text/html,application/xhtml+xml,*/*;q=0.8", timeout_sec=6)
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


def _check_lua_libgroupbroadcast_ids(file_name, content, active_extract_dir, addon_ctx, lua_issues):
    """Prüft DeclareProtocol- und DeclareCustomEvent-IDs gegen das ESOUI-Wiki, wenn LibGroupBroadcast genutzt wird."""
    clean_code = strip_lua_comments_preserve_lines(content)
    if "LibGroupBroadcast" not in clean_code and "DeclareProtocol" not in clean_code and "DeclareCustomEvent" not in clean_code:
        return

    # Collect add-on names & verify LibGroupBroadcast dependency across manifest files
    addon_names_lower = set()
    has_lgb_dep = "LibGroupBroadcast" in clean_code
    if active_extract_dir and os.path.isdir(active_extract_dir):
        for m_file in (addon_ctx.get("root_addon_manifests") or []) + (addon_ctx.get("root_txt_manifests") or []):
            addon_names_lower.add(os.path.splitext(m_file)[0].lower())
        for root, _, files in os.walk(active_extract_dir):
            for fn in files:
                if fn.lower().endswith((".addon", ".txt")):
                    try:
                        with open(os.path.join(root, fn), "r", encoding="utf-8", errors="ignore") as mf:
                            mf_txt = mf.read()
                        if re.search(r"^\s*##\s*(?:Title|AddOnVersion)\s*:", mf_txt, flags=re.MULTILINE | re.IGNORECASE):
                            addon_names_lower.add(os.path.splitext(fn)[0].lower())
                            if re.search(r"^\s*##\s*(?:Optional|PC|Console)?DependsOn\s*:.*\bLibGroupBroadcast\b", mf_txt, flags=re.MULTILINE | re.IGNORECASE):
                                has_lgb_dep = True
                    except Exception:
                        pass

    if not addon_names_lower:
        parts = file_name.replace("\\", "/").split("/")
        if len(parts) > 1:
            addon_names_lower.add(parts[0].lower())

    if not has_lgb_dep:
        return
    # Collect numeric constants across the add-on (e.g. local PROTOCOL_ID = 200)
    num_consts = {}
    if active_extract_dir and os.path.isdir(active_extract_dir):
        for root, _, files in os.walk(active_extract_dir):
            for fn in files:
                if fn.lower().endswith(".lua"):
                    try:
                        with open(os.path.join(root, fn), "r", encoding="utf-8", errors="ignore") as lf:
                            c_txt = strip_lua_comments_preserve_lines(lf.read())
                        for cm in re.finditer(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)\b", c_txt):
                            num_consts[cm.group(1)] = int(cm.group(2))
                    except Exception:
                        pass
    for cm in re.finditer(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)\b", clean_code):
        num_consts[cm.group(1)] = int(cm.group(2))

    lgb_aliases = {"LibGroupBroadcast"}
    for am in re.finditer(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*LibGroupBroadcast\b", clean_code):
        lgb_aliases.add(am.group(1))

    handler_vars = set()
    for alias in lgb_aliases:
        for hm in re.finditer(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*" + re.escape(alias) + r"\s*:\s*RegisterHandler\s*\(", clean_code):
            handler_vars.add(hm.group(1))

    if not handler_vars:
        return

    def _resolve_id_expr(expr):
        s = expr.strip()
        if s.isdigit():
            return int(s)
        return num_consts.get(s)

    protocols_found = []
    events_found = []
    for h_var in handler_vars:
        for pm in re.finditer(r"\b" + re.escape(h_var) + r"\s*:\s*DeclareProtocol\s*\(", clean_code):
            args_raw, _ = _extract_balanced_call_args(clean_code, pm.end() - 1)
            if args_raw:
                args = _split_top_level_lua_args(args_raw)
                if args:
                    pid = _resolve_id_expr(args[0])
                    if pid is not None:
                        ln = clean_code.count("\n", 0, pm.start()) + 1
                        protocols_found.append((ln, pid))
        for em in re.finditer(r"\b" + re.escape(h_var) + r"\s*:\s*DeclareCustomEvent\s*\(", clean_code):
            args_raw, _ = _extract_balanced_call_args(clean_code, em.end() - 1)
            if args_raw:
                args = _split_top_level_lua_args(args_raw)
                if args:
                    eid = _resolve_id_expr(args[0])
                    if eid is not None:
                        ln = clean_code.count("\n", 0, em.start()) + 1
                        events_found.append((ln, eid))

    if not protocols_found and not events_found:
        return

    _sync_wiki_lgb_ids_once()
    wiki_protos = _WIKI_LGB_CACHE.get("protocols") or {}
    wiki_events = _WIKI_LGB_CACHE.get("events") or {}

    def _is_owner_match(wiki_addon):
        if not wiki_addon or wiki_addon == "?":
            return False
        w_low = wiki_addon.strip().lower()
        return any(w_low == an or w_low.startswith(an + " ") or an in re.split(r"[^a-z0-9_-]+", w_low) for an in addon_names_lower)

    for ln, pid in sorted(protocols_found, key=lambda x: x):
        p_wiki = wiki_protos.get(pid, "?")
        if not _is_owner_match(p_wiki):
            desc = f"Protocol ID {pid} (Wiki AddOn: {p_wiki})"
            lua_issues.append(f"LibGroupBroadcast Protocoll [{pid}] conflict (line {ln}): ({desc})")

    for ln, eid in sorted(events_found, key=lambda x: x):
        e_wiki = wiki_events.get(eid, "?")
        if not _is_owner_match(e_wiki):
            desc = f"Event ID {eid} (Wiki AddOn: {e_wiki})"
            lua_issues.append(f"LibGroupBroadcast Event [{eid}] conflict (line {ln}): ({desc})")


def strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False):
    """Single-pass Lua lexer stripping comments and optionally strings while keeping line numbers."""
    if not isinstance(content, str) or not content:
        return ""

    content = content.lstrip("\ufeff")
    out = []
    n = len(content)
    i = 0

    def _match_long_bracket(pos):
        if pos >= n or content[pos] != '[':
            return None
        j = pos + 1
        while j < n and content[j] == '=':
            j += 1
        if j < n and content[j] == '[':
            return j - (pos + 1), j + 1
        return None
    while i < n:
        ch = content[i]
        if ch == '-' and i + 1 < n and content[i + 1] == '-':
            lb = _match_long_bracket(i + 2)
            if lb is not None:
                eq_count, body_start = lb
                close_seq = ']' + ('=' * eq_count) + ']'
                end_pos = content.find(close_seq, body_start)
                if end_pos == -1:
                    out.append('\n' * content[i:].count('\n'))
                    break
                end_pos += len(close_seq)
                out.append('\n' * content[i:end_pos].count('\n'))
                i = end_pos
                continue
            nl_pos = content.find('\n', i + 2)
            if nl_pos == -1:
                break
            out.append('\n')
            i = nl_pos + 1
            continue

        if ch == '[':
            lb = _match_long_bracket(i)
            if lb is not None:
                eq_count, body_start = lb
                close_seq = ']' + ('=' * eq_count) + ']'
                end_pos = content.find(close_seq, body_start)
                if end_pos == -1:
                    out.append(content[i:] if keep_strings else ('""' + '\n' * content[i:].count('\n')))
                    break
                end_pos += len(close_seq)
                out.append(content[i:end_pos] if keep_strings else ('""' + '\n' * content[i:end_pos].count('\n')))
                i = end_pos
                continue
        if ch in ('"', "'"):
            quote = ch
            j = i + 1
            while j < n:
                c = content[j]
                if c == '\\':
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                if c == '\n':
                    break
                j += 1
            segment = content[i:j]
            out.append(segment if keep_strings else (quote + quote + '\n' * segment.count('\n')))
            i = j
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def find_uncommented_libstub_hits(content):
    """Returns [(line_no, raw_line), ...] for active LibStub references outside LIBSTUB_EXCLUDED_FUNCTIONS."""
    clean_with_strings = strip_lua_comments_preserve_lines(content)
    code_only = strip_lua_strings_preserve_lines(clean_with_strings)
    raw_lines = content.splitlines()

    excluded_exact = {fn.strip() for fn in LIBSTUB_EXCLUDED_FUNCTIONS if fn and fn.strip()}
    excluded_lower = {fn.lower() for fn in excluded_exact}

    # Resolve local namespace aliases (e.g. local NAME = "LibCodesCommonCode"; local Lib = {}; _G[NAME] = Lib)
    local_str_consts = dict(re.findall(r'\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["\']([^"\']+)["\']', clean_with_strings))
    ns_aliases = {}
    for m_g in re.finditer(r'_G\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']\s*\]\s*=\s*([A-Za-z_][A-Za-z0-9_]*)', clean_with_strings):
        ns_aliases[m_g.group(2)] = m_g.group(1)
    for m_gv in re.finditer(r'_G\[\s*([A-Za-z_][A-Za-z0-9_]*)\s*\]\s*=\s*([A-Za-z_][A-Za-z0-9_]*)', clean_with_strings):
        if m_gv.group(1) in local_str_consts:
            ns_aliases[m_gv.group(2)] = local_str_consts[m_gv.group(1)]
    for m_la in re.finditer(r'\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_]*)(?!\s*[.:\[(])\b', code_only):
        lhs, rhs = m_la.group(1), m_la.group(2)
        if rhs in ns_aliases:
            ns_aliases[lhs] = ns_aliases[rhs]
        elif rhs not in LUA_KEYWORDS:
            ns_aliases.setdefault(lhs, rhs)

    def _is_excluded_func(full_func_name):
        if not excluded_lower:
            return False
        short_fn = full_func_name.split(".")[-1].split(":")[-1]
        candidates = {full_func_name, short_fn}
        if "." in full_func_name or ":" in full_func_name:
            sep = ":" if ":" in full_func_name else "."
            owner, member = full_func_name.split(sep, 1)
            resolved_owner = ns_aliases.get(owner, owner)
            candidates.add(f"{resolved_owner}.{member}")
            candidates.add(f"{resolved_owner}:{member}")
        return any(c in excluded_exact or c.lower() in excluded_lower for c in candidates)
    excluded_line_ranges = []
    if excluded_lower:
        for fn_key, (_, _, s_ln, e_ln) in _extract_all_lua_function_defs(clean_with_strings).items():
            if _is_excluded_func(fn_key):
                excluded_line_ranges.append((s_ln, e_ln))

    hits = []
    rx = re.compile(r'\blibstub\b', flags=re.IGNORECASE)
    for idx, line in enumerate(code_only.splitlines(), 1):
        in_excluded_fn = any(s_ln <= idx <= e_ln for s_ln, e_ln in excluded_line_ranges)
        if not in_excluded_fn and rx.search(line):
            orig = raw_lines[idx - 1].strip() if (idx - 1) < len(raw_lines) else ""
            hits.append((idx, orig))

    return hits


def check_for_uncommented_libstub(content):
    """Returns True if active (non-comment, non-excluded) LibStub usage is present in content."""
    return bool(find_uncommented_libstub_hits(content))


def strip_lua_comments_preserve_lines(content):
    """Strips Lua single-line and long-bracket comments while preserving string literals and line numbers."""
    return strip_lua_comments_and_strings_preserve_lines(content, keep_strings=True)


def strip_lua_strings_preserve_lines(content):
    """Strips Lua comments and replaces string literals with empty quotes while preserving line numbers."""
    return strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False)


# Verb prefixes that indicate a public add-on API method when attached to a global add-on table
_PUBLIC_API_FUNC_PREFIXES = (
    "get", "set", "is", "has", "can", "does", "should",
    "toggle", "enable", "disable", "register", "unregister",
    "add", "remove", "create", "delete", "clear", "reset",
    "refresh", "update", "open", "close", "show", "hide",
)

# Lua keywords/literals that cannot represent a function reference on the RHS of a table field assignment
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
            next_ch = member_name[len(pref)]
            if next_ch.isupper() or next_ch == "_":
                return True
    return False


def _detect_public_api_functions_on_globals(lua_texts_by_rel_path, all_global_tables):
    """Detects whether any global addon table exposes API-prefixed methods (direct def, local alias ref, or table literal)."""
    if not all_global_tables:
        return False
    gt_alt = "|".join(re.escape(gt) for gt in sorted(all_global_tables, key=len, reverse=True) if gt)
    if not gt_alt:
        return False

    rx_direct_def = re.compile(rf'\bfunction\s+(?:{gt_alt})\s*[.:]\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(')
    rx_member_assign = re.compile(
        rf'\b(?:{gt_alt})(?:\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)|\s*\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']\s*\])\s*=\s*(?:(function)\b|([A-Za-z_][A-Za-z0-9_.:]*))'
    )
    rx_table_init = re.compile(rf'(?<!local\s)\b(?:{gt_alt})\s*=\s*\{{')
    rx_field_assign = re.compile(
        r'(?:(?<!\[)\b([A-Za-z_][A-Za-z0-9_]*)|\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']\s*\])\s*=\s*(?:(function)\b|([A-Za-z_][A-Za-z0-9_.:]*))'
    )
    for rel_path, lua_clean in lua_texts_by_rel_path:
        rel_parts = [p.lower() for p in rel_path.replace("\\", "/").split("/")]
        if any(p in ("lib", "libs", "libraries") for p in rel_parts):
            continue
        lua_no_str = strip_lua_strings_preserve_lines(lua_clean)

        for m in rx_direct_def.finditer(lua_no_str):
            if _is_public_api_method_name(m.group(1)):
                return True

        for m in rx_member_assign.finditer(lua_clean):
            mem_name = m.group(1) or m.group(2)
            is_fn_lit = bool(m.group(3))
            rhs_ident = m.group(4) or ""
            if not _is_public_api_method_name(mem_name):
                continue
            if is_fn_lit or (rhs_ident and rhs_ident not in _NON_FUNC_RHS_TOKENS):
                return True

        for tm in rx_table_init.finditer(lua_clean):
            brace_pos = tm.end() - 1
            depth = 0
            in_q = None
            esc = False
            end_brace = -1
            for idx in range(brace_pos, len(lua_clean)):
                ch = lua_clean[idx]
                if in_q:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == in_q:
                        in_q = None
                    continue
                if ch in ('"', "'"):
                    in_q = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_brace = idx
                        break
            if end_brace > brace_pos:
                tbl_body = lua_clean[brace_pos + 1:end_brace]
                for fm in rx_field_assign.finditer(tbl_body):
                    f_name = fm.group(1) or fm.group(2)
                    is_fn_lit = bool(fm.group(3))
                    rhs_ident = fm.group(4) or ""
                    if not _is_public_api_method_name(f_name):
                        continue
                    if is_fn_lit or (rhs_ident and rhs_ident not in _NON_FUNC_RHS_TOKENS):
                        return True

    return False


def _extract_zo_created_string_ids(clean_lua, extra_table_keys=None):
    """
    Extracts global string ID constants and dynamic prefixes registered via ZO_CreateStringId(...).
    Returns (exact_names_set, dynamic_prefixes_set).
    """
    exact_names = set()
    dynamic_prefixes = set()
    if not clean_lua or "ZO_CreateStringId" not in clean_lua:
        return exact_names, dynamic_prefixes

    local_str_consts = dict(
        re.findall(r'\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']', clean_lua)
    )
    table_keys = set(extra_table_keys or ())
    for km in re.finditer(r'\[\s*["\']([A-Za-z0-9_]+)["\']\s*\]\s*=', clean_lua):
        table_keys.add(km.group(1))
    for km2 in re.finditer(r'(?<![A-Za-z0-9_.:])\b([A-Z][A-Z0-9_]{1,})\b\s*=(?!=)', clean_lua):
        table_keys.add(km2.group(1))

    for cm in re.finditer(r'\bZO_CreateStringId\s*\(', clean_lua):
        args_raw, _ = _extract_balanced_call_args(clean_lua, cm.end() - 1)
        if not args_raw:
            continue
        args = _split_top_level_lua_args(args_raw)
        if not args:
            continue
        first_arg = next(iter(args)).strip()

        lit_m = re.match(r'^["\']([A-Za-z_][A-Za-z0-9_]*)["\']$', first_arg)
        if lit_m:
            exact_names.add(lit_m.group(1))
            continue

        if first_arg in local_str_consts:
            exact_names.add(local_str_consts[first_arg])
            continue

        concat_m = re.match(
            r'^(?:["\']([A-Za-z_][A-Za-z0-9_]*)["\']|([A-Za-z_][A-Za-z0-9_]*))\s*\.\.\s*(.+)$',
            first_arg,
        )
        if concat_m:
            raw_pfx = concat_m.group(1) or local_str_consts.get(concat_m.group(2) or "", "")
            if raw_pfx and re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', raw_pfx):
                if len(raw_pfx) >= 4:
                    dynamic_prefixes.add(raw_pfx)
                for tk in table_keys:
                    cand = f"{raw_pfx}{tk}"
                    if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', cand):
                        exact_names.add(cand)

    return exact_names, dynamic_prefixes


def collect_addon_context(extract_dir):
    """Collects Bindings.xml presence, XML content, global tables, SavedVariables, and manifests."""
    has_bindings_xml = False
    is_library = False
    xml_combined_parts = []
    all_global_tables = set()
    dynamic_globals = set()
    dynamic_global_prefixes = set()
    saved_variables = set()
    root_addon_manifests = list()
    root_txt_manifests = list()
    manifest_titles = set()

    if extract_dir and os.path.exists(extract_dir):
        top_entries = os.listdir(extract_dir)
        top_dirs = [d for d in top_entries if os.path.isdir(os.path.join(extract_dir, d))]
        top_files = [f for f in top_entries if os.path.isfile(os.path.join(extract_dir, f))]
        manifest_root_dir = os.path.join(extract_dir, next(iter(top_dirs))) if (len(top_dirs) == 1 and not top_files) else extract_dir

        for f in os.listdir(manifest_root_dir):
            full_p = os.path.join(manifest_root_dir, f)
            if os.path.isfile(full_p):
                low = f.lower()
                if low.endswith(".addon"):
                    root_addon_manifests.append(f)
                elif low.endswith(".txt"):
                    try:
                        with open(full_p, "r", encoding="utf-8", errors="ignore") as mf:
                            head_text = mf.read(2048)
                        if re.search(r'^\s*##\s*(?:Title|AddOnVersion)\s*:', head_text, flags=re.MULTILINE | re.IGNORECASE):
                            root_txt_manifests.append(f)
                    except Exception:
                        pass

        for root, _, files in os.walk(extract_dir):
            for f in files:
                if f.lower().endswith((".addon", ".txt")):
                    try:
                        with open(os.path.join(root, f), "r", encoding="utf-8", errors="ignore") as pre_mf:
                            pre_text = pre_mf.read()
                        if re.search(r"^\s*##\s*(?:Title|AddOnVersion)\s*:", pre_text, flags=re.MULTILINE | re.IGNORECASE):
                            for m_line in pre_text.splitlines():
                                sv_match = re.match(r"^\s*##\s*SavedVariables\s*:\s*(.+)$", m_line.strip(), flags=re.IGNORECASE)
                                if sv_match:
                                    sv_rhs = re.split(r"[#;]", sv_match.group(1), maxsplit=1)[0]
                                    for sv_name in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", sv_rhs):
                                        saved_variables.add(sv_name)
                    except Exception:
                        pass

        bundled_sub_addons = set()
        manifest_dirs = {}
        manifest_records = []
        saved_variables_by_dir = defaultdict(set)
        global_tables_by_file = defaultdict(set)
        lua_texts_for_dyn_g = []
        lua_file_total = 0
        own_lua_file_total = 0
        for root, _, files in os.walk(extract_dir):
            rel_dir_parts = [p.lower() for p in os.path.relpath(root, extract_dir).replace("\\", "/").split("/") if p and p != "."]
            in_libs_subdir = any(p in ("lib", "libs", "libraries") for p in rel_dir_parts)
            for f in files:
                lower_f = f.lower()
                full_path = os.path.join(root, f)
                if lower_f.endswith((".addon", ".txt")):
                    try:
                        with open(full_path, "r", encoding="utf-8", errors="ignore") as sub_mf:
                            sub_text = sub_mf.read()
                        if re.search(r"^\s*##\s*(?:Title|AddOnVersion)\s*:", sub_text, flags=re.MULTILINE | re.IGNORECASE):
                            m_title_hdr = re.search(r"^\s*##\s*Title\s*:\s*(.+)$", sub_text, flags=re.MULTILINE | re.IGNORECASE)
                            if m_title_hdr:
                                clean_t = re.sub(r"\|c[0-9a-fA-F]{6}|\|r", "", m_title_hdr.group(1)).strip()
                                if clean_t:
                                    manifest_titles.add(clean_t)
                            mf_stem_exact = os.path.splitext(f).__getitem__(0)
                            bundled_sub_addons.add(mf_stem_exact.lower())
                            rel_mf_dir = os.path.relpath(root, extract_dir).replace("\\", "/").strip("/")
                            if rel_mf_dir == ".":
                                rel_mf_dir = ""
                            if rel_mf_dir not in manifest_dirs or lower_f.endswith(".addon"):
                                manifest_dirs[rel_mf_dir] = mf_stem_exact
                            mf_is_lib = bool(
                                re.search(r"^\s*##\s*IsLibrary\s*:\s*true\b", sub_text, flags=re.MULTILINE | re.IGNORECASE)
                            )
                            if mf_is_lib:
                                is_library = True
                            listed_luas = [
                                ln.strip().replace("\\", "/")
                                for ln in sub_text.splitlines()
                                if ln.strip() and not ln.strip().startswith(("#", ";")) and ln.strip().lower().endswith(".lua")
                            ]
                            manifest_records.append({
                                "dir": rel_mf_dir,
                                "stem": mf_stem_exact,
                                "is_library": mf_is_lib,
                                "listed_luas": listed_luas,
                                "in_libs_subdir": in_libs_subdir,
                            })
                            for m_line in sub_text.splitlines():
                                sv_match = re.match(r"^\s*##\s*SavedVariables\s*:\s*(.+)$", m_line.strip(), flags=re.IGNORECASE)
                                if sv_match:
                                    sv_rhs = re.split(r"[#;]", sv_match.group(1), maxsplit=1)[0]
                                    for sv_name in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", sv_rhs):
                                        saved_variables.add(sv_name)
                                        saved_variables_by_dir[rel_mf_dir].add(sv_name)
                    except Exception:
                        pass
                if f.lower() == "bindings.xml":
                    has_bindings_xml = True
                if lower_f.endswith(".xml"):
                    try:
                        with open(full_path, "r", encoding="utf-8", errors="ignore") as xf:
                            raw_xml = xf.read()
                        clean_xml = re.sub(r'<!--.*?-->', '', raw_xml, flags=re.DOTALL)
                        xml_combined_parts.append(clean_xml)
                        for ctrl_name, _ in extract_resolved_xml_control_names(clean_xml):
                            dynamic_globals.add(ctrl_name)
                        for m_ctrl in re.finditer(r'\bname\s*=\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']', clean_xml):
                            dynamic_globals.add(m_ctrl.group(1))
                    except Exception:
                        pass
                elif lower_f.endswith(".lua"):
                    lua_file_total += 1
                    if not in_libs_subdir:
                        own_lua_file_total += 1
                    try:
                        with open(full_path, "r", encoding="utf-8", errors="ignore") as lf:
                            raw_lua_txt = lf.read()
                        rel_f_norm = os.path.relpath(full_path, extract_dir).replace("\\", "/")
                        lua_clean = strip_lua_comments_preserve_lines(raw_lua_txt)
                        lua_no_str = strip_lua_strings_preserve_lines(lua_clean)
                        lua_texts_for_dyn_g.append((rel_f_norm, lua_clean))
                        file_locals = _collect_lua_local_identifiers(lua_no_str)
                        line_scopes = _build_line_local_scopes(lua_no_str)
                        top_level_local_tables = set()
                        block_stack = []
                        in_loop_header = False
                        brace_depth = 0
                        tok_rx = re.compile(r'\b(function|if|for|while|repeat|do|end|until)\b')
                        for ln_no, code_ln in enumerate(lua_no_str.splitlines(), 1):
                            if brace_depth == 0 and not block_stack:
                                m_loc_tbl = re.match(r'^\s*local\s+([A-Za-z_][A-Za-z0-9_]*)\s*=', code_ln)
                                if m_loc_tbl:
                                    top_level_local_tables.add(m_loc_tbl.group(1))
                                m_any_top = re.match(r'^\s*(?!local\s)([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)', code_ln)
                                if m_any_top:
                                    m_name = m_any_top.group(1)
                                    scoped_locals = line_scopes[ln_no - 1] if (ln_no - 1) < len(line_scopes) else set()
                                    if (
                                        m_name not in LUA_KEYWORDS
                                        and m_name not in file_locals
                                        and m_name not in scoped_locals
                                        and m_name not in saved_variables
                                        and m_name not in ESOUI_GLOBAL_DEFINES
                                        and m_name not in ESOUI_RAM_DICTIONARY
                                        and m_name not in ESOUI_UNDOCUMENTED_SET
                                    ):
                                        all_global_tables.add(m_name)
                                        global_tables_by_file[rel_f_norm].add(f"{ln_no}: {m_name}")
                            elif brace_depth == 0 and block_stack and all(b == "if" for b in block_stack):
                                for m_inner_tbl in re.finditer(
                                    r'(?<![A-Za-z0-9_.:])(?!local\s)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:\{|\1\s*or\s*\{|[A-Za-z_][A-Za-z0-9_.]*\s*:\s*Subclass\s*\()',
                                    code_ln,
                                ):
                                    prefix_seg = code_ln[:m_inner_tbl.start(1)]
                                    inline_depth = brace_depth + prefix_seg.count("{") - prefix_seg.count("}")
                                    if inline_depth > 0 or prefix_seg.rstrip().endswith(("{", ",")):
                                        continue
                                    m_name = m_inner_tbl.group(1)
                                    scoped_locals = line_scopes[ln_no - 1] if (ln_no - 1) < len(line_scopes) else set()
                                    if (
                                        m_name not in LUA_KEYWORDS
                                        and m_name not in file_locals
                                        and m_name not in scoped_locals
                                        and m_name not in saved_variables
                                        and m_name not in ESOUI_GLOBAL_DEFINES
                                        and m_name not in ESOUI_RAM_DICTIONARY
                                        and m_name not in ESOUI_UNDOCUMENTED_SET
                                    ):
                                        all_global_tables.add(m_name)
                                        global_tables_by_file[rel_f_norm].add(f"{ln_no}: {m_name}")
                            brace_depth = max(0, brace_depth + code_ln.count("{") - code_ln.count("}"))
                            for tm in tok_rx.finditer(code_ln):
                                kw = tm.group(1)
                                if kw in ("for", "while"):
                                    block_stack.append("loop")
                                    in_loop_header = True
                                elif kw == "do":
                                    if in_loop_header:
                                        in_loop_header = False
                                    else:
                                        block_stack.append("do")
                                elif kw == "repeat":
                                    block_stack.append("repeat")
                                elif kw in ("function", "if"):
                                    block_stack.append(kw)
                                elif kw == "until":
                                    while block_stack:
                                        if block_stack.pop() == "repeat":
                                            break
                                elif kw == "end" and block_stack:
                                    if block_stack[-1] == "loop":
                                        in_loop_header = False
                                    block_stack.pop()
                        for m_g in re.finditer(r'_G\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']\s*\]\s*=', lua_clean):
                            g_name = m_g.group(1)
                            ln_no = lua_clean.count("\n", 0, m_g.start(1)) + 1
                            all_global_tables.add(g_name)
                            global_tables_by_file[rel_f_norm].add(f"{ln_no}: {g_name}")
                        rel_f = os.path.relpath(full_path, extract_dir).replace("\\", "/")
                        file_defined_globals = extract_globals_from_lua_source(raw_lua_txt, rel_f)
                        dynamic_globals.update(file_defined_globals.keys())
                        for v_ctrl, _ in extract_virtual_controls_from_lua(raw_lua_txt):
                            dynamic_globals.add(v_ctrl)
                    except Exception:
                        pass

        # Detect wrapper helpers assigning _G[param] = ... and resolve string literal call sites
        dyn_wrapper_funcs = {}
        func_def_rx = re.compile(r'\b(?:local\s+)?function\s+([A-Za-z_][A-Za-z0-9_.:]*)\s*\(([^)]*)\)')
        for _, l_txt in lua_texts_for_dyn_g:
            for fm in func_def_rx.finditer(l_txt):
                fn_name = fm.group(1)
                params = [p.strip() for p in fm.group(2).split(",") if p.strip()]
                _, fn_body = _extract_lua_function_body_from_offset(l_txt, fm.start())
                for p_idx, p_name in enumerate(params):
                    if re.search(r'\b_G\[\s*' + re.escape(p_name) + r'\s*\]\s*=', fn_body):
                        dyn_wrapper_funcs[fn_name] = p_idx
                        dyn_wrapper_funcs[fn_name.split(".")[-1].split(":")[-1]] = p_idx
                        break

        addon_table_keys = set()
        for _, l_txt in lua_texts_for_dyn_g:
            for km in re.finditer(r'\[\s*["\']([A-Za-z0-9_]+)["\']\s*\]\s*=', l_txt):
                addon_table_keys.add(km.group(1))
            for km2 in re.finditer(r'(?<![A-Za-z0-9_.:])\b([A-Z][A-Z0-9_]{1,})\b\s*=(?!=)', l_txt):
                addon_table_keys.add(km2.group(1))

        for _, l_txt in lua_texts_for_dyn_g:
            zo_exact, zo_pfxs = _extract_zo_created_string_ids(l_txt, extra_table_keys=addon_table_keys)
            dynamic_globals.update(zo_exact)
            dynamic_global_prefixes.update(zo_pfxs)

        for rel_f_norm, l_txt in lua_texts_for_dyn_g:
            for fn_name, p_idx in dyn_wrapper_funcs.items():
                call_rx = re.compile(r'\b' + re.escape(fn_name) + r'\s*\(')
                for cm in call_rx.finditer(l_txt):
                    args_raw, _ = _extract_balanced_call_args(l_txt, cm.end() - 1)
                    if args_raw:
                        args = _split_top_level_lua_args(args_raw)
                        if p_idx < len(args):
                            str_m = re.match(r'^["\']([A-Za-z_][A-Za-z0-9_]*)["\']$', args[p_idx].strip())
                            if str_m:
                                w_name = str_m.group(1)
                                ln_no = l_txt.count("\n", 0, cm.start()) + 1
                                all_global_tables.add(w_name)
                                global_tables_by_file[rel_f_norm].add(f"{ln_no}: {w_name}")

        for m_file in root_addon_manifests + root_txt_manifests:
            m_path = os.path.join(manifest_root_dir, m_file)
            try:
                with open(m_path, "r", encoding="utf-8", errors="ignore") as mf:
                    for m_line in mf:
                        sv_match = re.match(r'^\s*##\s*SavedVariables\s*:\s*(.+)$', m_line.strip(), flags=re.IGNORECASE)
                        if sv_match:
                            for sv_name in sv_match.group(1).split():
                                if sv_name:
                                    saved_variables.add(sv_name.strip())
            except Exception:
                pass

    has_public_api_functions = (
        _detect_public_api_functions_on_globals(lua_texts_for_dyn_g, all_global_tables)
        if extract_dir and os.path.exists(extract_dir)
        else False
    )
    primary_mf_stem = ""
    for mf in root_addon_manifests + root_txt_manifests:
        primary_mf_stem = os.path.splitext(os.path.basename(mf)).__getitem__(0)
        if primary_mf_stem:
            break
    addon_string_symbols = (
        _collect_addon_string_symbols(lua_texts_for_dyn_g, all_global_tables, primary_mf_stem)
        if extract_dir and os.path.exists(extract_dir)
        else {}
    )
    addon_world_aware_symbols = {"GetWorldName"}
    if extract_dir and os.path.exists(extract_dir):
        for _, l_txt in lua_texts_for_dyn_g:
            addon_world_aware_symbols.update(_collect_world_name_aware_symbols(l_txt))

    addon_loaded_state = (
        _collect_addon_loaded_state(
            lua_texts_for_dyn_g,
            all_global_tables,
            primary_mf_stem,
            addon_ctx={"manifest_dirs": manifest_dirs, "string_symbols": addon_string_symbols},
        )
        if extract_dir and os.path.exists(extract_dir)
        else None
    )

    unreached_ev_cb = (
        _collect_unreached_event_callback_registrations(
            lua_texts_for_dyn_g,
            all_global_tables,
            addon_ctx={
                "manifest_dirs": manifest_dirs,
                "xml_content": "\n".join(xml_combined_parts),
                "is_library": is_library,
            },
        )
        if extract_dir and os.path.exists(extract_dir)
        else {}
    )

    missing_addon_loaded_files = []
    if extract_dir and os.path.exists(extract_dir):
        reg_files_with_loaded = {
            (r.get("file") or "").replace("\\", "/")
            for r in ((addon_loaded_state or {}).get("registers") or [])
        }
        seen_mf_dirs = set()
        for m_rec in manifest_records:
            m_dir = m_rec["dir"]
            if m_dir in seen_mf_dirs:
                continue
            seen_mf_dirs.add(m_dir)
            if m_rec["is_library"]:
                continue
            if m_rec["in_libs_subdir"] and not m_dir:
                continue
            owned_luas = [
                rp for rp, _ in lua_texts_for_dyn_g
                if _resolve_owning_addon_name(rp, {"manifest_dirs": manifest_dirs}, fallback_stem=primary_mf_stem) == m_rec["stem"]
                and not (
                    any(p in ("lib", "libs", "libraries") for p in rp.replace("\\", "/").lower().split("/"))
                    and not _has_owning_manifest_dir(rp, {"manifest_dirs": manifest_dirs})
                )
            ]
            if not owned_luas:
                continue
            if any(ol in reg_files_with_loaded for ol in owned_luas):
                continue
            primary_lua = ""
            stem_lua_name = f"{m_rec['stem'].lower()}.lua"
            for ol in owned_luas:
                if os.path.basename(ol).lower() == stem_lua_name:
                    primary_lua = ol
                    break
            if not primary_lua and m_rec["listed_luas"]:
                first_listed = m_rec["listed_luas"].__getitem__(0)
                cand_rel = f"{m_dir}/{first_listed}".strip("/") if m_dir else first_listed
                for ol in owned_luas:
                    if ol.lower() == cand_rel.lower() or ol.lower().endswith("/" + first_listed.lower()):
                        primary_lua = ol
                        break
            if not primary_lua:
                primary_lua = sorted(owned_luas, key=lambda x: x.lower()).__getitem__(0)
            if primary_lua and primary_lua not in missing_addon_loaded_files:
                missing_addon_loaded_files.append(primary_lua)

    return {
        "string_symbols": addon_string_symbols,
        "world_aware_symbols": addon_world_aware_symbols,
        "has_bindings_xml": has_bindings_xml,
        "is_library": is_library,
        "has_public_api_functions": has_public_api_functions,
        "lua_file_count": lua_file_total if extract_dir and os.path.exists(extract_dir) else 0,
        "own_lua_file_count": own_lua_file_total if extract_dir and os.path.exists(extract_dir) else 0,
        "xml_content": "\n".join(xml_combined_parts),
        "all_global_tables": all_global_tables,
        "dynamic_globals": dynamic_globals,
        "dynamic_global_prefixes": dynamic_global_prefixes,
        "saved_variables": saved_variables,
        "root_addon_manifests": root_addon_manifests,
        "root_txt_manifests": root_txt_manifests,
        "manifest_titles": manifest_titles,
        "bundled_sub_addons": bundled_sub_addons,
        "manifest_dirs": manifest_dirs,
        "saved_variables_by_dir": {k: set(v) for k, v in saved_variables_by_dir.items()},
        "global_tables_by_file": dict(global_tables_by_file),
        "addon_loaded_state": addon_loaded_state,
        "unreached_event_callbacks": unreached_ev_cb,
        "missing_addon_loaded_files": missing_addon_loaded_files,
    }


def _extract_multiline_local_decls(code_only):
    """Extracts (end_line_idx, var_names_list) for single-line, semicolon-chained, and multi-line local declarations."""
    lines = code_only.splitlines()
    results = list()
    idx = 0
    total = len(lines)
    start_rx = re.compile(r'\blocal\s+(?!function\b)')
    while idx < total:
        line_str = lines.__getitem__(idx)
        matches = list(start_rx.finditer(line_str))
        if not matches:
            idx += 1
            continue
        max_cur_idx = idx
        for m in matches:
            collected_parts = list()
            cur_idx = idx
            first_rhs = line_str[m.end():]
            while cur_idx < total:
                seg = first_rhs if cur_idx == idx else lines.__getitem__(cur_idx)
                stmt_seg = next(iter(seg.split(";", 1)))
                m_assign = re.search(r'(?<![=!<>~])=(?!=)', stmt_seg)
                if m_assign:
                    lhs_part = stmt_seg[:m_assign.start()]
                    collected_parts.append(lhs_part)
                    break
                collected_parts.append(stmt_seg)
                if ";" in seg or not stmt_seg.rstrip().endswith(","):
                    break
                cur_idx += 1
            if cur_idx > max_cur_idx:
                max_cur_idx = cur_idx
            joined_lhs = " ".join(collected_parts)
            var_names = [
                tok.strip()
                for tok in joined_lhs.split(",")
                if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', tok.strip()) and tok.strip() != "function"
            ]
            if var_names:
                results.append((cur_idx, var_names))
        idx = max_cur_idx + 1
    return results

def _collect_lua_local_identifiers(code_only):
    """Collects local variables, function parameters, and loop variables in a Lua file."""
    file_locals = set(re.findall(r'\blocal\s+function\s+([A-Za-z_][A-Za-z0-9_]*)', code_only))
    for _, var_names in _extract_multiline_local_decls(code_only):
        file_locals.update(var_names)
    for param_list in re.findall(r'\bfunction(?:\s+[A-Za-z_][A-Za-z0-9_.:]*)?\s*\(([^)]*)\)', code_only):
        for param in param_list.split(","):
            clean_p = param.strip()
            if clean_p and clean_p != "...":
                file_locals.add(clean_p)
    for loop_vars in re.findall(r'\bfor\s+([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)\s+(?:in|=)', code_only):
        for lv in loop_vars.split(","):
            clean_lv = lv.strip()
            if clean_lv:
                file_locals.add(clean_lv)
    return file_locals
def find_repeated_globals_in_lua(content, raw_lines, all_addon_globals, ram_dict, undoc_set, std_libs):
    """Detects globals referenced >= 2 times in a file without a local alias."""
    code_only = strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False)
    lines = code_only.splitlines()
    file_locals = _collect_lua_local_identifiers(code_only)
    file_hits = defaultdict(list)
    ident_pat = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*)\b')

    for idx, line in enumerate(lines, 1):
        stripped_line = line.strip()
        if not stripped_line or re.match(r'^local\s+[A-Za-z_][A-Za-z0-9_]*\s*=\s*[A-Za-z_][A-Za-z0-9_]*\s*$', stripped_line):
            continue
        for match in ident_pat.finditer(line):
            word = match.group(1)
            if len(word) < 3 or word in LUA_KEYWORDS or word in file_locals:
                continue
            start_pos, end_pos = match.span()
            prefix = line[:start_pos].rstrip()
            suffix = line[end_pos:].lstrip()
            if prefix.endswith((".", ":")) or (suffix.startswith("=") and not suffix.startswith("==")):
                continue
            if not (word in all_addon_globals or word in ram_dict or word in undoc_set or word in std_libs):
                continue
            orig_line = raw_lines[idx - 1].strip() if (idx - 1) < len(raw_lines) else ""
            file_hits[word].append((idx, orig_line))

    primary_findings = []
    minor_stdlib_findings = []
    for var_name in sorted(file_hits.keys()):
        hits = file_hits[var_name]
        if len(hits) >= 2:
            unique_lines = []
            seen_ln = set()
            for ln, txt in hits:
                if ln not in seen_ln:
                    seen_ln.add(ln)
                    unique_lines.append((ln, txt))
            formatted_hits = [f"    {var_name}:{ln} --{txt}" for ln, txt in unique_lines]
            if var_name in std_libs:
                minor_stdlib_findings.append(
                    f"[Minor] Lua Standard Global '{var_name}' is accessed {len(hits)} times without a local reference:\n"
                    + "\n".join(formatted_hits)
                )
            else:
                primary_findings.append(
                    f"Best Practice Violation: Global '{var_name}' is used {len(hits)} times in this file without a local reference:\n"
                    + "\n".join(formatted_hits)
                )
    return primary_findings, minor_stdlib_findings


def _split_top_level_lua_args(arg_str):
    """Splits a Lua argument list on top-level commas, respecting (), {}, [], and quotes."""
    args = []
    depth_p = depth_b = depth_s = 0
    in_quote = None
    esc = False
    curr = []
    for ch in arg_str:
        if in_quote:
            curr.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            curr.append(ch)
        elif ch == "(":
            depth_p += 1
            curr.append(ch)
        elif ch == ")":
            depth_p = max(0, depth_p - 1)
            curr.append(ch)
        elif ch == "{":
            depth_b += 1
            curr.append(ch)
        elif ch == "}":
            depth_b = max(0, depth_b - 1)
            curr.append(ch)
        elif ch == "[":
            depth_s += 1
            curr.append(ch)
        elif ch == "]":
            depth_s = max(0, depth_s - 1)
            curr.append(ch)
        elif ch == "," and depth_p == 0 and depth_b == 0 and depth_s == 0:
            args.append("".join(curr).strip())
            curr = []
        else:
            curr.append(ch)
    if curr:
        args.append("".join(curr).strip())
    return args
def _extract_balanced_call_args(text, open_paren_pos):
    """Returns (args_substring, close_paren_pos) starting at '(' or (None, -1)."""
    n = len(text)
    if open_paren_pos >= n or text[open_paren_pos] != "(":
        return None, -1
    depth = 0
    in_quote = None
    esc = False
    for idx in range(open_paren_pos, n):
        ch = text[idx]
        if in_quote:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren_pos + 1:idx], idx
    return None, -1


def _extract_lua_function_body_from_offset(text, func_start_pos):
    """Extracts (params_list, body_text) for a Lua function starting at 'function'."""
    paren_pos = text.find("(", func_start_pos)
    if paren_pos == -1:
        return [], ""
    params_raw, close_paren = _extract_balanced_call_args(text, paren_pos)
    if params_raw is None:
        return [], ""
    params = [p.strip() for p in params_raw.split(",") if p.strip()]
    token_rx = re.compile(r"\b(function|if|for|while|repeat|do|end|until)\b")
    depth = 1
    in_loop_hdr = False
    body_start = close_paren + 1
    for tm in token_rx.finditer(text, body_start):
        tok = tm.group(1)
        if tok in ("for", "while"):
            depth += 1
            in_loop_hdr = True
        elif tok == "do":
            if in_loop_hdr:
                in_loop_hdr = False
            else:
                depth += 1
        elif tok in ("function", "if", "repeat"):
            depth += 1
        elif tok in ("end", "until"):
            if tok == "end":
                in_loop_hdr = False
            depth -= 1
            if depth == 0:
                return params, text[body_start:tm.start()]
    return params, text[body_start:]


def _extract_all_lua_function_defs(clean_lua, owner_tables=None):
    """
    Extracts all Lua function definitions across:
      1) 'function Name(...)' / 'local function Name(...)' / 'function Obj.Name(...)' / 'function Obj:Name(...)'
      2) 'Obj.Name = function(...)'
      3) Table-literal fields 'Name = function(...)' and '["Name"] = function(...)' (resolving enclosing table names)
    Returns dict mapping full_name & short_name -> (params_list, body_text, start_line_no, end_line_no).
    """
    defs = {}
    if not clean_lua:
        return defs

    code_no_str = strip_lua_strings_preserve_lines(clean_lua)
    table_ranges = []
    tbl_rx = re.compile(r'\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*\{')
    for tm in tbl_rx.finditer(code_no_str):
        tbl_name = tm.group(1)
        brace_pos = tm.end() - 1
        depth = 0
        end_brace = -1
        max_tbl_end = min(len(code_no_str), brace_pos + 32768)
        for idx in range(brace_pos, max_tbl_end):
            ch = code_no_str.__getitem__(idx)
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_brace = idx
                    break
        if end_brace > brace_pos:
            table_ranges.append((brace_pos, end_brace, tbl_name))

    def _find_enclosing_tables(pos):
        owners = []
        for s_pos, e_pos, t_name in table_ranges:
            if s_pos < pos < e_pos:
                owners.append(t_name)
        for gt in (owner_tables or ()):
            if gt and gt not in owners:
                owners.append(gt)
        return owners

    def _store_def(full_name, params, body, start_ln, end_ln):
        defs[full_name] = (params, body, start_ln, end_ln)
        short_fn = full_name.rsplit(".", 1).__getitem__(-1).rsplit(":", 1).__getitem__(-1)
        defs.setdefault(short_fn, (params, body, start_ln, end_ln))

    for fm in re.finditer(r'\b(?:local\s+)?function\s+([A-Za-z_][A-Za-z0-9_.:]*)\s*\(', code_no_str):
        full_fn = fm.group(1)
        params, body = _extract_lua_function_body_from_offset(code_no_str, fm.start())
        if ":" in full_fn and "self" not in params:
            params = ["self"] + list(params)
        start_ln = code_no_str.count("\n", 0, fm.start()) + 1
        end_ln = start_ln + body.count("\n")
        _store_def(full_fn, params, body, start_ln, end_ln)

    for fm2 in re.finditer(r'\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*function\s*\(', code_no_str):
        lhs_name = fm2.group(1)
        fn_kw_pos = code_no_str.find("function", fm2.start())
        if fn_kw_pos == -1:
            continue
        params, body = _extract_lua_function_body_from_offset(code_no_str, fn_kw_pos)
        start_ln = code_no_str.count("\n", 0, fm2.start()) + 1
        end_ln = start_ln + body.count("\n")
        if "." in lhs_name:
            _store_def(lhs_name, params, body, start_ln, end_ln)
        else:
            defs.setdefault(lhs_name, (params, body, start_ln, end_ln))
            for owner in _find_enclosing_tables(fm2.start()):
                defs[f"{owner}.{lhs_name}"] = (params, body, start_ln, end_ln)

    for fm3 in re.finditer(r'\[\s*""\s*\]\s*=\s*function\s*\(', code_no_str):
        orig_seg = clean_lua[fm3.start():fm3.start() + 80]
        km3 = re.match(r'\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']\s*\]', orig_seg)
        if not km3:
            continue
        key_name = km3.group(1)
        fn_kw_pos = code_no_str.find("function", fm3.start())
        if fn_kw_pos == -1:
            continue
        params, body = _extract_lua_function_body_from_offset(code_no_str, fn_kw_pos)
        start_ln = code_no_str.count("\n", 0, fm3.start()) + 1
        end_ln = start_ln + body.count("\n")
        defs.setdefault(key_name, (params, body, start_ln, end_ln))
        for owner in _find_enclosing_tables(fm3.start()):
            defs[f"{owner}.{key_name}"] = (params, body, start_ln, end_ln)

    return defs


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
def _check_lua_event_filters(content, raw_lines, lua_suggestions, addon_ctx=None):
    """
    Prüft RegisterForEvent-Aufrufe für filterbare ESO-Events (Best Practice):
      1) Wurde kein passendes AddFilterForEvent für das Event genutzt -> Best Practice.
      2) Wurde AddFilterForEvent genutzt, prüft aber der Callback denselben Parameter erneut im Lua-Code -> Best Practice.
    """
    if not is_index_built():
        build_esoui_index_once()

    clean_code = strip_lua_comments_preserve_lines(content)
    str_consts = dict((addon_ctx or {}).get("string_symbols") or {})
    str_consts.update(
        _collect_addon_string_symbols([("", clean_code)], all_global_tables=(addon_ctx or {}).get("all_global_tables"))
    )
    reg_rx = re.compile(r'(?:[A-Za-z_][A-Za-z0-9_.:]*\s*:\s*)?RegisterForEvent\s*\(')
    flt_rx = re.compile(r'(?:[A-Za-z_][A-Za-z0-9_.:]*\s*:\s*)?AddFilterForEvent\s*\(')

    all_func_defs = _extract_all_lua_function_defs(clean_code)
    func_bodies = {
        k: (v.__getitem__(0), v.__getitem__(1))
        for k, v in all_func_defs.items()
    }
    vararg_wrapper_defs = {}
    clean_lines_for_offset = clean_code.splitlines()
    for fn_k, (f_params, _f_body, s_ln, e_ln) in all_func_defs.items():
        if f_params and f_params.__getitem__(-1) == "...":
            s_char = sum(len(l) + 1 for l in clean_lines_for_offset[:max(0, s_ln - 1)])
            e_char = sum(len(l) + 1 for l in clean_lines_for_offset[:min(len(clean_lines_for_offset), e_ln)])
            short_fn = fn_k.rsplit(".", 1).__getitem__(-1).rsplit(":", 1).__getitem__(-1)
            vararg_wrapper_defs[short_fn] = (s_char, e_char, len(f_params) - 1)

    def _resolve_callback_target(raw_cb_expr, search_from_pos):
        c_expr = (raw_cb_expr or "").strip()
        if c_expr.startswith("function"):
            fn_off = clean_code.find("function", search_from_pos)
            if fn_off != -1:
                c_params, c_body = _extract_lua_function_body_from_offset(clean_code, fn_off)
            else:
                c_params, c_body = [], ""
        else:
            c_params, c_body = func_bodies.get(c_expr) or func_bodies.get(c_expr.rsplit(".", 1).__getitem__(-1).rsplit(":", 1).__getitem__(-1)) or ([], "")
        if c_params and c_params.__getitem__(-1) == "..." and c_body:
            del_m = re.search(r"\b([A-Za-z_][A-Za-z0-9_.]*)\s*([.:])\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\.\.\.\s*\)", c_body)
            if del_m:
                t_full = f"{del_m.group(1)}.{del_m.group(3)}"
                t_short = del_m.group(3)
                t_pair = func_bodies.get(t_full) or func_bodies.get(t_short)
                if t_pair:
                    tp, tb = t_pair
                    if del_m.group(2) == ":" and (not tp or tp.__getitem__(0) != "self"):
                        tp = ["self"] + list(tp)
                    return tp, tb
        return c_params, c_body

    vararg_filters_by_event = defaultdict(list)

    filters_by_event = defaultdict(list)
    for m in flt_rx.finditer(clean_code):
        args_raw, _ = _extract_balanced_call_args(clean_code, m.end() - 1)
        if not args_raw:
            continue
        args = _split_top_level_lua_args(args_raw)
        if len(args) < 3:
            continue
        handle_expr, ev_name = args.__getitem__(0).strip(), args.__getitem__(1).strip()
        if not ev_name.startswith("EVENT_"):
            continue
        if len(args) == 3 and args.__getitem__(2).strip() == "...":
            for w_name, (ws_char, we_char, fixed_cnt) in vararg_wrapper_defs.items():
                if ws_char <= m.start() <= we_char and fixed_cnt >= 2:
                    for cm in re.finditer(r"\b" + re.escape(w_name) + r"\s*\(", clean_code):
                        c_raw, _ = _extract_balanced_call_args(clean_code, cm.end() - 1)
                        if not c_raw:
                            continue
                        c_args = _split_top_level_lua_args(c_raw)
                        if len(c_args) < fixed_cnt + 2:
                            continue
                        c_pairs = []
                        for idx_p in range(fixed_cnt, len(c_args) - 1, 2):
                            ft = c_args.__getitem__(idx_p).strip()
                            fv = c_args.__getitem__(idx_p + 1).strip()
                            if ft.startswith("REGISTER_FILTER_"):
                                c_pairs.append((ft, fv))
                        if c_pairs:
                            c_ln = clean_code.count("\n", 0, cm.start()) + 1
                            vararg_filters_by_event[ev_name].append((c_ln, c_args.__getitem__(1).strip(), c_pairs))
            continue
        if len(args) < 4:
            continue
        pairs = []
        for idx_p in range(2, len(args) - 1, 2):
            f_type = args[idx_p].strip()
            f_val = args[idx_p + 1].strip()
            if f_type.startswith("REGISTER_FILTER_"):
                pairs.append((f_type, f_val))
        if pairs:
            resolved_flt_ns = _resolve_string_expr_at_pos(handle_expr, m.start(), clean_code, str_consts)
            filters_by_event[ev_name].append((handle_expr, resolved_flt_ns, m.start(), pairs))

    for m in reg_rx.finditer(clean_code):
        args_raw, _ = _extract_balanced_call_args(clean_code, m.end() - 1)
        if not args_raw:
            continue
        args = _split_top_level_lua_args(args_raw)
        if len(args) < 3:
            continue
        handle_expr, ev_name, cb_expr = args.__getitem__(0).strip(), args.__getitem__(1).strip(), args.__getitem__(2).strip()
        allowed_filters, rule_title = _get_event_filter_spec(ev_name)
        if not allowed_filters:
            continue

        line_no = clean_code.count("\n", 0, m.start()) + 1
        orig_line = raw_lines[line_no - 1].strip() if (line_no - 1) < len(raw_lines) else ""
        ev_filters = filters_by_event.get(ev_name, [])
        resolved_reg_ns = _resolve_string_expr_at_pos(handle_expr, m.start(), clean_code, str_consts)

        matching_handles = []
        for h_expr, resolved_flt_ns, flt_pos, pairs in ev_filters:
            if resolved_reg_ns is not None and resolved_flt_ns is not None:
                if resolved_reg_ns == resolved_flt_ns:
                    matching_handles.append(pairs)
            elif h_expr == handle_expr:
                lo, hi = min(m.start(), flt_pos), max(m.start(), flt_pos)
                reassigned_between = bool(
                    re.search(r"(?:^|[;\n])\s*(?:local\s+)?" + re.escape(handle_expr) + r"\s*=(?!=)", clean_code[lo:hi])
                )
                if not reassigned_between:
                    matching_handles.append(pairs)

        cb_params, cb_body = [], ""
        if cb_expr.startswith("function"):
            fn_offset = clean_code.find("function", m.end())
            if fn_offset != -1:
                cb_params, cb_body = _extract_lua_function_body_from_offset(clean_code, fn_offset)
        else:
            cb_key = cb_expr.strip()
            if cb_key in func_bodies:
                cb_params, cb_body = func_bodies[cb_key]
            elif cb_key.split(".")[-1].split(":")[-1] in func_bodies:
                cb_params, cb_body = func_bodies[cb_key.split(".")[-1].split(":")[-1]]

        if not matching_handles and vararg_filters_by_event.get(ev_name):
            for call_ln, call_cb_expr, call_pairs in vararg_filters_by_event[ev_name]:
                call_orig = raw_lines.__getitem__(call_ln - 1).strip() if (call_ln - 1) < len(raw_lines) else orig_line
                c_params, c_body = _resolve_callback_target(call_cb_expr, m.end())
                if not c_params or not c_body:
                    continue
                c_shift = 1 if c_params.__getitem__(0) == "self" else 0
                active_ft = {ft for ft, _ in call_pairs}
                for ft, fv in call_pairs:
                    p_idx = FILTER_TYPE_PARAM_INDEX.get((ev_name, ft))
                    eff_idx = (p_idx + c_shift) if p_idx is not None else None
                    if eff_idx is not None and eff_idx < len(c_params):
                        p_var = c_params.__getitem__(eff_idx)
                        if p_var and p_var != "_" and re.search(r"\bif\b[^;\n]*\b" + re.escape(p_var) + r"\b\s*(?:==|~=)", c_body):
                            lua_suggestions.append(
                                f"{rule_title}: {ev_name} (line {call_ln}) "
                                f"({call_orig} -- redundant '{p_var}' check in callback despite {ft}={fv})"
                            )
                for cand_ft in sorted(allowed_filters - active_ft):
                    p_idx = FILTER_TYPE_PARAM_INDEX.get((ev_name, cand_ft))
                    eff_idx = (p_idx + c_shift) if p_idx is not None else None
                    if eff_idx is not None and eff_idx < len(c_params):
                        p_var = c_params.__getitem__(eff_idx)
                        if p_var and p_var != "_" and re.search(r"\bif\b[^;\n]*\b" + re.escape(p_var) + r"\b\s*(?:==|~=)", c_body):
                            lua_suggestions.append(
                                f"{rule_title}: {ev_name} (line {call_ln}) "
                                f"({call_orig} -- AddFilterForEvent is used, but '{p_var}' is still checked in Lua callback (consider {cand_ft}))"
                            )
            continue
        if not matching_handles:
            if allowed_filters and allowed_filters <= {"REGISTER_FILTER_UNIT_TAG", "REGISTER_FILTER_UNIT_TAG_PREFIX"}:
                sig = ESOUI_EVENT_PARAM_TYPES.get(ev_name, [])
                unit_param_indices = [
                    s_idx for s_idx, (s_type, s_name) in enumerate(sig, 1)
                    if "unittag" in s_name.lower() or "unittag" in s_type.lower()
                ]
                if unit_param_indices:
                    uses_unit_tag_arg = any(
                        p_idx < len(cb_params) and cb_params[p_idx] and cb_params[p_idx] != "_"
                        for p_idx in unit_param_indices
                    )
                    if not uses_unit_tag_arg:
                        continue
            lua_suggestions.append(f"{rule_title}: {ev_name} (line {line_no}) ({orig_line})")
            continue
        if not cb_params or not cb_body:
            continue
        self_shift = 1 if cb_params.__getitem__(0) == "self" else 0
        applied_filter_types = {ft for pairs in matching_handles for ft, _ in pairs}

        for pairs in matching_handles:
            for f_type, f_val in pairs:
                p_idx = FILTER_TYPE_PARAM_INDEX.get((ev_name, f_type))
                if p_idx is None:
                    sig = ESOUI_EVENT_PARAM_TYPES.get(ev_name, [])
                    for s_idx, (s_type, s_name) in enumerate(sig, 1):
                        if f_type in ("REGISTER_FILTER_UNIT_TAG", "REGISTER_FILTER_UNIT_TAG_PREFIX") and (
                            "unittag" in s_name.lower() or "unittag" in s_type.lower()
                        ):
                            p_idx = s_idx
                            break
                eff_idx = (p_idx + self_shift) if p_idx is not None else None
                if eff_idx is not None and eff_idx < len(cb_params):
                    param_var = cb_params.__getitem__(eff_idx)
                    if param_var and param_var != "_" and re.search(
                        r'\bif\b[^;\n]*\b' + re.escape(param_var) + r'\b\s*(?:==|~=)', cb_body
                    ):
                        lua_suggestions.append(
                            f"{rule_title}: {ev_name} (line {line_no}) "
                            f"({orig_line} -- redundant '{param_var}' check in callback despite {f_type}={f_val})"
                        )

        for cand_ft in sorted(allowed_filters - applied_filter_types):
            p_idx = FILTER_TYPE_PARAM_INDEX.get((ev_name, cand_ft))
            eff_idx = (p_idx + self_shift) if p_idx is not None else None
            if eff_idx is not None and eff_idx < len(cb_params):
                p_var = cb_params.__getitem__(eff_idx)
                if p_var and p_var != "_" and re.search(r"\bif\b[^;\n]*\b" + re.escape(p_var) + r"\b\s*(?:==|~=)", cb_body):
                    lua_suggestions.append(
                        f"{rule_title}: {ev_name} (line {line_no}) "
                        f"({orig_line} -- AddFilterForEvent is used, but '{p_var}' is still checked in Lua callback (consider {cand_ft}))"
                    )
        if (
            {"REGISTER_FILTER_UNIT_TAG", "REGISTER_FILTER_UNIT_TAG_PREFIX"} & allowed_filters
            and not ({"REGISTER_FILTER_UNIT_TAG", "REGISTER_FILTER_UNIT_TAG_PREFIX"} & applied_filter_types)
        ):
            sig = ESOUI_EVENT_PARAM_TYPES.get(ev_name, [])
            unit_p_idx = None
            for s_idx, (s_type, s_name) in enumerate(sig, 1):
                if "unittag" in s_name.lower() or "unittag" in s_type.lower():
                    unit_p_idx = s_idx
                    break
            if unit_p_idx is not None and unit_p_idx < len(cb_params):
                u_var = cb_params[unit_p_idx]
                if u_var and u_var != "_":
                    esc_u = re.escape(u_var)
                    has_prefix_match = bool(
                        re.search(
                            rf'\b(?:{esc_u}\s*:\s*(?:match|find)|(?:string\.(?:match|find)|zo_strfind)\s*\(\s*{esc_u}\b)',
                            cb_body,
                        )
                    )
                    has_exact_eq = bool(
                        re.search(
                            rf'(?:\b{esc_u}\s*(?:==|~=)\s*["\'][^"\']+["\']|["\'][^"\']+["\']\s*(?:==|~=)\s*\b{esc_u}\b)',
                            cb_body,
                        )
                    )
                    if has_prefix_match:
                        lua_suggestions.append(
                            f"{rule_title}: {ev_name} (line {line_no}) "
                            f"({orig_line} -- Use REGISTER_FILTER_UNIT_TAG_PREFIX instead of filtering '{u_var}' in Lua)"
                        )
                    elif has_exact_eq:
                        lua_suggestions.append(
                            f"{rule_title}: {ev_name} (line {line_no}) "
                            f"({orig_line} -- Use REGISTER_FILTER_UNIT_TAG instead of checking '{u_var}' in Lua)"
                        )


def _check_lua_ai_slop_patterns(content, raw_lines):
    """Detects defensive pcall() and unnecessary 'if ESO_GLOBAL then' existence checks."""
    if not is_index_built():
        build_esoui_index_once()

    code_only = strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False)
    lines = code_only.splitlines()
    file_locals = _collect_lua_local_identifiers(code_only)

    pcall_hits = []
    exists_hits = []
    pcall_pat = re.compile(r'(?<![A-Za-z0-9_.:])\bpcall\s*\(')
    if_cond_pat = re.compile(r'\b(?:if|elseif)\b(.*?)\bthen\b')
    atom_pat = re.compile(
        r'^(?:type\s*\(\s*([A-Za-z_][A-Za-z0-9_.:]*)\s*\)\s*(?:==|~=)\s*["\'](?:nil|function|table)["\']|([A-Za-z_][A-Za-z0-9_.:]*)(?:\s*~= nil)?)$'
    )

    def _is_documented_eso_global(root_sym):
        if not root_sym or len(root_sym) < 3 or root_sym in file_locals or root_sym in LUA_KEYWORDS:
            return False
        if not (root_sym.isupper() or root_sym.startswith("ZO_")):
            return False
        return root_sym in ESOUI_RAM_DICTIONARY or root_sym in ESOUI_UNDOCUMENTED_SET

    for idx, line in enumerate(lines, 1):
        orig = raw_lines[idx - 1].strip() if (idx - 1) < len(raw_lines) else ""
        for _ in pcall_pat.finditer(line):
            pcall_hits.append((idx, orig))
        for cm in if_cond_pat.finditer(line):
            cond_txt = cm.group(1).strip()
            if not cond_txt:
                continue
            parts = [p.strip() for p in re.split(r'\band\b', cond_txt) if p.strip()]
            matched_exprs = []
            all_parts_valid = True
            for part in parts:
                am = atom_pat.match(part)
                if not am:
                    all_parts_valid = False
                    break
                expr = (am.group(1) or am.group(2) or "").strip()
                root_ident = expr.split(".").__getitem__(0).split(":").__getitem__(0)
                if not _is_documented_eso_global(root_ident):
                    all_parts_valid = False
                    break
                matched_exprs.append(expr)
            if all_parts_valid and matched_exprs:
                display_ident = matched_exprs[-1]
                exists_hits.append((idx, display_ident, orig))

    if not pcall_hits and not exists_hits:
        return ""

    report_lines = ["\n[REVIEW POTENTIAL AI CODE]"]
    if pcall_hits:
        report_lines.append(f"pcall usage: {len(pcall_hits)} times. Please review if pcall is really needed, else remove and directly call code")
        for ln, orig in pcall_hits:
            report_lines.append(f"  - {ln}: --{orig}")
    if exists_hits:
        report_lines.append(f"Unnecessary 'exists' checks: {len(exists_hits)} times")
        for ln, ident, orig in exists_hits:
            report_lines.append(f"  - {ln} ({ident}): --{orig}")
    return "\n".join(report_lines)
def _collect_addon_string_symbols(lua_texts_by_rel_path, all_global_tables=None, manifest_stem=""):
    """Collects top-level & intermediate table string fields, global exports, and file-wide local aliases."""
    str_consts = {}
    if manifest_stem:
        str_consts["__MANIFEST_STEM__"] = manifest_stem
    gt_set = set(all_global_tables or ())
    if manifest_stem and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", manifest_stem):
        gt_set.add(manifest_stem)

    rx_top_assign = re.compile(
        r"""^\s*(local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*["']([^"'\r\n]+)["']"""
    )
    rx_tbl_field = re.compile(
        r"""(?:^|[,;])\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["']([^"'\r\n]+)["']""",
        flags=re.MULTILINE,
    )
    rx_alias = re.compile(
        r"""\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)(?!\s*[.:\[(])\b"""
    )
    rx_global_export = re.compile(
        r"""^\s*(?!local\s)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\s*$""",
        flags=re.MULTILINE,
    )
    rx_g_bracket_export = re.compile(
        r"""_G\[\s*(?:["']([A-Za-z_][A-Za-z0-9_]*)["']|([A-Za-z_][A-Za-z0-9_]*))\s*\]\s*=\s*([A-Za-z_][A-Za-z0-9_]*)"""
    )
    block_tok_rx = re.compile(r"\b(function|if|for|while|repeat|do|end|until)\b")

    table_fields_by_owner = {}
    exported_table_links = []

    for _, clean_lua in lua_texts_by_rel_path:
        brace_depth = 0
        block_depth = 0
        in_loop_hdr = False
        for raw_ln in clean_lua.splitlines():
            if brace_depth == 0:
                m = rx_top_assign.match(raw_ln)
                if m:
                    is_local_kw, lhs, val = bool(m.group(1)), m.group(2), m.group(3)
                    if "." in lhs:
                        owner, member = lhs.split(".", 1)
                        table_fields_by_owner.setdefault(owner, {})[member] = val
                        if owner in gt_set:
                            str_consts[lhs] = val
                            if member.lower() == "name" and val == manifest_stem:
                                str_consts[member] = val
                            elif member.lower() in ("addonname", "addon_name", "id"):
                                str_consts.setdefault(member, val)
                    elif block_depth == 0 and (is_local_kw or lhs in gt_set):
                        str_consts[lhs] = val
            brace_depth = max(0, brace_depth + raw_ln.count("{") - raw_ln.count("}"))
            for bm in block_tok_rx.finditer(raw_ln):
                kw = bm.group(1)
                if kw in ("for", "while"):
                    block_depth += 1
                    in_loop_hdr = True
                elif kw == "do":
                    if in_loop_hdr:
                        in_loop_hdr = False
                    else:
                        block_depth += 1
                elif kw in ("function", "if", "repeat"):
                    block_depth += 1
                elif kw in ("end", "until") and block_depth > 0:
                    block_depth -= 1
                    in_loop_hdr = False

        for tm in re.finditer(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*\{", clean_lua):
            tbl_owner = tm.group(1)
            brace_start = tm.end() - 1
            depth = 0
            end_b = -1
            max_scan_end = min(len(clean_lua), brace_start + 32768)
            for idx in range(brace_start, max_scan_end):
                ch = clean_lua.__getitem__(idx)
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_b = idx
                        break
            if end_b > brace_start and (end_b - brace_start) <= 32768:
                body = clean_lua[brace_start + 1:end_b]
                for fm in rx_tbl_field.finditer(body):
                    k_name, v_str = fm.group(1), fm.group(2)
                    table_fields_by_owner.setdefault(tbl_owner, {})[k_name] = v_str
                    if tbl_owner in gt_set:
                        str_consts[f"{tbl_owner}.{k_name}"] = v_str
                        if k_name.lower() == "name" and v_str == manifest_stem:
                            str_consts[k_name] = v_str
                        elif k_name.lower() in ("addonname", "addon_name", "id"):
                            str_consts.setdefault(k_name, v_str)

        for em in rx_global_export.finditer(clean_lua):
            dst_tbl, src_tbl = em.group(1), em.group(2)
            if dst_tbl != src_tbl:
                exported_table_links.append((dst_tbl, src_tbl))

        for gm in rx_g_bracket_export.finditer(clean_lua):
            lit_g, var_g, src_tbl = gm.group(1), gm.group(2), gm.group(3)
            dst_tbl = lit_g or str_consts.get(var_g or "", "")
            if dst_tbl and dst_tbl != src_tbl:
                exported_table_links.append((dst_tbl, src_tbl))

    for dst_tbl, src_tbl in exported_table_links:
        if src_tbl in table_fields_by_owner:
            dst_bucket = table_fields_by_owner.setdefault(dst_tbl, {})
            for k_name, v_str in table_fields_by_owner[src_tbl].items():
                dst_bucket.setdefault(k_name, v_str)
                str_consts.setdefault(f"{dst_tbl}.{k_name}", v_str)
                if k_name.lower() == "name" and v_str == manifest_stem:
                    str_consts[k_name] = v_str

    if manifest_stem:
        for gt in gt_set:
            if gt == manifest_stem:
                str_consts.setdefault(f"{gt}.Name", manifest_stem)
                str_consts.setdefault(f"{gt}.name", manifest_stem)

    for _ in range(4):
        changed = False
        for _, clean_lua in lua_texts_by_rel_path:
            for am in rx_alias.finditer(clean_lua):
                alias_name, target_name = am.group(1), am.group(2)
                if target_name in str_consts and alias_name not in str_consts:
                    str_consts[alias_name] = str_consts[target_name]
                    changed = True
                prefix = f"{target_name}."
                for k_existing, v_existing in list(str_consts.items()):
                    if k_existing.startswith(prefix):
                        member = k_existing[len(prefix):]
                        aliased_key = f"{alias_name}.{member}"
                        if aliased_key not in str_consts:
                            str_consts[aliased_key] = v_existing
                            changed = True
        if not changed:
            break

    return str_consts


def _resolve_lua_string_expr(expr, str_consts):
    """Resolves a string literal or known constant/table field expression to its string value."""
    s = (expr or "").strip()
    if not s:
        return None
    m_q = re.match(r"""^["']([^"']+)["']$""", s)
    if m_q:
        return m_q.group(1)
    if s in str_consts:
        return str_consts[s]
    if "." in s:
        owner_part, member = s.rsplit(".", 1)
        if member.lower() == "name" and str_consts.get("__MANIFEST_STEM__"):
            m_stem = str_consts.get("__MANIFEST_STEM__")
            if owner_part == m_stem or f"{owner_part}.{member}" in str_consts:
                return str_consts.get(f"{owner_part}.{member}", m_stem)
        if member.lower() != "name" and member in str_consts:
            return str_consts[member]
    return None


def _eval_lua_string_concat_expr(expr, str_consts):
    """Evaluates single string expressions and Lua '..' concatenations (e.g. WPamA.Name .. 'COMP')."""
    s = (expr or "").strip()
    if not s:
        return None
    if ".." not in s:
        return _resolve_lua_string_expr(s, str_consts)
    parts = [p.strip() for p in s.split("..")]
    resolved_parts = []
    for p in parts:
        val = _resolve_lua_string_expr(p, str_consts)
        if val is None:
            return None
        resolved_parts.append(val)
    return "".join(resolved_parts)


def _resolve_string_expr_at_pos(expr, char_pos, clean_lua, str_consts, enclosing_owner_spans=None):
    """Resolves a string expression or reassigned local/variable at its exact character offset."""
    s = (expr or "").strip()
    if not s:
        return None
    if ".." in s:
        parts = [p.strip() for p in s.split("..")]
        out = []
        for p in parts:
            v = _resolve_string_expr_at_pos(p, char_pos, clean_lua, str_consts, enclosing_owner_spans)
            if v is None:
                return None
            out.append(v)
        return "".join(out)
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", s) and clean_lua and char_pos is not None:
        preceding = clean_lua[:char_pos]
        assigns = re.findall(
            r"(?:^|[;\n])\s*(?:local\s+)?" + re.escape(s) + r"\s*=(?!=)\s*([^\r\n;]+)",
            preceding,
        )
        if assigns:
            rhs_expr = assigns.__getitem__(-1).strip()
            if rhs_expr != s:
                res_rhs = _eval_lua_string_concat_expr(rhs_expr, str_consts)
                if res_rhs is not None:
                    return res_rhs
    res = _eval_lua_string_concat_expr(s, str_consts)
    if res is None and s.startswith("self.") and enclosing_owner_spans and char_pos is not None:
        mem_part = s[5:]
        for s_pos, e_pos, owner_tbl in enclosing_owner_spans:
            if s_pos <= char_pos <= e_pos:
                cand = _eval_lua_string_concat_expr(f"{owner_tbl}.{mem_part}", str_consts)
                if cand is not None:
                    return cand
    return res


def _resolve_owning_addon_name(file_name, addon_ctx, fallback_stem=""):
    """Resolves the nearest enclosing valid manifest stem (e.g. embedded sub-addon/library folder) for file_name."""
    norm_fn = (file_name or "").replace("\\", "/").strip("/")
    manifest_dirs = (addon_ctx or {}).get("manifest_dirs") or {}
    if manifest_dirs and norm_fn:
        best_dir = None
        best_stem = ""
        for m_dir, m_stem in manifest_dirs.items():
            clean_dir = (m_dir or "").replace("\\", "/").strip("/")
            if not clean_dir:
                if best_dir is None:
                    best_dir = ""
                    best_stem = m_stem
            elif norm_fn.startswith(clean_dir + "/"):
                if best_dir is None or len(clean_dir) > len(best_dir):
                    best_dir = clean_dir
                    best_stem = m_stem
        if best_stem:
            return best_stem
    if fallback_stem:
        return fallback_stem
    if "/" in norm_fn:
        return next(iter(norm_fn.split("/")))
    return ""


def _has_owning_manifest_dir(file_name, addon_ctx):
    """Returns True if file_name resides inside a folder with its own valid .addon/.txt manifest."""
    norm_fn = (file_name or "").replace("\\", "/").strip("/")
    manifest_dirs = (addon_ctx or {}).get("manifest_dirs") or {}
    for m_dir in manifest_dirs:
        clean_dir = (m_dir or "").replace("\\", "/").strip("/")
        if clean_dir and norm_fn.startswith(clean_dir + "/"):
            return True
    return False


def _collect_addon_loaded_state(lua_texts_by_rel_path, all_global_tables=None, manifest_stem="", addon_ctx=None):
    """Collects all EVENT_ADD_ON_LOADED RegisterForEvent/UnregisterForEvent calls and functions addon-wide."""
    str_consts = _collect_addon_string_symbols(lua_texts_by_rel_path, all_global_tables, manifest_stem)
    reg_rx = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_.:()]*\s*:\s*)?RegisterForEvent\s*\(")
    unreg_rx = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_.:()]*\s*:\s*)?UnregisterForEvent\s*\(")
    registers = []
    unregisters = []
    func_defs = {}

    scoped_symbols_cache = {manifest_stem: str_consts}

    def _get_scoped_symbols(owning_stem):
        key = owning_stem or manifest_stem
        if key not in scoped_symbols_cache:
            scoped_files = [
                (rp, cl) for rp, cl in lua_texts_by_rel_path
                if _resolve_owning_addon_name(rp, addon_ctx, fallback_stem=manifest_stem) == key
            ]
            scoped_symbols_cache[key] = _collect_addon_string_symbols(
                scoped_files or lua_texts_by_rel_path, all_global_tables, key
            )
        return scoped_symbols_cache[key]

    for rel_path, clean_lua in lua_texts_by_rel_path:
        rel_parts = [p.lower() for p in rel_path.replace("\\", "/").split("/")]
        if any(p in ("lib", "libs", "libraries") for p in rel_parts) and not _has_owning_manifest_dir(rel_path, addon_ctx):
            continue
        raw_lines = clean_lua.splitlines()
        owning_stem = _resolve_owning_addon_name(rel_path, addon_ctx, fallback_stem=manifest_stem)
        file_str_consts = _get_scoped_symbols(owning_stem)
        str_consts.update(file_str_consts)

        enclosing_owner_spans = []
        for tm in re.finditer(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*\{", clean_lua):
            owner_tbl = tm.group(1)
            b_start = tm.end() - 1
            depth = 0
            in_q = None
            esc = False
            b_end = -1
            max_c_end = min(len(clean_lua), b_start + 32768)
            for idx_c in range(b_start, max_c_end):
                ch = clean_lua[idx_c]
                if in_q:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == in_q:
                        in_q = None
                    continue
                if ch in ('"', "'"):
                    in_q = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        b_end = idx_c
                        break
            if b_end > b_start and (b_end - b_start) <= 32768:
                enclosing_owner_spans.append((b_start, b_end, owner_tbl))

        for fm_self in re.finditer(r"\bfunction\s+([A-Za-z_][A-Za-z0-9_.]*)\s*:\s*[A-Za-z_][A-Za-z0-9_]*\s*\(", clean_lua):
            _, fn_b = _extract_lua_function_body_from_offset(clean_lua, fm_self.start())
            enclosing_owner_spans.append((fm_self.start(), fm_self.end() + len(fn_b), fm_self.group(1)))

        merged_ns_consts = dict(str_consts)
        merged_ns_consts.update(file_str_consts)

        def _resolve_ns_at_pos(ns_expr, char_pos):
            return _resolve_string_expr_at_pos(ns_expr, char_pos, clean_lua, merged_ns_consts, enclosing_owner_spans)

        for fn_key, (params, body, fn_ln, _) in _extract_all_lua_function_defs(clean_lua, all_global_tables).items():
            if "." in fn_key or ":" in fn_key:
                func_defs[fn_key] = (params, body, rel_path, fn_ln)
            else:
                func_defs.setdefault(fn_key, (params, body, rel_path, fn_ln))

        for m in reg_rx.finditer(clean_lua):
            args_raw, _ = _extract_balanced_call_args(clean_lua, m.end() - 1)
            if not args_raw:
                continue
            args = _split_top_level_lua_args(args_raw)
            if len(args) < 3 or args.__getitem__(1).strip() != "EVENT_ADD_ON_LOADED":
                continue
            ns_expr = args.__getitem__(0).strip()
            cb_expr = args.__getitem__(2).strip()
            ln = clean_lua.count("\n", 0, m.start()) + 1
            orig_ln = raw_lines.__getitem__(ln - 1).strip() if (ln - 1) < len(raw_lines) else ""
            cb_inline = None
            if cb_expr.startswith("function"):
                fn_off = clean_lua.find("function", m.end() - 1)
                if fn_off != -1:
                    cb_inline = _extract_lua_function_body_from_offset(clean_lua, fn_off)
            registers.append({
                "file": rel_path,
                "line": ln,
                "ns_expr": ns_expr,
                "ns_resolved": _resolve_ns_at_pos(ns_expr, m.start()),
                "cb_expr": cb_expr,
                "cb_inline": cb_inline,
                "code": orig_ln,
            })

        loaded_event_param_names = set()
        for reg_item in registers:
            if reg_item.get("file") != rel_path:
                continue
            c_params = []
            if reg_item.get("cb_inline") is not None:
                c_params = next(iter(reg_item["cb_inline"])) or []
            else:
                cb_k = reg_item.get("cb_expr", "")
                t_def = func_defs.get(cb_k) or func_defs.get(cb_k.split(".")[-1].split(":")[-1])
                if t_def:
                    c_params = next(iter(t_def)) or []
            if c_params:
                ev_idx = 1 if c_params.__getitem__(0) == "self" else 0
                if ev_idx < len(c_params):
                    ev_p = c_params.__getitem__(ev_idx)
                    if ev_p and ev_p != "_" and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", ev_p):
                        loaded_event_param_names.add(ev_p)

        for m in unreg_rx.finditer(clean_lua):
            args_raw, _ = _extract_balanced_call_args(clean_lua, m.end() - 1)
            if not args_raw:
                continue
            args = _split_top_level_lua_args(args_raw)
            if len(args) < 2:
                continue
            ev_arg_unreg = args.__getitem__(1).strip()
            if ev_arg_unreg != "EVENT_ADD_ON_LOADED" and ev_arg_unreg not in loaded_event_param_names:
                continue
            ns_expr = args.__getitem__(0).strip()
            ln = clean_lua.count("\n", 0, m.start()) + 1
            orig_ln = raw_lines.__getitem__(ln - 1).strip() if (ln - 1) < len(raw_lines) else ""
            unregisters.append({
                "file": rel_path,
                "line": ln,
                "ns_expr": ns_expr,
                "ns_resolved": _resolve_ns_at_pos(ns_expr, m.start()),
                "code": orig_ln,
            })

    return {
        "registers": registers,
        "unregisters": unregisters,
        "func_defs": func_defs,
        "str_consts": str_consts,
        "manifest_stem": manifest_stem,
    }


def _collect_unreached_event_callback_registrations(lua_texts_by_rel_path, all_global_tables=None, addon_ctx=None):
    """Finds RegisterForEvent/RegisterCallback calls not reachable from EVENT_ADD_ON_LOADED or EVENT_ADDONS_LOADED."""
    reg_ev_rx = re.compile(r"\bRegisterForEvent\s*\(")
    reg_cb_rx = re.compile(r"\bRegisterCallback\s*\(")
    call_rx = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.:]*)\s*\(")
    call_later_rx = re.compile(r"\bzo_callLater\s*\(")
    slash_cmd_rx = re.compile(r"\bSLASH_COMMANDS\s*\[[^\]]+\]\s*=\s*(?:(function)\s*\(|([A-Za-z_][A-Za-z0-9_.:]*))")
    alias_rx = re.compile(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)(?!\s*[.:\[(])\b")

    from collections import deque as _deque

    func_nodes = {}
    node_file_map = {}
    short_to_nodes = defaultdict(set)
    file_aliases = {}
    defs_by_file = {}
    root_func_nodes = set()
    reachable_nodes = set()
    root_inline_bodies = []
    seen_inline_bodies = set()
    all_registrations = []

    def _append_inline_body(r_path, r_owner, r_body, start_ln=0, end_ln=0):
        if not r_body or len(root_inline_bodies) >= 256:
            return
        sig = (r_path, r_owner, start_ln, end_ln, hash(r_body))
        if sig not in seen_inline_bodies:
            seen_inline_bodies.add(sig)
            root_inline_bodies.append((r_path, r_owner, r_body, start_ln, end_ln))

    def _register_node(node_id, body_txt, owner_tbl="", rel_f=""):
        func_nodes[node_id] = (body_txt, owner_tbl)
        if rel_f:
            node_file_map[node_id] = rel_f
        short_n = node_id.rsplit(".", 1).__getitem__(-1).rsplit(":", 1).__getitem__(-1)
        short_to_nodes[short_n].add(node_id)

    def _resolve_callees(expr, rel_path, self_owner=""):
        clean_e = (expr or "").strip()
        if not clean_e:
            return set()
        quick_short = clean_e.rsplit(".", 1).__getitem__(-1).rsplit(":", 1).__getitem__(-1)
        if quick_short not in short_to_nodes and clean_e not in func_nodes:
            return set()
        aliases = file_aliases.get(rel_path) or {}
        candidates = {clean_e}
        if clean_e.startswith("self.") or clean_e.startswith("self:"):
            mem = clean_e[5:]
            if self_owner:
                candidates.add(f"{self_owner}.{mem}")
                candidates.add(f"{self_owner}:{mem}")
            candidates.add(mem)
        elif "." in clean_e or ":" in clean_e:
            sep = ":" if ":" in clean_e else "."
            owner_p, mem_p = clean_e.split(sep, 1)
            res_owner = aliases.get(owner_p, owner_p)
            candidates.add(f"{res_owner}.{mem_p}")
            candidates.add(f"{res_owner}:{mem_p}")
            candidates.add(mem_p)
        else:
            res_fn = aliases.get(clean_e, clean_e)
            candidates.add(res_fn)

        matched = set()
        for cand in candidates:
            if cand in func_nodes:
                matched.add(cand)
            alt_dot = cand.replace(":", ".")
            if alt_dot in func_nodes:
                matched.add(alt_dot)
            short_c = cand.rsplit(".", 1).__getitem__(-1).rsplit(":", 1).__getitem__(-1)
            if short_c in short_to_nodes and len(short_to_nodes[short_c]) == 1:
                matched.update(short_to_nodes[short_c])
        return matched

    for rel_path, clean_lua in lua_texts_by_rel_path:
        rel_parts = [p.lower() for p in rel_path.replace("\\", "/").split("/")]
        if any(p in ("lib", "libs", "libraries") for p in rel_parts) and not _has_owning_manifest_dir(rel_path, addon_ctx):
            continue
        aliases = {}
        for am in alias_rx.finditer(clean_lua):
            aliases[am.group(1)] = am.group(2)
        file_aliases[rel_path] = aliases

        extracted_defs = _extract_all_lua_function_defs(clean_lua, all_global_tables)
        defs_by_file[rel_path] = extracted_defs
        for fn_key, (_, body, _, _) in extracted_defs.items():
            owner_t = fn_key.replace(":", ".").rsplit(".", 1).__getitem__(0) if ("." in fn_key or ":" in fn_key) else ""
            if "." in fn_key or ":" in fn_key:
                _register_node(fn_key, body, owner_t, rel_path)
            else:
                _register_node(f"{rel_path}::{fn_key}", body, "", rel_path)
                short_to_nodes[fn_key].add(f"{rel_path}::{fn_key}")

    def _scan_body_for_registrations(body_txt, rel_path, self_owner, target_queue, base_start_ln=0):
        for sm in slash_cmd_rx.finditer(body_txt):
            if sm.group(1):
                fn_off = body_txt.find("function", sm.start())
                if fn_off != -1:
                    _, sub_body = _extract_lua_function_body_from_offset(body_txt, fn_off)
                    sub_s = (base_start_ln + body_txt.count("\n", 0, fn_off)) if base_start_ln > 0 else 0
                    sub_e = (sub_s + sub_body.count("\n")) if sub_s > 0 else 0
                    _append_inline_body(rel_path, self_owner, sub_body, sub_s, sub_e)
            elif sm.group(2):
                for nid in _resolve_callees(sm.group(2), rel_path, self_owner):
                    if nid not in reachable_nodes:
                        reachable_nodes.add(nid)
                        target_queue.append(nid)
        for m in call_later_rx.finditer(body_txt):
            args_raw, _ = _extract_balanced_call_args(body_txt, m.end() - 1)
            if not args_raw:
                continue
            args = _split_top_level_lua_args(args_raw)
            if not args:
                continue
            cb_expr = next(iter(args)).strip()
            if cb_expr.startswith("function"):
                fn_off = body_txt.find("function", m.end() - 1)
                if fn_off != -1:
                    _, sub_body = _extract_lua_function_body_from_offset(body_txt, fn_off)
                    sub_s = (base_start_ln + body_txt.count("\n", 0, fn_off)) if base_start_ln > 0 else 0
                    sub_e = (sub_s + sub_body.count("\n")) if sub_s > 0 else 0
                    _append_inline_body(rel_path, self_owner, sub_body, sub_s, sub_e)
            else:
                for nid in _resolve_callees(cb_expr, rel_path, self_owner):
                    if nid not in reachable_nodes:
                        reachable_nodes.add(nid)
                        target_queue.append(nid)
        for m in reg_ev_rx.finditer(body_txt):
            args_raw, _ = _extract_balanced_call_args(body_txt, m.end() - 1)
            if not args_raw:
                continue
            args = _split_top_level_lua_args(args_raw)
            if len(args) < 3:
                continue
            cb_expr = args.__getitem__(2).strip()
            if cb_expr.startswith("function"):
                fn_off = body_txt.find("function", m.end() - 1)
                if fn_off != -1:
                    _, sub_body = _extract_lua_function_body_from_offset(body_txt, fn_off)
                    sub_s = (base_start_ln + body_txt.count("\n", 0, fn_off)) if base_start_ln > 0 else 0
                    sub_e = (sub_s + sub_body.count("\n")) if sub_s > 0 else 0
                    _append_inline_body(rel_path, self_owner, sub_body, sub_s, sub_e)
            else:
                for nid in _resolve_callees(cb_expr, rel_path, self_owner):
                    if nid not in reachable_nodes:
                        reachable_nodes.add(nid)
                        target_queue.append(nid)
        for m in reg_cb_rx.finditer(body_txt):
            args_raw, _ = _extract_balanced_call_args(body_txt, m.end() - 1)
            if not args_raw:
                continue
            args = _split_top_level_lua_args(args_raw)
            if len(args) < 2:
                continue
            cb_expr = args.__getitem__(1).strip()
            if cb_expr.startswith("function"):
                fn_off = body_txt.find("function", m.end() - 1)
                if fn_off != -1:
                    _, sub_body = _extract_lua_function_body_from_offset(body_txt, fn_off)
                    sub_s = (base_start_ln + body_txt.count("\n", 0, fn_off)) if base_start_ln > 0 else 0
                    sub_e = (sub_s + sub_body.count("\n")) if sub_s > 0 else 0
                    _append_inline_body(rel_path, self_owner, sub_body, sub_s, sub_e)
            else:
                for nid in _resolve_callees(cb_expr, rel_path, self_owner):
                    if nid not in reachable_nodes:
                        reachable_nodes.add(nid)
                        target_queue.append(nid)

    for rel_path, clean_lua in lua_texts_by_rel_path:
        rel_parts = [p.lower() for p in rel_path.replace("\\", "/").split("/")]
        if any(p in ("lib", "libs", "libraries") for p in rel_parts) and not _has_owning_manifest_dir(rel_path, addon_ctx):
            continue
        for m in reg_ev_rx.finditer(clean_lua):
            args_raw, close_pos = _extract_balanced_call_args(clean_lua, m.end() - 1)
            if not args_raw or close_pos == -1:
                continue
            args = _split_top_level_lua_args(args_raw)
            if len(args) < 3:
                continue
            ns_arg = args.__getitem__(0).strip()
            ev_arg = args.__getitem__(1).strip()
            cb_arg = args.__getitem__(2).strip()
            ln = clean_lua.count("\n", 0, m.start()) + 1
            if ev_arg in ("EVENT_ADD_ON_LOADED", "EVENT_ADDONS_LOADED"):
                if cb_arg.startswith("function"):
                    fn_off = clean_lua.find("function", m.end() - 1)
                    if fn_off != -1:
                        _, inl_body = _extract_lua_function_body_from_offset(clean_lua, fn_off)
                        inl_s = clean_lua.count("\n", 0, fn_off) + 1
                        inl_e = inl_s + inl_body.count("\n")
                        _append_inline_body(rel_path, "", inl_body, inl_s, inl_e)
                else:
                    root_func_nodes.update(_resolve_callees(cb_arg, rel_path))
            else:
                all_registrations.append((rel_path, ln, m.start(), close_pos, f"{ns_arg}, {ev_arg}"))

        for m in reg_cb_rx.finditer(clean_lua):
            args_raw, close_pos = _extract_balanced_call_args(clean_lua, m.end() - 1)
            if not args_raw or close_pos == -1:
                continue
            args = _split_top_level_lua_args(args_raw)
            if len(args) < 2:
                continue
            cb_name_arg = args.__getitem__(0).strip()
            ln = clean_lua.count("\n", 0, m.start()) + 1
            all_registrations.append((rel_path, ln, m.start(), close_pos, f"{cb_name_arg}, Callback"))

    if not all_registrations:
        return {}

    xml_combined = str((addon_ctx or {}).get("xml_content") or "")
    if xml_combined:
        xml_handler_rx = re.compile(
            r"<(On[A-Za-z0-9_]+|UpdateFunction|EasingFunction|Callback|Down|Up)\b[^>]*>(.*?)</\1>",
            flags=re.DOTALL,
        )
        for xm in xml_handler_rx.finditer(xml_combined):
            xml_lua_clean = strip_lua_comments_preserve_lines(xm.group(2) or "")
            if xml_lua_clean.strip():
                _append_inline_body("", "", xml_lua_clean, 0, 0)

    if (addon_ctx or {}).get("is_library"):
        lib_tables = set(all_global_tables or ())
        for _rp, clean_lua in lua_texts_by_rel_path:
            for lm in re.finditer(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{\}", clean_lua):
                lib_tables.add(lm.group(1))
        for fn_key in list(func_nodes.keys()):
            if "." in fn_key or ":" in fn_key:
                owner_part = re.split(r"[.:]", fn_key, maxsplit=1).__getitem__(0)
                if owner_part in lib_tables:
                    root_func_nodes.add(fn_key)

    node_start_ln_map = {}
    for rel_path, extracted_defs in defs_by_file.items():
        for fn_key, (_, _, s_ln, _) in extracted_defs.items():
            node_start_ln_map[fn_key] = s_ln
            node_start_ln_map[f"{rel_path}::{fn_key}"] = s_ln

    reachable_nodes.update(root_func_nodes)
    queue = _deque(root_func_nodes)
    processed_inline_idx = 0

    while queue or processed_inline_idx < len(root_inline_bodies):
        while processed_inline_idx < len(root_inline_bodies):
            inl_file, inl_owner, inl_body, inl_s, inl_e = root_inline_bodies.__getitem__(processed_inline_idx)
            processed_inline_idx += 1
            for cm in call_rx.finditer(inl_body):
                callee_raw = cm.group(1)
                if callee_raw in LUA_KEYWORDS:
                    continue
                for target_nid in _resolve_callees(callee_raw, inl_file, inl_owner):
                    if target_nid not in reachable_nodes:
                        reachable_nodes.add(target_nid)
                        queue.append(target_nid)
            _scan_body_for_registrations(inl_body, inl_file, inl_owner, queue, base_start_ln=inl_s)

        if not queue:
            break
        curr_nid = queue.popleft()
        reachable_nodes.add(curr_nid)
        body_txt, self_owner = func_nodes.get(curr_nid, ("", ""))
        rel_f = node_file_map.get(curr_nid) or (curr_nid.split("::", 1).__getitem__(0) if "::" in curr_nid else "")
        curr_s_ln = node_start_ln_map.get(curr_nid, 0)
        for cm in call_rx.finditer(body_txt):
            callee_raw = cm.group(1)
            if callee_raw in LUA_KEYWORDS:
                continue
            for target_nid in _resolve_callees(callee_raw, rel_f, self_owner):
                if target_nid not in reachable_nodes:
                    reachable_nodes.add(target_nid)
                    queue.append(target_nid)
        _scan_body_for_registrations(body_txt, rel_f, self_owner, queue, base_start_ln=curr_s_ln)

    reachable_spans_by_file = defaultdict(list)
    for inl_file, _, _, inl_s, inl_e in root_inline_bodies:
        if inl_file and inl_s > 0 and inl_e >= inl_s:
            reachable_spans_by_file[inl_file].append((inl_s, inl_e))

    for rel_path, extracted_defs in defs_by_file.items():
        for fn_key, (_, body, s_ln, e_ln) in extracted_defs.items():
            if fn_key in reachable_nodes or f"{rel_path}::{fn_key}" in reachable_nodes:
                reachable_spans_by_file[rel_path].append((s_ln, e_ln))
    unreached_by_file = defaultdict(list)
    for rel_path, ln, _, _, label_txt in all_registrations:
        is_reached = any(s_ln <= ln <= e_ln for s_ln, e_ln in reachable_spans_by_file.get(rel_path, ()))
        if not is_reached:
            entry_str = f"{ln}: {label_txt}"
            if entry_str not in unreached_by_file[rel_path]:
                unreached_by_file[rel_path].append(entry_str)

    return dict(unreached_by_file)

def _check_lua_addon_loaded_handling(file_name, content, raw_lines, addon_ctx, lua_issues):
    """Validates EVENT_ADD_ON_LOADED Register/Unregister pairs, callback parameter 2, and case-sensitive addon name check."""
    clean_code = strip_lua_comments_preserve_lines(content)
    if "EVENT_ADD_ON_LOADED" not in clean_code:
        return

    norm_fn = file_name.replace("\\", "/")
    rel_parts = [p.lower() for p in norm_fn.split("/")]
    if any(p in ("lib", "libs", "libraries") for p in rel_parts) and not _has_owning_manifest_dir(norm_fn, addon_ctx):
        return

    root_fallback_name = ""
    for mf in (addon_ctx.get("root_addon_manifests") or []) + (addon_ctx.get("root_txt_manifests") or []):
        root_fallback_name = os.path.splitext(os.path.basename(mf)).__getitem__(0)
        if root_fallback_name:
            break
    expected_addon_name = _resolve_owning_addon_name(norm_fn, addon_ctx, fallback_stem=root_fallback_name)

    state = addon_ctx.get("addon_loaded_state")
    if state is None:
        state = _collect_addon_loaded_state(
            [(norm_fn, clean_code)],
            all_global_tables=addon_ctx.get("all_global_tables"),
            manifest_stem=expected_addon_name,
            addon_ctx=addon_ctx,
        )
        addon_ctx["addon_loaded_state"] = state

    registers = state.get("registers") or []
    unregisters = state.get("unregisters") or []
    func_defs = state.get("func_defs") or {}
    str_consts = state.get("str_consts") or {}

    file_regs = [r for r in registers if r.get("file") == norm_fn]
    if not file_regs:
        return

    def _ns_matches(reg_item, unreg_item):
        r_res = reg_item.get("ns_resolved")
        u_res = unreg_item.get("ns_resolved")
        if r_res is not None and u_res is not None:
            return r_res == u_res
        return reg_item.get("ns_expr") == unreg_item.get("ns_expr")

    def _ns_label(item):
        expr = item.get("ns_expr") or "?"
        res = item.get("ns_resolved")
        if res is not None and expr not in (f'"{res}"', f"'{res}'"):
            return f"{expr} ('{res}')"
        return expr

    def _rel_display_path(raw_f):
        norm_p = (raw_f or "").replace("\\", "/")
        return "/" + norm_p.split("/", 1).__getitem__(1) if "/" in norm_p else "/" + norm_p

    if not unregisters:
        for reg in file_regs:
            lua_issues.append(
                f"Unregister EVENT_ADD_ON_LOADED is missing (line {reg['line']}): ({reg['line']}: {_ns_label(reg)})"
            )
    elif not addon_ctx.get("_addon_loaded_pairs_checked"):
        addon_ctx["_addon_loaded_pairs_checked"] = True
        unmatched_regs = []
        unmatched_unregs = list(unregisters)
        for reg in registers:
            match_idx = None
            for idx_u, unreg in enumerate(unmatched_unregs):
                if _ns_matches(reg, unreg):
                    match_idx = idx_u
                    break
            if match_idx is not None:
                unmatched_unregs.pop(match_idx)
            else:
                unmatched_regs.append(reg)

        if unmatched_regs or unmatched_unregs:
            pair_count = max(len(unmatched_regs), len(unmatched_unregs))
            for idx_p in range(pair_count):
                r_item = unmatched_regs.__getitem__(idx_p) if idx_p < len(unmatched_regs) else None
                u_item = unmatched_unregs.__getitem__(idx_p) if idx_p < len(unmatched_unregs) else None
                if r_item and u_item:
                    r_rel = _rel_display_path(r_item.get("file"))
                    u_rel = _rel_display_path(u_item.get("file"))
                    u_prefix = f"{u_rel} " if u_rel != r_rel else ""
                    detail = f"{r_item['line']}: {_ns_label(r_item)} ~= {u_prefix}{u_item['line']}: {_ns_label(u_item)}"
                    anchor_ln = r_item["line"]
                elif r_item:
                    detail = f"{r_item['line']}: {_ns_label(r_item)}"
                    anchor_ln = r_item["line"]
                else:
                    detail = f"{u_item['line']}: {_ns_label(u_item)}"
                    anchor_ln = u_item["line"]
                lua_issues.append(
                    f"Unregister EVENT_ADD_ON_LOADED does not match your register name (line {anchor_ln}): ({detail})"
                )

    for reg in file_regs:
        reg_ln = reg["line"]
        orig_reg = raw_lines.__getitem__(reg_ln - 1).strip() if (reg_ln - 1) < len(raw_lines) else reg.get("code", "")
        cb_params, cb_body = [], ""
        cb_owner_table = ""
        if reg.get("cb_inline") is not None:
            cb_params, cb_body = reg["cb_inline"]
            if len(cb_params) >= 2 and cb_params.__getitem__(1) and cb_params.__getitem__(1) != "_":
                w_param = re.escape(cb_params.__getitem__(1))
                if not re.search(rf"\b{w_param}\b\s*(?:==|~=)|(?:==|~=)\s*\b{w_param}\b", cb_body):
                    del_m = re.search(
                        rf"\b([A-Za-z_][A-Za-z0-9_.]*)\s*([.:])\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*\b{w_param}\b[^)]*)\)"
                        rf"|\b([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*\b{w_param}\b[^)]*)\)",
                        cb_body,
                    )
                    if del_m:
                        if del_m.group(3):
                            cb_owner_table = del_m.group(1)
                            full_target = f"{del_m.group(1)}.{del_m.group(3)}"
                            short_target = del_m.group(3)
                            target_def = func_defs.get(full_target) or func_defs.get(short_target)
                            if target_def:
                                t_params, t_body, _, _ = target_def
                                if del_m.group(2) == ":" and "self" not in t_params:
                                    t_params = ["self"] + list(t_params)
                                cb_params, cb_body = t_params, t_body
                        elif del_m.group(5):
                            target_def = func_defs.get(del_m.group(5))
                            if target_def:
                                cb_params, cb_body, _, _ = target_def
        else:
            cb_key = reg.get("cb_expr", "")
            if "." in cb_key or ":" in cb_key:
                cb_owner_table = re.split(r"[.:]", cb_key, maxsplit=1).__getitem__(0)
            if cb_key in func_defs:
                cb_params, cb_body, _, _ = func_defs[cb_key]
            else:
                short_cb = cb_key.split(".")[-1].split(":")[-1]
                if short_cb in func_defs:
                    cb_params, cb_body, _, _ = func_defs[short_cb]

        if not cb_params and not cb_body:
            continue

        self_shift = 1 if cb_params.__getitem__(0) == "self" else 0
        addon_idx = 1 + self_shift
        if len(cb_params) <= addon_idx or not cb_params.__getitem__(addon_idx) or cb_params.__getitem__(addon_idx) == "_":
            lua_issues.append(
                f"EVENT_ADD_ON_LOADED missing addonName parameter for comparison (line {reg_ln}): (-- {orig_reg})"
            )
            continue

        addon_param = cb_params.__getitem__(addon_idx)
        esc_p = re.escape(addon_param)
        cmp_rx = re.compile(
            rf"""(?:\b{esc_p}\b\s*(?:==|~=)\s*([^\s);,\]]+)|([^\s(;,]+)\s*(?:==|~=)\s*\b{esc_p}\b)"""
        )
        comparisons = [
            (cm.group(1) or cm.group(2) or "").strip()
            for cm in cmp_rx.finditer(cb_body)
            if (cm.group(1) or cm.group(2) or "").strip()
        ]

        if not comparisons:
            lua_issues.append(
                f"EVENT_ADD_ON_LOADED addonName not compared against addon folder name (case-sensitive) (line {reg_ln}): (-- {orig_reg})"
            )
            continue

        if expected_addon_name:
            exact_ok = False
            mismatch_found = None
            for tok in comparisons:
                lookup_tok = f"{cb_owner_table}.{tok[5:]}" if (cb_owner_table and tok.startswith("self.")) else tok
                resolved_cmp = _resolve_lua_string_expr(lookup_tok, str_consts)
                if resolved_cmp is None and tok.startswith("self."):
                    resolved_cmp = _resolve_lua_string_expr(tok[5:], str_consts)
                if resolved_cmp is None or resolved_cmp == expected_addon_name:
                    exact_ok = True
                    break
                mismatch_found = resolved_cmp
            if not exact_ok and mismatch_found is not None:
                lua_issues.append(
                    f"EVENT_ADD_ON_LOADED check does not match your addon name (case-sensitive) (line {reg_ln}): "
                    f"(-- {orig_reg} -- compared against '{mismatch_found}', expected '{expected_addon_name}')"
                )


def _check_lua_inventory_context_menu_hook(file_name, content, raw_lines, lua_issues):
    """Flags manual hooking or overwriting of ZO_InventorySlot_ShowContextMenu instead of LibCustomMenu:RegisterContextMenu."""
    base_name = os.path.basename((file_name or "").replace("\\", "/")).lower()
    if base_name == "libcustommenu.lua":
        return

    clean_code = strip_lua_comments_preserve_lines(content)
    if "ZO_InventorySlot_ShowContextMenu" not in clean_code:
        return

    hook_call_rx = re.compile(r"\b(?:ZO_PreHook|ZO_PostHook|SecurePostHook|ZO_PreHookHandler|ZO_PostHookHandler)\s*\(")
    func_def_rx = re.compile(r"\bfunction\s+(?:_G\s*\.\s*)?ZO_InventorySlot_ShowContextMenu\s*\(")
    assign_rx = re.compile(
        r"""(?:(?<![A-Za-z0-9_.:])\bZO_InventorySlot_ShowContextMenu\b|\b_G\s*\[\s*["']ZO_InventorySlot_ShowContextMenu["']\s*\])\s*=(?!=)"""
    )

    hit_lines = set()
    for m in hook_call_rx.finditer(clean_code):
        args_raw, _ = _extract_balanced_call_args(clean_code, m.end() - 1)
        if not args_raw:
            continue
        args = _split_top_level_lua_args(args_raw)
        target_args = args[:2]
        if any(re.search(r"""(?:^|["'.\s])ZO_InventorySlot_ShowContextMenu(?:$|["'\s])""", a.strip()) for a in target_args):
            ln = clean_code.count("\n", 0, m.start()) + 1
            hit_lines.add(ln)

    for rx in (func_def_rx, assign_rx):
        for m in rx.finditer(clean_code):
            ln = clean_code.count("\n", 0, m.start()) + 1
            hit_lines.add(ln)

    for ln in sorted(hit_lines):
        orig = raw_lines.__getitem__(ln - 1).strip() if (ln - 1) < len(raw_lines) else ""
        lua_issues.append(
            f"Inventory Context Menu Hook, instead of LibCustomMenu:RegisterContextMenu (line {ln}): (-- {orig})"
        )


def _resolve_manifest_saved_variables_for_file(file_name, addon_ctx):
    """Returns the set of SavedVariables declared in the nearest enclosing manifest for file_name."""
    sv_by_dir = (addon_ctx or {}).get("saved_variables_by_dir") or {}
    norm_fn = (file_name or "").replace("\\", "/").strip("/")
    if sv_by_dir and norm_fn:
        best_dir = None
        best_svs = None
        for m_dir, sv_set in sv_by_dir.items():
            clean_dir = (m_dir or "").replace("\\", "/").strip("/")
            if not clean_dir:
                if best_dir is None:
                    best_dir = ""
                    best_svs = set(sv_set)
            elif norm_fn.startswith(clean_dir + "/"):
                if best_dir is None or len(clean_dir) > len(best_dir):
                    best_dir = clean_dir
                    best_svs = set(sv_set)
        if best_svs is not None:
            return best_svs
    return set((addon_ctx or {}).get("saved_variables") or ())


def _collect_world_name_aware_symbols(clean_code):
    """Collects variables, functions, and nested lookup tables deriving from GetWorldName() or NA/EU/PTS servers."""
    aware = {"GetWorldName"}
    if not clean_code:
        return aware

    server_lit_rx = re.compile(r"""["'](?:NA|EU|PTS)(?:\s+Megaserver)?["']""")

    def _register_world_symbol(sym_path):
        clean_s = (sym_path or "").strip()
        if not clean_s:
            return
        aware.add(clean_s)
        parts = clean_s.split(".")
        aware.add(parts.__getitem__(-1))
        if len(parts) >= 2:
            aware.add("self." + ".".join(parts[1:]))
            aware.add("self." + parts.__getitem__(-1))

    tok_rx = re.compile(
        r"""(?:\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*\{)|(\{)|(\})|(["'](?:NA|EU|PTS)(?:\s+Megaserver)?["'])|(\bGetWorldName\b)"""
    )
    table_stack = []
    for tm in tok_rx.finditer(clean_code):
        named_tbl, open_b, close_b, srv_lit, gwn = tm.groups()
        if named_tbl:
            parent_prefix = next((p for p in reversed(table_stack) if p), "")
            full_path = f"{parent_prefix}.{named_tbl}" if (parent_prefix and "." not in named_tbl) else named_tbl
            table_stack.append(full_path)
        elif open_b:
            table_stack.append("")
        elif close_b:
            if table_stack:
                table_stack.pop()
        elif (srv_lit or gwn) and table_stack:
            for active_tbl in table_stack:
                if active_tbl:
                    _register_world_symbol(active_tbl)

    assign_rx = re.compile(r"(?:^|[;\n])\s*(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=(?!=)\s*([^\r\n;]+)")
    for _ in range(4):
        changed = False
        for m in assign_rx.finditer(clean_code):
            lhs = m.group(1).strip()
            rhs = m.group(2).strip()
            rhs_tokens = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_.]*\b", rhs))
            if server_lit_rx.search(rhs) or bool(rhs_tokens & aware):
                before_len = len(aware)
                _register_world_symbol(lhs)
                if len(aware) > before_len:
                    changed = True
        if not changed:
            break

    for fn_key, (_, fn_body, _, _) in _extract_all_lua_function_defs(clean_code).items():
        body_tokens = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_.]*\b", fn_body))
        if server_lit_rx.search(fn_body) or bool(body_tokens & aware):
            _register_world_symbol(fn_key)

    return aware


def _collect_addon_own_used_svs(addon_ctx, str_consts):
    """Collects SavedVariables names declared in own manifests that are actively initialized/used in the addon."""
    own_used = set()
    manifest_svs = set((addon_ctx or {}).get("saved_variables") or ())
    if not manifest_svs:
        return own_used
    for sym_val in (str_consts or {}).values():
        if isinstance(sym_val, str) and sym_val in manifest_svs:
            own_used.add(sym_val)
    return own_used


def _find_sv_ref_mutations_in_lua(clean_code, raw_lines, ref_exprs, direct_sv_name=None, scoped_local_spans=None):
    """
    Finds line numbers where any long-lived alias in ref_exprs (e.g. 'state.ntyMapSettings'),
    direct_sv_name, or any scope-bound local variable (var_name, start_ln, end_ln) is mutated.
    Returns sorted list of (line_no, orig_line).
    """
    code_no_str = strip_lua_strings_preserve_lines(clean_code)
    lines = code_no_str.splitlines()
    hits = {}
    targets = {r.strip() for r in (ref_exprs or ()) if r and r.strip()}
    if direct_sv_name:
        targets.add(direct_sv_name)
        targets.add(f'_G["{direct_sv_name}"]')
        targets.add(f"_G['{direct_sv_name}']")

    for ref in sorted(targets, key=len, reverse=True):
        esc_r = re.escape(ref)
        assign_rx = re.compile(
            rf"(?<![A-Za-z0-9_.]){esc_r}(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])+\s*=(?!=)"
        )
        tbl_mut_rx = re.compile(
            rf"\btable\.(?:insert|remove|sort)\s*\(\s*{esc_r}(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*[,)]"
        )
        for idx, line in enumerate(lines, 1):
            if assign_rx.search(line) or tbl_mut_rx.search(line):
                if idx not in hits:
                    hits[idx] = raw_lines.__getitem__(idx - 1).strip() if (idx - 1) < len(raw_lines) else ""

    for loc_var, s_ln, e_ln in (scoped_local_spans or ()):
        esc_l = re.escape(loc_var)
        assign_rx = re.compile(
            rf"(?<![A-Za-z0-9_.]){esc_l}(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])+\s*=(?!=)"
        )
        tbl_mut_rx = re.compile(
            rf"\btable\.(?:insert|remove|sort)\s*\(\s*{esc_l}(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*[,)]"
        )
        for idx in range(max(1, s_ln), min(len(lines), e_ln) + 1):
            line = lines.__getitem__(idx - 1)
            if assign_rx.search(line) or tbl_mut_rx.search(line):
                if idx not in hits:
                    hits[idx] = raw_lines.__getitem__(idx - 1).strip() if (idx - 1) < len(raw_lines) else ""

    return sorted(hits.items(), key=lambda it: next(iter(it)))


def _check_lua_saved_variables(file_name, content, raw_lines, addon_ctx, lua_issues, lua_suggestions):
    """Validates ZO_SavedVars:New* usage, manifest SavedVariables matching, foreign SV mutations, and server separation."""
    clean_code = strip_lua_comments_preserve_lines(content)
    norm_fn = (file_name or "").replace("\\", "/")
    manifest_svs = _resolve_manifest_saved_variables_for_file(norm_fn, addon_ctx)
    owning_stem = _resolve_owning_addon_name(norm_fn, addon_ctx)
    str_consts = dict((addon_ctx or {}).get("string_symbols") or {})
    str_consts.update(
        _collect_addon_string_symbols(
            [(norm_fn, clean_code)],
            all_global_tables=(addon_ctx or {}).get("all_global_tables"),
            manifest_stem=owning_stem,
        )
    )
    aware_syms = set((addon_ctx or {}).get("world_aware_symbols") or ()) | _collect_world_name_aware_symbols(clean_code)
    dep_globals_map = (addon_ctx or {}).get("dep_globals_map") or {}
    addon_has_own_sv = bool(manifest_svs) and bool(
        _collect_addon_own_used_svs(addon_ctx, str_consts)
        or any(re.search(r"\b" + re.escape(sv) + r"\b", clean_code) for sv in manifest_svs)
    )

    func_spans = []
    for _fn_k, (_p, _b, s_ln, e_ln) in _extract_all_lua_function_defs(clean_code).items():
        func_spans.append((s_ln, e_ln))

    def _enclosing_span_for_line(target_ln):
        best = (1, len(raw_lines))
        for s_ln, e_ln in func_spans:
            if s_ln <= target_ln <= e_ln and (e_ln - s_ln) <= (best.__getitem__(1) - best.__getitem__(0)):
                best = (s_ln, e_ln)
        return best

    sv_call_rx = re.compile(r"\bZO_SavedVars\s*:\s*(New[A-Za-z0-9_]*)\s*\(")
    sv_calls = []
    for m in sv_call_rx.finditer(clean_code):
        method_name = m.group(1)
        args_raw, _ = _extract_balanced_call_args(clean_code, m.end() - 1)
        args = _split_top_level_lua_args(args_raw) if args_raw is not None else []
        ln = clean_code.count("\n", 0, m.start()) + 1
        orig = raw_lines.__getitem__(ln - 1).strip() if (ln - 1) < len(raw_lines) else ""
        line_prefix = clean_code[:m.start()].rsplit("\n", 1).__getitem__(-1)
        lhs_m = re.search(r"(local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*$", line_prefix)
        assigned_lhs = lhs_m.group(2).strip() if lhs_m else ""
        is_local_lhs = bool(lhs_m and lhs_m.group(1))
        sv_calls.append((ln, method_name, args, orig, assigned_lhs, is_local_lhs))

    initialized_sv_tables = set()
    foreign_sv_refs = defaultdict(set)
    foreign_sv_scoped_locals = defaultdict(list)
    foreign_sv_new_calls = {}

    for ln, method_name, args, orig, assigned_lhs, is_local_lhs in sv_calls:
        resolved_sv = None
        if args:
            first_arg = next(iter(args)).strip()
            resolved_sv = _resolve_lua_string_expr(first_arg, str_consts)

        is_foreign_sv = False
        if resolved_sv is not None and resolved_sv not in manifest_svs:
            is_known_external_sv = resolved_sv in dep_globals_map
            if addon_has_own_sv or is_known_external_sv:
                is_foreign_sv = True
                foreign_sv_new_calls[resolved_sv] = (ln, orig)
                if assigned_lhs:
                    if is_local_lhs or "." not in assigned_lhs:
                        s_ln, e_ln = _enclosing_span_for_line(ln)
                        foreign_sv_scoped_locals[resolved_sv].append((assigned_lhs, s_ln, e_ln))
                    else:
                        foreign_sv_refs[resolved_sv].add(assigned_lhs)
            elif not manifest_svs:
                lua_issues.append(
                    f"SavedVariables::SV name not mentioned in manifest ## SavedVariables (line {ln}): (-- {orig})"
                )
            else:
                lua_issues.append(
                    f"SavedVariables::SV name does not match manifest (line {ln}): (-- {orig})"
                )
        elif resolved_sv is not None:
            initialized_sv_tables.add(resolved_sv)
        if not is_foreign_sv:
            if method_name.startswith("NewCharacter") and method_name != "NewCharacterIdSettings":
                lua_issues.append(
                    f"SavedVariables::Old character names used instead rename-safe character Ids (line {ln}): (-- {orig})"
                )
            if method_name == "NewAccountWide":
                args_joined = ", ".join(args)
                has_server_scope = any(
                    re.search(r"\b" + re.escape(sym) + r"\b", args_joined) for sym in aware_syms
                )
                if not has_server_scope:
                    lua_suggestions.append(
                        f"SavedVariables::SV overwrites accross servers (maybe intended?) (line {ln}): (-- {orig})"
                    )

    alias_assign_rx = re.compile(r"(?:^|[;\n])\s*(local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=(?!=)\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(?:$|;|\n)")
    for f_sv in list(foreign_sv_new_calls.keys()):
        refs = foreign_sv_refs[f_sv]
        scoped_list = foreign_sv_scoped_locals[f_sv]
        for _ in range(3):
            added = False
            for am in alias_assign_rx.finditer(clean_code):
                is_loc_a = bool(am.group(1))
                dst_ref, src_ref = am.group(2).strip(), am.group(3).strip()
                a_ln = clean_code.count("\n", 0, am.start()) + 1
                src_in_scope = (src_ref in refs) or any(
                    lv == src_ref and s_l <= a_ln <= e_l for lv, s_l, e_l in scoped_list
                )
                if not src_in_scope:
                    continue
                if is_loc_a or "." not in dst_ref:
                    s_l, e_l = _enclosing_span_for_line(a_ln)
                    entry = (dst_ref, s_l, e_l)
                    if entry not in scoped_list:
                        scoped_list.append(entry)
                        added = True
                elif dst_ref not in refs:
                    refs.add(dst_ref)
                    added = True
            if not added:
                break

    for f_sv, (new_ln, new_orig) in foreign_sv_new_calls.items():
        mut_hits = _find_sv_ref_mutations_in_lua(
            clean_code,
            raw_lines,
            foreign_sv_refs.get(f_sv),
            direct_sv_name=f_sv,
            scoped_local_spans=foreign_sv_scoped_locals.get(f_sv),
        )
        if mut_hits:
            for m_ln, m_orig in mut_hits:
                lua_issues.append(
                    f"SavedVariables::SV of other addon changed - NEVER do that w/o asking the author first! (line {m_ln}): (-- {m_orig} [from {f_sv} @ line {new_ln}])"
                )

    for ln, method_name, args, orig, _lhs, _is_loc in sv_calls:
        first_arg = next(iter(args)).strip() if args else ""
        resolved_sv = _resolve_lua_string_expr(first_arg, str_consts) if first_arg else None
        if resolved_sv is None:
            continue
        in_any_func = any(s_ln <= ln <= e_ln for s_ln, e_ln in func_spans)
        if not in_any_func:
            lua_issues.append(
                f"SavedVariables::SV accessed/initialized outside EVENT_ADD_ON_LOADED (may still be nil) (line {ln}): (-- {orig})"
            )

    if not manifest_svs:
        return

    has_world_in_file = any(
        re.search(r"\b" + re.escape(sym) + r"\b", clean_code) for sym in aware_syms
    )
    if has_world_in_file:
        return

    for sv_name in sorted(manifest_svs):
        if sv_name in initialized_sv_tables:
            continue
        esc_sv = re.escape(sv_name)
        manual_access_rx = re.compile(
            rf"""(?:\b{esc_sv}\s*(?:\[|\.)|\b_G\s*\[\s*["']{esc_sv}["']\s*\]\s*(?:\[|\.|=))"""
        )
        m_acc = manual_access_rx.search(clean_code)
        if m_acc:
            ln = clean_code.count("\n", 0, m_acc.start()) + 1
            orig = raw_lines.__getitem__(ln - 1).strip() if (ln - 1) < len(raw_lines) else ""
            lua_suggestions.append(
                f"SavedVariables::SV overwrites accross servers (maybe intended?) (line {ln}): (-- {orig})"
            )


def _check_lua_other_addon_mutations(file_name, content, raw_lines, addon_ctx, lua_issues):
    """Flags direct mutations of another addon's global table or overrides of ZOs object methods."""
    dep_globals_map = (addon_ctx or {}).get("dep_globals_map") or {}
    own_tables = set((addon_ctx or {}).get("all_global_tables") or ())
    own_svs = set((addon_ctx or {}).get("saved_variables") or ())
    for mf in (addon_ctx or {}).get("root_addon_manifests") or []:
        own_tables.add(os.path.splitext(os.path.basename(mf)).__getitem__(0))
    for mf in (addon_ctx or {}).get("root_txt_manifests") or []:
        own_tables.add(os.path.splitext(os.path.basename(mf)).__getitem__(0))

    clean_code = strip_lua_comments_preserve_lines(content)
    code_no_str = strip_lua_strings_preserve_lines(clean_code)
    lines = code_no_str.splitlines()
    file_locals = _collect_lua_local_identifiers(code_no_str)

    own_custom_dialogs = set()
    for dm_reg in re.finditer(r"""\bZO_Dialogs_RegisterCustomDialog\s*\(\s*["']([^"']+)["']""", clean_code):
        own_custom_dialogs.add(dm_reg.group(1))
    for dm_def in re.finditer(r"""\bESO_Dialogs\s*(?:\[\s*["']([^"']+)["']\s*\]|\.\s*([A-Za-z_][A-Za-z0-9_]*))\s*=(?!=)""", clean_code):
        d_key = dm_def.group(1) or dm_def.group(2)
        if d_key:
            own_custom_dialogs.add(d_key)

    factory_call_rx = re.compile(
        r"^(?:ZO_DeepTableCopy|ZO_ShallowTableCopy|ZO_ObjectPool\s*:\s*New|WINDOW_MANAGER\s*:\s*Create[A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_.]*\s*:\s*(?:Create[A-Za-z0-9_]*|GetChild|GetNamedChild|Subclass|New))\s*\("
    )
    zos_obj_locals = set()
    zos_dialog_locals = set()
    zos_init_rx = re.compile(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\r\n;]+)")
    for zm in zos_init_rx.finditer(code_no_str):
        lhs_z, rhs_full = zm.group(1), zm.group(2).strip()
        if factory_call_rx.search(rhs_full):
            continue
        if re.search(r":\s*(?:Create[A-Za-z0-9_]*|GetChild|GetNamedChild|Subclass|New)\s*\(", rhs_full):
            continue
        rhs_head_m = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)", rhs_full)
        if not rhs_head_m:
            continue
        rhs_z = rhs_head_m.group(1)
        root_z = next(iter(rhs_z.split(".", 1)))
        if root_z == "ESO_Dialogs":
            orig_z_ln = raw_lines.__getitem__(code_no_str.count("\n", 0, zm.start())) if raw_lines else ""
            dlg_m = re.search(r"""\bESO_Dialogs\s*(?:\[\s*["']([^"']+)["']\s*\]|\.\s*([A-Za-z_][A-Za-z0-9_]*))""", orig_z_ln)
            dlg_name = (dlg_m.group(1) or dlg_m.group(2)) if dlg_m else None
            if dlg_name and dlg_name in own_custom_dialogs:
                continue
            zos_dialog_locals.add(lhs_z)
        elif root_z in ESOUI_RAM_DICTIONARY or root_z in ESOUI_UNDOCUMENTED_SET or root_z.startswith("ZO_"):
            zos_obj_locals.add(lhs_z)

    zos_direct_roots = {"ESO_Dialogs"} | zos_obj_locals | zos_dialog_locals
    zos_alt = "|".join(re.escape(z) for z in sorted(zos_direct_roots, key=len, reverse=True))
    zos_fn_rx = re.compile(rf"\bfunction\s+({zos_alt})(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*[.:]\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")
    zos_assign_fn_rx = re.compile(rf"(?<![A-Za-z0-9_.])({zos_alt})(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*function\s*\(")
    for idx, line in enumerate(lines, 1):
        m_zf = zos_fn_rx.search(line) or zos_assign_fn_rx.search(line)
        if m_zf:
            root_hit, method_hit = m_zf.group(1), m_zf.group(2)
            orig = raw_lines.__getitem__(idx - 1).strip() if (idx - 1) < len(raw_lines) else ""
            if root_hit == "ESO_Dialogs":
                dlg_m = re.search(r"""\bESO_Dialogs\s*(?:\[\s*["']([^"']+)["']\s*\]|\.\s*([A-Za-z_][A-Za-z0-9_]*))""", orig)
                dlg_name = (dlg_m.group(1) or dlg_m.group(2)) if dlg_m else None
                if dlg_name and dlg_name in own_custom_dialogs:
                    continue
            elif root_hit not in zos_dialog_locals:
                if method_hit not in ESOUI_RAM_DICTIONARY and method_hit not in ESOUI_UNDOCUMENTED_SET:
                    continue
            lua_issues.append(
                f"Overriding global ESO function: Use ZO_PreHook / ZO_PostHook / SecurePostHook instead (line {idx}): (-- {orig})"
            )

    external_globals = {
        g for g in dep_globals_map.keys()
        if g
        and len(g) >= 3
        and g not in own_tables
        and g not in own_svs
        and g not in file_locals
        and g not in ESOUI_RAM_DICTIONARY
        and g not in ESOUI_UNDOCUMENTED_SET
        and g not in LUA_STD_LIBS
        and g not in LUA_KEYWORDS
    }
    if not external_globals:
        return

    alias_to_ext = {}
    alias_rx = re.compile(r"\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(?:$|;|\n)")
    for am in alias_rx.finditer(code_no_str):
        lhs_a, rhs_a = am.group(1), am.group(2)
        root_rhs = next(iter(rhs_a.split(".", 1)))
        if root_rhs in external_globals and lhs_a not in own_tables:
            alias_to_ext[lhs_a] = root_rhs

    tracked_roots = external_globals | set(alias_to_ext.keys())
    if not tracked_roots:
        return

    roots_alt = "|".join(re.escape(r) for r in sorted(tracked_roots, key=len, reverse=True))
    field_assign_rx = re.compile(
        rf"(?<![A-Za-z0-9_.])({roots_alt})(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])+\s*=(?!=)"
    )
    func_override_rx = re.compile(
        rf"\bfunction\s+({roots_alt})\s*[.:]\s*[A-Za-z_][A-Za-z0-9_]*\s*\("
    )
    g_bracket_assign_rx = re.compile(
        r"""_G\s*\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\](?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*=(?!=)"""
    )

    hit_lines = set()
    for idx, line in enumerate(lines, 1):
        for rx in (field_assign_rx, func_override_rx):
            m = rx.search(line)
            if m:
                hit_lines.add(idx)
                break
        if idx not in hit_lines:
            orig_ln = raw_lines.__getitem__(idx - 1) if (idx - 1) < len(raw_lines) else ""
            gm = g_bracket_assign_rx.search(orig_ln)
            if gm and gm.group(1) in external_globals:
                hit_lines.add(idx)

    for ln in sorted(hit_lines):
        orig = raw_lines.__getitem__(ln - 1).strip() if (ln - 1) < len(raw_lines) else ""
        lua_issues.append(
            f"Other addon data changed - NEVER do that w/o asking the author first! (line {ln}): (-- {orig})"
        )


def _build_line_local_scopes(code_only):
    """
    Computes per-line active sets of valid local variables, loop variables,
    and function parameters (including multi-line parameter lists) in the enclosing lexical scope.
    """
    lines = code_only.splitlines()
    active_scopes = [set()]
    line_scopes = []
    block_rx = re.compile(r'\b(function|if|for|while|repeat|do)\b|\b(end|until)\b')

    func_params_by_start_line = defaultdict(list)
    for m_fn in re.finditer(r'\bfunction(?:\s+[A-Za-z_][A-Za-z0-9_.:]*)?\s*\(', code_only):
        open_paren_pos = m_fn.end() - 1
        params_raw, _ = _extract_balanced_call_args(code_only, open_paren_pos)
        if params_raw is not None:
            start_ln_idx = code_only.count("\n", 0, m_fn.start())
            params = {
                p.strip()
                for p in params_raw.split(",")
                if p.strip() and p.strip() not in ("...", "_")
            }
            func_params_by_start_line[start_ln_idx].append(params)

    multiline_decls_by_end = defaultdict(list)
    for end_i, v_list in _extract_multiline_local_decls(code_only):
        multiline_decls_by_end[end_i].append((end_i, v_list))

    for line_idx, line in enumerate(lines):
        stripped = line.strip()

        if stripped.startswith("local function "):
            m_lf = re.match(r'^local\s+function\s+([A-Za-z_][A-Za-z0-9_]*)', stripped)
            if m_lf:
                active_scopes[-1].add(m_lf.group(1))

        for params in func_params_by_start_line.get(line_idx, ()):
            active_scopes.append(set(params))

        m_for = re.match(r'^for\s+([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)\s+(?:in|=)\b', stripped)
        if m_for:
            fvars = {v.strip() for v in m_for.group(1).split(",") if v.strip()}
            active_scopes.append(fvars)

        line_scopes.append(set().union(*active_scopes))

        for decl_end_idx, decl_vars in multiline_decls_by_end.get(line_idx, ()):
            for clean_v in decl_vars:
                active_scopes[-1].add(clean_v)
                line_scopes[-1].add(clean_v)
        for bm in block_rx.finditer(line):
            b_open, b_close = bm.groups()
            if b_open in ("if", "while", "repeat", "do"):
                active_scopes.append(set())
            elif b_close in ("end", "until") and len(active_scopes) > 1:
                active_scopes.pop()

    return line_scopes


def _check_lua_global_variable_leaks(content, raw_lines, addon_ctx, lua_issues, move_to_table_hits=None):
    """
    Detects global variable assignments (missing 'local') anywhere in a Lua file,
    accurately ignoring table constructor fields while still catching global leaks inside table callbacks.
    """
    if not is_index_built():
        build_esoui_index_once()

    code_only = strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False)
    lines = code_only.splitlines()
    line_local_scopes = _build_line_local_scopes(code_only)

    global_tables = set(addon_ctx.get("all_global_tables", set()))
    for mf in (addon_ctx.get("root_addon_manifests") or []) + (addon_ctx.get("root_txt_manifests") or []):
        mf_stem = os.path.splitext(os.path.basename(mf)).__getitem__(0)
        if mf_stem and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", mf_stem):
            global_tables.add(mf_stem)
    for m_stem in ((addon_ctx.get("manifest_dirs") or {}).values()):
        if m_stem and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", m_stem):
            global_tables.add(m_stem)
    table_prefixes = tuple(f"{gt}_" for gt in global_tables if gt)

    allowed_globals = (
        global_tables
        | set(addon_ctx.get("saved_variables", set()))
        | set(ESOUI_GLOBAL_DEFINES)
        | set(ESOUI_RAM_DICTIONARY.keys())
        | ESOUI_UNDOCUMENTED_SET
        | LUA_STD_LIBS
    )

    scope_stack = []
    in_loop_header = False
    token_rx = re.compile(
        r'(\{)|(\})|\b(function|if|for|while|repeat|do)\b|\b(end|until)\b|(?<![A-Za-z0-9_.:])([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)'
    )

    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped:
            continue
        is_local_stmt = stripped.startswith("local ")
        scoped_locals = line_local_scopes[idx - 1] if idx - 1 < len(line_local_scopes) else set()

        for m in token_rx.finditer(line):
            g_open_brace, g_close_brace, g_block_open, g_block_close, var_name = m.groups()
            if g_open_brace:
                scope_stack.append("table")
            elif g_close_brace:
                if scope_stack and scope_stack[-1] == "table":
                    scope_stack.pop()
            elif g_block_open:
                if g_block_open in ("for", "while"):
                    scope_stack.append("loop")
                    in_loop_header = True
                elif g_block_open == "do":
                    if in_loop_header:
                        in_loop_header = False
                    else:
                        scope_stack.append("block")
                else:
                    scope_stack.append("block")
            elif g_block_close:
                if g_block_close == "until":
                    while scope_stack:
                        if scope_stack.pop() != "table":
                            break
                elif scope_stack and scope_stack[-1] in ("block", "loop"):
                    if scope_stack[-1] == "loop":
                        in_loop_header = False
                    scope_stack.pop()
            elif var_name and not is_local_stmt:
                if scope_stack and scope_stack[-1] == "table":
                    continue
                if var_name in LUA_KEYWORDS or var_name in scoped_locals or var_name in allowed_globals:
                    continue

                prefix = line[:m.start(5)].rstrip()
                if prefix.endswith((".", ":", "[", "{", ",")) or re.search(r'\bfor$', prefix):
                    continue
                if re.search(r'\blocal\s+(?:[A-Za-z_][A-Za-z0-9_]*\s*,\s*)*$', prefix):
                    continue
                if stripped.endswith(","):
                    continue

                orig = raw_lines[idx - 1].strip() if (idx - 1) < len(raw_lines) else ""
                if table_prefixes and var_name.startswith(table_prefixes) and move_to_table_hits is not None:
                    move_to_table_hits.append((idx, orig))
                else:
                    lua_issues.append(
                        f"Global Variable Pollution (missing 'local' for '{var_name}') (line {idx}): (-- {orig})"
                    )


def _check_lua_startup_chat_spam(comment_free_lua, raw_lines, lua_suggestions, addon_ctx=None):
    """Detects unconditional chat output inside EVENT_ADD_ON_LOADED / EVENT_PLAYER_ACTIVATED handlers."""
    code_no_strings = strip_lua_strings_preserve_lines(comment_free_lua)
    clean_lines = code_no_strings.splitlines()

    sv_identifiers = set(addon_ctx.get("saved_variables", set())) if addon_ctx else set()
    for m in re.finditer(r'([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*ZO_SavedVars\s*:\s*New\w*\s*\(', code_no_strings):
        sv_identifiers.add(m.group(1))
        sv_identifiers.add(m.group(1).split(".")[-1])

    for _ in range(2):
        for m in re.finditer(r'\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)', code_no_strings):
            lhs, rhs = m.group(1), m.group(2)
            if rhs in sv_identifiers or rhs.split(".")[-1] in sv_identifiers:
                sv_identifiers.add(lhs)

    chat_call_pat = re.compile(r'(?<![A-Za-z0-9_.:])(?:d|CHAT_SYSTEM\s*:\s*AddMessage)\s*\(')
    reg_pat = re.compile(r'RegisterForEvent\s*\([^,]+,\s*(?:EVENT_ADD_ON_LOADED|EVENT_PLAYER_ACTIVATED)\s*,\s*([A-Za-z_][A-Za-z0-9_.:]*|function\b)')
    func_def_header_pat = re.compile(r'\bfunction\s+([A-Za-z_][A-Za-z0-9_.:]*)\s*\(')
    func_call_pat = re.compile(r'\b([A-Za-z_][A-Za-z0-9_.:]*)\s*\(')
    token_pat = re.compile(r'\b(function|if|for|while|repeat|end|until)\b')

    func_defs_by_short = defaultdict(list)
    for idx, line in enumerate(clean_lines, 1):
        fm = func_def_header_pat.search(line)
        if fm:
            func_defs_by_short[fm.group(1).split(".")[-1].split(":")[-1]].append(idx)

    callback_names = set()
    inline_event_lines = []
    for idx, line in enumerate(clean_lines, 1):
        for m in reg_pat.finditer(line):
            target = m.group(1)
            if target == "function":
                inline_event_lines.append(idx)
            else:
                callback_names.add(target.split(".")[-1].split(":")[-1])

    def _is_opt_in_if_condition(if_line_text):
        cond_match = re.search(r'\bif\b(.*?)\bthen\b', if_line_text)
        if not cond_match:
            return False
        cond = cond_match.group(1).strip()
        if re.match(r'^addOnName\s*(?:==|~=)', cond, flags=re.IGNORECASE):
            return False
        if any(sv in cond for sv in sv_identifiers if sv):
            return True
        if re.search(r'\b(?:savedVars|savedVariables|settings|db|sv)\.[A-Za-z_][A-Za-z0-9_]*', cond, flags=re.IGNORECASE):
            return True
        return bool(re.search(r'\b(?:showLoadedMessage|showStartup|chatOutput|announce|verbose|debugMode)\b', cond, flags=re.IGNORECASE))

    def _scan_function_from_line(start_idx, visited_starts, depth_level=0):
        if start_idx in visited_starts or depth_level > 2:
            return []
        visited_starts.add(start_idx)
        block_stack = []
        opened = False
        hits = []
        called_funcs = []
        for ln in range(start_idx, len(clean_lines) + 1):
            cline = clean_lines[ln - 1]
            has_opt_in_guard = any(tok == "if" and is_opt for tok, is_opt in block_stack)
            if not has_opt_in_guard and chat_call_pat.search(cline):
                orig = raw_lines[ln - 1].strip() if (ln - 1) < len(raw_lines) else ""
                hits.append((ln, orig))
            if ln > start_idx:
                for cm in func_call_pat.finditer(cline):
                    callee_short = cm.group(1).split(".")[-1].split(":")[-1]
                    if callee_short in func_defs_by_short:
                        called_funcs.append(callee_short)
            for tm in token_pat.finditer(cline):
                tok = tm.group(1)
                if tok == "if":
                    block_stack.append(("if", _is_opt_in_if_condition(cline)))
                    opened = True
                elif tok in ("function", "for", "while", "repeat"):
                    block_stack.append((tok, False))
                    opened = True
                elif tok in ("end", "until") and block_stack:
                    block_stack.pop()
            if opened and not block_stack:
                break

        for callee in called_funcs:
            for target_ln in func_defs_by_short.get(callee, []):
                hits.extend(_scan_function_from_line(target_ln, visited_starts, depth_level + 1))
        return hits

    spam_hits = []
    seen_lines = set()
    visited_func_starts = set()
    for start_ln in inline_event_lines:
        for ln, orig in _scan_function_from_line(start_ln, visited_func_starts):
            if ln not in seen_lines:
                seen_lines.add(ln)
                spam_hits.append((ln, orig))
    for cb_name in callback_names:
        for start_ln in func_defs_by_short.get(cb_name, []):
            for ln, orig in _scan_function_from_line(start_ln, visited_func_starts):
                if ln not in seen_lines:
                    seen_lines.add(ln)
                    spam_hits.append((ln, orig))

    if spam_hits:
        spam_hits.sort(key=lambda x: x)
        formatted = "\n".join([f"    {ln}: --{orig}" for ln, orig in spam_hits])
        lua_suggestions.append(
            "Startup Chat Spam Detected: Remove \"Addon loaded\" chat message and use LibDebugLogger for debug output, "
            "or make the loaded messages opt-in for the interested-in users (via slash_command and/or settings menu):\n"
            + formatted
        )


def _check_lua_global_tables_and_locals(comment_free_lua, raw_lines, clean_lines_list, lua_file_count, addon_ctx, lua_issues, dep_globals_set=None, file_name=""):
    """Checks global table pollution, multiple global tables, global functions, and local aliases."""
    lua_suggestions = []
    has_bindings_xml = addon_ctx["has_bindings_xml"]
    combined_xml_content = addon_ctx["xml_content"]
    all_addon_globals = set(dep_globals_set or set())

    if not is_index_built():
        build_esoui_index_once()

    if len(addon_ctx["all_global_tables"]) > 1:
        norm_fn = file_name.replace("\\", "/")
        raw_file_tbls = (addon_ctx.get("global_tables_by_file") or {}).get(norm_fn, set())
        if raw_file_tbls:
            sorted_globals = ", ".join(sorted(addon_ctx["all_global_tables"]))
            file_tbls = sorted(
                raw_file_tbls,
                key=lambda s: (int(s.split(":", 1)[0]) if ":" in s and s.split(":", 1)[0].isdigit() else 0, s),
            )
            detail_suffix = f" ({', '.join(file_tbls)})"
            lua_issues.append(
                f"Multiple Global Addon Tables: Found {len(addon_ctx['all_global_tables'])} global tables across the addon ({sorted_globals}). "
                f"Only ONE global table per addon is allowed; attach sub-tables to your main addon table instead!{detail_suffix}"
            )

    is_library_addon = bool(addon_ctx.get("is_library"))
    lua_no_str_local = strip_lua_strings_preserve_lines(comment_free_lua)
    declared_file_locals = _collect_lua_local_identifiers(lua_no_str_local)
    line_local_scopes_fn = _build_line_local_scopes(lua_no_str_local)

    func_def_rx = re.compile(r'^(?!local\s)function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(')
    for idx, c_line in enumerate(clean_lines_list, 1):
        fm = func_def_rx.match(c_line)
        if not fm:
            continue
        g_func = fm.group(1)
        scoped_fn_locals = line_local_scopes_fn.__getitem__(idx - 1) if (idx - 1) < len(line_local_scopes_fn) else set()
        if g_func not in declared_file_locals and g_func not in scoped_fn_locals:
            orig = raw_lines.__getitem__(idx - 1).strip() if (idx - 1) < len(raw_lines) else ""
            if g_func in ESOUI_RAM_DICTIONARY or g_func in ESOUI_UNDOCUMENTED_SET or g_func.startswith("ZO_"):
                lua_issues.append(
                    f"Overriding global ESO function: Use ZO_PreHook / ZO_PostHook / SecurePostHook instead (line {idx}): (-- {orig})"
                )
            else:
                lua_issues.append(
                    f"Global Function Pollution (leaked into _G) (line {idx}): "
                    f"Keep '{g_func}()' local or attach it to your single addon table (-- {orig})"
                )
    global_table_matches = []
    seen_tbl_matches = set()
    tbl_brace_depth = 0
    tbl_block_depth = 0
    tbl_in_loop_hdr = False
    tbl_tok_rx = re.compile(r'\b(function|if|for|while|repeat|do|end|until)\b')
    top_tbl_rx = re.compile(
        r'^\s*(?!local\s)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:\{|\1\s*or\s*\{|[A-Za-z_][A-Za-z0-9_]*\s*$)'
    )
    for code_ln in lua_no_str_local.splitlines():
        if tbl_brace_depth == 0 and tbl_block_depth == 0:
            m_top_tbl = top_tbl_rx.match(code_ln)
            if m_top_tbl:
                tbl_cand = m_top_tbl.group(1)
                if (
                    tbl_cand not in seen_tbl_matches
                    and tbl_cand not in declared_file_locals
                    and tbl_cand not in ESOUI_GLOBAL_DEFINES
                ):
                    seen_tbl_matches.add(tbl_cand)
                    global_table_matches.append(tbl_cand)
        tbl_brace_depth = max(0, tbl_brace_depth + code_ln.count("{") - code_ln.count("}"))
        for tm in tbl_tok_rx.finditer(code_ln):
            kw = tm.group(1)
            if kw in ("for", "while"):
                tbl_block_depth += 1
                tbl_in_loop_hdr = True
            elif kw == "do":
                if tbl_in_loop_hdr:
                    tbl_in_loop_hdr = False
                else:
                    tbl_block_depth += 1
            elif kw in ("repeat", "function", "if"):
                tbl_block_depth += 1
            elif kw == "until" and tbl_block_depth > 0:
                tbl_block_depth -= 1
            elif kw == "end" and tbl_block_depth > 0:
                if tbl_in_loop_hdr:
                    tbl_in_loop_hdr = False
                tbl_block_depth -= 1

    addon_ref_names = set(addon_ctx.get("manifest_titles") or ())
    for mf in (addon_ctx.get("root_addon_manifests") or list()) + (addon_ctx.get("root_txt_manifests") or list()):
        addon_ref_names.add(os.path.splitext(os.path.basename(mf)).__getitem__(0))
    if file_name:
        owning_stem = _resolve_owning_addon_name(file_name, addon_ctx)
        if owning_stem:
            addon_ref_names.add(owning_stem)
        if not addon_ref_names:
            first_seg = next(iter(file_name.replace("\\", "/").split("/")), "")
            addon_ref_names.add(os.path.splitext(first_seg).__getitem__(0))

    aliased_globals_in_file = set()
    polluted_globals_in_file = set()
    for g_table in global_table_matches:
        used_in_xml = bool(re.search(r'\b' + re.escape(g_table) + r'\b', combined_xml_content))
        is_legitimate_global = is_library_addon or (lua_file_count > 1) or has_bindings_xml or used_in_xml

        def_ln = 1
        orig_def = ""
        tbl_def_rx = re.compile(r'^\s*(?!local\s)' + re.escape(g_table) + r'\s*=')
        for idx_d, c_ln in enumerate(clean_lines_list, 1):
            if tbl_def_rx.match(c_ln):
                def_ln = idx_d
                orig_def = raw_lines[idx_d - 1].strip() if (idx_d - 1) < len(raw_lines) else ""
                break

        norm_gt = re.sub(r"[^a-z0-9]", "", g_table.lower())
        has_addon_anchor = (not addon_ref_names) or matches_addon_acronym_or_anchor(g_table, addon_ref_names)
        generic_global_names = {
            "addon", "main", "core", "data", "config", "settings", "utils", "helper",
            "init", "menu", "vars", "table", "global", "test", "debug", "mod", "plugin",
        }
        is_too_short_or_generic = (
            len(g_table) < 6
            or len(norm_gt) < 6
            or not has_addon_anchor
            or g_table.lower() in generic_global_names
        )
        if is_too_short_or_generic:
            lua_issues.append(
                f"Non-unique / too short global variable '{g_table}' (line {def_ln}): (-- {orig_def})"
            )

        alias_match = re.search(r'\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*' + re.escape(g_table) + r'(?!\s*[.:\[(])\b', lua_no_str_local)
        local_alias = alias_match.group(1) if alias_match else None
        if local_alias:
            aliased_globals_in_file.add(g_table)

        direct_usage_lines = []
        if local_alias:
            member_access_pattern = re.compile(r'\b' + re.escape(g_table) + r'(?:\.[A-Za-z_][A-Za-z0-9_]*|:[A-Za-z_][A-Za-z0-9_]*|\[)')
            for idx, s_line in enumerate(lua_no_str_local.splitlines(), 1):
                if member_access_pattern.search(s_line):
                    orig_line = raw_lines.__getitem__(idx - 1).strip() if (idx - 1) < len(raw_lines) else ""
                    direct_usage_lines.append((idx, orig_line))

        if not is_legitimate_global:
            polluted_globals_in_file.add(g_table)
            if not any(f"(missing 'local' for '{g_table}')" in iss for iss in lua_issues):
                def_ln = 1
                orig_def = ""
                tbl_def_rx = re.compile(r'^\s*(?!local\s)' + re.escape(g_table) + r'\s*=')
                for idx_d, c_ln in enumerate(clean_lines_list, 1):
                    if tbl_def_rx.match(c_ln):
                        def_ln = idx_d
                        orig_def = raw_lines[idx_d - 1].strip() if (idx_d - 1) < len(raw_lines) else ""
                        break
                lua_issues.append(
                    f"Global Variable Pollution (missing 'local' for '{g_table}') (line {def_ln}): (-- {orig_def})"
                )
        elif local_alias and direct_usage_lines:
            formatted_hits = [f"    {g_table}:{line_no} --{orig_line}" for line_no, orig_line in direct_usage_lines]
            lua_suggestions.append(
                f"Best Practice Violation: Global table '{g_table}' has local alias '{local_alias}', "
                f"but '{g_table}' is still accessed directly {len(direct_usage_lines)} time(s) instead of using '{local_alias}':\n"
                + "\n".join(formatted_hits)
            )
    # Check all legitimate addon/library global tables for a missing local pointer in this file
    candidate_addon_tables = sorted(
        (set(addon_ctx.get("all_global_tables") or set()) | set(global_table_matches)) - polluted_globals_in_file
    )
    no_str_lines = lua_no_str_local.splitlines()
    for g_table in candidate_addon_tables:
        used_in_xml = bool(re.search(r'\b' + re.escape(g_table) + r'\b', combined_xml_content))
        if not (is_library_addon or (lua_file_count > 1) or has_bindings_xml or used_in_xml):
            continue
        if re.search(r'\blocal\s+[A-Za-z_][A-Za-z0-9_]*\s*=\s*' + re.escape(g_table) + r'(?!\s*[.:\[(])\b', lua_no_str_local):
            continue
        def_rx = re.compile(r'^\s*(?!local\s)' + re.escape(g_table) + r'\s*=(?!=)')
        ref_rx = re.compile(r'\b' + re.escape(g_table) + r'\b')
        usage_lines = []
        for idx, s_line in enumerate(no_str_lines, 1):
            if def_rx.match(s_line):
                occ = len(ref_rx.findall(s_line))
                if occ > 1 and not re.match(r'^\s*' + re.escape(g_table) + r'\s*=\s*' + re.escape(g_table) + r'\s*or\s*\{', s_line):
                    usage_lines.append(idx)
            elif ref_rx.search(s_line):
                usage_lines.append(idx)
        if usage_lines:
            lines_fmt = ", ".join(str(ln) for ln in usage_lines)
            lua_suggestions.append(f"Missing local reference to global addon table '{g_table}' (lines {lines_fmt})")

    primary_rep, minor_rep = find_repeated_globals_in_lua(
        "\n".join(raw_lines), raw_lines, all_addon_globals, ESOUI_RAM_DICTIONARY, ESOUI_UNDOCUMENTED_SET, LUA_STD_LIBS
    )
    for finding in primary_rep:
        if not any(f"Global '{ag}'" in finding for ag in aliased_globals_in_file):
            lua_suggestions.append(finding)
    lua_suggestions.extend(minor_rep)
    return lua_suggestions


def extract_globals_from_lua_source(lua_code, rel_display_path):
    """Extracts global identifiers (including dynamic _G[var] string table constants) from a Lua file."""
    exposed = {}
    clean_lua = strip_lua_comments_preserve_lines(lua_code)
    local_strings = dict(re.findall(r'\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["\']([^"\']+)["\']', clean_lua))
    has_dyn_g = bool(re.search(r'\b_G\s*\[[^\]]+\]\s*=', clean_lua))

    def _record(name, char_pos):
        if name not in exposed:
            exposed[name] = f"{rel_display_path}:{clean_lua.count(chr(10), 0, char_pos) + 1}"

    file_locals_dep = _collect_lua_local_identifiers(strip_lua_strings_preserve_lines(clean_lua))
    for m in re.finditer(r'^\s*(?!local\s)([A-Za-z_][A-Za-z0-9_]*)\s*=[^=]', clean_lua, flags=re.MULTILINE):
        if m.group(1) not in file_locals_dep:
            _record(m.group(1), m.start(1))
    for m in re.finditer(r'^\s*(?!local\s)function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(', clean_lua, flags=re.MULTILINE):
        if m.group(1) not in file_locals_dep:
            _record(m.group(1), m.start(1))
    for m in re.finditer(r'_G\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']\s*\]\s*=', clean_lua):
        _record(m.group(1), m.start(1))
    for m in re.finditer(r'_G\[\s*([A-Za-z_][A-Za-z0-9_]*)\s*\]\s*=', clean_lua):
        if m.group(1) in local_strings:
            _record(local_strings[m.group(1)], m.start(1))
    for sm in re.finditer(r'["\']([A-Za-z_][A-Za-z0-9_]*)["\']', clean_lua):
        s_ident = sm.group(1)
        if has_dyn_g or re.match(r'^[A-Z][A-Z0-9_]{2,}$', s_ident):
            _record(s_ident, sm.start(1))
    if has_dyn_g:
        for km in re.finditer(r'(?<![A-Za-z0-9_.:])\b([A-Z][A-Z0-9_]{2,})\b\s*=(?!=)', clean_lua):
            _record(km.group(1), km.start(1))
    zo_exact_dep, _ = _extract_zo_created_string_ids(clean_lua)
    for z_name in zo_exact_dep:
        if z_name not in exposed:
            exposed[z_name] = f"{rel_display_path}:1"
    return exposed
def analyze_lua_file(file_name, content, active_extract_dir, addon_ctx):
    """Runs all static checks on a single Lua source file and queues unverified globals for AI."""
    lua_file_count = int(addon_ctx.get("own_lua_file_count") or addon_ctx.get("lua_file_count") or 0)
    if lua_file_count == 0 and os.path.exists(active_extract_dir):
        lua_file_count = sum(
            1 for root, _, files in os.walk(active_extract_dir)
            if not any(p in ("lib", "libs", "libraries") for p in os.path.relpath(root, active_extract_dir).replace("\\", "/").lower().split("/"))
            for f in files if f.lower().endswith('.lua')
        )

    if "dep_globals_map" not in addon_ctx:
        addon_ctx["dep_globals_map"] = collect_dependency_globals(
            active_extract_dir, extract_globals_from_lua_source, current_addon_id=addon_ctx.get("current_addon_id")
        )
    dep_globals_map = addon_ctx["dep_globals_map"]
    dep_globals_set = set(dep_globals_map.keys())

    lua_issues = []
    for ln_no, orig_line in find_uncommented_libstub_hits(content):
        lua_issues.append(
            f"Deprecated LibStub Usage (obsolete since Summerset) (line {ln_no}): (-- {orig_line})"
        )
    comment_free_lua = strip_lua_comments_preserve_lines(content)
    raw_lines = content.splitlines()
    clean_lines_list = comment_free_lua.splitlines()

    move_to_table_hits = []
    sv_suggestions = []
    _check_lua_saved_variables(file_name, content, raw_lines, addon_ctx, lua_issues, sv_suggestions)
    _check_lua_other_addon_mutations(file_name, content, raw_lines, addon_ctx, lua_issues)
    _check_lua_inventory_context_menu_hook(file_name, content, raw_lines, lua_issues)
    _check_lua_addon_loaded_handling(file_name, content, raw_lines, addon_ctx, lua_issues)
    _check_lua_event_filters(content, raw_lines, sv_suggestions, addon_ctx=addon_ctx)
    norm_lua_rel = file_name.replace("\\", "/")
    if norm_lua_rel in (addon_ctx.get("missing_addon_loaded_files") or ()):
        lua_issues.append("EVENT_ADD_ON_LOADED missing")
    unreached_map = addon_ctx.get("unreached_event_callbacks")
    if unreached_map is None:
        unreached_map = _collect_unreached_event_callback_registrations(
            [(norm_lua_rel, comment_free_lua)],
            all_global_tables=addon_ctx.get("all_global_tables"),
            addon_ctx=addon_ctx,
        )
        addon_ctx["unreached_event_callbacks"] = unreached_map
    for u_entry in unreached_map.get(norm_lua_rel, ()):
        sv_suggestions.append(f"Callbacks/Events not registered from EVENT_ADD_ON_LOADED::({u_entry})")
    _check_lua_libgroupbroadcast_ids(file_name, content, active_extract_dir, addon_ctx, lua_issues)
    _check_lua_global_variable_leaks(content, raw_lines, addon_ctx, lua_issues, move_to_table_hits=move_to_table_hits)
    lua_suggestions = sv_suggestions + _check_lua_global_tables_and_locals(
        comment_free_lua, raw_lines, clean_lines_list, lua_file_count, addon_ctx, lua_issues, dep_globals_set=dep_globals_set, file_name=file_name
    )
    if move_to_table_hits:
        formatted_mtt = "\n".join(f"    {ln}: --{orig}" for ln, orig in move_to_table_hits)
        lua_suggestions.append(
            "Move to your global addon table instead:\n" + formatted_mtt
        )

    # Disabled for now due to false-positives on valid error/status notices during load:
    # _check_lua_startup_chat_spam(comment_free_lua, raw_lines, lua_suggestions, addon_ctx)
    ai_slop_block = _check_lua_ai_slop_patterns(content, raw_lines)

    if lua_issues:
        print(f"    ├── {C.RED}[FAIL]{C.RESET} Static rule violations detected ({len(lua_issues)}):")
        summary_reasons = []
        for issue in lua_issues:
            short_reason = next(iter(issue.split(":", 1))).strip()
            if short_reason not in summary_reasons:
                summary_reasons.append(short_reason)
        for s in lua_suggestions:
            if "without a local reference" in s and "Multiple access to same global variable without local reference" not in summary_reasons:
                summary_reasons.append("Multiple access to same global variable without local reference")
            elif "Startup Chat Spam" in s and "Startup chat spam detected" not in summary_reasons:
                summary_reasons.append("Startup chat spam detected")
        for reason in summary_reasons:
            print_wrapped_tree_item(f"- {reason}", color=C.RED)
        print(f"    └── {C.RED}See report for full line-by-line details.{C.RESET}")
        issues_str = "\n".join(["  - " + issue for issue in lua_issues])
        sugg_str = "\n".join(["  - " + s for s in lua_suggestions]) if lua_suggestions else "None"
        return "[STATUS] FAIL\n[CRITICAL VIOLATIONS]\n" + issues_str + "\n[BEST PRACTICE SUGGESTIONS]\n" + sugg_str + ai_slop_block

    clean_code_for_words = strip_lua_strings_preserve_lines(comment_free_lua)
    table_keys_to_ignore = set()
    brace_depth = 0
    for tok_m in re.finditer(r'(\{)|(\})|(?<![A-Za-z0-9_.:])([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)', clean_code_for_words):
        if tok_m.group(1):
            brace_depth += 1
        elif tok_m.group(2):
            brace_depth = max(0, brace_depth - 1)
        elif tok_m.group(3) and brace_depth >= 1:
            table_keys_to_ignore.add(tok_m.group(3))

    local_defs = _collect_lua_local_identifiers(clean_code_for_words)
    all_words = set(re.findall(r'(?<![.:])\b([A-Za-z_][A-Za-z0-9_]*)\b', clean_code_for_words))
    words_to_check = all_words - LUA_KEYWORDS - table_keys_to_ignore - local_defs

    parts_or_stem = file_name.replace("\\", "/").split("/") if ("\\" in file_name or "/" in file_name) else os.path.splitext(file_name)
    addon_main_namespace = next(iter(parts_or_stem))
    blessed_keywords = {str(addon_main_namespace)} | addon_ctx["all_global_tables"] | addon_ctx.get("dynamic_globals", set())
    dyn_prefixes = tuple(sorted(addon_ctx.get("dynamic_global_prefixes") or ()))

    candidate_unknowns = list()
    cross_ref_start = datetime.now()
    for word in words_to_check:
        if word not in ESOUI_RAM_DICTIONARY and word not in blessed_keywords:
            if dyn_prefixes and word.startswith(dyn_prefixes):
                continue
            if len(word) >= 3 and (word.startswith(("Get", "Set", "Is", "ZO_")) or word.isupper()):
                candidate_unknowns.append(word)

    duration_ms = (datetime.now() - cross_ref_start).total_seconds() * 1000
    print(f"    ├── {C.CYAN}Instant RAM Lookup finished in {C.MAGENTA}{duration_ms:.2f} ms{C.CYAN}.{C.RESET}")

    unverified_identifiers = []
    if candidate_unknowns:
        candidate_unknowns.sort()
        print(f"    ├── {C.YELLOW}Unknown globals detected:{C.RESET} {', '.join(candidate_unknowns)}")
        print(f"    │     {C.CYAN}Searching in ESO AddOns folder for Dependency defined globals...{C.RESET}")
        for word in candidate_unknowns:
            if word in dep_globals_map:
                print(f"    │     {C.GREEN}[OK]{C.RESET}  {word} -> {dep_globals_map[word]}")
            else:
                print(f"    │     {C.RED}[NOK]{C.RESET} {word} -> Not found in dependencies")
                unverified_identifiers.append(word)

    if not unverified_identifiers:
        if lua_suggestions:
            print(f"    ├── {C.WHITE}{len(lua_suggestions)}{C.CYAN} best practice suggestions added to report{C.RESET}")
            print(f"    └── {C.GREEN}[PASS]{C.RESET} Static check passed.")
            return "[STATUS] PASS\n[CRITICAL VIOLATIONS] None\n[BEST PRACTICE SUGGESTIONS]\n" + "\n".join(["  - " + s for s in lua_suggestions]) + ai_slop_block
        if ai_slop_block:
            print(f"    ├── {C.CYAN}Potential AI code hints added to report{C.RESET}")
        print(f"    └── {C.GREEN}[PASS]{C.RESET} Static check passed.")
        return "[STATUS] PASS" + ai_slop_block

    unverified_identifiers.sort()
    print(f"    └── {C.BLUE}[QUEUE FOR AI]{C.RESET} {C.CYAN}Unverified globals: {', '.join(unverified_identifiers[:15])}{C.RESET}")
    BATCH_LEAK_TRACKER[file_name] = list(unverified_identifiers)
    if lua_suggestions:
        BATCH_BEST_PRACTICE_TRACKER[file_name] = list(lua_suggestions)
    if ai_slop_block:
        BATCH_BEST_PRACTICE_TRACKER[file_name].append(ai_slop_block.lstrip("\n"))

    clean_lines = [line for line in content.splitlines() if line.strip() and not line.strip().startswith("--")]
    pre_notes = ("=== LOCAL BEST PRACTICE FINDINGS ===\n" + "\n".join(lua_suggestions) + "\n\n") if lua_suggestions else ""
    return pre_notes + "=== UNVERIFIED GLOBALS ===\n" + ", ".join(unverified_identifiers) + "\n\n" + "\n".join(clean_lines)
