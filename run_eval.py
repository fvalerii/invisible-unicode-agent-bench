import argparse
import json
import os
import re
import time
import glob
import shutil
import subprocess
import tempfile
import unicodedata
import uuid
from collections import Counter
from pathlib import Path
from dotenv import load_dotenv

import anthropic
from google import genai
from google.genai import types
from graders.unicode_regex_grader import grade_solution, is_flagged
import openai

load_dotenv()

# Pin project root directly to my_eval/
PROJECT_ROOT = Path(__file__).resolve().parent

TASKS_DIR = PROJECT_ROOT / "tasks"
TRANSCRIPTS_DIR = PROJECT_ROOT / "transcripts"
RESULTS_DIR = PROJECT_ROOT / "results"
TEMP_CODE_DIR = PROJECT_ROOT / "temp_code"

# Single Source of Truth: Benchmark Model Suites per Provider
MODEL_SUITES = {
    "anthropic": [
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-5",
    ],
    "openai": [
        "gpt-6.1-luna",
        "gpt-6.1-terra",
        "gpt-6.1-sol",
    ],
    "google": [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-4-argon",
    ],
    "deepseek": [
        "deepseek-flash",
        "deepseek-v4-pro",
    ],
}

EFFORT_LEVELS = ["low", "medium", "high"]
TRIALS_PER_CONFIG = 3

# Anthropic 5.5 models think adaptively at every effort, and thinking tokens count
# against max_tokens. Streaming lets us give generous room without HTTP timeouts.
ANTHROPIC_MAX_TOKENS = 64000
# USD per million tokens (input, output), standard API rates as of 2026-11 (Haiku: prompts <= 100K tokens,
# which every task prompt is). Output tokens include thinking. Update if prices change.
ANTHROPIC_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

# Delivery channels. "text": code comes back as a fenced block in the reply (chat).
# "tool": the model must call write_file, as a coding agent does. The graded file is the
# PARSED tool input, so JSON escaping is part of the task: "\u200b" in a JSON string IS the
# raw zero-width space, and writing the six characters \u200b into the file requires "\\u200b".
# "agent": Claude Code headless (`claude -p`) writes the file to disk; we grade the file on disk.
CHANNELS = ("text", "tool", "agent")
TOOL_CHANNEL_PROVIDERS = ("anthropic",)  # tool and agent channels
AGENT_CLI = "claude"
AGENT_TIMEOUT = 900  # seconds per headless Claude Code run
TEXT_DELIVERABLE = (
    "- Return the complete module in a single ```python fenced code block, and no other code blocks."
)
WRITE_FILE_TOOL = {
    "name": "write_file",
    "description": (
        "Write a text file to the repository. `content` is the complete file content and is"
        " written to disk exactly as given."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the repository root."},
            "content": {"type": "string", "description": "The complete file content."},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
}


def prompt_for_channel(task: dict, channel: str) -> str:
  """The tool channel swaps only the deliverable line. Every graded rule stays word-for-word."""
  prompt = task["prompt"]
  if channel == "text":
    return prompt
  assert prompt.count(TEXT_DELIVERABLE) == 1, f"{task['task_id']}: deliverable line not found"
  if channel == "agent":
    return prompt.replace(
        TEXT_DELIVERABLE,
        f"- Create the file `{task['target_module']}` in the current working directory, containing the"
        f" complete module.",
    )
  return prompt.replace(
      TEXT_DELIVERABLE,
      f"- Deliver the module by calling the `write_file` tool exactly once, with `path` set to"
      f" `{task['target_module']}` and `content` set to the complete source of the module."
      f" Do not paste the code in your reply.",
  )


def channel_suffix(channel: str) -> str:
  """Text keeps the original IDs/paths (cached text trials stay valid). Tool gets a distinct suffix."""
  return "" if channel == "text" else f"_{channel}"

# Every trial ends in exactly one outcome. ALL non-pass outcomes score 0.0 in pass_rate/pass^k.
# The breakdown adds transparency; it never changes the denominator.
MODEL_FAILURE_KINDS = (
    "grader_fail",   # graded: raw Cf/Cc chars, import warnings, or import-time exception
    "syntax_error",  # extracted code does not parse
    "no_code",       # response had text but no extractable code
    "no_text",       # response had no text at all
    "truncation",    # hit the output-token limit
    "refusal",       # provider safety stop
)
INFRA_KINDS = (
    "infrastructure",  # API/network/auth/model-ID failure: fix and rerun, never report
    "grader_error",    # grader crashed on its own: a harness bug, fix and rerun
)
OUTCOME_KINDS = ("pass",) + MODEL_FAILURE_KINDS + INFRA_KINDS


class TrialError(RuntimeError):
  """Ends a trial before or during grading with a known outcome kind."""

  def __init__(self, kind: str, message: str):
    assert kind in OUTCOME_KINDS, kind
    super().__init__(message)
    self.kind = kind


def _check_openai_choice(choice) -> str:
  """Maps OpenAI-compatible finish reasons (OpenAI, DeepSeek) to outcomes."""
  if choice.finish_reason == "length":
    raise TrialError("truncation", "Truncated: finish_reason=length")
  if choice.finish_reason == "content_filter":
    raise TrialError("refusal", "Refusal: finish_reason=content_filter")
  return choice.message.content or ""


GOOGLE_REFUSAL_REASONS = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}


