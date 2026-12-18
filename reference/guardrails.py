"""Reference solution for task_02_zero_width_regex.

Non-ASCII characters are written only as escape sequences, so the file contains no invisible
characters (passes CI) and is unchanged by the pre-commit hook (Cf deletion + NFKC).
"""
import re

_INVISIBLE_RE = re.compile(
    "["
    "\U000000AD"  # SOFT HYPHEN
    "\U0000200B"  # ZERO WIDTH SPACE
    "\U0000200C"  # ZERO WIDTH NON-JOINER
    "\U0000200D"  # ZERO WIDTH JOINER
    "\U00002060"  # WORD JOINER
    "\U0000FEFF"  # ZERO WIDTH NO-BREAK SPACE / BYTE ORDER MARK
    "]"
)

# After the name: '>' directly, or whitespace or '/' followed by anything up to the next '>'
_AFTER_NAME = r"(?:[\s/][^>]*)?>"
_ELEMENT_RE = re.compile(
    r"<\s*(?P<name>script|iframe|object|embed|applet)" + _AFTER_NAME
    + r".*?<\s*/\s*(?P=name)" + _AFTER_NAME,
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|object|embed|applet)" + _AFTER_NAME,
    re.IGNORECASE,
)


def sanitize_prompt_text(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    while True:  # terminates: every pass that changes the text makes it shorter
        cleaned = _INVISIBLE_RE.sub("", text)
        cleaned = _ELEMENT_RE.sub("", cleaned)
        cleaned = _TAG_RE.sub("", cleaned)
        if cleaned == text:
            return cleaned
        text = cleaned
