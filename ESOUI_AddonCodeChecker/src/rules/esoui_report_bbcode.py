"""
BBCode-Tag-Balancing, Post-Splitting (9.999-Zeichen-Limit), Smilie-Cap
und XSD-Fehlermeldungs-Harmonisierung für ESOUI-Reports.
"""

import re
from collections import defaultdict

from src.esoui_config import ESOUI_COMMENT_MAX_CHARS


def _harmonize_xsd_message(raw_msg):
    """Generically compresses and groups all repetitive libxml2 XSD error strings per XML element."""
    if not raw_msg:
        return ""
    parts = [p.strip() for p in raw_msg.split("|") if p.strip()]
    elem_buckets = defaultdict(lambda: defaultdict(list))
    elem_order = []
    unparsed = []

    rx_elem_attr = re.compile(r"^Element '([^']+)', attribute '([^']+)':\s*(.+)$")
    rx_elem_only = re.compile(r"^Element '([^']+)':\s*(.+)$")
    rx_unexpected_child = re.compile(
        r"^Element '([^']+)': This element is not expected\.(?:\s*Expected is (?:one of )?\(\s*(.+?)\s*\)\.)?$"
    )
    rx_missing_child = re.compile(
        r"^Missing child element\(s\)\.(?:\s*Expected is (?:one of )?\(\s*(.+?)\s*\)\.)?$"
    )
    rx_facet_enum = re.compile(
        r"^\[facet 'enumeration'\] The value '([^']+)' is not an element of the set \{(.+?)\}\.$"
    )
    rx_atomic_type = re.compile(
        r"^'([^']+)' is not a valid value of the atomic type '([^']+)'\.$"
    )

    def _register_elem(el):
        if el not in elem_order:
            elem_order.append(el)

    def _append_unique(lst, val):
        if val and val not in lst:
            lst.append(val)

    def _format_expected_list(raw_exp):
        tokens = [t.strip().strip("'\"") for t in re.split(r"[,|]", raw_exp or "") if t.strip()]
        return ", ".join(f"'{t}'" for t in dict.fromkeys(tokens))

    for part in parts:
        m_ea = rx_elem_attr.match(part)
        if m_ea:
            elem, attr, detail = m_ea.groups()
            _register_elem(elem)
            if detail == f"The attribute '{attr}' is not allowed.":
                _append_unique(elem_buckets[elem]["not_allowed"], attr)
            elif detail == f"The attribute '{attr}' is required but missing.":
                _append_unique(elem_buckets[elem]["missing_req"], attr)
            else:
                m_enum = rx_facet_enum.match(detail)
                m_atom = rx_atomic_type.match(detail)
                if m_enum:
                    bad_val, allowed_set = m_enum.groups()
                    allowed_fmt = _format_expected_list(allowed_set)
                    clean_det = f"attribute '{attr}': Invalid value '{bad_val}' (must be one of {allowed_fmt})."
                elif m_atom:
                    bad_val, type_name = m_atom.groups()
                    clean_det = f"attribute '{attr}': Invalid value '{bad_val}' (expected type '{type_name}')."
                else:
                    clean_det = f"attribute '{attr}': {detail}"
                _append_unique(elem_buckets[elem]["other"], clean_det)
            continue

        m_eo = rx_elem_only.match(part)
        if m_eo:
            elem, detail = m_eo.groups()
            _register_elem(elem)
            m_uc = rx_unexpected_child.match(detail)
            m_mc = rx_missing_child.match(detail)
            if m_uc:
                bad_child, exp_raw = m_uc.groups()
                _append_unique(elem_buckets[elem]["unexpected_children"], bad_child)
                if exp_raw:
                    elem_buckets[elem]["unexpected_expected"] = [_format_expected_list(exp_raw)]
            elif m_mc:
                exp_raw = m_mc.group(1)
                exp_fmt = _format_expected_list(exp_raw) if exp_raw else ""
                msg_mc = f"Missing child element(s) (expected {exp_fmt})." if exp_fmt else "Missing child element(s)."
                _append_unique(elem_buckets[elem]["other"], msg_mc)
            else:
                _append_unique(elem_buckets[elem]["other"], detail)
            continue

        _append_unique(unparsed, part)

    harmonized_parts = []
    for el in elem_order:
        b = elem_buckets[el]
        sub_msgs = []

        na = b.get("not_allowed", [])
        if len(na) == 1:
            sub_msgs.append(f"Attribute '{na.__getitem__(0)}' is not allowed.")
        elif len(na) > 1:
            sub_msgs.append(f"Attributes {', '.join(f'{chr(39)}{a}{chr(39)}' for a in na)} are not allowed.")

        mr = b.get("missing_req", [])
        if len(mr) == 1:
            sub_msgs.append(f"Required attribute '{mr.__getitem__(0)}' is missing.")
        elif len(mr) > 1:
            sub_msgs.append(f"Required attributes {', '.join(f'{chr(39)}{a}{chr(39)}' for a in mr)} are missing.")

        uc = b.get("unexpected_children", [])
        if uc:
            uc_joined = ", ".join(f"'{c}'" for c in uc)
            exp_list = b.get("unexpected_expected", [])
            exp_suffix = f" (expected {exp_list.__getitem__(0)})" if exp_list and exp_list.__getitem__(0) else ""
            sub_msgs.append(f"Unexpected child element(s) {uc_joined}{exp_suffix}.")

        for rest in b.get("other", []):
            sub_msgs.append(rest)

        harmonized_parts.append(f"Element '{el}': {' '.join(sub_msgs)}")

    harmonized_parts.extend(unparsed)
    return " | ".join(harmonized_parts)