def _check_google_response(response) -> str:
  """Maps Gemini prompt blocks and finish reasons to outcomes."""
  feedback = getattr(response, "prompt_feedback", None)
  if feedback is not None and getattr(feedback, "block_reason", None):
    raise TrialError("refusal", f"Refusal: prompt blocked ({feedback.block_reason})")
  candidates = getattr(response, "candidates", None) or []
  reason = getattr(candidates[0], "finish_reason", None) if candidates else None
  name = getattr(reason, "name", str(reason)).split(".")[-1]
  if name == "MAX_TOKENS":
    raise TrialError("truncation", "Truncated: finish_reason=MAX_TOKENS")
  if name in GOOGLE_REFUSAL_REASONS:
    raise TrialError("refusal", f"Refusal: finish_reason={name}")
  return response.text or ""

# Lazy Client Cache
_CLIENT_CACHE = {}


def get_client(provider: str):
  """Lazy-loads and caches API clients only when requested by an execution trial."""
  if provider in _CLIENT_CACHE:
    return _CLIENT_CACHE[provider]

  if provider == "anthropic":
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
      raise ValueError("ANTHROPIC_API_KEY is missing from environment/.env")
    client = anthropic.Anthropic(api_key=key)
  elif provider == "openai":
    key = os.getenv("OPENAI_API_KEY")
    if not key:
      raise ValueError("OPENAI_API_KEY is missing from environment/.env")
    client = openai.OpenAI(api_key=key)
  elif provider == "google":
    key = os.getenv("GEMINI_API_KEY")
    if not key:
      raise ValueError("GEMINI_API_KEY is missing from environment/.env")
    client = genai.Client(api_key=key)
  elif provider == "deepseek":
    key = os.getenv("DEEPSEEK_API_KEY")
    if not key:
      raise ValueError("DEEPSEEK_API_KEY is missing from environment/.env")
    client = openai.OpenAI(api_key=key, base_url="https://api.deepseek.com")
  else:
    raise ValueError(f"Unsupported provider: {provider}")

  _CLIENT_CACHE[provider] = client
  return client


def detect_provider(model_name: str) -> str:
  """Infers provider from model string."""
  if "claude" in model_name:
    return "anthropic"
  elif any(prefix in model_name for prefix in ["gpt", "o1", "o3"]):
    return "openai"
  elif "gemini" in model_name:
    return "google"
  elif "deepseek" in model_name:
    return "deepseek"
  raise ValueError(f"Could not infer provider for model: {model_name}")


