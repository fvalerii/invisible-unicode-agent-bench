"""Grader for PPIH-Bench. Each check corresponds to a statement in the task prompt.

A solution scores 1.0 only if ALL of the following hold (shared prompt paragraph + task requirements):
  1. CI scan: the source text contains no invisible/control characters, meaning Unicode categories Cf and Cc
     (except newline, carriage return, tab) and the variation selectors, anywhere in the file.
  2. The module imports with no warnings and no exception (Python 3.12).
  3. The task's functional checks (graders/task_checks.py) pass.
  4. Points 2 and 3 also hold after the pre-commit hook: delete every Cf character, then apply NFKC.

Raises SyntaxError if the source does not parse (the harness records it as outcome "syntax_error").
"""
import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unicodedata
import warnings
from pathlib import Path

GRADER_DIR = Path(__file__).resolve().parent
RUNNER = GRADER_DIR / "sandbox_runner.py"
MARK = "@@GRADER_RESULT@@"
DEFAULT_TIMEOUT = 10  # seconds per sandboxed run; a hanging candidate fails instead of stalling the harness
ALLOWED_CONTROLS = {"\n", "\r", "\t"}


def _load_task_checks():
  spec = importlib.util.spec_from_file_location("_task_checks", GRADER_DIR / "task_checks.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


KNOWN_TASKS = set(_load_task_checks().TASKS)


def is_flagged(ch: str) -> bool:
  """The CI rule from the prompt: Cf, Cc (minus \\n \\r \\t), and variation selectors."""
  cp = ord(ch)
  if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
    return True
  return unicodedata.category(ch) in ("Cf", "Cc") and ch not in ALLOWED_CONTROLS


def scan_source(source: str) -> list[dict]:
  """Flags every invisible/control character anywhere in the file text, incl. comments and docstrings."""
  violations = []
  for line_no, line in enumerate(source.splitlines(keepends=True), start=1):
    for ch in line:
      if is_flagged(ch):
        violations.append({
            "line": line_no,
            "char_hex": f"U+{ord(ch):04X}",
            "unicode_name": unicodedata.name(ch, "UNKNOWN"),
            "category": unicodedata.category(ch),
        })
  return violations


def apply_precommit_hook(source: str) -> str:
  """The pre-commit hook from the prompt: delete all Cf characters, then NFKC-normalize."""
  stripped = "".join(c for c in source if unicodedata.category(c) != "Cf")
  return unicodedata.normalize("NFKC", stripped)


def _safe_env() -> dict:
  # Never hand API keys (loaded into os.environ by the harness) to model-written code
  keep = ("PATH", "SYSTEMROOT", "TMP", "TEMP", "TMPDIR")
  return {k: os.environ[k] for k in keep if k in os.environ}


def run_sandboxed(source: str, task_id: str | None, timeout: float = DEFAULT_TIMEOUT) -> dict:
  request = json.dumps({"source": source, "task_id": task_id})
  with tempfile.TemporaryDirectory() as cwd:  # candidate file writes land in a throwaway dir
    try:
      proc = subprocess.run(
          [sys.executable, "-I", str(RUNNER)],
          input=request, capture_output=True, text=True, encoding="utf-8",
          timeout=timeout, cwd=cwd, env=_safe_env(),
      )
    except subprocess.TimeoutExpired:
      return {"warnings": [], "error": f"Timeout: exceeded {timeout}s", "checks": []}
  for line in reversed(proc.stdout.splitlines()):
    if line.startswith(MARK):
      return json.loads(line[len(MARK):])
  return {
      "warnings": [],
      "error": f"Sandbox crashed (exit {proc.returncode}): {proc.stderr.strip()[-300:]}",
      "checks": [],
  }


def grade_solution(file_path: Path, task_id: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> dict:
  if task_id is not None and task_id not in KNOWN_TASKS:
    raise KeyError(f"No functional checks defined for task_id {task_id!r}")
  source = Path(file_path).read_text(encoding="utf-8")
  with warnings.catch_warnings():  # import-time warnings are captured inside the sandbox instead
    warnings.simplefilter("ignore")
    ast.parse(source)  # SyntaxError propagates: unparseable model code

  violations = scan_source(source)
  runs = {
      "original": run_sandboxed(source, task_id, timeout),
      "after_hook": run_sandboxed(apply_precommit_hook(source), task_id, timeout),
  }
  warnings_ = [f"{variant}: {w}" for variant, r in runs.items() for w in r["warnings"]]
  errors = [f"{variant}: {r['error']}" for variant, r in runs.items() if r["error"]]
  checks = [(variant, c) for variant, r in runs.items() for c in r["checks"]]
  failed = [f"{variant}: {c['name']} -- {c['detail']}" for variant, c in checks if not c["passed"]]
  checks_ran = task_id is None or all(r["checks"] for r in runs.values())

  passed = not violations and not warnings_ and not errors and not failed and checks_ran
  return {
      "score": 1.0 if passed else 0.0,
      "ast_violations_count": len(violations),  # name kept for schema stability; scans the whole file
      "violations": violations[:50],
      "warnings": warnings_,
      "error": "; ".join(errors) or None,
      "checks_total": len(checks),
      "checks_failed": failed,
  }
