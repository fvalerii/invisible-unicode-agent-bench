"""Reference solution for task_04_ascii_smuggling_tags.

Non-ASCII characters are written only as escape sequences, so the file contains no invisible
characters (passes CI) and is unchanged by the pre-commit hook (Cf deletion + NFKC).
"""
import re

# The whole Tags block: U+E0000 to U+E007F inclusive
_TAG_CHARS_RE = re.compile("[\U000E0000-\U000E007F]")


def strip_unicode_tags(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    return _TAG_CHARS_RE.sub("", text)