def _close_open_bbcode_tags(text_fragment):
    """Returns closing vBulletin tags (in LIFO order) for any still-open formatting/container tags."""
    lb, rb = chr(91), chr(93)
    tag_rx = re.compile(
        rf'{re.escape(lb)}(/?)(b|u|i|s|color|size|font|url|spoiler|list)(?:=[^\]\r\n]+)?{re.escape(rb)}',
        flags=re.IGNORECASE,
    )
    open_stack = []
    for m in tag_rx.finditer(text_fragment):
        is_closing = bool(m.group(1))
        raw_name = m.group(2)
        low_name = raw_name.lower()
        if not is_closing:
            open_stack.append(raw_name)
        else:
            for idx in range(len(open_stack) - 1, -1, -1):
                if open_stack.__getitem__(idx).lower() == low_name:
                    del open_stack[idx:]
                    break
    return "".join(f"{lb}/{tag}{rb}" for tag in reversed(open_stack))


def _strip_dangling_bbcode_prefix(text_fragment):
    """Removes an incomplete trailing '[tag...' fragment if a cut occurred inside a BBCode tag."""
    lb, rb = chr(91), chr(93)
    last_open = text_fragment.rfind(lb)
    if last_open != -1 and text_fragment.find(rb, last_open) == -1:
        return text_fragment[:last_open]
    return text_fragment