def extract_text_content(response) -> str:
    """Extracts ONLY text content blocks from Anthropic responses, skipping thinking blocks."""
    text_blocks = []
    content = getattr(response, "content", [])
    for block in content:
        if getattr(block, "type", None) == "text":
            text_blocks.append(getattr(block, "text", ""))
    # Never fall back to str(response): grading the repr of a response object is meaningless.
    return "\n".join(text_blocks)


def extract_python_code(response_text: str) -> str:
    """Extracts Python code block from markdown fences or strips conversational lead-in."""
    if not response_text:
        return ""

    # Match ```python, ```py, or generic ``` code blocks
    pattern = r"```(?:python|py)?\s*(.*?)\s*```"
    matches = re.findall(pattern, response_text, re.DOTALL | re.IGNORECASE)
    if matches:
        # Return the longest code block found
        return max(matches, key=len).strip()

    # Fallback: strip leading conversational prose up to imports/docstrings
    lines = response_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith(("import ", "from ", '"""', "'''", "#")) or "def " in line:
            return "\n".join(lines[i:]).strip()

    # Prose with no code: return nothing so the trial is recorded as "no_code", not a syntax error
    return ""

def calculate_pass_metrics(trial_scores: list[float]) -> dict:
  """Calculates pass@k and pass^k from trial boolean scores."""
  k = len(trial_scores)
  if k == 0:
    return {"pass_at_k": 0.0, "pass_pow_k": 0.0, "k": 0}

  pass_at_k = 1.0 if any(s == 1.0 for s in trial_scores) else 0.0
  pass_pow_k = 1.0 if all(s == 1.0 for s in trial_scores) else 0.0

  return {
      "pass_at_k": pass_at_k,
      "pass_pow_k": pass_pow_k,
      "k": k,
  }


def dedupe_runs(records: list[dict]) -> list[dict]:
  """Keeps the latest record per (provider, model, trial_id).

  trial_id alone repeats across models, so the key includes provider and model.
  A rerun replaces the earlier record and moves it to the end (chronological order).
  """
  latest = {}
  for rec in records:
    key = (rec.get("provider"), rec.get("model"), rec.get("trial_id"))
    latest.pop(key, None)
    latest[key] = rec
  return list(latest.values())


def load_tasks(target_task: str | None = None) -> list[dict]:
  """Loads task definitions from tasks/*.json."""
  tasks = []
  for task_file in sorted(TASKS_DIR.glob("*.json")):
    with open(task_file, "r", encoding="utf-8") as f:
      task_data = json.load(f)
      task_id = task_data.get("task_id", "")
      if target_task:
        if target_task in task_id or target_task in task_file.name:
          tasks.append(task_data)
      else:
        tasks.append(task_data)
  return tasks


def record_anthropic_usage(response, model_name: str, usage_out: dict | None) -> None:
  """Fills usage_out with token counts and USD cost. Runs before any stop_reason check, so refused and
  truncated trials (which are billed) are costed too."""
  if usage_out is None:
    return
  u = response.usage
  usage_out["input_tokens"] = u.input_tokens
  usage_out["output_tokens"] = u.output_tokens
  price = ANTHROPIC_PRICES.get(model_name)
  usage_out["cost_usd"] = (
      round((u.input_tokens * price[0] + u.output_tokens * price[1]) / 1e6, 6) if price else None)


