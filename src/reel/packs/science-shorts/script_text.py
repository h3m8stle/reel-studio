"""Read the science script format, not arbitrary Markdown.

The two fixed headings enclose literal narration and citation rows. Narration
may contain claim markers, editorial comments, shallow list items and thematic
breaks. Other block structures and non-prose inline markup are not supported.
The citation check owns the syntax and validation of individual source rows.
"""

import re
from dataclasses import dataclass
from unicodedata import category

CLAIM_ID = r"C[1-9][0-9]*"
CLAIM = re.compile(rf"\[({CLAIM_ID})\]")
# Comment tokens occupy one logical line. Their encoded line breaks are
# restored only for citations, whose numeric-claim rule uses physical lines.
COMMENT_EDGE = "\x1e"
COMMENT_BREAK = "\x1f"
HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
INLINE_SPACE = rf"[^\S\r\n{COMMENT_EDGE}{COMMENT_BREAK}]"
EDITORIAL_RUN = re.compile(
    rf"(?<!{INLINE_SPACE})(?:{INLINE_SPACE}*(?:{CLAIM.pattern}|{COMMENT_EDGE}{COMMENT_BREAK}*{COMMENT_EDGE}))+"
    rf"{INLINE_SPACE}*"
)
ATX_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
SETEXT_UNDERLINE = re.compile(r" {0,3}(?:-+|=+)[ \t]*")
OTHER_BLOCK = re.compile(r"(?: {4}| {0,3}\t)(?=\s*\S)| {0,3}(?:`{3,}|~{3,}|>)")
THEMATIC_BREAK = re.compile(r" {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})")
LIST_PREFIX = re.compile(r" {0,3}(?:[-+*]|(?P<start>[0-9]{1,9})[.)])(?=[ \t]|$)")
REFERENCE_DEFINITION = re.compile(r"^[ \t]*\[(?:\\.|[^\[\]\\\n]|\n(?![ \t]*\n))++\]:", re.MULTILINE)
# Brackets may be literal punctuation but cannot form links or images.
AMPERSAND = r"&(?!#(?:[0-9]+|[xX][0-9A-Fa-f]+);|[A-Za-z][A-Za-z0-9]*;)"
LITERAL = rf"(?:[^\[\]<>`&]++|{AMPERSAND})"
BRACKET_END = rf"\](?!\(|\[(?!{CLAIM_ID}\]))"
BRACKETS = rf"\[(?!\^){LITERAL}*+{BRACKET_END}"
LONE_BRACKET = rf"\[(?![^\[\]]*\])|{BRACKET_END}"
COMPARISON = r"(?<=\s)[<>](?=\s)|(?<=\w)[<>](?=\w)"
PROSE = re.compile(rf"(?:{LITERAL}|{BRACKETS}|{LONE_BRACKET}|{COMPARISON})*+")
# A single star before a parenthesized number can be a multiplication operator.
EMPHASIS_RUN = re.compile(
    r"(?<=[0-9)])[ \t]*(?P<multiplication>\*)(?=\([+-]?[0-9]+(?:\.[0-9]+)?\))|\\[\\*_]|\*+|_+|\n[ \t]*\n"
)
# Reject tag and autolink syntax, not arbitrary prose between comparison signs.
TAG_SPACE = r"[ \t\r\n]"
TAG_NAME = r"[A-Za-z][A-Za-z0-9-]*+"
ATTRIBUTE_NAME = r"""[^\x00-\x20\x7f-\x9f"'<>/=]++"""
ATTRIBUTE_VALUE = r"""(?:"[^"]*"|'[^']*'|[^ \t\r\n"'=<>`]+)"""
TAG_ATTRIBUTE = rf"{ATTRIBUTE_NAME}(?:{TAG_SPACE}*+={TAG_SPACE}*+{ATTRIBUTE_VALUE})?"
DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
# Between operands, prefer comparisons when the apparent attributes are all bare words.
AMBIGUOUS_COMPARISON = rf"(?<=\w)<{TAG_NAME}(?:{TAG_SPACE}++{ATTRIBUTE_NAME})++>(?=\w)"
ANGLE_MARKUP = re.compile(
    rf"(?!{AMBIGUOUS_COMPARISON})"
    rf"<(?:{TAG_NAME}(?:{TAG_SPACE}++{TAG_ATTRIBUTE})*+{TAG_SPACE}*+/?|/{TAG_NAME}{TAG_SPACE}*+)>"
    r"|<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20<>]*>"
    rf"|<[A-Za-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@{DOMAIN_LABEL}(?:\.{DOMAIN_LABEL})*>"
)
SECTION_ERROR = "Expected exactly two sections: '## Narration' and '## Sources'."
PROSE_ERROR = "Narration must be plain text with claim markers, not HTML or inline Markdown."


@dataclass(frozen=True, slots=True)
class ScriptText:
    spoken: str
    _prose: str
    _source_lines: list[str]

    @property
    def citation_text(self) -> str:
        return _citation_text(self._prose)

    @property
    def sources(self) -> str:
        return _citation_text("\n".join(self._source_lines))