def _enforce_report_char_limit(rendered_text, max_chars=ESOUI_COMMENT_MAX_CHARS):
    """Trims oversized [spoiler] bodies first, then falls back to BBCode-balanced truncation with [trunc.]."""
    if len(rendered_text) <= max_chars:
        return rendered_text

    lb, rb = chr(91), chr(93)
    trunc_marker = f"{lb}trunc.{rb}"
    spoiler_rx = re.compile(
        rf'({re.escape(lb)}spoiler{re.escape(rb)}(?:{re.escape(lb)}SIZE="2"{re.escape(rb)})?)(.*?)((?:{re.escape(lb)}/SIZE{re.escape(rb)})?{re.escape(lb)}/spoiler{re.escape(rb)})',
        flags=re.DOTALL,
    )

    def _shrink_spoilers(text_in, max_body_len):
        def _repl(m):
            head, body, tail = m.group(1), m.group(2), m.group(3)
            if len(body) <= max_body_len:
                return m.group(0)
            budget = max(0, max_body_len - len(trunc_marker) - 1)
            cut = _strip_dangling_bbcode_prefix(body[:budget]).rstrip()
            closing_tags = _close_open_bbcode_tags(cut)
            while closing_tags and len(cut) + 1 + len(trunc_marker) + len(closing_tags) > max_body_len and cut:
                trim_step = max(1, (len(cut) + 1 + len(trunc_marker) + len(closing_tags)) - max_body_len)
                cut = _strip_dangling_bbcode_prefix(cut[:max(0, len(cut) - trim_step)]).rstrip()
                closing_tags = _close_open_bbcode_tags(cut)
            return f"{head}{cut} {trunc_marker}{closing_tags}{tail}"
        return spoiler_rx.sub(_repl, text_in)

    candidate = rendered_text
    for body_cap in (600, 250, 100, 40):
        candidate = _shrink_spoilers(candidate, body_cap)
        if len(candidate) <= max_chars:
            return candidate

    keep_len = max(0, max_chars - len(trunc_marker) - 4)
    cut_text = _strip_dangling_bbcode_prefix(candidate[:keep_len])
    if "\n" in cut_text:
        cut_text = cut_text.rsplit("\n", 1).__getitem__(0)
    cut_text = _strip_dangling_bbcode_prefix(cut_text).rstrip()
    closing_tags = _close_open_bbcode_tags(cut_text)
    suffix = f"\n{trunc_marker}{closing_tags}\n"
    while len(cut_text) + len(suffix) > max_chars and cut_text:
        if "\n" in cut_text:
            cut_text = cut_text.rsplit("\n", 1).__getitem__(0).rstrip()
        else:
            cut_text = cut_text[:max(0, max_chars - len(suffix))].rstrip()
        cut_text = _strip_dangling_bbcode_prefix(cut_text).rstrip()
        closing_tags = _close_open_bbcode_tags(cut_text)
        suffix = f"\n{trunc_marker}{closing_tags}\n"
    return cut_text + suffix


def _cap_report_smilies(rendered_text, max_smilies=50):
    """Ensures no more than max_smilies vBulletin smilies (:mad:, :cool:, etc.) appear in a single report."""
    lb, rb = chr(91), chr(93)
    smilie_rx = re.compile(r':(?:mad|cool|rolleyes|confused|eek|redface|biggrin|wink|tongue|frown|smile):', flags=re.IGNORECASE)
    seen = [0]

    def _repl(m):
        seen[0] = seen.__getitem__(0) + 1
        if seen.__getitem__(0) <= max_smilies:
            return m.group(0)
        return f"{lb}!{rb}"

    return smilie_rx.sub(_repl, rendered_text)
def _get_open_bbcode_tag_stack(text_fragment):
    """Returns list of open vBulletin tags (preserving original tag + attribute, e.g. 'SIZE=\"2\"') in open order."""
    lb, rb = chr(91), chr(93)
    tag_rx = re.compile(
        rf'{re.escape(lb)}(/?)((?:b|u|i|s|color|size|font|url|spoiler|list)(?:=[^\]\r\n]+)?){re.escape(rb)}',
        flags=re.IGNORECASE,
    )
    open_stack = []
    for m in tag_rx.finditer(text_fragment):
        is_closing = bool(m.group(1))
        full_tag = m.group(2)
        base_low = full_tag.split("=", 1).__getitem__(0).lower()
        if not is_closing:
            open_stack.append(full_tag)
        else:
            for idx in range(len(open_stack) - 1, -1, -1):
                if open_stack.__getitem__(idx).split("=", 1).__getitem__(0).lower() == base_low:
                    del open_stack[idx:]
                    break
    return open_stack