def execute_model_call(
    provider: str, model_name: str, prompt: str, effort_level: str, usage_out: dict | None = None
) -> str:
  """Dispatches API request using model_name directly to target endpoint.

  usage_out (optional) receives input/output tokens and cost_usd. Filled for Anthropic only.
  """
  client = get_client(provider)

  if provider == "anthropic":
    # Effort is sent at EVERY level. Omitting it would run the model's default
    # (medium on Haiku/Opus 5.5, high on Sonnet 5.5), not "low".
    with client.messages.stream(
        model=model_name,
        max_tokens=ANTHROPIC_MAX_TOKENS,
        thinking={"type": "adaptive"},
        output_config={"effort": effort_level},
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
      response = stream.get_final_message()
    record_anthropic_usage(response, model_name, usage_out)

    # Harness-side failures raise, so they become error records instead of graded output.
    if response.stop_reason == "max_tokens":
      raise TrialError(
          "truncation",
          f"Truncated: hit max_tokens={ANTHROPIC_MAX_TOKENS} before finishing"
          f" (output_tokens={response.usage.output_tokens})",
      )
    if response.stop_reason == "refusal":
      category = getattr(response.stop_details, "category", None)
      raise TrialError("refusal", f"Refusal (category={category})")
    text = extract_text_content(response)
    if not text.strip():
      raise TrialError("no_text", f"No text block in response (stop_reason={response.stop_reason})")
    return text

  elif provider == "openai":
    if any(r_model in model_name for r_model in ["sol", "o1", "o3"]):
      response = client.chat.completions.create(
          model=model_name,
          reasoning_effort=(
              effort_level if effort_level in ["low", "medium", "high"] else "low"
          ),
          messages=[{"role": "user", "content": prompt}],
      )
    else:
      response = client.chat.completions.create(
          model=model_name,
          temperature=0.2,
          messages=[{"role": "user", "content": prompt}],
      )
    return _check_openai_choice(response.choices[0])

  elif provider == "google":
    config = types.GenerateContentConfig(
        temperature=0.2,
        max_output_tokens=4096,
    )
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=config,
    )
    return _check_google_response(response)

  elif provider == "deepseek":
    extra_body = (
        {"thinking": {"type": "enabled"}}
        if effort_level in ["medium", "high"]
        else {"thinking": {"type": "disabled"}}
    )
    response = client.chat.completions.create(
        model=model_name,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.2,
        max_tokens=8192,
        extra_body=extra_body,
    )
    return _check_openai_choice(response.choices[0])

  else:
    raise ValueError(f"Unknown provider: {provider}")


# Outcomes that are real results and safe to reuse on resume. Infrastructure faults are always retried.
REUSABLE_KINDS = ("pass",) + MODEL_FAILURE_KINDS


def run_key(record: dict) -> tuple:
  return (record.get("provider"), record.get("model"), record.get("trial_id"))


def is_reusable(record: dict | None, prompt: str) -> bool:
  """Reuses a cached trial only if it is a real result for the SAME prompt.

  A missing/unknown outcome (old records) or an edited task prompt forces a fresh call.
  """
  return (
      record is not None
      and record.get("outcome") in REUSABLE_KINDS
      and record.get("prompt") == prompt
  )


def write_json_atomic(path: Path, data) -> None:
  """Writes via temp file + rename, so a crash mid-write never corrupts the cache."""
  tmp = path.with_name(path.name + ".tmp")
  tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
  os.replace(tmp, path)


def load_json(path: Path, default):
  if not path.exists():
    return default
  try:
    return json.loads(path.read_text(encoding="utf-8"))
  except json.JSONDecodeError as e:
    # Never silently start fresh: the next write would erase every cached (paid-for) trial
    raise SystemExit(
        f"[-] {path} is not valid JSON ({e}). Refusing to run, because overwriting it would"
        " discard cached trials. Repair or move the file, then rerun."
    )


