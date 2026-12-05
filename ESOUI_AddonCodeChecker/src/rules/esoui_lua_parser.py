"""
Zustandsfreier Lua-Lexer (Kommentar-/String-Stripping mit Zeilenerhalt),
Argument-/Klammer-Splitter, Funktionsbody-Extraktor, Lexical-Scope-Builder
und gemeinsamer XML-Inline-Script-Extraktor.
"""

import functools
import re
from collections import defaultdict

XML_INLINE_SCRIPT_TAG_RX = re.compile(
    r"<(On[A-Za-z0-9_]+|UpdateFunction|EasingFunction|Callback|Down|Up)\b[^>]*>(.*?)</\1>",
    flags=re.DOTALL,
)


def extract_xml_script_blocks(xml_content):
    """Yields (tag_name, script_text, body_start_offset) for all inline Lua handler blocks in XML."""
    if not xml_content:
        return
    for m in XML_INLINE_SCRIPT_TAG_RX.finditer(xml_content):
        yield str(m.group(1)), str(m.group(2) or ""), m.start(2)


@functools.lru_cache(maxsize=64)
def strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False):
    """Single-pass Lua lexer stripping comments and optionally strings while keeping line numbers."""
    if not isinstance(content, str) or not content:
        return ""

    content = content.lstrip("\ufeff")
    out = []
    n = len(content)
    i = 0

    def _match_long_bracket(pos):
        if pos >= n or content.__getitem__(pos) != "[":
            return None
        j = pos + 1
        while j < n and content.__getitem__(j) == "=":
            j += 1
        if j < n and content.__getitem__(j) == "[":
            return j - (pos + 1), j + 1
        return None

    while i < n:
        ch = content.__getitem__(i)
        if ch == "-" and i + 1 < n and content.__getitem__(i + 1) == "-":
            lb = _match_long_bracket(i + 2)
            if lb is not None:
                eq_count, body_start = lb
                close_seq = "]" + ("=" * eq_count) + "]"
                end_pos = content.find(close_seq, body_start)
                if end_pos == -1:
                    out.append("\n" * content[i:].count("\n"))
                    break
                end_pos += len(close_seq)
                out.append("\n" * content[i:end_pos].count("\n"))
                i = end_pos
                continue
            nl_pos = content.find("\n", i + 2)
            if nl_pos == -1:
                break
            out.append("\n")
            i = nl_pos + 1
            continue

        if ch == "[":
            lb = _match_long_bracket(i)
            if lb is not None:
                eq_count, body_start = lb
                close_seq = "]" + ("=" * eq_count) + "]"
                end_pos = content.find(close_seq, body_start)
                if end_pos == -1:
                    out.append(content[i:] if keep_strings else ('""' + "\n" * content[i:].count("\n")))
                    break
                end_pos += len(close_seq)
                out.append(content[i:end_pos] if keep_strings else ('""' + "\n" * content[i:end_pos].count("\n")))
                i = end_pos
                continue

        if ch in ('"', "'"):
            quote = ch
            j = i + 1
            while j < n:
                c = content.__getitem__(j)
                if c == "\\":
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                if c == "\n":
                    break
                j += 1
            segment = content[i:j]
            out.append(segment if keep_strings else (quote + quote + "\n" * segment.count("\n")))
            i = j
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def strip_lua_comments_preserve_lines(content):
    """Strips Lua single-line and long-bracket comments while preserving string literals and line numbers."""
    return strip_lua_comments_and_strings_preserve_lines(content, keep_strings=True)


