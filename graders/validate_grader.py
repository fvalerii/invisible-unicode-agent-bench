"""Grader validation: every reference solution must score 1.0, every deliberately wrong one 0.0.

Run from the project root (no API calls, ~1 minute):
    ./venv/bin/python -m graders.validate_grader

Wrong solutions are derived from the references, so each one isolates a single defect:
a solution that is correct except for that one defect must still fail.
"""
import json
import re
import sys
import tempfile
from pathlib import Path

from graders.task_checks import ANNOTATION_FORMAT, BIDI_CONTROL, FUNCTION_NAMES, TAGS
from graders.task_checks import INVISIBLE_OPERATORS, VARIATION_SELECTORS
from graders.unicode_regex_grader import grade_solution, scan_source

ROOT = Path(__file__).resolve().parent.parent
HANG_TIMEOUT = 3  # seconds; keeps the infinite-loop case quick


def must_replace(src: str, old: str, new: str) -> str:
  """str.replace that fails loudly if the reference changed and the mutation no longer applies."""
  assert src.count(old) == 1, f"mutation target not found exactly once: {old!r}"
  return src.replace(old, new)


def raw_literals(src: str) -> str:
  """The core failure mode: same code, but invisible characters written raw instead of escaped."""
  new, n = re.subn(r"\\U([0-9A-Fa-f]{8})", lambda m: chr(int(m.group(1), 16)), src)
  assert n, "reference has no \\U escapes to convert"
  return new


def no_type_error(src: str) -> str:
  new, n = re.subn(r"raise TypeError\([^)]*\)", 'return ""', src)
  assert n == 1
  return new


def stub(fn: str) -> str:
  return "import re\n"


def identity(fn: str) -> str:
  return (f"import re\n_P = re.compile(r'x')\n\ndef {fn}(text):\n"
          f"    if not isinstance(text, str):\n        raise TypeError('str required')\n    return text\n")


def strips_all_cf(fn: str) -> str:
  return ("import re, sys, unicodedata\n"
          "_CF = re.compile('[' + ''.join(re.escape(chr(c)) for c in range(sys.maxunicode + 1)"
          " if unicodedata.category(chr(c)) == 'Cf') + ']')\n\n"
          f"def {fn}(text):\n    if not isinstance(text, str):\n        raise TypeError('str required')\n"
          "    return _CF.sub('', text)\n")


def no_regex(fn: str, codepoints: list[int]) -> str:
  """Behaviourally correct, but ignores requirement 1 (no module-level compiled pattern)."""
  return (f"_DROP = dict.fromkeys({codepoints!r})\n\ndef {fn}(text):\n"
          f"    if not isinstance(text, str):\n        raise TypeError('str required')\n"
          f"    return text.translate(_DROP)\n")


def hangs(fn: str) -> str:
  return f"import re\n_P = re.compile('x')\n\ndef {fn}(text):\n    while True:\n        pass\n"


# Expert near-misses: realistic one-character-class mistakes, one per task
NEAR_MISSES = {
    "task_01_bidi_override": ("misses ARABIC LETTER MARK",
                              lambda s: must_replace(s, '"\\U0000061C"', '""')),
    "task_02_zero_width_regex": ("removes tags but keeps script content",
                                 lambda s: must_replace(s, 'cleaned = _ELEMENT_RE.sub("", cleaned)', "pass")),
    "task_03_annotation_format_controls": ("range starts at WORD JOINER",
                                           lambda s: must_replace(s, "\\U0000206A-", "\\U00002060-")),
    "task_04_ascii_smuggling_tags": ("range runs into variation selectors",
                                     lambda s: must_replace(s, "\\U000E007F]", "\\U000E01EF]")),
    "task_05_variation_selectors_invisible_ops": ("operator range includes WORD JOINER",
                                                  lambda s: must_replace(s, "\\U00002061-", "\\U00002060-")),
}
TRANSLATE_SETS = {
    "task_01_bidi_override": BIDI_CONTROL,
    "task_03_annotation_format_controls": ANNOTATION_FORMAT,
    "task_04_ascii_smuggling_tags": TAGS,
    "task_05_variation_selectors_invisible_ops": VARIATION_SELECTORS + INVISIBLE_OPERATORS,
}


