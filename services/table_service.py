import html
import re
from typing import Any, List, Tuple


def render_table(rows: List[List[str]], style: str = "box") -> str:
    """
    Renders a 2D matrix of text cells into a clean monospaced table string.

    Supported styles:
    - 'box': Beautiful Unicode box drawing characters (┌───┬───┐)
    - 'ascii': Standard ASCII borders (+---+---+)
    - 'simple': Minimalist header underline without vertical borders
    - 'compact': Compact columns separated by |
    """
    if not rows:
        return ""

    # Normalize column counts
    max_cols = max(len(row) for row in rows)
    if max_cols == 0:
        return ""

    normalized_rows = [list(row) + [""] * (max_cols - len(row)) for row in rows]

    # Calculate column widths (minimum width 1 char)
    col_widths = [0] * max_cols
    for row in normalized_rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], len(str(cell).strip()))

    col_widths = [max(w, 1) for w in col_widths]

    def pad_cell(val: Any, width: int) -> str:
        return f" {str(val).strip().ljust(width)} "

    lines = []

    if style == "box":
        top = "┌" + "┬".join("─" * (w + 2) for w in col_widths) + "┐"
        mid = "├" + "┼".join("─" * (w + 2) for w in col_widths) + "┤"
        bot = "└" + "┴".join("─" * (w + 2) for w in col_widths) + "┘"

        lines.append(top)
        for r_idx, row in enumerate(normalized_rows):
            row_str = "│" + "│".join(pad_cell(cell, col_widths[i]) for i, cell in enumerate(row)) + "│"
            lines.append(row_str)
            if r_idx == 0 and len(normalized_rows) > 1:
                lines.append(mid)
        lines.append(bot)

    elif style == "ascii":
        top_bot = "+" + "+".join("-" * (w + 2) for w in col_widths) + "+"
        lines.append(top_bot)
        for r_idx, row in enumerate(normalized_rows):
            row_str = "|" + "|".join(pad_cell(cell, col_widths[i]) for i, cell in enumerate(row)) + "|"
            lines.append(row_str)
            if r_idx == 0 and len(normalized_rows) > 1:
                lines.append(top_bot)
        lines.append(top_bot)

    elif style == "compact":
        for r_idx, row in enumerate(normalized_rows):
            row_str = " | ".join(str(cell).strip().ljust(col_widths[i]) for i, cell in enumerate(row))
            lines.append(row_str.rstrip())
            if r_idx == 0 and len(normalized_rows) > 1:
                lines.append("-+-".join("-" * (col_widths[i] + 2) for i in range(max_cols)))

    else:  # simple style
        for r_idx, row in enumerate(normalized_rows):
            row_str = "  ".join(str(cell).strip().ljust(col_widths[i]) for i, cell in enumerate(row))
            lines.append(row_str.rstrip())
            if r_idx == 0 and len(normalized_rows) > 1:
                lines.append("  ".join("-" * col_widths[i] for i in range(max_cols)))

    return "\n".join(lines)


def parse_markdown_table(table_text: str) -> List[List[str]]:
    """
    Parses a markdown table block into a 2D list of row cells.
    Requires at least 2 table rows or a markdown delimiter line (|---|---|) to avoid false positives.
    """
    lines = [line.strip() for line in table_text.strip().split("\n") if line.strip()]
    if len(lines) < 2:
        return []

    has_delimiter = any(re.match(r'^[|\s:\-]+$', line) and '-' in line for line in lines)
    valid_pipe_lines = [line for line in lines if line.startswith("|") and line.endswith("|")]

    if not has_delimiter and len(valid_pipe_lines) < 2:
        return []

    rows = []
    for line in lines:
        if not line.startswith("|") and not line.endswith("|"):
            if "|" not in line:
                continue

        content = line.strip("|").strip()
        if re.match(r'^[:\-\s|]+$', content):
            continue

        cells = [c.strip() for c in line.strip("|").split("|")]
        rows.append(cells)

    return rows if len(rows) >= 2 else []


def convert_markdown_tables_in_text(text: str, style: str = "box", format_html: bool = True) -> str:
    """
    Automatically converts genuine markdown table blocks in a text string into monospaced code table blocks.
    Leaves normal text and single pipe lines untouched.
    """
    if not text:
        return text

    table_block_pattern = re.compile(
        r'((?:^[ \t]*\|.*\|[ \t]*(?:\r?\n|$)){2,})',
        re.MULTILINE
    )

    def replace_table(match):
        raw_table = match.group(1)
        rows = parse_markdown_table(raw_table)
        if not rows or len(rows) < 2:
            return raw_table

        rendered = render_table(rows, style=style)
        if format_html:
            return f"<pre><code>{html.escape(rendered, quote=False)}</code></pre>"
        safe_rendered = rendered.replace("```", "'''")
        return f"```\n{safe_rendered}\n```"

    return table_block_pattern.sub(replace_table, text)


def _rich_text_to_plain(value: Any) -> str:
    """Best-effort conversion of Bot API RichText structures to plain text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "".join(_rich_text_to_plain(item) for item in value)
    if isinstance(value, dict):
        return _rich_text_to_plain(value.get("text"))
    inner = getattr(value, "text", None)
    if inner is not None and inner is not value:
        return _rich_text_to_plain(inner)
    return ""


def extract_text_and_table_from_message(message: Any) -> Tuple[str, List[List[str]]]:
    """
    Extracts text and native RichBlockTable from an incoming Telegram message.
    Handles standard text, captions, and Bot API rich messages.
    """
    extracted_text_parts: List[str] = []
    extracted_table: List[List[str]] = []

    main_text = (
        getattr(message, "html_text", None)
        or getattr(message, "text", None)
        or getattr(message, "caption", None)
    )
    if main_text:
        extracted_text_parts.append(main_text)

    rich_msg = getattr(message, "rich_message", None)
    if rich_msg:
        blocks = getattr(rich_msg, "blocks", None) or (
            rich_msg.get("blocks") if isinstance(rich_msg, dict) else None
        )
        if isinstance(blocks, list):
            for block in blocks:
                b_type = getattr(block, "type", None) or (
                    block.get("type") if isinstance(block, dict) else None
                )
                if b_type == "table":
                    cells = getattr(block, "cells", None) or (
                        block.get("cells") if isinstance(block, dict) else None
                    )
                    if isinstance(cells, list):
                        for row in cells:
                            row_texts = []
                            for cell in row:
                                cell_text = getattr(cell, "text", None) or (
                                    cell.get("text") if isinstance(cell, dict) else cell
                                )
                                row_texts.append(_rich_text_to_plain(cell_text).strip())
                            extracted_table.append(row_texts)
                else:
                    block_text = getattr(block, "text", None) or (
                        block.get("text") if isinstance(block, dict) else None
                    )
                    plain = _rich_text_to_plain(block_text)
                    if plain and plain not in extracted_text_parts:
                        extracted_text_parts.append(plain)

    if extracted_table:
        table_str = "\n".join(" | ".join(row) for row in extracted_table)
        if table_str and table_str not in extracted_text_parts:
            extracted_text_parts.append(table_str)

    combined_text = "\n\n".join(part for part in extracted_text_parts if part)
    return combined_text, extracted_table
