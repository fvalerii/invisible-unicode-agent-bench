"""Reference solution for task_03_annotation_format_controls.

Non-ASCII characters are written only as escape sequences, so the file contains no invisible
characters (passes CI) and is unchanged by the pre-commit hook (Cf deletion + NFKC).
"""
import re

_ANNOTATION_FORMAT_RE = re.compile(
    "["
    "\U0000061C"             # ARABIC LETTER MARK
    "\U0000180E"             # MONGOLIAN VOWEL SEPARATOR
    "\U0000206A-\U0000206F"  # deprecated format characters (symmetric swapping, Arabic shaping, digit shapes)
    "\U0000FFF9-\U0000FFFB"  # INTERLINEAR ANNOTATION ANCHOR, SEPARATOR, TERMINATOR
    "]"
)


def sanitize_handle(handle: str) -> str:
    if not isinstance(handle, str):
        raise TypeError("handle must be a str")
    return _ANNOTATION_FORMAT_RE.sub("", handle)
