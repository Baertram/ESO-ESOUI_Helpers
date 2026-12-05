"""
ZIP-Archiv-Strukturprüfung, DDS-Header-Validierung (Dimensionen & DXT3/DXT5-Kompression)
sowie Ollama-LLM-Code-Review mit Chunk-Splitting und ESC-Abbruch.
"""

import concurrent.futures
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zipfile
from collections import defaultdict

if os.name == "nt":
    import msvcrt
else:
    import select

from ollama import Client

from src.esoui_config import (
    AI_NUM_CTX,
    AI_TIMEOUT_SECONDS,
    ALLOWED_DOC_EXTENSIONS,
    ALLOWED_DOC_STEMS,
    ALLOWED_EXTENSIONS,
    ALLOWED_LANGUAGE_PATCH_ROOT_PREFIXES,
    BLOCKED_EXECUTABLE_EXTENSIONS,
    C,
    FORBIDDEN_KEYWORDS,
    FORBIDDEN_OS_JUNK_NAMES,
    MODEL_NAME,
    OLLAMA_HOST,
    print_wrapped_tree_item,
)

try:
    from add_input.esoui_rules_bestpractice import CUSTOM_RULES
except ImportError:
    try:
        from esoui_rules_bestpractice import CUSTOM_RULES
    except ImportError:
        CUSTOM_RULES = ""

client = Client(host=OLLAMA_HOST)
OLLAMA_PREFLIGHT_CACHE = None


def _build_bbcode_zip_list(namelist, flagged_paths, manifest_paths=None, errors_only=False):
    """Builds a nested vBulletin [SIZE="2"][list]...[/list][/SIZE] tree marking flagged items with :mad: and manifests with [MANIFEST]."""
    lb, rb = chr(91), chr(93)
    tree = {}
    flagged_norm = {p.replace("\\", "/").rstrip("/") for p in flagged_paths}
    manifest_norm = {p.replace("\\", "/").rstrip("/") for p in (manifest_paths or set())}
    omitted_clean_files = 0

    for entry in namelist:
        norm = entry.replace("\\", "/").strip("/")
        if not norm:
            continue
        is_entry_file = not entry.endswith("/")
        if errors_only and is_entry_file:
            is_flagged_entry = (norm in flagged_norm) or any(norm.startswith(fp + "/") for fp in flagged_norm)
            if not is_flagged_entry and norm not in manifest_norm:
                omitted_clean_files += 1
                continue
        parts = norm.split("/")
        node = tree
        for idx, part in enumerate(parts):
            is_leaf_file = (idx == len(parts) - 1) and is_entry_file
            if part not in node:
                node[part] = None if is_leaf_file else {}
            elif node[part] is None and not is_leaf_file:
                node[part] = {}
            if not is_leaf_file:
                node = node[part]

    def _prune_empty_dirs(sub_tree):
        for k in list(sub_tree.keys()):
            if isinstance(sub_tree[k], dict):
                _prune_empty_dirs(sub_tree[k])
                if not sub_tree[k]:
                    del sub_tree[k]

    if errors_only:
        _prune_empty_dirs(tree)

    out_lines = [f'{lb}SIZE="2"{rb}{lb}list{rb}']
    mad_smilies_used = [0]
    max_tree_mad_smilies = 49

    def _walk(sub_tree, parent_path=""):
        items = sorted(sub_tree.items(), key=lambda kv: (kv.__getitem__(-1) is None, next(iter(kv)).lower()))
        dds_shown = 0
        dds_truncated = False
        for name, child in items:
            curr_path = f"{parent_path}/{name}" if parent_path else name
            is_bad = (curr_path in flagged_norm) or any(
                curr_path.startswith(fp + "/") for fp in flagged_norm
            )
            if child is None and name.lower().endswith(".dds") and not is_bad:
                dds_shown += 1
                if dds_shown > 1:
                    if not dds_truncated:
                        out_lines.append(f"{lb}*{rb} ...")
                        dds_truncated = True
                    continue

            display_name = f"{name}/" if child is not None else name
            if child is None and curr_path in manifest_norm:
                display_name = f"{display_name} {lb}MANIFEST{rb}"
            if is_bad:
                if mad_smilies_used.__getitem__(0) < max_tree_mad_smilies:
                    mad_smilies_used[0] = mad_smilies_used.__getitem__(0) + 1
                    bad_marker = ":mad:"
                else:
                    bad_marker = f"{lb}!{rb}"
                out_lines.append(f'{lb}*{rb} {lb}color="Red"{rb}{bad_marker} {display_name}{lb}/color{rb}')
            else:
                out_lines.append(f"{lb}*{rb} {display_name}")
            if child is not None:
                out_lines.append(f"{lb}list{rb}")
                _walk(child, curr_path)
                out_lines.append(f"{lb}/list{rb}")

    _walk(tree)
    if omitted_clean_files > 0:
        out_lines.append(f"{lb}*{rb} [i]... ({omitted_clean_files} clean files without critical errors omitted)[/i]")
    out_lines.append(f"{lb}/list{rb}{lb}/SIZE{rb}")
    return "\n".join(out_lines)