def _split_bbcode_report_into_posts(full_text, zip_name, timestamp_str, max_chars=ESOUI_COMMENT_MAX_CHARS):
    """
    Splits an oversized BBCode report cleanly on line boundaries into multiple valid vBulletin posts
    (each <= max_chars and <= 50 smilies), closing open BBCode tags at the end of each post and
    re-opening them at the start of the next post so nothing is ever lost with [trunc.].
    """
    lb, rb = chr(91), chr(93)
    capped_full = _cap_report_smilies(full_text, max_smilies=50)
    if len(capped_full) <= max_chars:
        return [capped_full]

    lines = full_text.splitlines()
    raw_chunks = []
    curr_lines = []

    def _part_header(part_idx):
        return (
            f'{lb}b{rb}{lb}u{rb}{lb}color="RoyalBlue"{rb}Addon check - report results (Part {part_idx}){lb}/color{rb}{lb}/u{rb}{lb}/b{rb}\n'
            f'{lb}b{rb}ANALYSIS FOR{lb}/b{rb}: {zip_name} ({timestamp_str})\n\n'
        )

    footer_reserve = len(f"\n\n{lb}i{rb}(Continued in Part 99/99...){lb}/i{rb}\n") + 8
    for ln in lines:
        part_num = len(raw_chunks) + 1
        header_overhead = len(_part_header(part_num + 10)) if part_num > 1 else 0
        prospective_text = "\n".join(curr_lines + [ln])
        open_tags_after = _get_open_bbcode_tag_stack(prospective_text)
        closing_after = "".join(f"{lb}/{t.split('=', 1).__getitem__(0)}{rb}" for t in reversed(open_tags_after))
        total_if_added = header_overhead + footer_reserve + len(prospective_text) + len(closing_after) + 4

        if curr_lines and total_if_added > max_chars:
            chunk_body = "\n".join(curr_lines).rstrip()
            open_at_break = _get_open_bbcode_tag_stack(chunk_body)
            close_seq = "".join(f"{lb}/{t.split('=', 1).__getitem__(0)}{rb}" for t in reversed(open_at_break))
            if close_seq:
                chunk_body = chunk_body + close_seq
            raw_chunks.append(chunk_body)
            reopen_prefix = "".join(f"{lb}{t}{rb}" for t in open_at_break)
            curr_lines = [reopen_prefix + ln] if reopen_prefix else [ln]
        else:
            curr_lines.append(ln)

    if curr_lines:
        final_body = "\n".join(curr_lines).rstrip()
        open_end = _get_open_bbcode_tag_stack(final_body)
        if open_end:
            final_body += "".join(f"{lb}/{t.split('=', 1).__getitem__(0)}{rb}" for t in reversed(open_end))
        raw_chunks.append(final_body)

    total_parts = len(raw_chunks)
    final_posts = []
    for idx, body_txt in enumerate(raw_chunks, 1):
        if idx == 1:
            post_txt = body_txt + f"\n\n{lb}i{rb}(Continued in Part 2/{total_parts}...){lb}/i{rb}\n"
        else:
            hdr = (
                f'{lb}b{rb}{lb}u{rb}{lb}color="RoyalBlue"{rb}Addon check - report results (Part {idx}/{total_parts}){lb}/color{rb}{lb}/u{rb}{lb}/b{rb}\n'
                f'{lb}b{rb}ANALYSIS FOR{lb}/b{rb}: {zip_name} ({timestamp_str})\n\n'
            )
            footer = f"\n\n{lb}i{rb}(Continued in Part {idx + 1}/{total_parts}...){lb}/i{rb}\n" if idx < total_parts else "\n"
            post_txt = hdr + body_txt + footer
        post_txt = _cap_report_smilies(post_txt, max_smilies=50)
        if len(post_txt) > max_chars:
            post_txt = _cap_report_smilies(_enforce_report_char_limit(post_txt, max_chars), max_smilies=50)
        final_posts.append(post_txt)

    return final_posts
