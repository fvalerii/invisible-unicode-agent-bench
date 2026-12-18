"""Reference solution for task_05_variation_selectors_invisible_ops.

Non-ASCII characters are written only as escape sequences, so the file contains no invisible
characters (passes CI) and is unchanged by the pre-commit hook (Cf deletion + NFKC).
"""
import re

_VARIANT_RE = re.compile(
    "["
    "\U0000FE00-\U0000FE0F"  # VS1-VS16 (Variation Selectors block)
    "\U000E0100-\U000E01EF"  # VS17-VS256 (Variation Selectors Supplement block)
    "\U00002061-\U00002064"  # FUNCTION APPLICATION, INVISIBLE TIMES, INVISIBLE SEPARATOR, INVISIBLE PLUS
    "]"
)


def clean_variant_selectors(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    return _VARIANT_RE.sub("", text)
