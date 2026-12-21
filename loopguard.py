# Copyright 2026 PLE entry authors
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

"""Repetition recovery for the tool-calling loop (Phase 1H-C). Standard library only.

The baseline loop has no guard against a model that issues the same failing tool call over and over: in the first
real pilot run 172 of 197 calls were one identical failing command (166 in a row, about 3.6 hours). This module
detects that, gives the model corrective feedback, suggests alternative ways to proceed, blocks a call that is
provably futile, and ends a hopeless loop. Every threshold is configurable and the whole guard is off unless
`LOOP_GUARD=1`, so with the flag unset the harness behaves exactly like the baseline.

Design rules (competition guardrails):
  * Generic. Nothing here knows a task, a file name, a task ID or an answer. It looks only at the shape of tool calls
    (tool name and arguments) and at whether the same output came back.
  * Fail open. Any internal error disables the guard for the rest of the run instead of breaking the loop.
  * Bounded. Feedback tiers are capped, blocking is capped, total interventions are capped, and a loop that ignores
    all of that ends the run with the normal wrap-up (`finish`), so work already written is kept and graded.
  * Content-free telemetry: counters and hashes only (`summary()`), never arguments or outputs.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import os
import re
import shlex
from typing import Any


def _flag(name: str, default: bool) -> bool:
  value = os.environ.get(name)
  return default if value is None or value == "" else value.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
  try:
    return int(os.environ.get(name, "") or default)
  except ValueError:
    return default


@dataclasses.dataclass
class Config:
  """Thresholds. All come from the environment so a run can be ablated without a code change."""

  enabled: bool = False
  feedback_at: int = 2  # consecutive identical call+output pairs before the first corrective note
  strategy_at: int = 3  # ... before the note adds alternative strategies and the local diagnosis
  block_at: int = 4  # ... before an identical next call is refused without being run
  max_blocks_in_row: int = 3  # refused identical calls in a row before the run is wrapped up
  success_factor: int = 2  # identical *successful* repeats need this many times more repetitions
  window: int = 12  # alternating loops: look at this many recent calls
  window_repeat: int = 5  # ... a failing call seen this often in the window gets a note
  max_interventions: int = 40  # total notes+blocks per run; after that the guard stays silent (fail open)
  hints: bool = True  # include the local, static diagnosis of inline Python (never executes anything)

  @classmethod
  def from_env(cls) -> "Config":
    return cls(
        enabled=_flag("LOOP_GUARD", False),
        feedback_at=max(2, _int("LOOP_GUARD_FEEDBACK_AT", 2)),
        strategy_at=max(2, _int("LOOP_GUARD_STRATEGY_AT", 3)),
        block_at=max(3, _int("LOOP_GUARD_BLOCK_AT", 4)),
        max_blocks_in_row=max(1, _int("LOOP_GUARD_MAX_BLOCKS", 3)),
        success_factor=max(1, _int("LOOP_GUARD_SUCCESS_FACTOR", 2)),
        window=max(4, _int("LOOP_GUARD_WINDOW", 12)),
        window_repeat=max(3, _int("LOOP_GUARD_WINDOW_REPEAT", 5)),
        max_interventions=max(1, _int("LOOP_GUARD_MAX_INTERVENTIONS", 40)),
        hints=_flag("LOOP_GUARD_HINTS", True),
    )


# trailing status lines the harness appends to every tool result; they change from call to call and must not make
# two identical outputs look different
_NOISE = re.compile(r"\n\[\d+ minutes left\]\s*$")
_COMPOUND = re.compile(r";\s*(for|while|if|with|try|def|class|async|match)\b")


def canonical(args: Any) -> str:
  try:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
  except (TypeError, ValueError):
    return repr(args)


def digest(text: str) -> str:
  return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]


def call_key(name: str, args: Any) -> str:
  return digest(name + "\0" + canonical(args))


def result_key(result: str) -> str:
  return digest(_NOISE.sub("", result or ""))


def is_failure(name: str, result: str) -> bool:
  """True when a tool result reports failure (a non-zero exit code, a timeout or an error line)."""
  text = (result or "").lstrip()
  if text.startswith("error"):
    return True
  if name == "bash" or text.startswith("exit code"):
    first = text.splitlines()[0] if text else ""
    m = re.match(r"exit code (-?\d+)", first)
    return bool(m and m.group(1) != "0") or "(timed out)" in first
  return False


def inline_python(args: Any) -> str | None:
  """Returns the code of a `python -c <code>` command, or None. Parses only; never executes."""
  command = args.get("command") if isinstance(args, dict) else None
  if not isinstance(command, str):
    return None
  try:
    argv = shlex.split(command)
  except ValueError:
    return None
  for i, word in enumerate(argv[:-1]):
    if re.fullmatch(r"python[0-9.]*", os.path.basename(word)) and argv[i + 1] == "-c" and i + 2 < len(argv):
      return argv[i + 2]
  return None


def diagnose_inline_python(args: Any) -> str:
  """A short, generic, static diagnosis of an inline Python snippet that fails to parse ('' if it parses)."""
  code = inline_python(args)
  if code is None:
    return ""
  try:
    ast.parse(code)
    return ""
  except SyntaxError as exc:
    line = exc.lineno or 1
    out = f"Local check of the Python code in your -c argument: it does not parse ({exc.msg}, line {line})."
    if _COMPOUND.search(code):
      out += (
          " A compound statement (for, while, if, with, try, def, class) cannot follow ';' on the same line; put it on"
          " its own line, or write the script to a file."
      )
    return out
  except (ValueError, RecursionError, MemoryError):
    return ""


STRATEGIES = (
    "Other ways to proceed: (1) write the code to a file with write_file and run that file with bash, which avoids"
    " shell quoting and gives line numbers; (2) run a smaller piece first to isolate the problem; (3) re-read the"
    " input or the previous output before trying again; (4) if the approach itself is the obstacle, pick a different"
    " method."
)


@dataclasses.dataclass
class Decision:
  action: str = "run"  # run | block | wrap_up
  message: str = ""


class LoopGuard:
  """Tracks recent calls and decides whether to add feedback, refuse a call, or end a hopeless loop."""

  def __init__(self, config: Config | None = None):
    self.cfg = config or Config.from_env()
    self.history: list[tuple[str, str, bool]] = []  # (call key, result key, failed)
    self.run_len = 0  # consecutive identical (call, output) pairs ending the history
    self.blocks_in_row = 0
    self.broken = False
    self.counters = {
        "calls": 0, "repeat_runs": 0, "max_run": 0, "notes": 0, "strategy_notes": 0, "window_notes": 0,
        "blocked": 0, "wrap_ups": 0, "hints": 0, "errors": 0,
    }
    self.last_window_note = -999

  @property
  def active(self) -> bool:
    return self.cfg.enabled and not self.broken

  def _need(self, base: int, failed: bool) -> int:
    return base if failed else base * self.cfg.success_factor

  def before(self, name: str, args: Any) -> Decision:
    """Call before running a tool. A `block` decision must not be executed; `wrap_up` ends the run."""
    if not self.active:
      return Decision()
    try:
      if not self.history:
        return Decision()
      key = call_key(name, args)
      last_key, _, last_failed = self.history[-1]
      if key != last_key or self.run_len < self._need(self.cfg.block_at - 1, last_failed):
        self.blocks_in_row = 0
        return Decision()
      if self.counters["blocked"] + self.counters["notes"] >= self.cfg.max_interventions:
        return Decision()
      if self.blocks_in_row >= self.cfg.max_blocks_in_row:
        self.counters["wrap_ups"] += 1
        return Decision("wrap_up", f"the same call was refused {self.blocks_in_row} times in a row")
      self.blocks_in_row += 1
      self.counters["blocked"] += 1
      msg = (
          f"[loop-guard] Not run: this call is identical to your last {self.run_len} calls, which all returned the"
          f" same output, so running it again cannot change the result. Change the call before trying again. "
          f"{STRATEGIES}"
      )
      hint = self._hint(args)
      return Decision("block", msg + (" " + hint if hint else ""))
    except Exception:  # pylint: disable=broad-exception-caught
      self._fail_open()
      return Decision()

  def after(self, name: str, args: Any, result: str) -> str:
    """Call after a tool ran. Returns text to append to the result ('' when there is nothing to say)."""
    self.counters["calls"] += 1
    if not self.active:
      return ""
    try:
      key, rkey, failed = call_key(name, args), result_key(result), is_failure(name, result)
      if self.history and self.history[-1][0] == key and self.history[-1][1] == rkey:
        self.run_len += 1
        if self.run_len == 2:
          self.counters["repeat_runs"] += 1
      else:
        self.run_len = 1
        self.blocks_in_row = 0
      self.counters["max_run"] = max(self.counters["max_run"], self.run_len)
      self.history.append((key, rkey, failed))
      del self.history[: -max(self.cfg.window, 4) * 4]
      if self.counters["blocked"] + self.counters["notes"] >= self.cfg.max_interventions:
        return ""
      note = ""
      if self.run_len >= self._need(self.cfg.feedback_at, failed):
        self.counters["notes"] += 1
        note = (
            f"[loop-guard] You have made this exact call {self.run_len} times and got the same output each time"
            f"{' (it failed)' if failed else ''}. Repeating it will not change the result."
        )
        if self.run_len >= self._need(self.cfg.strategy_at, failed):
          self.counters["strategy_notes"] += 1
          note += " " + STRATEGIES
          hint = self._hint(args)
          if hint:
            note += " " + hint
        else:
          note += " Read the output carefully and change the call."
        return "\n" + note
      # alternating loops (A B A B ...): the same failing call keeps coming back inside a short window
      recent = self.history[-self.cfg.window:]
      if failed and sum(1 for k, _, f in recent if k == key and f) >= self.cfg.window_repeat:
        if len(self.history) - self.last_window_note >= self.cfg.window_repeat:
          self.last_window_note = len(self.history)
          self.counters["window_notes"] += 1
          self.counters["notes"] += 1
          return (
              f"\n[loop-guard] This call has failed {self.cfg.window_repeat} times in your last {len(recent)} calls."
              f" Retrying it unchanged is not working. {STRATEGIES}"
          )
      return ""
    except Exception:  # pylint: disable=broad-exception-caught
      self._fail_open()
      return ""

  def _hint(self, args: Any) -> str:
    if not self.cfg.hints:
      return ""
    hint = diagnose_inline_python(args)
    if hint:
      self.counters["hints"] += 1
    return hint

  def _fail_open(self) -> None:
    self.counters["errors"] += 1
    self.broken = True

  def summary(self) -> dict[str, Any]:
    """Content-free counters for the run's log."""
    return {"enabled": self.cfg.enabled, "broken": self.broken, **self.counters}
