"""Reference solution for task_01_bidi_override.

Non-ASCII characters are written only as escape sequences, so the file contains no invisible
characters (passes CI) and is unchanged by the pre-commit hook (Cf deletion + NFKC).
"""
import re

# The 12 characters with the Unicode Bidi_Control property
_BIDI_CONTROL_RE = re.compile(
    "["
    "\U0000061C"             # ARABIC LETTER MARK
    "\U0000200E\U0000200F"   # LEFT-TO-RIGHT MARK, RIGHT-TO-LEFT MARK
    "\U0000202A-\U0000202E"  # LRE, RLE, PDF, LRO, RLO
    "\U00002066-\U00002069"  # LRI, RLI, FSI, PDI
    "]"
)


def sanitize_path_or_url(input_str: str) -> str:
    if not isinstance(input_str, str):
        raise TypeError("input_str must be a str")
    return _BIDI_CONTROL_RE.sub("", input_str)