def _inspect_dds_header(header_bytes):
    """
    Inspects the first 128..148 bytes of a DDS file.
    Returns (is_valid_dds, width, height, compression_label, is_recommended_dxt3_or_dxt5).
    """
    if not header_bytes or len(header_bytes) < 128:
        return False, 0, 0, "Invalid/Truncated", False
    magic, dw_size, _flags, height, width = struct.unpack("<4sIIII", header_bytes[:20])
    if magic != b"DDS " or dw_size != 124 or width <= 0 or height <= 0:
        return False, 0, 0, "Invalid/Truncated", False

    pf_size, pf_flags, four_cc = struct.unpack("<II4s", header_bytes[76:88])
    if pf_size != 32:
        return False, width, height, "Invalid PixelFormat", False

    has_fourcc = bool(pf_flags & 0x4)
    if has_fourcc:
        if four_cc == b"DXT5":
            return True, width, height, "DXT5", True
        if four_cc == b"DXT3":
            return True, width, height, "DXT3", True
        if four_cc == b"DXT1":
            return True, width, height, "DXT1", False
        if four_cc == b"DX10":
            if len(header_bytes) >= 132:
                dxgi_fmt = struct.unpack("<I", header_bytes[128:132]).__getitem__(0)
                if dxgi_fmt in (77, 78):
                    return True, width, height, "DXT5 (BC3/DX10)", True
                if dxgi_fmt in (74, 75):
                    return True, width, height, "DXT3 (BC2/DX10)", True
                if dxgi_fmt in (71, 72):
                    return True, width, height, "DXT1 (BC1/DX10)", False
                if dxgi_fmt in (98, 99):
                    return True, width, height, "BC7 (DX10)", False
                return True, width, height, f"DX10 (format {dxgi_fmt})", False
            return False, width, height, "Truncated DX10 Header", False
        clean_cc = "".join(chr(b) if 32 <= b < 127 else "?" for b in four_cc).strip() or "Unknown FourCC"
        return True, width, height, clean_cc, False

    return True, width, height, "Uncompressed RGBA/RGB", False