def strip_lua_strings_preserve_lines(content):
    """Strips Lua comments and replaces string literals with empty quotes while preserving line numbers."""
    return strip_lua_comments_and_strings_preserve_lines(content, keep_strings=False)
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
    if open_paren_pos >= n or text.__getitem__(open_paren_pos) != "(":
        return None, -1
    depth = 0
    in_quote = None
    esc = False
    for idx in range(open_paren_pos, n):
        ch = text.__getitem__(idx)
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
      3) Table-literal fields 'Name = function(...)' and '["Name"] = function(...)'
    Returns dict mapping full_name & short_name -> (params_list, body_text, start_line_no, end_line_no).
    """
    defs = {}
    if not clean_lua:
        return defs

    code_no_str = strip_lua_strings_preserve_lines(clean_lua)
    table_ranges = []
    tbl_rx = re.compile(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*\{")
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

    for fm in re.finditer(r"\b(?:local\s+)?function\s+([A-Za-z_][A-Za-z0-9_.:]*)\s*\(", code_no_str):
        full_fn = fm.group(1)
        params, body = _extract_lua_function_body_from_offset(code_no_str, fm.start())
        if ":" in full_fn and "self" not in params:
            params = ["self"] + list(params)
        start_ln = code_no_str.count("\n", 0, fm.start()) + 1
        end_ln = start_ln + body.count("\n")
        _store_def(full_fn, params, body, start_ln, end_ln)

    for fm2 in re.finditer(r"\b(?:local\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*function\s*\(", code_no_str):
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


def _extract_multiline_local_decls(code_only):
    """Extracts (end_line_idx, var_names_list) for single-line, semicolon-chained, and multi-line local declarations."""
    lines = code_only.splitlines()
    results = list()
    idx = 0
    total = len(lines)
    start_rx = re.compile(r"\blocal\s+(?!function\b)")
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
                m_assign = re.search(r"(?<![=!<>~])=(?!=)", stmt_seg)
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
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tok.strip()) and tok.strip() != "function"
            ]
            if var_names:
                results.append((cur_idx, var_names))
        idx = max_cur_idx + 1
    return results


def _collect_lua_local_identifiers(code_only):
    """Collects local variables, function parameters, and loop variables in a Lua file."""
    file_locals = set(re.findall(r"\blocal\s+function\s+([A-Za-z_][A-Za-z0-9_]*)", code_only))
    for _, var_names in _extract_multiline_local_decls(code_only):
        file_locals.update(var_names)
    for param_list in re.findall(r"\bfunction(?:\s+[A-Za-z_][A-Za-z0-9_.:]*)?\s*\(([^)]*)\)", code_only):
        for param in param_list.split(","):
            clean_p = param.strip()
            if clean_p and clean_p != "...":
                file_locals.add(clean_p)
    for loop_vars in re.findall(r"\bfor\s+([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)\s+(?:in|=)", code_only):
        for lv in loop_vars.split(","):
            clean_lv = lv.strip()
            if clean_lv:
                file_locals.add(clean_lv)
    return file_locals


def _build_line_local_scopes(code_only):
    """Computes per-line active sets of valid local variables, loop variables, and function parameters."""
    lines = code_only.splitlines()
    active_scopes = [set()]
    line_scopes = []
    block_rx = re.compile(r"\b(function|if|for|while|repeat|do)\b|\b(end|until)\b")

    func_params_by_start_line = defaultdict(list)
    for m_fn in re.finditer(r"\bfunction(?:\s+[A-Za-z_][A-Za-z0-9_.:]*)?\s*\(", code_only):
        open_paren_pos = m_fn.end() - 1
        params_raw, _ = _extract_balanced_call_args(code_only, open_paren_pos)
        if params_raw is not None:
            start_ln_idx = code_only.count("\n", 0, m_fn.start())
            params = {p.strip() for p in params_raw.split(",") if p.strip() and p.strip() not in ("...", "_")}
            func_params_by_start_line[start_ln_idx].append(params)

    multiline_decls_by_end = defaultdict(list)
    for end_i, v_list in _extract_multiline_local_decls(code_only):
        multiline_decls_by_end[end_i].append((end_i, v_list))

    for line_idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("local function "):
            m_lf = re.match(r"^local\s+function\s+([A-Za-z_][A-Za-z0-9_]*)", stripped)
            if m_lf:
                active_scopes.__getitem__(-1).add(m_lf.group(1))
        for params in func_params_by_start_line.get(line_idx, ()):
            active_scopes.append(set(params))
        m_for = re.match(r"^for\s+([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)\s+(?:in|=)\b", stripped)
        if m_for:
            active_scopes.append({v.strip() for v in m_for.group(1).split(",") if v.strip()})
        line_scopes.append(set().union(*active_scopes))
        for _decl_end_idx, decl_vars in multiline_decls_by_end.get(line_idx, ()):
            for clean_v in decl_vars:
                active_scopes.__getitem__(-1).add(clean_v)
                line_scopes.__getitem__(-1).add(clean_v)
        for bm in block_rx.finditer(line):
            b_open, b_close = bm.groups()
            if b_open in ("if", "while", "repeat", "do"):
                active_scopes.append(set())
            elif b_close in ("end", "until") and len(active_scopes) > 1:
                active_scopes.pop()

    return line_scopes
