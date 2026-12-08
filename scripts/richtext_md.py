#!/usr/bin/env python3
"""Markdown -> Feishu native RichText (POST, type=2) builder for larkx_watch.py.

Converts common Markdown syntax (headings, bold, italic, strikethrough, inline code,
fenced code blocks, unordered/ordered lists, blockquotes, horizontal rules, links)
into Feishu's native PutMessageRequest(type=2, POST) RichText protobuf tree.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

# Tag constants from larkx.proto.proto_pb2.RichTextElement.Tag
TAG_TEXT = 1
TAG_P = 3
TAG_AT = 5
TAG_A = 6
TAG_H1 = 23
TAG_H2 = 24
TAG_H3 = 25
TAG_UL = 26
TAG_OL = 27
TAG_LI = 28
TAG_QUOTE = 29
TAG_CODE = 30
TAG_CODE_BLOCK = 31
TAG_HR = 32

_RICH_DETECT_PATTERNS = [
    re.compile(r"(?m)^\s{0,3}#{1,6}\s+\S"),          # headings (H1-H6)
    re.compile(r"(?m)^\s*```"),                       # fenced code block
    re.compile(r"(?m)^\s*[-*•]\s+\S"),                # unordered list
    re.compile(r"(?m)^\s*\d+\.\s+\S"),                # ordered list
    re.compile(r"(?m)^\s*>\s+\S"),                    # blockquote
    re.compile(r"(?m)^\s*([-*_])\1{2,}\s*$"),         # horizontal rule
    re.compile(r"(?m)^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$"),  # markdown table
    re.compile(r"\*\*[^*\n]+\*\*"),                   # bold
    re.compile(r"`[^`\n]+`"),                         # inline code
    re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)"),  # markdown link
]

_INLINE_TOKEN_RE = re.compile(
    r"(`[^`\n]+`)"                                    # 1: inline code
    r"|(\*\*[^*\n]+\*\*)"                             # 2: bold
    r"|(~~[^~\n]+~~)"                                 # 3: strikethrough
    r"|(\[[^\]\n]+\]\(https?://[^)\s]+\))"            # 4: markdown link
    r"|((?<!\*)\*[^*\n]+\*(?!\*))"                    # 5: italic
)

_LINK_RE = re.compile(r"^\[([^\]\n]+)\]\((https?://[^)\s]+)\)$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
_UL_RE = re.compile(r"^(\s*)[-*•]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_HR_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_FENCE_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _split_table_row(line: str) -> List[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _format_table_as_items(headers: List[str], rows: List[List[str]]) -> List[str]:
    items: List[str] = []
    for row in rows:
        if not any(c.strip() for c in row):
            continue
        padded = row + [""] * max(0, len(headers) - len(row))
        first = padded[0].strip() if padded else ""
        if first and not (first.startswith("**") and first.endswith("**")):
            first_fmt = f"**{first}**"
        else:
            first_fmt = first
        rest_parts: List[str] = []
        for idx in range(1, max(len(headers), len(padded))):
            val = padded[idx].strip() if idx < len(padded) else ""
            if not val:
                continue
            hdr = headers[idx].strip() if idx < len(headers) else ""
            if hdr and len(headers) > 2:
                rest_parts.append(f"{hdr}：{val}")
            else:
                rest_parts.append(val)
        if first_fmt and rest_parts:
            items.append(f"{first_fmt}：{' ｜ '.join(rest_parts)}")
        elif first_fmt:
            items.append(first_fmt)
        elif rest_parts:
            items.append(" ｜ ".join(rest_parts))
    return items


def has_rich_markdown(text: str, title: Optional[str] = None) -> bool:
    """Return True if text/title should be sent as Feishu native POST RichText."""
    if title and title.strip():
        return True
    if not text:
        return False
    return any(p.search(text) for p in _RICH_DETECT_PATTERNS)


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _encode_pb_str(field_num: int, value: str) -> bytes:
    raw = value.encode("utf-8")
    tag = (field_num << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(raw)) + raw


def _encode_anchor_property(href: str, text_content: str) -> bytes:
    # Feishu AnchorProperty: 1 = href (string), 2 = content (string), 3 = textContent (string)
    return _encode_pb_str(1, href) + _encode_pb_str(2, text_content) + _encode_pb_str(3, text_content)


def _encode_code_block_property(code_text: str) -> bytes:
    # Feishu CodeBlockProperty: 2 = content (string)
    return _encode_pb_str(2, code_text)


def _strip_markdown_inline(text: str) -> str:
    """Produce clean plain text for innerText / notifications."""
    out = text
    out = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", out)
    out = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", out)
    out = re.sub(r"~~([^~\n]+)~~", r"\1", out)
    out = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", out)
    out = re.sub(r"`([^`\n]+)`", r"\1", out)
    return out


class _RichTextBuilder:
    def __init__(self, proto_mod: Any, cid_fn: Callable[[], str], rich_text_msg: Any):
        self.P = proto_mod
        self.cid_fn = cid_fn
        self.rt = rich_text_msg
        self.plain_lines: List[str] = []

    def _new_id(self) -> str:
        return str(self.cid_fn())

    def _add_elem(
        self,
        tag: int,
        prop_bytes: Optional[bytes] = None,
        style: Optional[Dict[str, str]] = None,
        child_ids: Optional[List[str]] = None,
    ) -> str:
        eid = self._new_id()
        el = self.rt.elements.dictionary[eid]
        el.tag = tag
        # Feishu server requires `property` to be explicitly present on every
        # RichTextElement (even empty bytes b"" on container nodes like P/UL/LI/H1-H3).
        el.property = prop_bytes if prop_bytes is not None else b""
        if style:
            for k, v in style.items():
                el.style[k] = v
        if child_ids:
            el.childIds.extend(child_ids)
        return eid

    def add_text(self, content: str, style: Optional[Dict[str, str]] = None) -> str:
        tp = self.P.TextProperty()
        tp.content = content
        return self._add_elem(TAG_TEXT, prop_bytes=tp.SerializeToString(), style=style)

    def add_inline_code(self, code_text: str) -> str:
        # Represent inline code as CODE(30) wrapping a TEXT(1) leaf
        # (and also set TextProperty on TEXT leaf so both Feishu client and decoders read it cleanly)
        child_id = self.add_text(code_text)
        return self._add_elem(TAG_CODE, child_ids=[child_id])

    def add_link(self, label: str, href: str) -> str:
        eid = self._add_elem(TAG_A, prop_bytes=_encode_anchor_property(href, label))
        self.rt.anchorIds.append(eid)
        return eid

    def add_at(self, user_id: str, name: str) -> str:
        ap = self.P.AtProperty()
        ap.userId = str(user_id)
        display = str(name or "").strip()
        if not display:
            display = f"@{user_id}"
        elif not display.startswith("@"):
            display = f"@{display}"
        ap.content = display
        eid = self._add_elem(TAG_AT, prop_bytes=ap.SerializeToString())
        self.rt.atIds.append(eid)
        return eid

    def _add_styled_text_with_code(self, content: str, style: Dict[str, str]) -> List[str]:
        """Emit styled text while cleanly unwrapping any nested `inline code`."""
        parts = re.split(r"(`[^`\n]+`)", content)
        out: List[str] = []
        for part in parts:
            if not part:
                continue
            if len(part) >= 2 and part.startswith("`") and part.endswith("`"):
                inner = part[1:-1]
                child_id = self.add_text(inner, style=style)
                out.append(self._add_elem(TAG_CODE, child_ids=[child_id]))
            else:
                out.append(self.add_text(part, style=style))
        return out or [self.add_text("", style=style)]

    def parse_inline(self, line: str) -> List[str]:
        """Parse inline markdown tokens into a list of element IDs."""
        if not line:
            return [self.add_text("")]
        ids: List[str] = []
        pos = 0
        for m in _INLINE_TOKEN_RE.finditer(line):
            if m.start() > pos:
                ids.append(self.add_text(line[pos : m.start()]))
            tok = m.group(0)
            if m.group(1):  # `code`
                ids.append(self.add_inline_code(tok[1:-1]))
            elif m.group(2):  # **bold**
                ids.extend(self._add_styled_text_with_code(tok[2:-2], style={"fontWeight": "bold"}))
            elif m.group(3):  # ~~strike~~
                ids.extend(self._add_styled_text_with_code(tok[2:-2], style={"textDecoration": "lineThrough"}))
            elif m.group(4):  # [label](url)
                lm = _LINK_RE.match(tok)
                if lm:
                    ids.append(self.add_link(lm.group(1), lm.group(2)))
                else:
                    ids.append(self.add_text(tok))
            elif m.group(5):  # *italic*
                ids.extend(self._add_styled_text_with_code(tok[1:-1], style={"fontStyle": "italic"}))
            pos = m.end()
        if pos < len(line):
            ids.append(self.add_text(line[pos:]))
        return ids or [self.add_text("")]

    def add_paragraph(self, line: str) -> str:
        children = self.parse_inline(line)
        self.plain_lines.append(_strip_markdown_inline(line))
        return self._add_elem(TAG_P, child_ids=children)

    def add_heading(self, level: int, text: str) -> str:
        tag = {1: TAG_H1, 2: TAG_H2, 3: TAG_H3}.get(level, TAG_H3)
        children = self.parse_inline(text)
        self.plain_lines.append(_strip_markdown_inline(text))
        return self._add_elem(tag, child_ids=children)

    def add_list(self, ordered: bool, items: List[str]) -> str:
        li_ids: List[str] = []
        for idx, item in enumerate(items, 1):
            children = self.parse_inline(item)
            li_ids.append(self._add_elem(TAG_LI, child_ids=children))
            prefix = f"{idx}. " if ordered else "• "
            self.plain_lines.append(prefix + _strip_markdown_inline(item))
        return self._add_elem(TAG_OL if ordered else TAG_UL, child_ids=li_ids)

    def add_quote(self, lines: List[str]) -> str:
        p_ids: List[str] = []
        for ln in lines:
            children = self.parse_inline(ln)
            p_ids.append(self._add_elem(TAG_P, child_ids=children))
            self.plain_lines.append("> " + _strip_markdown_inline(ln))
        return self._add_elem(TAG_QUOTE, child_ids=p_ids)

    def add_code_block(self, code_lines: List[str], lang: str = "") -> str:
        code_text = "\n".join(code_lines)
        child_id = self.add_text(code_text)
        self.plain_lines.append(code_text)
        return self._add_elem(
            TAG_CODE_BLOCK,
            prop_bytes=_encode_code_block_property(code_text),
            child_ids=[child_id],
        )

    def add_hr(self) -> str:
        self.plain_lines.append("---")
        return self._add_elem(TAG_HR)


def _strip_leading_plain_mentions(text: str, mentions: List[Dict[str, str]]) -> str:
    """Strip duplicate leading plain-text '@Name' tokens that will be emitted as native AT elements."""
    out = text
    for m in mentions:
        name = str(m.get("name") or "").strip().lstrip("@")
        if not name:
            continue
        pattern = re.compile(r"^\s*@" + re.escape(name) + r"(?:[\s,，:：]+)?")
        out = pattern.sub("", out, count=1)
    return out


def build_post_richtext(
    proto_mod: Any,
    cid_fn: Callable[[], str],
    pm_content: Any,
    markdown_text: str,
    title: Optional[str] = None,
    mentions: Optional[List[Dict[str, str]]] = None,
) -> str:
    """Populate pm_content (PutMessageRequest.content) with native Feishu POST RichText.

    Returns the plain-text innerText summary.
    """
    if title:
        pm_content.title = str(title).strip()

    clean_mentions: List[Dict[str, str]] = [
        {"user_id": str(m["user_id"]).strip(), "name": str(m.get("name") or "").strip()}
        for m in (mentions or [])
        if m and str(m.get("user_id") or "").strip()
    ]
    if clean_mentions:
        markdown_text = _strip_leading_plain_mentions(markdown_text, clean_mentions)

    b = _RichTextBuilder(proto_mod, cid_fn, pm_content.richText)
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    top_ids: List[str] = []

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]

        # Skip blank lines (blocks already have visual spacing; keep single spacer only if needed)
        if not line.strip():
            i += 1
            continue

        # Fenced code block ```...```
        fm = _FENCE_RE.match(line)
        if fm:
            lang = fm.group(1) or ""
            code_lines: List[str] = []
            i += 1
            while i < n and not _FENCE_RE.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing ```
            top_ids.append(b.add_code_block(code_lines, lang=lang))
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            top_ids.append(b.add_hr())
            i += 1
            continue

        # Heading # / ## / ###
        hm = _HEADING_RE.match(line)
        if hm:
            top_ids.append(b.add_heading(len(hm.group(1)), hm.group(2).strip()))
            i += 1
            continue

        # Blockquote > ...
        qm = _QUOTE_RE.match(line)
        if qm:
            q_lines: List[str] = []
            while i < n:
                m2 = _QUOTE_RE.match(lines[i])
                if not m2:
                    break
                q_lines.append(m2.group(1).strip())
                i += 1
            top_ids.append(b.add_quote(q_lines))
            continue

        # Markdown table (header | sep | rows...) -> native unordered list
        if "|" in line and (i + 1) < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: List[List[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(_split_table_row(lines[i]))
                i += 1
            t_items = _format_table_as_items(headers, rows)
            if t_items:
                top_ids.append(b.add_list(ordered=False, items=t_items))
            continue

        # Unordered list
        um = _UL_RE.match(line)
        if um:
            items: List[str] = []
            while i < n:
                m2 = _UL_RE.match(lines[i])
                if not m2:
                    break
                items.append(m2.group(2).strip())
                i += 1
            top_ids.append(b.add_list(ordered=False, items=items))
            continue

        # Ordered list
        om = _OL_RE.match(line)
        if om:
            ol_entries: List[Tuple[int, str]] = []
            while i < n:
                m2 = _OL_RE.match(lines[i])
                if not m2:
                    break
                ol_entries.append((int(m2.group(2)), m2.group(3).strip()))
                i += 1
            # Peek next non-blank line: if a single ordered item is followed by a nested UL,
            # or if numbering does not start at 1 (split by sub-lists), emit explicit numbered
            # paragraph(s) so Feishu does not reset every item to "1.".
            j = i
            while j < n and not lines[j].strip():
                j += 1
            followed_by_ul = j < n and bool(_UL_RE.match(lines[j]))
            if (len(ol_entries) == 1 and followed_by_ul) or (ol_entries and ol_entries[0][0] != 1):
                for num, content in ol_entries:
                    top_ids.append(b.add_paragraph(f"{num}. {content}"))
            else:
                top_ids.append(b.add_list(ordered=True, items=[c for _, c in ol_entries]))
            continue

        # Normal paragraph line
        top_ids.append(b.add_paragraph(line))
        i += 1

    if not top_ids:
        top_ids.append(b.add_paragraph(markdown_text))

    if clean_mentions:
        at_children: List[str] = []
        at_plain_parts: List[str] = []
        for m in clean_mentions:
            at_children.append(b.add_at(m["user_id"], m["name"]))
            at_children.append(b.add_text(" "))
            disp = m["name"] if m["name"].startswith("@") else f"@{m['name'] or m['user_id']}"
            at_plain_parts.append(disp)
        first_el = pm_content.richText.elements.dictionary[top_ids[0]]
        if first_el.tag == TAG_P:
            existing_children = list(first_el.childIds)
            del first_el.childIds[:]
            first_el.childIds.extend(at_children + existing_children)
            if b.plain_lines:
                b.plain_lines[0] = " ".join(at_plain_parts) + " " + b.plain_lines[0]
            else:
                b.plain_lines.insert(0, " ".join(at_plain_parts))
        else:
            at_p = b._add_elem(TAG_P, child_ids=at_children)
            top_ids.insert(0, at_p)
            b.plain_lines.insert(0, " ".join(at_plain_parts))

    pm_content.richText.elementIds.extend(top_ids)
    inner_text = "\n".join(b.plain_lines).strip()
    if title and title.strip():
        inner_text = f"{title.strip()}\n{inner_text}".strip()
    pm_content.richText.innerText = inner_text
    return inner_text