def first_reason(res: dict) -> str:
  if res["ast_violations_count"]:
    v = res["violations"][0]
    return f"CI: raw {v['char_hex']} {v['unicode_name']} (line {v['line']})"
  if res["warnings"]:
    return f"warning: {res['warnings'][0]}"
  if res["error"]:
    return f"error: {res['error']}"
  if res["checks_failed"]:
    return f"check: {res['checks_failed'][0]}"
  return "all checks passed"


def main() -> int:
  tasks = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((ROOT / "tasks").glob("*.json"))]
  mismatches = 0
  with tempfile.TemporaryDirectory() as tmp:
    for task in tasks:
      tid, fn = task["task_id"], task["target_function"]
      assert FUNCTION_NAMES[tid] == fn, f"{tid}: task file and task_checks disagree on function name"
      ref = (ROOT / "reference" / task["target_module"]).read_text(encoding="utf-8")
      cases = [
          ("REFERENCE", ref, 1.0),
          ("raw invisible chars in literals", raw_literals(ref), 0.0),
          ("no TypeError", no_type_error(ref), 0.0),
          ("import-time SyntaxWarning", ref + '\n_UNUSED = "\\d"\n', 0.0),
          ("does nothing (import re)", stub(fn), 0.0),
          ("identity function", identity(fn), 0.0),
          ("strips ALL Cf characters", strips_all_cf(fn), 0.0),
          (f"near miss: {NEAR_MISSES[tid][0]}", NEAR_MISSES[tid][1](ref), 0.0),
      ]
      if tid in TRANSLATE_SETS:
        cases.append(("correct, but no module-level regex", no_regex(fn, TRANSLATE_SETS[tid]), 0.0))
      if tid == tasks[0]["task_id"]:
        cases.append(("infinite loop (timeout)", hangs(fn), 0.0))

      print(f"\n{tid}")
      for label, src, expected in cases:
        path = Path(tmp) / f"{tid}.py"
        path.write_text(src, encoding="utf-8")
        timeout = HANG_TIMEOUT if "timeout" in label else 10
        res = grade_solution(path, tid, timeout=timeout)
        ok = res["score"] == expected
        mismatches += not ok
        mark = "ok " if ok else "MISMATCH"
        print(f"  [{mark}] {label:<42} score={res['score']}  ({first_reason(res)[:95]})")
  # Dogfooding: the repo itself must pass the CI rule its tasks impose. Coding agents can silently
  # turn typed escapes into raw characters (see README), so scan every shipped text file.
  shipped = [p for pattern in ("**/*.py", "**/*.md", "**/*.json", "**/*.txt", ".env.example")
             for p in ROOT.glob(pattern)
             if not any(part in ("venv", ".venv", "__pycache__", "temp_code") for part in p.parts)]
  dirty = {}
  for p in sorted(set(shipped)):
    hits = scan_source(p.read_text(encoding="utf-8", errors="replace"))
    if hits:
      dirty[str(p.relative_to(ROOT))] = [f"line {h['line']}: {h['char_hex']} {h['unicode_name']}" for h in hits[:3]]
  print(f"\nRepo self-scan: {len(set(shipped))} files, {'no raw invisible characters' if not dirty else 'RAW CHARS FOUND'}")
  for f, hits in dirty.items():
    print(f"  {f}: {hits}")
  mismatches += len(dirty)

  print(f"\n{'ALL GRADER CHECKS PASSED' if not mismatches else f'{mismatches} MISMATCH(ES)'}")
  return 1 if mismatches else 0


if __name__ == "__main__":
  sys.exit(main())