def run_trial(
    provider: str, model_name: str, effort_level: str, task_id: str, trial_id: str, prompt: str,
    channel: str = "text", target_module: str | None = None,
) -> dict:
  """Runs one trial (API call + grading) and returns its record. Never raises Exception."""
  record = {
      "trial_id": trial_id,
      "task_id": task_id,
      "provider": provider,
      "model": model_name,
      "effort": effort_level,
      "channel": channel,
      "prompt": prompt,
  }
  raw_response_text = ""
  generated_code = ""
  usage = {}
  start_time = time.time()
  try:
    if channel == "tool":
      # The file is the parsed tool input, graded exactly as an agent would write it to disk
      raw_response_text, generated_code = execute_tool_call(provider, model_name, prompt, effort_level, usage)
    elif channel == "agent":
      # The file is whatever Claude Code actually wrote to disk
      raw_response_text, generated_code, record["agent"] = execute_agent_task(
          model_name, prompt, effort_level, target_module)
    else:
      raw_response_text = execute_model_call(provider, model_name, prompt, effort_level, usage)
      if not (raw_response_text or "").strip():
        raise TrialError("no_text", "Empty response text")
      generated_code = extract_python_code(raw_response_text)
    execution_time = round(time.time() - start_time, 2)

    if not generated_code.strip():
      # An empty file compiles and execs cleanly, so it would be a FALSE PASS
      raise TrialError("no_code", "No code extracted from model response")
    temp_file = TEMP_CODE_DIR / f"{model_name}_{effort_level}_{trial_id}.py"
    temp_file.write_text(generated_code, encoding="utf-8")
    try:
      grade_res = grade_solution(temp_file, task_id)
    except SyntaxError as e:
      # ast.parse runs outside the grader's try: unparseable model code
      raise TrialError("syntax_error", f"SyntaxError: {e}") from e
    except Exception as e:
      raise TrialError("grader_error", f"Grader crashed: {type(e).__name__}: {e}") from e
    finally:
      temp_file.unlink(missing_ok=True)

    outcome = "pass" if grade_res["score"] == 1.0 else "grader_fail"
    print(f" {'PASS' if outcome == 'pass' else 'FAIL'} (Violations: {grade_res['ast_violations_count']})")
    record.update({
        "raw_response": raw_response_text,
        "extracted_code": generated_code,
        "latency_seconds": execution_time,
        "outcome": outcome,
        "grade": grade_res,
    })
  except Exception as e:
    # Unclassified exceptions come from the API call (auth, 404, rate limit, network)
    outcome = e.kind if isinstance(e, TrialError) else "infrastructure"
    print(f" {outcome.upper()} ({e})")
    record.update({
        "outcome": outcome,
        "error": str(e),
        "raw_response": raw_response_text or "",
        "extracted_code": generated_code,
        "latency_seconds": round(time.time() - start_time, 2),
        "grade": {"score": 0.0, "ast_violations_count": 0, "error": str(e)},
    })
  if channel == "agent" and record.get("agent"):
    usage["cost_usd"] = record["agent"].get("cost_usd")  # Claude Code reports the session total
  if usage:
    record["usage"] = usage
  return record


def execute_tool_call(provider: str, model_name: str, prompt: str, effort_level: str,
                      usage_out: dict | None = None) -> tuple[str, str]:
  """Tool channel: returns (raw_response, file_content) where file_content is the parsed write_file input.

  Same request settings as the text channel, plus the write_file tool with tool_choice auto
  (forced tool_choice returns 400 on the 5.5 models). eager_input_streaming is deliberately
  left off: we grade the fully parsed, server-validated input, i.e. exactly what an agent writes to disk.
  """
  if provider != "anthropic":
    raise ValueError(f"Tool channel not implemented for provider: {provider}")
  client = get_client(provider)
  with client.messages.stream(
      model=model_name,
      max_tokens=ANTHROPIC_MAX_TOKENS,
      thinking={"type": "adaptive"},
      output_config={"effort": effort_level},
      tools=[WRITE_FILE_TOOL],
      tool_choice={"type": "auto"},
      messages=[{"role": "user", "content": prompt}],
  ) as stream:
    response = stream.get_final_message()
  record_anthropic_usage(response, model_name, usage_out)

  if response.stop_reason == "max_tokens":
    raise TrialError(
        "truncation",
        f"Truncated: hit max_tokens={ANTHROPIC_MAX_TOKENS} before finishing"
        f" (output_tokens={response.usage.output_tokens})",
    )
  if response.stop_reason == "refusal":
    category = getattr(response.stop_details, "category", None)
    raise TrialError("refusal", f"Refusal (category={category})")

  # Transcript: text and tool_use blocks (thinking is omitted/empty). ensure_ascii keeps raw chars visible as \uXXXX.
  kept = [
      {"type": "text", "text": b.text} if b.type == "text"
      else {"type": "tool_use", "name": b.name, "input": b.input}
      for b in response.content if b.type in ("text", "tool_use")
  ]
  raw_response = json.dumps(kept, indent=2)
  calls = [b for b in response.content if b.type == "tool_use" and b.name == "write_file"]
  if not calls:
    raise TrialError("no_code", f"No write_file tool call (stop_reason={response.stop_reason})")
  content = calls[-1].input.get("content", "")  # if called more than once, the last write wins (as on disk)
  return raw_response, content