def _check_zip_structure(zip_path, report_data):
    """Inspects all ZIP archive entries and populates report_data['zip_tree_bbcode'] & violations."""
    forbidden_entries = []
    disallowed_by_ext = defaultdict(list)
    dds_textures = []
    dds_invalid_entries = []
    dds_non_recommended_comp = []
    legacy_font_files = []
    non_addon_files = []
    unreferenced_txt_files = []
    flagged_paths = set()
    manifest_paths = set()
    seen_hidden_dirs = set()

    try:
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            all_entries = zip_ref.namelist()
            for entry in all_entries:
                normalized = entry.replace("\\", "/")
                parts = [p for p in normalized.split("/") if p]
                if not parts:
                    continue

                is_dir = normalized.endswith("/")
                base_filename = parts.__getitem__(-1).lower()
                base_stem, entry_ext = os.path.splitext(base_filename)

                hidden_or_os_reason = None
                for idx, part in enumerate(parts):
                    part_lower = part.lower()
                    if (
                        part.startswith(".")
                        or part_lower in FORBIDDEN_OS_JUNK_NAMES
                        or any(kw in part_lower for kw in FORBIDDEN_KEYWORDS)
                    ):
                        if idx < len(parts) - 1 or is_dir:
                            dir_prefix = "/".join(parts[:idx + 1]) + "/"
                            if dir_prefix not in seen_hidden_dirs:
                                seen_hidden_dirs.add(dir_prefix)
                                hidden_or_os_reason = (dir_prefix, "hidden/dev/OS folder")
                        else:
                            hidden_or_os_reason = (normalized, "hidden/OS/dev file")
                        break
                if hidden_or_os_reason:
                    flagged_path, reason_label = hidden_or_os_reason
                    non_addon_files.append((f"{flagged_path} ({reason_label})", True))
                    forbidden_entries.append(flagged_path)
                    continue

                if is_dir:
                    continue

                is_doc_or_license = (base_stem in ALLOWED_DOC_STEMS) or (entry_ext in ALLOWED_DOC_EXTENSIONS)
                if entry_ext == ".dds":
                    try:
                        with zip_ref.open(entry) as dds_fp:
                            dds_hdr = dds_fp.read(148)
                    except Exception:
                        dds_hdr = b""
                    dds_ok, dds_w, dds_h, dds_fmt, dds_comp_ok = _inspect_dds_header(dds_hdr)
                    if not dds_ok:
                        dds_textures.append((normalized, f"invalid/truncated DDS header ({dds_fmt})", True, False))
                        dds_invalid_entries.append(f"{normalized} (invalid/truncated DDS header)")
                        flagged_paths.add(normalized)
                    elif (dds_w % 4 != 0) or (dds_h % 4 != 0):
                        dds_textures.append((normalized, f"{dds_w}x{dds_h}, {dds_fmt} - dds textures' height/width must be divisible by 4", True, False))
                        dds_invalid_entries.append(f"{normalized} ({dds_w}x{dds_h} - dds textures' height/width must be divisible by 4)")
                        flagged_paths.add(normalized)
                    elif not dds_comp_ok:
                        dds_textures.append((normalized, f"{dds_w}x{dds_h}, {dds_fmt} - Best practice: Use DXT5 or DXT3 compression", False, True))
                        dds_non_recommended_comp.append((dds_fmt, normalized, f"{dds_w}x{dds_h}"))
                    else:
                        dds_textures.append((normalized, f"{dds_w}x{dds_h}, {dds_fmt}", False, False))
                elif entry_ext == ".font":
                    legacy_font_files.append(normalized)
                elif is_doc_or_license:
                    pass
                elif entry_ext in BLOCKED_EXECUTABLE_EXTENSIONS:
                    non_addon_files.append((normalized, True))
                elif entry_ext not in ALLOWED_EXTENSIONS:
                    non_addon_files.append((normalized, False))
                elif entry_ext in (".txt", ".addon"):
                    try:
                        text_preview = zip_ref.read(entry).decode("utf-8", errors="ignore")
                        if re.search(r"^\s*##\s*(?:Title|AddOnVersion)\s*:", text_preview, flags=re.MULTILINE | re.IGNORECASE):
                            manifest_paths.add(normalized)
                        elif entry_ext == ".txt":
                            unreferenced_txt_files.append((f"{normalized} (missing '## Title:' / '## AddOnVersion:' manifest tag)", False))
                        else:
                            non_addon_files.append((f"{normalized} (missing '## Title:' / '## AddOnVersion:' manifest tag)", False))
                    except Exception:
                        non_addon_files.append((f"{normalized} (unreadable manifest)", False))

                if not is_doc_or_license and entry_ext not in ALLOWED_EXTENSIONS:
                    disallowed_by_ext[entry_ext].append(normalized)
            if not manifest_paths and unreferenced_txt_files:
                non_addon_files.extend(unreferenced_txt_files)

            if dds_textures:
                has_dds_crit = any(item.__getitem__(2) for item in dds_textures)
                has_dds_bp = any(item.__getitem__(3) for item in dds_textures)
                dds_hdr_col = C.RED if has_dds_crit else (C.YELLOW if has_dds_bp else C.CYAN)
                print(f"    ├── {dds_hdr_col}Textures (.dds) found ({len(dds_textures)}):{C.RESET}")
                for tex_path, tex_info, is_crit_dds, is_bp_dds in sorted(dds_textures, key=lambda x: x.__getitem__(0).lower()):
                    if is_crit_dds:
                        print(f"    │     {C.RED}- [CRITICAL] {tex_path} ({tex_info}){C.RESET}")
                    elif is_bp_dds:
                        print(f"    │     {C.YELLOW}- {tex_path} ({tex_info}){C.RESET}")
                    else:
                        print(f"    │     - {tex_path} ({tex_info})")
            else:
                print("    ├── Textures (.dds): None")

            if legacy_font_files:
                print(f"    ├── {C.YELLOW}Legacy font files (.font) found ({len(legacy_font_files)}) - Best practice: Migrate to slug file:{C.RESET}")
                for fnt in sorted(legacy_font_files):
                    print(f"    │     - {fnt} (Best practice: Migrate to slug file)")
                for fnt in sorted(legacy_font_files):
                    report_data["best_practices"]["Possible action: Please consider migrating the font files to slug files"].append((fnt, None, ""))

            if non_addon_files:
                has_any_critical = any(is_crit for _, is_crit in non_addon_files)
                header_color = C.RED if has_any_critical else C.YELLOW
                print(f"    └── {header_color}Non-addon-relevant / forbidden items found ({len(non_addon_files)}):{C.RESET}")
                for nf, is_crit in sorted(non_addon_files, key=lambda x: x):
                    if is_crit:
                        print_wrapped_tree_item(f"- [CRITICAL] {nf}", color=C.RED)
                    else:
                        print_wrapped_tree_item(f"- {nf}", color=C.YELLOW)
            else:
                print(f"    └── {C.GREEN}Non-addon-relevant / forbidden items: None{C.RESET}")

            for fe in forbidden_entries:
                flagged_paths.add(fe)
            for files in disallowed_by_ext.values():
                for f_item in files:
                    flagged_paths.add(f_item)

            top_level_dirs = set()
            has_lang_patch_files = False
            has_invalid_lang_patch_root = False
            for entry in all_entries:
                norm_e = entry.replace("\\", "/").strip("/")
                if not norm_e:
                    continue
                parts_e = norm_e.split("/")
                first_seg = parts_e.__getitem__(0)
                if first_seg.startswith(".") or first_seg.lower() in FORBIDDEN_OS_JUNK_NAMES:
                    continue
                norm_e_slash = norm_e + ("/" if entry.endswith("/") else "")
                low_e_slash = norm_e_slash.lower()
                is_lang_patch_entry = any(
                    low_e_slash.startswith(pfx) or pfx.startswith(low_e_slash)
                    for pfx in ALLOWED_LANGUAGE_PATCH_ROOT_PREFIXES
                )
                if is_lang_patch_entry:
                    if any(low_e_slash.startswith(pfx) for pfx in ALLOWED_LANGUAGE_PATCH_ROOT_PREFIXES):
                        has_lang_patch_files = True
                    continue
                if "/esoui/lang/" in f"/{low_e_slash}" or "/gamedata/lang/" in f"/{low_e_slash}":
                    has_invalid_lang_patch_root = True
                if len(parts_e) > 1 or entry.endswith("/"):
                    top_level_dirs.add(first_seg)

            zip_manifest_folder_errors = []
            has_wrong_addon_zip = has_invalid_lang_patch_root
            has_multiple_top_dirs = len(top_level_dirs) > 1

            if has_lang_patch_files and not top_level_dirs:
                pass
            elif not top_level_dirs:
                has_wrong_addon_zip = True
            elif manifest_paths:
                for m_path in sorted(manifest_paths):
                    m_parts = m_path.replace("\\", "/").split("/")
                    m_stem, _ = os.path.splitext(m_parts.__getitem__(-1))
                    if len(m_parts) < 2 or m_parts.__getitem__(-2) != m_stem:
                        has_wrong_addon_zip = True
                        break
            else:
                has_wrong_addon_zip = True

            if has_wrong_addon_zip:
                zip_manifest_folder_errors.append(
                    ("Wrong addon zip", "Foldername must match manifest (case-sensitive)")
                )
            if has_multiple_top_dirs:
                zip_manifest_folder_errors.append(
                    ("Check addon zip", "Contains multiple folders: DO NOT OVERWRITE OTHER ADDONS FROM WITHIN YOUR ADDON!")
                )

            report_data["zip_manifest_folder_errors"] = zip_manifest_folder_errors
            report_data["zip_all_entries"] = list(all_entries)
            report_data["zip_flagged_paths"] = set(flagged_paths)
            report_data["zip_manifest_paths"] = set(manifest_paths)
            report_data["zip_tree_bbcode"] = _build_bbcode_zip_list(all_entries, flagged_paths, manifest_paths)

            if forbidden_entries:
                report_data["zip_violations"].append("Hidden, OS-metadata, or development folders/files found")
            for dds_err in dds_invalid_entries:
                report_data["zip_violations"].append(f"Invalid .dds texture: {dds_err}")
            if dds_non_recommended_comp:
                grouped_dds = report_data.setdefault("dds_compression_grouped", defaultdict(list))
                for dds_fmt_lbl, dds_fp, dds_dims in dds_non_recommended_comp:
                    grouped_dds[dds_fmt_lbl].append((dds_fp, dds_dims))
            for ext, files in disallowed_by_ext.items():
                report_data["zip_violations"].append(f"Disallowed file extension '{ext}' found ({len(files)} file(s))")
            for nf, is_crit in non_addon_files:
                if not is_crit:
                    report_data["best_practices"]["Possible action: Non-addon-relevant file"].append((nf, None, ""))
    except Exception as e:
        print(f"    └── {C.RED}[ERROR] Failed to read ZIP structure: {str(e)}{C.RESET}")
        report_data["zip_violations"].append(f"Failed to read ZIP structure: {str(e)}")