def _mask_comment(comment: re.Match[str]) -> str:
    return COMMENT_EDGE + COMMENT_BREAK * comment[0].count("\n") + COMMENT_EDGE


def _citation_text(text: str) -> str:
    return text.replace(COMMENT_EDGE, "\N{NO-BREAK SPACE}").replace(COMMENT_BREAK, "\n")


def _closes_word(text: str, index: int) -> bool:
    if index == len(text):
        return False
    mark = text[index]
    trailing = ".,;:?!…。，、；：？！"
    if mark in trailing or category(mark) in {"Pe", "Pf"}:
        return True
    # Straight quotes have no separate opening and closing characters.
    return mark in "\"'" and (
        index + 1 == len(text) or text[index + 1].isspace() or text[index + 1] in trailing
    )


def _has_emphasis(prose: str, start: int, end: int) -> bool:
    """Find matching runs that wrap prose without consuming literal operators or identifiers."""
    opened: set[str] = set()
    for run in EMPHASIS_RUN.finditer(prose, start, end):
        multiplication = run["multiplication"]
        delimiter = multiplication or run[0]
        if delimiter.startswith("\n"):
            opened.clear()
            continue
        if delimiter.startswith("\\"):
            continue
        delimiter_start = run.end() - len(delimiter)
        before = prose[delimiter_start - 1] if delimiter_start > start else " "
        after = prose[run.end()] if run.end() < end else " "
        in_word_bold = delimiter == "**" and before.isalpha() and after.isalpha()
        can_close = in_word_bold or not (after.isalnum() or after == "_")
        if can_close and not before.isspace():
            # Adjacent italic and bold closers are scanned as one run.
            if delimiter in opened or (delimiter == "***" and "*" in opened and "**" in opened):
                return True
        # An apparent operator cannot open emphasis, but can close an existing pair.
        if multiplication is not None:
            continue
        can_open = in_word_bold or not (before.isalnum() or before == "_")
        if can_open and not after.isspace():
            opened.add(delimiter)
    return False


def read_script(script: str) -> ScriptText:
    """Validate the supported structure and return citation and speech projections."""
    if COMMENT_EDGE in script or COMMENT_BREAK in script:
        raise ValueError("Script contains unsupported control characters.")
    lines = iter(HTML_COMMENT.sub(_mask_comment, script.strip()).split("\n"))
    if next(lines) != "## Narration":
        raise ValueError(SECTION_ERROR)

    narration: list[str] = []
    narration_offset = 0
    item_boundaries: list[int] = []
    sources: list[str] = []
    has_sources = False
    block: str | None = None
    list_indent = 0
    for line in lines:
        if line == "## Sources" and not has_sources:
            has_sources = True
            block = None
            continue
        if (
            ATX_HEADING.match(line)
            or OTHER_BLOCK.match(line)
            or (
                SETEXT_UNDERLINE.fullmatch(line)
                and (block == "paragraph" or (block == "list" and line.startswith(" " * list_indent)))
            )
        ):
            raise ValueError(SECTION_ERROR)
        if has_sources:
            sources.append(line)
        if not line.strip():
            block = None
        elif THEMATIC_BREAK.fullmatch(line):
            block = None
            line = ""
        elif (item := LIST_PREFIX.match(line)) and (
            # Only a nonempty bullet or a list starting at 1 can interrupt a paragraph.
            block != "paragraph" or (line[item.end() :].strip() and item["start"] in (None, "1"))
        ):
            line = line[item.end() :]
            text = line.lstrip(" \t")
            if ATX_HEADING.match(text) or OTHER_BLOCK.match(text) or LIST_PREFIX.match(text):
                raise ValueError(SECTION_ERROR)
            # Inline markup cannot span sibling items after their prefixes are stripped.
            if not has_sources:
                item_boundaries.append(narration_offset)
            # Empty markers cannot make the next line a lazy list continuation.
            block = "list" if text.strip() else None
            list_indent = item.end() + 1
        elif block is None:
            block = "paragraph"
        if not has_sources:
            if not PROSE.fullmatch(line):
                raise ValueError(PROSE_ERROR)
            narration.append(line)
            narration_offset += len(line) + 1
    if not has_sources:
        raise ValueError(SECTION_ERROR)

    prose = "\n".join(narration)
    item_boundaries.append(len(prose))
    start = 0
    for end in item_boundaries:
        if REFERENCE_DEFINITION.search(prose, start, end):
            raise ValueError("Narration cannot contain Markdown reference definitions.")
        if _has_emphasis(prose, start, end):
            raise ValueError(PROSE_ERROR)
        start = end
    if ANGLE_MARKUP.search(prose):
        raise ValueError(PROSE_ERROR)
    # Attach closing punctuation without joining words, including quoted ones.
    spoken = EDITORIAL_RUN.sub(lambda token: "" if _closes_word(prose, token.end()) else " ", prose)
    if not any(character.isalnum() for character in spoken):
        raise ValueError("Narration must contain spoken text, not just claim markers.")
    return ScriptText(spoken, prose, sources)
