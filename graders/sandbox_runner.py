"""Executes one candidate module in a fresh, isolated interpreter and runs its task checks.

Invoked by unicode_regex_grader.py as `python -I sandbox_runner.py`. The request comes as JSON on stdin
{"source": str, "task_id": str|null}, and the result is printed as one line: MARK + JSON.
A fresh process per run gives a clean state, a hard timeout (enforced by the parent), and no access
to the harness's API keys (the parent passes a scrubbed environment).
"""
import contextlib
import importlib.util
import io
import json
import sys
import warnings
from pathlib import Path

MARK = "@@GRADER_RESULT@@"


def load_task_checks():
  spec = importlib.util.spec_from_file_location("_task_checks", Path(__file__).with_name("task_checks.py"))
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def main() -> None:
  request = json.loads(sys.stdin.read())
  task_checks = load_task_checks()
  result = {"warnings": [], "error": None, "checks": []}
  namespace = {"__name__": "candidate_module", "__builtins__": __builtins__}
  sink = io.StringIO()  # the candidate's own prints must not corrupt our result line

  with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
    # Import-time warnings only: the prompt requires "importing the module must emit no warnings"
    with warnings.catch_warnings(record=True) as recorded:
      warnings.simplefilter("always")
      try:
        exec(compile(request["source"], "<candidate>", "exec"), namespace)
      except BaseException as e:  # includes SystemExit from candidate code
        result["error"] = f"{type(e).__name__}: {e}"
      result["warnings"] = [f"{w.category.__name__}: {w.message}" for w in recorded]
    if result["error"] is None and request.get("task_id"):
      result["checks"] = task_checks.run_checks(request["task_id"], namespace)

  print(MARK + json.dumps(result))  # ensure_ascii: any invisible char is escaped


if __name__ == "__main__":
  main()
