"""
SavedVariables-Validierung (Manifest-Abgleich, Server-Trennung, fremde SVs)
sowie Schutz vor direkten Mutationen fremder Addon-Tabellen und ZOs-Singletons.
"""

import os
import re
from collections import defaultdict

from src.esoui_config import LUA_KEYWORDS, LUA_STD_LIBS
from src.esoui_ram_index import ESOUI_RAM_DICTIONARY, ESOUI_UNDOCUMENTED_SET
from src.rules.esoui_lua_parser import (
    _collect_lua_local_identifiers,
    _extract_all_lua_function_defs,
    _extract_balanced_call_args,
    _extract_lua_function_body_from_offset,
    _split_top_level_lua_args,
    strip_lua_comments_preserve_lines,
    strip_lua_strings_preserve_lines,
)
from src.rules.esoui_zos_rules import detect_zos_object_overrides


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


def _check_lua_saved_variables(
    file_name,
    content,
    raw_lines,
    addon_ctx,
    lua_issues,
    lua_suggestions,
    resolve_owning_addon_fn,
    collect_string_symbols_fn,
    resolve_string_expr_fn,
):
    """Validates ZO_SavedVars:New* usage, manifest SavedVariables matching, foreign SV mutations, and server separation."""
    clean_code = strip_lua_comments_preserve_lines(content)
    norm_fn = (file_name or "").replace("\\", "/")
    manifest_svs = _resolve_manifest_saved_variables_for_file(norm_fn, addon_ctx)
    owning_stem = resolve_owning_addon_fn(norm_fn, addon_ctx)
    str_consts = dict((addon_ctx or {}).get("string_symbols") or {})
    str_consts.update(
        collect_string_symbols_fn(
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
            resolved_sv = resolve_string_expr_fn(first_arg, str_consts)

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

    unreached_info = (addon_ctx or {}).get("unreached_event_callbacks")
    reachable_spans_map = (
        unreached_info.get("reachable_spans")
        if isinstance(unreached_info, dict) and "reachable_spans" in unreached_info
        else None
    )
    all_func_spans = list(func_spans)
    for m_anon in re.finditer(r"\bfunction\s*\(", clean_code):
        _, anon_body = _extract_lua_function_body_from_offset(clean_code, m_anon.start())
        s_ln = clean_code.count("\n", 0, m_anon.start()) + 1
        e_ln = s_ln + anon_body.count("\n")
        all_func_spans.append((s_ln, e_ln))

    for ln, method_name, args, orig, _lhs, _is_loc in sv_calls:
        first_arg = next(iter(args)).strip() if args else ""
        resolved_sv = resolve_string_expr_fn(first_arg, str_consts) if first_arg else None
        if resolved_sv is None or resolved_sv in foreign_sv_new_calls:
            continue
        if reachable_spans_map is not None:
            file_reachable = reachable_spans_map.get(norm_fn, ())
            is_valid_sv_scope = any(s_ln <= ln <= e_ln for s_ln, e_ln in file_reachable)
        else:
            is_valid_sv_scope = any(s_ln <= ln <= e_ln for s_ln, e_ln in all_func_spans)
        if not is_valid_sv_scope:
            lua_issues.append(
                f"SavedVariables::SV accessed/initialized outside EVENT_ADD_ON_LOADED (may still be nil) (line {ln}): (-- {orig})"
            )

    if not manifest_svs or any(re.search(r"\b" + re.escape(sym) + r"\b", clean_code) for sym in aware_syms):
        return

    for sv_name in sorted(manifest_svs):
        if sv_name in initialized_sv_tables:
            continue
        esc_sv = re.escape(sv_name)
        m_acc = re.compile(
            rf"""(?:\b{esc_sv}\s*(?:\[|\.)|\b_G\s*\[\s*["']{esc_sv}["']\s*\]\s*(?:\[|\.|=))"""
        ).search(clean_code)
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

    for ov_ln, ov_orig in detect_zos_object_overrides(clean_code, code_no_str, raw_lines):
        lua_issues.append(
            f"Overriding global ESO function: Use ZO_PreHook / ZO_PostHook / SecurePostHook instead (line {ov_ln}): (-- {ov_orig})"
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
    func_override_rx = re.compile(rf"\bfunction\s+({roots_alt})\s*[.:]\s*[A-Za-z_][A-Za-z0-9_]*\s*\(")
    g_bracket_assign_rx = re.compile(
        r"""_G\s*\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\](?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*|\s*\[[^\]]+\])*\s*=(?!=)"""
    )

    hit_lines = set()
    for idx, line in enumerate(lines, 1):
        for rx in (field_assign_rx, func_override_rx):
            if rx.search(line):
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