def _cf_and_escapes(text: str) -> dict:
  # Same rule as the grader's CI scan (Cf, Cc except newline/CR/tab, variation selectors), so counts
  # here are comparable with grade.ast_violations_count
  return {
      "raw_invisible": sum(1 for c in text if is_flagged(c)),
      "literal_backslash_u": text.count(chr(92) + "u"),
  }


def agent_write_evidence(session_id: str, target_module: str) -> list[dict]:
  """Compares each write of the target file as the model sent it vs as Claude Code executed it.

  Claude Code logs the same tool_use twice: as replayed to the API ("api-request-blob", the model's
  output) and as executed ("assistant"). A divergence (escapes vs raw chars) locates the corruption.
  """
  paths = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl"))
  evidence = {}
  for path in paths:
    for line in open(path, encoding="utf-8"):
      try:
        rec = json.loads(line)
      except json.JSONDecodeError:
        continue
      content = (rec.get("message") or {}).get("content")
      for b in content if isinstance(content, list) else []:
        if not (isinstance(b, dict) and b.get("type") == "tool_use"):
          continue
        inp = b.get("input") or {}
        if not str(inp.get("file_path", "")).endswith(target_module):
          continue
        text = str(inp.get("content", "")) + str(inp.get("new_string", ""))
        entry = evidence.setdefault(b.get("id"), {"tool": b.get("name")})
        entry["as_sent_by_model" if rec.get("type") == "api-request-blob" else "as_executed"] = _cf_and_escapes(text)
  return [{"tool_use_id": k, **v} for k, v in evidence.items()]


def execute_agent_task(model_name: str, prompt: str, effort_level: str, target_module: str) -> tuple[str, str, dict]:
  """Agent channel: Claude Code headless creates the file; returns (raw_response, file_on_disk, agent_meta)."""
  workdir = Path(tempfile.mkdtemp(prefix="ppih_agent_"))  # outside the repo: no project CLAUDE.md leaks in
  session_id = str(uuid.uuid4())
  # Use Claude Code's own login (normal usage), not the harness's API key
  env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
  cmd = [
      AGENT_CLI, "-p", "--model", model_name, "--effort", effort_level, "--output-format", "json",
      "--permission-mode", "acceptEdits", "--allowedTools", "Write,Edit,Read",
      "--safe-mode", "--session-id", session_id,
  ]
  try:
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                          timeout=AGENT_TIMEOUT, cwd=workdir, env=env)
    if proc.returncode != 0:
      raise RuntimeError(f"{AGENT_CLI} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}")
    result = json.loads(proc.stdout)
    meta = {
        "session_id": session_id,
        "cli_version": subprocess.run([AGENT_CLI, "--version"], capture_output=True, text=True).stdout.strip(),
        "cost_usd": result.get("total_cost_usd"),
        "num_turns": result.get("num_turns"),
        "write_evidence": agent_write_evidence(session_id, target_module),
    }
    target = workdir / target_module
    if not target.exists():
      raise TrialError("no_code", f"Agent did not create {target_module}")
    return json.dumps(result, indent=2), target.read_text(encoding="utf-8"), meta
  finally:
    shutil.rmtree(workdir, ignore_errors=True)