def _ensure_ollama_and_model_ready(model_name):
    """Checks if Ollama is installed, starts the server if inactive, and verifies the local model."""
    global OLLAMA_PREFLIGHT_CACHE
    if OLLAMA_PREFLIGHT_CACHE is not None:
        return OLLAMA_PREFLIGHT_CACHE

    print(f"    ├── {C.CYAN}Checking Ollama installation & server status...{C.RESET}")
    ollama_exe = shutil.which("ollama")
    if not ollama_exe and os.name == "nt":
        win_default = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe")
        if os.path.isfile(win_default):
            ollama_exe = win_default

    if not ollama_exe:
        return False, "Ollama is not installed or not found in PATH."

    server_running = False
    try:
        client.list()
        server_running = True
        print(f"    │     {C.GREEN}[OK]{C.RESET} Ollama server is already active.")
    except Exception:
        print(f"    │     {C.YELLOW}⚙ Ollama server is not running. Starting background service...{C.RESET}")
        try:
            creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            subprocess.Popen([ollama_exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creation_flags)
            for _ in range(20):
                time.sleep(0.5)
                try:
                    client.list()
                    server_running = True
                    print(f"    │     {C.GREEN}[OK]{C.RESET} Ollama server started successfully.")
                    break
                except Exception:
                    pass
        except Exception as start_err:
            return False, f"Failed to start Ollama server: {start_err}"

    if not server_running:
        return False, "Ollama server did not respond after startup attempt."

    try:
        models_resp = client.list()
        raw_models = models_resp.get("models", []) if isinstance(models_resp, dict) else getattr(models_resp, "models", [])
        installed_names = set()
        for m in raw_models:
            m_name = m.get("model") or m.get("name") if isinstance(m, dict) else getattr(m, "model", None) or getattr(m, "name", None)
            if m_name:
                installed_names.add(str(m_name))
                if str(m_name).endswith(":latest"):
                    installed_names.add(str(m_name)[:-7])

        target_short = model_name[:-7] if model_name.endswith(":latest") else model_name
        if model_name not in installed_names and target_short not in installed_names:
            return False, f"LLM '{model_name}' is not installed locally (install via: ollama pull {model_name})."
        print(f"    │     {C.GREEN}[OK]{C.RESET} LLM '{model_name}' found locally.")
    except Exception as list_err:
        return False, f"Could not query installed Ollama models: {list_err}"

        OLLAMA_PREFLIGHT_CACHE = (True, "Ready")
    return OLLAMA_PREFLIGHT_CACHE


def _split_large_lua_file_for_ai(rel_path, source_text, max_chars=14000):
    """
    Splits an oversized Lua file at top-level block boundaries ('end' at depth 0)
    so each chunk fits comfortably within Ollama's timeout window without breaking functions.
    Prepends top-level 'local' header declarations as read-only context for parts 2..N.
    """
    if len(source_text) <= max_chars or not rel_path.lower().endswith(".lua"):
        return [(rel_path, source_text)]

    lines = source_text.splitlines()
    header_locals = []
    for ln in lines[:120]:
        s = ln.strip()
        if s.startswith("local ") and not s.startswith("local function"):
            header_locals.append(ln)
    header_ctx = "\n".join(header_locals[:40])

    open_rx = re.compile(r"\b(function|if|for|while|repeat|do)\b")
    close_rx = re.compile(r"\b(end|until)\b")

    chunks = []
    curr_lines = []
    curr_len = 0
    depth = 0

    for ln in lines:
        code_part = re.sub(r"--.*$", "", ln)
        code_part = re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*"', '""', code_part)
        code_part = re.sub(r"'[^'\\]*(?:\\.[^'\\]*)*'", "''", code_part)

        opens = len(open_rx.findall(code_part))
        closes = len(close_rx.findall(code_part))

        curr_lines.append(ln)
        curr_len += len(ln) + 1
        depth = max(0, depth + opens - closes)

        if depth == 0 and curr_len >= max_chars:
            chunks.append("\n".join(curr_lines))
            curr_lines = []
            curr_len = 0

    if curr_lines:
        chunks.append("\n".join(curr_lines))

    if len(chunks) <= 1:
        return [(rel_path, source_text)]

    total_parts = len(chunks)
    result_parts = []
    for idx, chunk_body in enumerate(chunks, 1):
        if idx == 1 or not header_ctx:
            part_payload = f"-- [AI CHUNK {idx}/{total_parts} OF {rel_path}]\n{chunk_body}"
        else:
            part_payload = (
                f"-- [AI CHUNK {idx}/{total_parts} OF {rel_path} - CONTINUATION]\n"
                f"-- [FILE-LEVEL LOCALS CONTEXT START - DO NOT FLAG AS UNUSED]\n"
                f"{header_ctx}\n"
                f"-- [FILE-LEVEL LOCALS CONTEXT END]\n\n"
                f"{chunk_body}"
            )
        result_parts.append((f"{rel_path} (part {idx}/{total_parts})", part_payload))
    return result_parts


def _poll_escape_key_pressed():
    """Returns True if ESC was pressed in the terminal without blocking."""
    try:
        if os.name == "nt":
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if ch == "\x1b":
                    return True
            return False
        if sys.stdin and sys.stdin.isatty():
            ready, _, _ = select.select([sys.stdin], [], [], 0)
            if ready:
                ch = sys.stdin.read(1)
                if ch == "\x1b":
                    return True
    except Exception:
        pass
    return False


def _run_ai_code_review(addon_code_bundle):
    """Reviews queued files sequentially with Ollama and returns parsed AI findings [(rel_path, ai_response)]."""
    ai_findings = []
    if not addon_code_bundle:
        print(f"  {C.GREEN}✔ All files passed local pre-checks. Skipping AI review!{C.RESET}")
        return ai_findings

    ai_ready, status_reason = _ensure_ollama_and_model_ready(MODEL_NAME)
    if not ai_ready:
        print(f"  {C.YELLOW}⚠ AI review skipped: {status_reason} Using RAM tracker fallback...{C.RESET}")
        return ai_findings

    expanded_work_items = []
    for raw_idx, file_block in enumerate(addon_code_bundle, 1):
        lines = file_block.splitlines()
        first_line = next(iter(lines), "")
        orig_rel_path = first_line.replace("### START_FILE:", "").strip() or f"file_{raw_idx}"
        marker = "[SOURCE_CODE]\n"
        end_marker = f"\n### END_FILE: {orig_rel_path}"
        if marker in file_block:
            body_part = file_block.split(marker, 1).__getitem__(1)
            if end_marker in body_part:
                body_part = body_part.split(end_marker, 1).__getitem__(0)
        else:
            body_part = file_block

        parts = _split_large_lua_file_for_ai(orig_rel_path, body_part, max_chars=14000)
        if len(parts) > 1:
            print(
                f"  {C.YELLOW}ℹ Splitting large file {C.BOLD}{orig_rel_path}{C.RESET}{C.YELLOW} "
                f"into {len(parts)} scope-safe chunks to prevent AI timeout.{C.RESET}"
            )
        for display_label, part_code in parts:
            expanded_work_items.append((orig_rel_path, display_label, part_code))

    total_items = len(expanded_work_items)
    print(
        f"\n  {C.BLUE}{C.BOLD}[AI REVIEW] Reviewing {total_items} item(s) with Ollama ({MODEL_NAME}) "
        f"{C.CYAN}(Press ESC anytime to abort AI review){C.BLUE}...{C.RESET}"
    )

    aborted_by_esc = False
    for idx, (orig_rel_path, display_label, part_code) in enumerate(expanded_work_items, 1):
        if aborted_by_esc or _poll_escape_key_pressed():
            print(f"  {C.YELLOW}⏹ AI review aborted by user (ESC). Finalizing report with static results...{C.RESET}")
            break

        print(f"  {C.CYAN}[AI {idx}/{total_items}]{C.RESET} Reviewing {C.BOLD}{display_label}{C.RESET}...")

        review_payload = f"### START_FILE: {display_label}\n\n[SOURCE_CODE]\n{part_code}\n### END_FILE: {display_label}\n"
        prompt = (
            f"You are a strict, silent code reviewer for Elder Scrolls Online addons.\n"
            f"Review the code section below (which may be a numbered part of a larger file) against these rules:\n{CUSTOM_RULES}\n"
            f"IMPORTANT: All .dds texture files (dimensions and compression) are already checked statically by the ZIP analyzer. "
            f"NEVER output any claims or rules about .dds texture dimensions, power-of-two, divisibility, or .dds compression.\n\n"
            f"FILE TO REVIEW:\n\"\"\"\n{review_payload}\n\"\"\"\n\n"
            f"Output ONLY plain text using:\n"
            f"--- [File: {orig_rel_path}] ---\n[STATUS] PASS or FAIL\n"
            f"[CRITICAL VIOLATIONS] None OR itemized list\n"
            f"[BEST PRACTICE SUGGESTIONS] None OR itemized list\n"
        )

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(
            lambda p=prompt: client.generate(
                model=MODEL_NAME,
                prompt=p,
                keep_alive="10m",
                options={"temperature": 0.0, "top_p": 0.1, "num_ctx": AI_NUM_CTX, "num_predict": 1024},
            )
        )
        start_wait = time.perf_counter()
        try:
            while not future.done():
                if _poll_escape_key_pressed():
                    aborted_by_esc = True
                    future.cancel()
                    executor.shutdown(wait=False, cancel_futures=True)
                    break
                if int(time.perf_counter() - start_wait) >= AI_TIMEOUT_SECONDS:
                    future.cancel()
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise TimeoutError("AI review timed out")
                time.sleep(0.1)

            if aborted_by_esc:
                print(f"    └── {C.YELLOW}⏹ AI review aborted by user (ESC). Finalizing report with static results...{C.RESET}")
                break

            response = future.result()
            executor.shutdown(wait=False)
            ai_response = response.get("response", "").strip()
            if "--- [File:" in ai_response and "[STATUS]" in ai_response:
                ai_findings.append((orig_rel_path, ai_response))
        except Exception as e:
            executor.shutdown(wait=False)
            print(f"    └── {C.YELLOW}⚠ AI fallback for {display_label}: {e}{C.RESET}")

    return ai_findings
