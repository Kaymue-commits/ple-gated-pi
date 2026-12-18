# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
# Time kept back from the first pass for the deliverable gate and repair
# rounds. The first pass is stopped this long before the deadline (at most
# REVIEW_MAX_FRACTION of the whole budget), so a run that is still working
# when time runs short still gets checked and repaired.
REVIEW_RESERVE_SEC = 2700
REVIEW_MAX_FRACTION = 0.25
MAX_REPAIR_ROUNDS = 2
# A repair round is only started if at least this much time is left.
MIN_REPAIR_SEC = 240
CHECKPOINT = "/tmp/ple_checkpoint.md"
GATE_SCRIPT = "/tmp/ple_gate.py"
PREFINISH = "/tmp/ple_prefinish"
CONSTRAINTS = PREFINISH + "/constraints.json"
MCP_LOG = PREFINISH + "/mcp_log.json"
CATALOG_TIMEOUT_SEC = 30
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, put every"
    " deliverable exactly where and in the format the instruction asks, and"
    " check what you wrote. When you are done, reply with a short summary of"
    " what you delivered and where."
    "\n\nWorking rules:\n"
    "1. Deliver early: write a first complete version of every required"
    " deliverable well before the end, then improve it in place. A missing"
    " deliverable scores zero.\n"
    "2. Keep a checkpoint file at " + CHECKPOINT + " in the task container:"
    " the requirements and deliverable paths, key values with units, decisions"
    " and their sources, what is done and what is still open. Update it after"
    " each major step, and read it again if you lose track.\n"
    "3. Hard constraints first: list every required file, format, code clause,"
    " clearance, clash and unit rule from the instruction and task files, then"
    " write a small script that re-opens your deliverables and checks each one"
    " independently. Fix every failure and re-run the script after the fix."
    " Also write the hard constraints you found to " + CONSTRAINTS + " as"
    ' {{"constraints": [{{"id": "C001", "type": "numeric_upper_bound",'
    ' "variable": "...", "value": <computed>, "value_unit": "mm",'
    ' "limit": <from requirements>, "unit": "mm", "severity": "hard"}}]}}'
    " (types: numeric_upper_bound, numeric_lower_bound, equality, unit_consistency"
    " with expected_in_unit, material_match with value/expected, required_file"
    " with path, required_zip_member with path/member). Only record limits that"
    " the instruction or task files state. After any project-app action, record"
    " it in " + MCP_LOG + ' as [{{"op": "...", "required": true, "confirmed": true}}].' 
    " Keep units consistent (mm vs m, in vs mm, kip vs kN).\n"
    "4. Project apps (mail, document store, wiki, case tracking such as"
    " OpenProject or Nextcloud): use the MCP tools provided to you; they are"
    " already authenticated; they appear as tools named mcp__<server>__<tool>,"
    " or can be called from codemode scripts. Do not try to log in to the apps' own web or REST"
    " APIs with curl. If a task asks you to file, log or close something in an"
    " app, do it through those tools and confirm it.\n"
    "5. Do not end your turn while a deliverable is missing or a check fails."
    " Only reply with the final summary when everything is written and checked."
)


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  window = UNKNOWN_MODEL["contextWindow"]
  try:
    window = int(os.environ.get("PLE_CONTEXT_WINDOW") or window)
  except ValueError:
    pass
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **UNKNOWN_MODEL, "contextWindow": window}]
    models.write_text(json.dumps({"providers": {name: config}}))
  # Context management: Pi compacts (summarizes older turns) once the
  # conversation passes contextWindow - reserveTokens. Pi assumes 128000
  # tokens for a model it does not know; PLE_CONTEXT_WINDOW overrides that.
  # Trigger at about 70% of the window, keep about the latest 15%.
  settings = {
      "compaction": {
          "enabled": True,
          "reserveTokens": int(window * 0.30),
          "keepRecentTokens": int(window * 0.15),
      },
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  # "direct" exposure declares the MCP tools to the model like built-in
  # tools. With Pi's default ("codemode") exposure they are hidden behind
  # codemode scripts, and the template runs never called any MCP tool.
  servers = {
      s["name"]: {
          "url": relay.mcp_url(s["name"]),
          "timeout": 300,
          "exposure": "direct",
      }
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


FILE_RE = re.compile(
    r"(?:/|\b)[\w\-./]*[\w\-]\.(?:zip|docx|xlsx|pptx|pdf|py|ifc|json|dxf|csv|md)\b"
)
DELIVER_WORDS = re.compile(
    r"deliver|submit|submission|write|save|output|return|produce|named|file[d]?\b"
    r"|package|create|export|store",
    re.I,
)


def deliverable_candidates(instruction: str) -> list[str]:
  """Guesses deliverable paths/names from the task instruction.

  Looks at sentences that talk about delivering, writing, saving or submitting
  and collects file names with typical deliverable extensions. Input files
  named elsewhere are ignored unless they sit under an output/submission dir.
  """
  found: list[str] = []
  for sentence in re.split(r"(?<=[.!?])\s+|\n", instruction):
    if not DELIVER_WORDS.search(sentence):
      continue
    for m in FILE_RE.finditer(sentence):
      tok = m.group(0)
      if tok not in found:
        found.append(tok)
  # Always watch the common package names if the instruction mentions them.
  for common in ("submission.zip", "solution.py", "model.ifc"):
    if common in instruction and common not in found:
      found.append(common)
  return select_deliverables(found)


def select_deliverables(found: list[str]) -> list[str]:
  """Keeps only the files that are plausibly the graded deliverable.

  Package tasks name submission.zip (its members are inside the zip), the MEP
  routing tasks name solution.py, and site/model tasks name model.ifc. Other
  names in those instructions are inputs, templates or files the script
  writes. Otherwise the named documents (docx/xlsx/pdf) are kept, minus
  templates and superseded versions.
  """
  base = lambda t: t.rstrip("/").split("/")[-1].lower()
  for primary in ("submission.zip", "solution.py", "model.ifc"):
    hits = [t for t in found if base(t) == primary]
    if hits:
      hits.sort(key=lambda t: (not t.startswith("/"), -len(t)))
      return [hits[0]]
  out: list[str] = []
  for t in found:
    b = base(t)
    if b.endswith((".docx", ".xlsx", ".pdf", ".pptx")) and not re.search(
        r"template|_v\d|checklist|export|request|report\.xlsx", b
    ):
      if b not in [base(o) for o in out]:
        out.append(t)
  return out[:5]


STATE = {"baseline": None, "exit": None}


MEMBER_LINE = re.compile(
    r"^\s*(?:[-*]|\d+[.)])\s+`([^`/\\]+\.(?:csv|json|md|txt|xlsx|docx|pdf|dxf|ifc|py))`",
    re.M,
)


def zip_members_from_instruction(instruction: str) -> list[str]:
  """File names the instruction lists (numbered or bulleted, in backticks)
  when it says the deliverable zip contains them. Only used when the
  instruction talks about what the zip contains."""
  if not re.search(r"\b(?:contain\w*|include\w*|inside)\b", instruction, re.I):
    return []
  out: list[str] = []
  for m in MEMBER_LINE.finditer(instruction):
    if m.group(1) not in out and not m.group(1).lower().endswith(".zip"):
      out.append(m.group(1))
  # Names with a placeholder segment (e.g. CT_SCHEDULE_P.dxf, where P
  # stands for the plant code) are patterns, not literal member names.
  if any(re.search(r"(^|_)[A-Z](_|\.)", n) for n in out):
    return []
  return out


def manifest_for(
    candidates: list[str], instruction: str = ""
) -> dict[str, Any]:
  dels = []
  members = zip_members_from_instruction(instruction) if instruction else []
  for c in candidates:
    d: dict[str, Any] = {"path": c, "required": True}
    if members and c.rstrip("/").split("/")[-1].lower().endswith(".zip"):
      d["members"] = members
      d["members_at_root"] = True
    if c.rstrip("/").split("/")[-1].lower() == "solution.py":
      pass  # running agent code could have side effects
    dels.append(d)
  return {"deliverables": dels}


async def run_gate(
    session: taskbridge.Session, candidates: list[str]
) -> dict[str, Any]:
  """Runs prefinish/run_all.py in the task container (falls back to gate.py).

  The report is mapped to the old gate shape: "problems" lists deterministic
  failures (missing/invalid deliverables, hard constraint failures, unconfirmed
  app actions). UNKNOWN is recorded in "unknowns" and never counts as a pass,
  but it does not by itself start a repair round.
  """
  if not candidates:
    return {"checked": [], "problems": [], "note": "no deliverable candidates parsed"}
  try:
    await session.exec(f"mkdir -p {PREFINISH}", timeout_sec=60)
    for fn in ("run_all.py", "checkpoint.py"):
      await session.write_file(f"{PREFINISH}/{fn}", (HERE / "prefinish" / fn).read_text())
    await session.write_file(f"{PREFINISH}/deliverables.json", json.dumps(manifest_for(candidates, session.instruction)))
    cmd = (
        f"cd {PREFINISH} && python3 run_all.py --manifest deliverables.json"
        " --constraints constraints.json --mcp-log mcp_log.json"
        " --checkpoint /tmp/ple_checkpoint.md --report report.json"
        " --initial initial.json"
    )
    if mcp_required_flag[0]:
      cmd += " --require-mcp"
    if STATE["baseline"]:
      await session.write_file(f"{PREFINISH}/baseline.json", STATE["baseline"])
      cmd += " --baseline baseline.json"
    res = await session.exec(cmd + "; echo EXIT=$?", timeout_sec=900)
    out = res.get("output") or ""
    rep = None
    txt = out.split("\nEXIT=")[0]
    try:
      rep = json.loads(txt[txt.index("{"):])
    except Exception:
      rep = None
    if rep is None or rep.get("exit_code") == 4:
      raise RuntimeError(f"run_all unusable: {out[-400:]}")
    STATE["exit"] = rep.get("exit_code")
    STATE["baseline"] = json.dumps(rep)
    # checkpoint the verified state (atomic write in the container)
    await session.exec(
        f"cd {PREFINISH} && python3 -c \"import json,checkpoint;"
        " r=json.load(open('report.json'));"
        " checkpoint.save('checkpoint.json', 'verified' if r['exit_code']==0 else 'needs_repair',"
        " r['deliverables'], extra={'exit_code': r['exit_code']})\"",
        timeout_sec=120,
    )
    return {
        "checked": rep.get("deliverables", []),
        "problems": rep.get("failures", []),
        "unknowns": rep.get("unknowns", []),
        "checks": rep.get("checks", {}),
        "exit_code": rep.get("exit_code"),
        "changed_since_baseline": rep.get("changed_since_baseline", []),
    }
  except Exception as e:
    await session.log(f"harness: prefinish failed, falling back to gate.py: {e!r}")
  script = (HERE / "gate.py").read_text()
  await session.write_file(GATE_SCRIPT, script)
  arg = shlex.quote(json.dumps(candidates))
  res = await session.exec(f"python3 {GATE_SCRIPT} {arg}", timeout_sec=300)
  out = res.get("output") or ""
  for line in reversed(out.strip().splitlines()):
    try:
      return json.loads(line)
    except ValueError:
      continue
  return {"checked": [], "problems": [], "gate_error": out[-500:]}


mcp_required_flag = [False]


def looks_unfinished(message: str) -> bool:
  m = (message or "").strip()
  return (not m) or m == "[tool call]" or m.startswith("(pi stopped")


def review_prompt(
    instruction: str,
    report: dict[str, Any],
    candidates: list[str],
    unfinished: bool,
    rnd: int,
) -> str:
  lines = [
      f"Review round {rnd}. The first working session has ended."
      " You are now the reviewer and fixer for the same task.",
      "",
      "The task instruction was:",
      "-----",
      instruction,
      "-----",
      f"Read {CHECKPOINT} if it exists.",
  ]
  if unfinished:
    lines.append(
        "The previous session stopped without a final summary, so it may have"
        " been cut off in the middle of the work."
    )
  lines.append(
      "Verifier report (exit codes: 0 all mandatory checks pass, 1 hard"
      " constraint failure, 2 missing/invalid deliverable, 3 unresolved"
      " UNKNOWN, 4 checker error; UNKNOWN is not a pass):"
  )
  lines.append(json.dumps(report, indent=1)[:6000])
  if candidates:
    lines.append("Deliverables expected from the instruction: " + ", ".join(candidates))
  lines += [
      "",
      "Do this now:",
      "0. Targeted repair only: fix exactly the items listed under problems"
      " (failures). Keep every deliverable that already passed unchanged;"
      " do not regenerate the whole package."
      "1. Make sure every required deliverable exists at the exact path and in"
      " the exact format the instruction asks for, and opens correctly."
      " Create anything missing.",
      "2. Re-read the requirements and check every hard constraint (required"
      " files and members, schema, units, code clauses, clearances, clashes,"
      " totals) with a script that re-opens the deliverables. Fix failures."
      "3. If the task asks for actions in project apps (filing a document,"
      " logging or closing a case), do them with the MCP tools and confirm."
      "4. Re-run your checks after the last change, then reply with a short"
      " summary of what is delivered and where.",
  ]
  return "\n".join(lines)


async def run_pi(
    session: taskbridge.Session,
    argv: list[str],
    env: dict[str, str],
    work: str,
    prompt: bytes,
    run: "Run",
    stop_before_sec: float,
) -> Any:
  return await taskbridge.run_process(
      argv,
      session,
      env=env,
      cwd=work,
      on_line=run.on_line,
      stdin=prompt,
      stop_before_sec=stop_before_sec,
      log_prefix="pi: ",
  )


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task, then gates and repairs the deliverables.

  1. First pass: Pi works on the task, but is stopped early enough to keep
     REVIEW_RESERVE_SEC (at most REVIEW_MAX_FRACTION of the budget) for review.
  2. Deliverable gate: gate.py checks in the task container that the
     deliverables named in the instruction exist, are non-empty and open.
  3. Repair rounds: if the gate finds problems, or the first pass ended
     without a final summary, Pi is resumed in the same session (full
     context kept) with a review prompt, up to MAX_REPAIR_ROUNDS times, and
     the gate runs again after each round.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  budget = session.limits.get("agent_timeout_sec")
  reserve = REVIEW_RESERVE_SEC
  if isinstance(budget, (int, float)) and budget > 0:
    reserve = min(reserve, budget * REVIEW_MAX_FRACTION)
  candidates = deliverable_candidates(session.instruction)
  mcp_names = [str(s.get("name")) for s in session.mcp_servers if s.get("name")]
  mcp_required_flag[0] = bool(mcp_names)
  STATE["baseline"] = None
  note = NOTE.format(workdir=session.workdir)
  if mcp_names:
    note += (
        "\n\nMCP servers available for this task (already authenticated): "
        + ", ".join(mcp_names)
        + ". Use their tools for anything stored in those apps."
    )
  await session.log(
      f"harness: deliverable candidates {candidates}; mcp {mcp_names};"
      f" review reserve {reserve:.0f}s"
  )
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    sessions = pathlib.Path(scratch) / "sessions"
    sessions.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      base = [
          PI,
          "--print",
          "--mode",
          "json",
          "--session-dir",
          str(sessions),
          "-nc",
          "-ns",
          "-np",
          "-na",
          "-e",
          str(HERE / "task-tools.ts"),
          "--provider",
          name,
          "--model",
          model,
          "--thinking",
          THINKING,
          "--append-system-prompt",
          note,
      ]
      # Snapshot deliverables that already exist (starter/placeholder files)
      # before the agent starts, so an untouched starter is not a pass.
      try:
        if candidates:
          await session.exec(f"mkdir -p {PREFINISH}", timeout_sec=60)
          await session.write_file(f"{PREFINISH}/run_all.py", (HERE / "prefinish" / "run_all.py").read_text())
          await session.write_file(f"{PREFINISH}/deliverables.json", json.dumps(manifest_for(candidates, session.instruction)))
          await session.exec(f"cd {PREFINISH} && python3 run_all.py --manifest deliverables.json --snapshot initial.json", timeout_sec=300)
      except Exception as e:
        await session.log(f"harness: initial snapshot failed {e!r}")
      run = Run(session, model)
      done = await run_pi(
          session,
          base + ["--session-id", "ple-task"],
          env,
          str(work),
          session.instruction.encode(),
          run,
          STOP_BEFORE_SEC + reserve,
      )
      if not run.replies:
        raise RuntimeError(
            f"pi exited with {done.code} before the model answered:"
            f" {done.stderr[-2000:]}"
        )
      first_message = session.final_message

      # Deliverable gate and repair rounds, within the reserved time.
      try:
        report = await run_gate(session, candidates)
      except Exception as e:  # never lose the first pass over a gate error
        await session.log(f"harness: gate error {e!r}")
        report = {"checked": [], "problems": []}
      await session.log(f"harness: gate after first pass {json.dumps(report)[:1500]}")
      unfinished = looks_unfinished(first_message)
      for rnd in range(1, MAX_REPAIR_ROUNDS + 1):
        problems = report.get("problems") or []
        if not problems and not unfinished:
          break
        left = session.time_left()
        if left is not None and left < STOP_BEFORE_SEC + MIN_REPAIR_SEC:
          await session.log(f"harness: {left:.0f}s left, no repair round {rnd}")
          break
        if session.cancelled.is_set():
          break
        prompt = review_prompt(
            session.instruction, report, candidates, unfinished, rnd
        )
        await session.log(
            f"harness: repair round {rnd}: {len(problems)} problem(s),"
            f" unfinished={unfinished}"
        )
        before = run.replies
        try:
          await run_pi(
              session,
              base + ["--continue"],
              env,
              str(work),
              prompt.encode(),
              run,
              STOP_BEFORE_SEC,
          )
        except Exception as e:
          await session.log(f"harness: repair round {rnd} failed: {e!r}")
          break
        unfinished = run.replies == before or looks_unfinished(
            session.final_message
        )
        try:
          report = await run_gate(session, candidates)
        except Exception as e:
          await session.log(f"harness: gate error {e!r}")
          break
        await session.log(
            f"harness: gate after round {rnd} {json.dumps(report)[:1500]}"
        )
  final = session.final_message
  if looks_unfinished(final) and not looks_unfinished(first_message):
    final = first_message
  return final or "(pi stopped without a final message)"