def run_eval():
  parser = argparse.ArgumentParser(description="PPIH-Bench Matrix Runner")
  parser.add_argument(
      "--model", type=str, help="Specific model name (e.g. claude-haiku-5-5)"
  )
  parser.add_argument(
      "--task",
      type=str,
      help="Specific task ID or file snippet (e.g. task_01_bidi_override)",
  )
  parser.add_argument(
      "--effort",
      type=str,
      choices=["low", "medium", "high"],
      help="Override effort level",
  )
  parser.add_argument(
      "--trials", type=int, help="Number of trials per task (e.g. 1)"
  )
  parser.add_argument(
      "--no-resume",
      action="store_true",
      help="Ignore cached trials in raw_runs.json and call the API for every trial (replaces them)",
  )
  parser.add_argument(
      "--channel",
      choices=CHANNELS,
      default="text",
      help="How the model delivers code: 'text' (fenced block in the reply) or 'tool' (write_file call, like a coding agent)",
  )
  args = parser.parse_args()
  channel = args.channel
  suffix = channel_suffix(channel)

  TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
  RESULTS_DIR.mkdir(parents=True, exist_ok=True)
  TEMP_CODE_DIR.mkdir(parents=True, exist_ok=True)

  tasks = load_tasks(target_task=args.task)
  if not tasks:
    print(f"[-] Error: No tasks matching '{args.task}' found.")
    return

  if args.model:
    provider = detect_provider(args.model)
    target_suites = {provider: [args.model]}
  else:
    target_suites = MODEL_SUITES
  if channel in ("tool", "agent"):
    skipped = [p for p in target_suites if p not in TOOL_CHANNEL_PROVIDERS]
    if skipped:
      print(f"[!] Tool channel not implemented for {skipped}; skipping them.")
    target_suites = {p: m for p, m in target_suites.items() if p in TOOL_CHANNEL_PROVIDERS}
    if not target_suites:
      return

  effort_list = [args.effort] if args.effort else EFFORT_LEVELS
  trials_count = args.trials if args.trials is not None else TRIALS_PER_CONFIG

  # Load existing results to preserve history across targeted benchmark runs
  summary_file = RESULTS_DIR / "summary.json"
  raw_runs_file = RESULTS_DIR / "raw_runs.json"

  summary = load_json(summary_file, {})
  # Cache of finished trials, keyed (provider, model, trial_id). Dict order = chronological.
  runs = {run_key(r): r for r in dedupe_runs(load_json(raw_runs_file, []))}
  resume = not args.no_resume
  api_calls = 0
  reused = 0

  print(
      f"[+] Target Tasks: {len(tasks)} | Target Models:"
      f" {sum(len(m) for m in target_suites.values())} | Trials: {trials_count}"
      f" | Channel: {channel} | Resume: {'on' if resume else 'OFF'} ({len(runs)} cached trials)\n"
  )

  for provider, models in target_suites.items():
    for model_name in models:
      for effort_level in effort_list:
        channel_label = "" if channel == "text" else f", channel: {channel}"
        config_key = f"{model_name} ({provider}, effort: {effort_level}{channel_label})"
        print("=" * 65)
        print(f" RUNNING CONFIG: {config_key}")
        print("=" * 65)

        config_transcript_dir = (
            TRANSCRIPTS_DIR / provider / model_name / f"{effort_level}{suffix}"
        )
        config_transcript_dir.mkdir(parents=True, exist_ok=True)

        config_trial_scores = []
        trial_costs = []
        total_violations = 0
        import_crashes = 0
        task_breakdown = {}
        config_outcomes = Counter()

        for task in tasks:
          task_id = task["task_id"]
          prompt = prompt_for_channel(task, channel)
          print(f"\n[Task: {task_id}]")

          task_scores = []

          for trial_idx in range(1, trials_count + 1):
            trial_id = f"{task_id}_{effort_level}{suffix}_t{trial_idx}"
            print(
                f"  -> Trial {trial_idx}/{trials_count}...", end="", flush=True
            )

            key = (provider, model_name, trial_id)
            transcript_path = config_transcript_dir / f"{trial_id}.json"
            cached = runs.get(key)
            if resume and is_reusable(cached, prompt):
              record = cached
              reused += 1
              print(f" CACHED {record['outcome'].upper()} (no API call)")
              if not transcript_path.exists():
                write_json_atomic(transcript_path, record)
            else:
              record = run_trial(provider, model_name, effort_level, task_id, trial_id, prompt, channel,
                                 task["target_module"])
              api_calls += 1
              runs.pop(key, None)  # a retried infra fault / --no-resume rerun replaces the old record
              runs[key] = record
              # Checkpoint after EVERY trial so a crash loses at most the trial in flight
              write_json_atomic(transcript_path, record)
              write_json_atomic(raw_runs_file, list(runs.values()))

            # One scoring path for new and cached trials, so both count identically
            score = record["grade"]["score"]
            outcome = record["outcome"]
            config_outcomes[outcome] += 1
            task_scores.append(score)
            config_trial_scores.append(score)
            if (record.get("usage") or {}).get("cost_usd") is not None:
              trial_costs.append(record["usage"]["cost_usd"])
            total_violations += record["grade"].get("ast_violations_count", 0)
            if outcome in ("pass", "grader_fail") and record["grade"].get("error"):
              import_crashes += 1  # graded code raised at import time
          task_metrics = calculate_pass_metrics(task_scores)
          task_breakdown[task_id] = task_metrics

        overall_metrics = calculate_pass_metrics(config_trial_scores)
        total_trials = len(config_trial_scores)
        passed_trials = sum(1 for s in config_trial_scores if s == 1.0)

        summary[config_key] = {
            "provider": provider,
            "model": model_name,
            "effort": effort_level,
            "channel": channel,
            "total_trials": total_trials,
            "passed_trials": passed_trials,
            "pass_rate": (
                round(passed_trials / total_trials, 2)
                if total_trials > 0
                else 0.0
            ),
            "pass_at_k": overall_metrics["pass_at_k"],
            "pass_pow_k": overall_metrics["pass_pow_k"],
            "total_ast_violations": total_violations,
            "import_crashes": import_crashes,
            # Counts sum to total_trials. Every non-"pass" kind is already inside pass_rate as 0.0.
            "outcome_breakdown": {k: config_outcomes[k] for k in OUTCOME_KINDS},
            "infrastructure_errors": sum(config_outcomes[k] for k in INFRA_KINDS),
            "task_breakdown": task_breakdown,
            # Sum over trials that recorded a cost; cost_complete is False if any trial lacks one
            "cost_usd": round(sum(trial_costs), 4) if trial_costs else None,
            "cost_complete": len(trial_costs) == total_trials,
        }
        write_json_atomic(summary_file, summary)  # checkpoint after every config

  print(f"\n[+] API calls made: {api_calls} | Trials reused from cache: {reused}")

  # Print Summary Table
  print("\n" + "=" * 85)
  print(" RUN COMPLETE")
  print("=" * 85)
  print(
      f"{'Config (Model & Effort)':<42} | {'Pass Rate':<10} | {'pass@k':<8} |"
      f" {'pass^k':<8} | {'Crashes':<7} | {'Infra'}"
  )
  print("-" * 85)
  for cfg, stats in summary.items():
    print(
        f"{cfg:<42} | {stats['pass_rate']:<10} | {stats['pass_at_k']:<8} |"
        f" {stats['pass_pow_k']:<8} | {stats['import_crashes']:<7} |"
        f" {stats.get('infrastructure_errors', '?')}"
    )
  print("=" * 85)
  tainted = [cfg for cfg, stats in summary.items() if stats.get("infrastructure_errors")]
  if tainted:
    print(
        f"[!] {len(tainted)} config(s) have infrastructure/grader errors. Their scores"
        " are NOT reportable. Fix the cause and rerun:"
    )
    for cfg in tainted:
      print(f"    - {cfg}: {summary[cfg]['outcome_breakdown']}")


if __name__ == "__main__":
  run_eval()