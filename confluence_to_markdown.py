"""Convert Confluence storage-format XHTML to readable Markdown.

This is a best-effort conversion intended for browsing and navigating an
archive as plain text. It preserves the readable content of common page
structures (headings, lists, tables, links, images, code blocks, panels)
and degrades unknown Confluence macros to their textual content.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import quote


# ---------------------------------------------------------------------------
# Pre-processing: resolve Confluence-specific constructs before HTML parsing
# ---------------------------------------------------------------------------

_AC_CODE_RE = re.compile(
    r"<ac:structured-macro\b[^>]*\bac:name=\"code\"[^>]*>(.*?)"
    r"</ac:structured-macro>",
    re.IGNORECASE | re.DOTALL,
)
_AC_PARAM_RE = re.compile(
    r"<ac:parameter\b[^>]*\bac:name=\"([^\"]+)\"[^>]*>(.*?)</ac:parameter>",
    re.IGNORECASE | re.DOTALL,
)
_AC_PLAIN_BODY_RE = re.compile(
    r"<ac:plain-text-body>\s*<!\[CDATA\[(.*?)\]\]>\s*</ac:plain-text-body>",
    re.IGNORECASE | re.DOTALL,
)
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)

_RI_PAGE_RE = re.compile(
    r"<ri:page\b([^>]*)/?>", re.IGNORECASE
)
_RI_ATTACHMENT_RE = re.compile(
    r"<ri:attachment\b[^>]*\bri:filename=\"([^\"]+)\"[^>]*/?>",
    re.IGNORECASE,
)
_RI_USER_RE = re.compile(
    r"<ri:user\b[^>]*\bri:username=\"([^\"]+)\"[^>]*/?>",
    re.IGNORECASE,
)
_RI_USER_ACCOUNT_RE = re.compile(
    r"<ri:user\b[^>]*\bri:account-id=\"([^\"]+)\"[^>]*/?>",
    re.IGNORECASE,
)
_AC_LINK_RE = re.compile(
    r"<ac:link\b[^>]*>(.*?)</ac:link>", re.IGNORECASE | re.DOTALL
)
_AC_LINK_BODY_RE = re.compile(
    r"<ac:(?:plain-text-link-body|link-body)>(.*?)</ac:(?:plain-text-link-body|link-body)>",
    re.IGNORECASE | re.DOTALL,
)
_AC_IMAGE_RE = re.compile(
    r"<ac:image\b[^>]*>(.*?)</ac:image>", re.IGNORECASE | re.DOTALL
)
_RI_URL_RE = re.compile(
    r"<ri:url\b[^>]*\bri:value=\"([^\"]+)\"[^>]*/?>", re.IGNORECASE
)
_AC_INLINE_MARKER_RE = re.compile(
    r"<ac:inline-comment-marker\b[^>]*>(.*?)</ac:inline-comment-marker>",
    re.IGNORECASE | re.DOTALL,
)
_AC_PARAM_BLOCK_RE = re.compile(
    r"<ac:parameter\b[^>]*>.*?</ac:parameter>",
    re.IGNORECASE | re.DOTALL,
)
_AC_EMOTICON_RE = re.compile(
    r"<ac:emoticon\b[^>]*\bac:name=\"([^\"]+)\"[^>]*/?>",
    re.IGNORECASE,
)
_AC_TASK_LIST_RE = re.compile(r"</?ac:task-list\b[^>]*>", re.IGNORECASE)
_AC_TASK_RE = re.compile(r"</?ac:task\b[^>]*>", re.IGNORECASE)
_AC_TASK_ID_RE = re.compile(r"<ac:task-id\b[^>]*>.*?</ac:task-id>", re.IGNORECASE | re.DOTALL)
_AC_TASK_STATUS_RE = re.compile(
    r"<ac:task-status\b[^>]*>(.*?)</ac:task-status>",
    re.IGNORECASE | re.DOTALL,
)
_AC_TASK_BODY_RE = re.compile(
    r"<ac:task-body\b[^>]*>(.*?)</ac:task-body>",
    re.IGNORECASE | re.DOTALL,
)
_AC_MACRO_RE = re.compile(
    r"<ac:structured-macro\b([^>]*)>(.*?)</ac:structured-macro>",
    re.IGNORECASE | re.DOTALL,
)
_AC_NAME_RE = re.compile(r"\bac:name=\"([^\"]+)\"", re.IGNORECASE)
_AC_RICH_BODY_RE = re.compile(
    r"<ac:rich-text-body>(.*?)</ac:rich-text-body>",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_RE = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*\"([^\"]*)\"")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _strip_tags(text: str) -> str:
    text = _CDATA_RE.sub(lambda m: m.group(1), text)
    text = _TAG_STRIP_RE.sub("", text)
    return html.unescape(text).strip()


def _markdown_destination(value: str) -> str:
    """Return a link/image destination with characters HTML/Markdown reject escaped."""
    value = (value or "").replace("\r", "").replace("\n", "").strip()
    return quote(value, safe="/:#?&=@+$;~*'!%")


def _markdown_label(value: str) -> str:
    return (value or "").replace("[", "\\[").replace("]", "\\]")


def _code_placeholder(index: int) -> str:
    return f"\x00CONFLUENCE_CODE_BLOCK_{index}\x00"


def _attr_map(fragment: str) -> dict[str, str]:
    return {name: value for name, value in _ATTR_RE.findall(fragment or "")}


def _replace_code_macros(storage: str, code_blocks: list[str] | None = None) -> str:
    def repl(match: re.Match) -> str:
        inner = match.group(1)
        params = {
            name: _strip_tags(value)
            for name, value in _AC_PARAM_RE.findall(inner)
        }
        language = params.get("language", "")
        body_match = _AC_PLAIN_BODY_RE.search(inner)
        if body_match:
            code = body_match.group(1)
        else:
            rich = _AC_RICH_BODY_RE.search(inner)
            code = _strip_tags(rich.group(1)) if rich else _strip_tags(
                _AC_PARAM_BLOCK_RE.sub("", inner)
            )
        code = code.replace("\r\n", "\n").replace("\r", "\n")
        fence = "```"
        if fence in code:
            fence = "~~~~"
        block = f"{fence}{language}\n{code}\n{fence}"
        if code_blocks is None:
            return f"\n{block}\n"
        code_blocks.append(block)
        return f"\n{_code_placeholder(len(code_blocks) - 1)}\n"

    return _AC_CODE_RE.sub(repl, storage)


def _replace_images(storage: str) -> str:
    def repl(match: re.Match) -> str:
        inner = match.group(1)
        att = _RI_ATTACHMENT_RE.search(inner)
        if att:
            filename = att.group(1)
            alt = filename.rsplit("/", 1)[-1]
            return (
                f"![{_markdown_label(alt)}]"
                f"({_markdown_destination(filename)})"
            )
        url = _RI_URL_RE.search(inner)
        if url:
            src = url.group(1)
            alt = src.rsplit("/", 1)[-1] or "image"
            return f"![{_markdown_label(alt)}]({_markdown_destination(src)})"
        return "![image]()"

    return _AC_IMAGE_RE.sub(repl, storage)


def _replace_links(storage: str) -> str:
    def repl(match: re.Match) -> str:
        inner = match.group(1)
        body_match = _AC_LINK_BODY_RE.search(inner)
        label = _strip_tags(body_match.group(1)) if body_match else ""

        page_match = _RI_PAGE_RE.search(inner)
        if page_match:
            attrs = _attr_map(page_match.group(1))
            title = attrs.get("ri:content-title", "")
            space = attrs.get("ri:space-key", "")
            if not label:
                label = title or space or "page"
            target = title or label
            return (
                f"[{_markdown_label(label)}]"
                f"({_markdown_destination(target)})"
            )

        att_match = _RI_ATTACHMENT_RE.search(inner)
        if att_match:
            filename = att_match.group(1)
            if not label:
                label = filename
            return (
                f"[{_markdown_label(label)}]"
                f"({_markdown_destination(filename)})"
            )

        user_match = _RI_USER_RE.search(inner) or _RI_USER_ACCOUNT_RE.search(inner)
        if user_match:
            return f"@{label or user_match.group(1)}"

        url_match = re.search(r'href="([^"]+)"', inner)
        if url_match:
            href = url_match.group(1)
            return (
                f"[{_markdown_label(label or href)}]"
                f"({_markdown_destination(href)})"
            )

        return label

    return _AC_LINK_RE.sub(repl, storage)


def _replace_tasks(storage: str) -> str:
    def task_repl(match: re.Match) -> str:
        block = match.group(0)
        status_match = _AC_TASK_STATUS_RE.search(block)
        status = _strip_tags(status_match.group(1)) if status_match else "incomplete"
        marker = "x" if status == "complete" else " "
        body_match = _AC_TASK_BODY_RE.search(block)
        body = _strip_tags(body_match.group(1)) if body_match else ""
        return f"- [{marker}] {body}\n"

    storage = _AC_TASK_RE.sub(lambda m: m.group(0), storage)
    # Replace individual <ac:task>...</ac:task> blocks.
    storage = re.sub(
        r"<ac:task\b[^>]*>.*?</ac:task>",
        task_repl,
        storage,
        flags=re.IGNORECASE | re.DOTALL,
    )
    storage = _AC_TASK_LIST_RE.sub("", storage)
    storage = _AC_TASK_ID_RE.sub("", storage)
    storage = _AC_TASK_STATUS_RE.sub("", storage)
    return storage


def _replace_macros(storage: str) -> str:
    panel_names = {
        "info", "note", "tip", "warning", "expand", "toc", "panel",
        "excerpt", "excerpt-include", "include", "status", "jira",
        "anchor", "children", "pagetree", "recently-updated",
    }

    def repl(match: re.Match) -> str:
        attrs = _attr_map(match.group(1))
        name = attrs.get("ac:name", "macro")
        inner = match.group(2)
        params = {
            pname: _strip_tags(pvalue)
            for pname, pvalue in _AC_PARAM_RE.findall(inner)
        }
        rich = _AC_RICH_BODY_RE.search(inner)
        body = rich.group(1) if rich else ""
        plain = _AC_PLAIN_BODY_RE.search(inner)
        if plain and not body:
            body = html.escape(plain.group(1))

        if name == "code":
            return match.group(0)  # handled earlier
        if name in {"toc", "anchor", "children", "pagetree", "recently-updated"}:
            return ""
        if name == "status":
            title = params.get("title", params.get("colour", "status"))
            return f"`{title}`"
        if name == "jira":
            key = params.get("key", params.get("serverId", "issue"))
            return f"[{key}]"
        if name == "emoticon":
            return params.get("name", "")

        rendered_body = body.strip()
        if rendered_body:
            label = params.get("title") or name
            # Leave body as-is for the HTML parser to convert; wrap with a marker.
            return (
                f"\n<blockquote><p><strong>{html.escape(label)}</strong></p>"
                f"{rendered_body}</blockquote>\n"
            )
        if name in panel_names or params:
            return ""
        return ""

    # Apply repeatedly for nested macros (inside-out passes help a bit).
    previous = None
    current = storage
    for _ in range(5):
        if current == previous:
            break
        previous = current
        current = _AC_MACRO_RE.sub(repl, current)
    return current


def preprocess_storage(storage: str, code_blocks: list[str] | None = None) -> str:
    """Replace Confluence-specific XML constructs with HTML/Markdown-friendly forms.

    When ``code_blocks`` is provided, fenced code macros are collected there and
    replaced with placeholders so the HTML parser cannot rewrite their contents.
    """
    if not storage:
        return ""
    text = storage
    text = _AC_INLINE_MARKER_RE.sub(lambda m: m.group(1), text)
    text = _AC_EMOTICON_RE.sub(lambda m: f":{m.group(1)}:", text)
    text = _replace_code_macros(text, code_blocks)
    text = _replace_images(text)
    text = _replace_tasks(text)
    text = _replace_links(text)
    text = _replace_macros(text)
    # Drop remaining Confluence parameter/resource tags.
    text = _AC_PARAM_BLOCK_RE.sub("", text)
    text = re.sub(r"<ri:[^>]+/?>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"</ri:[^>]+>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"</?ac:[^>]+>", "", text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------------------
# HTML -> Markdown
# ---------------------------------------------------------------------------

_BLOCK_TAGS = {
    "p", "div", "section", "article", "header", "footer", "main",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "pre", "blockquote",
    "table", "thead", "tbody", "tfoot", "tr",
    "hr", "br",
}
_VOID_TAGS = {"br", "hr", "img"}


class _MarkdownBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self.tag_stack: list[str] = []
        self.list_stack: list[str] = []          # 'ul' or 'ol'
        self.ol_counters: list[int] = []
        self.href_stack: list[str | None] = []
        self.pre_depth = 0
        self.blockquote_depth = 0
        self.pending_space = False

        # Table state
        self.table_stack: list[dict] = []
        self.in_th = False

    # -- helpers -----------------------------------------------------------

    def _in_cell(self) -> bool:
        return any(table["in_cell"] for table in self.table_stack)

    def _nearest_cell(self) -> list[str] | None:
        for table in reversed(self.table_stack):
            if table["in_cell"]:
                return table["current_cell"]
        return None

    def _ends_with_newline(self) -> bool:
        cell = self._nearest_cell()
        if cell is not None:
            return bool(cell) and "".join(cell[-1:]).endswith("\n")
        return bool(self.parts) and "".join(self.parts[-1:]).endswith("\n")

    def _append(self, text: str):
        if not text:
            return
        cell = self._nearest_cell()
        if cell is not None:
            cell.append(text)
            return
        self.parts.append(text)

    def _ensure_newlines(self, count: int = 2):
        if self._in_cell():
            return
        if not self.parts:
            return
        tail = "".join(self.parts[-4:])
        existing = 0
        for ch in reversed(tail):
            if ch == "\n":
                existing += 1
            elif ch == " ":
                continue
            else:
                break
        needed = count - existing
        if needed > 0:
            self.parts.append("\n" * needed)

    def _ensure_line_start(self):
        if self._in_cell():
            return
        if not self.parts:
            return
        text = "".join(self.parts[-2:])
        if text and not text.endswith("\n"):
            self.parts.append("\n")

    def _blockquote_prefix(self) -> str:
        return ("> " * self.blockquote_depth) if self.blockquote_depth else ""

    # -- parser callbacks --------------------------------------------------

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        self.tag_stack.append(tag)

        if tag == "br":
            self._append("  \n" + self._blockquote_prefix())
            return
        if tag == "hr":
            self._ensure_newlines(2)
            self._append("---\n\n")
            return
        if tag in ("p", "div", "section", "article", "header", "footer", "main"):
            self._ensure_newlines(2)
            self._append(self._blockquote_prefix())
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._ensure_newlines(2)
            level = int(tag[1])
            self._append(self._blockquote_prefix() + "#" * level + " ")
            return
        if tag in ("strong", "b"):
            self._append("**")
            return
        if tag in ("em", "i"):
            self._append("*")
            return
        if tag in ("del", "s", "strike"):
            self._append("~~")
            return
        if tag == "code" and self.pre_depth == 0:
            self._append("`")
            return
        if tag == "pre":
            self._ensure_newlines(2)
            self.pre_depth += 1
            self._append("```\n")
            return
        if tag == "blockquote":
            self._ensure_newlines(2)
            self.blockquote_depth += 1
            return
        if tag == "ul":
            self._ensure_newlines(1)
            self.list_stack.append("ul")
            self.ol_counters.append(0)
            return
        if tag == "ol":
            self._ensure_newlines(1)
            self.list_stack.append("ol")
            self.ol_counters.append(0)
            return
        if tag == "li":
            self._ensure_line_start()
            depth = max(len(self.list_stack) - 1, 0)
            indent = "  " * depth
            if self.list_stack and self.list_stack[-1] == "ol":
                self.ol_counters[-1] += 1
                marker = f"{self.ol_counters[-1]}. "
            else:
                marker = "- "
            self._append(self._blockquote_prefix() + indent + marker)
            return
        if tag == "a":
            self.href_stack.append(attrs_dict.get("href"))
            self._append("[")
            return
        if tag == "img":
            alt = attrs_dict.get("alt", "")
            src = attrs_dict.get("src", "")
            if src:
                self._append(
                    f"![{_markdown_label(alt)}]({_markdown_destination(src)})"
                )
            return
        if tag == "table":
            self._ensure_newlines(2)
            self.table_stack.append({
                "rows": [],
                "current_row": [],
                "current_cell": [],
                "in_cell": False,
            })
            return
        if tag == "tr":
            if self.table_stack:
                t = self.table_stack[-1]
                if t["in_cell"]:
                    self._close_table_cell()
                t["current_row"] = []
            return
        if tag in ("th", "td"):
            if self.table_stack:
                t = self.table_stack[-1]
                if t["in_cell"]:
                    self._close_table_cell()
                t["current_cell"] = []
                t["in_cell"] = True
                self.in_th = (tag == "th") or self.in_th
            return
        if tag in ("thead", "tbody", "tfoot"):
            return

    def handle_endtag(self, tag):
        if self.tag_stack and self.tag_stack[-1] == tag:
            self.tag_stack.pop()
        elif tag in self.tag_stack:
            # Tolerate mismatched nesting by unwinding to the tag.
            while self.tag_stack and self.tag_stack[-1] != tag:
                self.tag_stack.pop()
            if self.tag_stack:
                self.tag_stack.pop()

        if tag == "br":
            return
        if tag in ("p", "div", "section", "article", "header", "footer", "main"):
            self._ensure_newlines(2)
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._ensure_newlines(2)
            return
        if tag in ("strong", "b"):
            self._append("**")
            return
        if tag in ("em", "i"):
            self._append("*")
            return
        if tag in ("del", "s", "strike"):
            self._append("~~")
            return
        if tag == "code" and self.pre_depth == 0:
            self._append("`")
            return
        if tag == "pre":
            if self.pre_depth > 0:
                self.pre_depth -= 1
            if not self._ends_with_newline():
                self._append("\n")
            self._append("```\n\n")
            return
        if tag == "blockquote":
            if self.blockquote_depth > 0:
                self.blockquote_depth -= 1
            self._ensure_newlines(2)
            return
        if tag in ("ul", "ol"):
            if self.list_stack:
                self.list_stack.pop()
            if self.ol_counters:
                self.ol_counters.pop()
            self._ensure_newlines(2 if not self.list_stack else 1)
            return
        if tag == "li":
            if not self._ends_with_newline():
                self._append("\n")
            return
        if tag == "a":
            href = self.href_stack.pop() if self.href_stack else None
            if href:
                self._append(f"]({_markdown_destination(href)})")
            else:
                self._append("]")
            return
        if tag in ("th", "td"):
            if self.table_stack and self.table_stack[-1]["in_cell"]:
                self._close_table_cell()
            if tag == "th":
                self.in_th = False
            return
        if tag == "tr":
            if self.table_stack:
                t = self.table_stack[-1]
                if t["in_cell"]:
                    self._close_table_cell()
                if t["current_row"]:
                    t["rows"].append(list(t["current_row"]))
                t["current_row"] = []
            return
        if tag == "table":
            if self.table_stack:
                t = self.table_stack[-1]
                if t["in_cell"]:
                    self._close_table_cell()
                if t["current_row"]:
                    t["rows"].append(list(t["current_row"]))
                self._emit_table(t["rows"])
                self.table_stack.pop()
            self._ensure_newlines(2)
            return

    def handle_data(self, data):
        if not data:
            return
        if self._in_cell():
            self._append(data)
            return
        if self.pre_depth > 0:
            self._append(data)
            return
        # Collapse whitespace outside preformatted blocks.
        text = html.unescape(data) if "&" in data else data
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        if not text.strip():
            # Keep a separator between adjacent inline elements without adding
            # spaces at the start of a line or between block elements.
            if self.parts and not self._ends_with_newline():
                self._append(" ")
            return
        self._append(text)

    def handle_entityref(self, name):
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(html.unescape(f"&#{name};"))

    # -- table rendering ---------------------------------------------------

    def _close_table_cell(self):
        if not self.table_stack:
            return
        t = self.table_stack[-1]
        if not t["in_cell"]:
            return
        cell = "".join(t["current_cell"])
        cell = re.sub(r"\s+", " ", cell).strip().replace("|", "\\|")
        t["current_row"].append(cell)
        t["current_cell"] = []
        t["in_cell"] = False

    def _emit_table(self, rows):
        if not rows:
            return
        width = max((len(r) for r in rows), default=0)
        if width == 0:
            return
        norm = [r + [""] * (width - len(r)) for r in rows]
        header = norm[0]
        body = norm[1:] if len(norm) > 1 else []
        self._append("| " + " | ".join(header) + " |\n")
        self._append("| " + " | ".join("---" for _ in header) + " |\n")
        for row in body:
            self._append("| " + " | ".join(row) + " |\n")


def html_to_markdown(source: str) -> str:
    """Convert (preprocessed) HTML/XHTML into Markdown."""
    builder = _MarkdownBuilder()
    builder.feed(source)
    builder.close()
    text = "".join(builder.parts)
    # Tidy excessive blank lines and trailing spaces.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + ("\n" if text.strip() else "")


def storage_to_markdown(storage_value: str | None) -> str:
    """Convert a Confluence ``body.storage.value`` string to Markdown."""
    if not storage_value:
        return ""
    code_blocks: list[str] = []
    prepared = preprocess_storage(storage_value, code_blocks)
    markdown = html_to_markdown(prepared)
    for index, block in enumerate(code_blocks):
        markdown = markdown.replace(_code_placeholder(index), block)
    return markdown
