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

"""Deliverable awareness for the tool-calling loop (Phase 1H-J). Standard library only.

Why: in P1HR-ENH-SINGLE-01 the run used its whole time budget on exploration and slow model calls and ended with no
deliverable at all (verifier ERR_NO_SUBMISSION). With `DELIVERABLE_AWARE=1` the harness

* reads the task instruction it was given and finds the file or directory paths that the text asks the agent to write
  (a generic rule: a path-like token near a delivery word, that does not exist yet when the task starts);
* at a configurable share of the time budget asks the agent to write a first version now (`checkpoint`);
* when the time left falls to a reserve, tells the agent to stop exploring and assemble (`assembly`);
* before it accepts a text-only answer as the end of the run, checks that something exists at those paths, and if not
  sends the agent back to work (up to `DELIVERABLE_MAX_NUDGES` times);
* records, content-free, why the run ended and whether anything was found, and states a missing deliverable in the
  final summary instead of ending silently.

It never writes, edits or fabricates a deliverable, never reads graders or artifacts, and nothing depends on a task,
an ID or a file name: the paths come only from the instruction text at run time. When the instruction names no path,
the checks fall back to one generic reminder. Everything is off unless `DELIVERABLE_AWARE` is set.
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Any

# a path-like token: has a slash, and either ends with a slash (a directory) or has a short extension
_PATH = re.compile(r"(?<![\w/.\-])((?:/|\./)?(?:[\w.@+\-]+/)+(?:[\w.@+\-]*\.[A-Za-z0-9]{1,5}|))(?![\w/\-])")
_DELIVERY_WORDS = re.compile(
    r"\b(deliver\w*|submit\w*|submission|writ(?:e|ten|ing)|sav(?:e|ed|ing)|output\w*|produc(?:e|ed|ing)|creat(?:e|ed|ing)"
    r"|place|put|expected|results?|upload\w*)\b",
    re.I,
)
_TRAIL = ".,;:)]}'\"`"
CONTEXT_CHARS = 160
# a bare file name (no slash) with a common deliverable extension, e.g. "submit solution.py"
_BARE = re.compile(
    r"(?<![\w/.\-])([\w.@+\-]{1,60}\.(?:py|zip|ifc|csv|json|xlsx|xls|docx|pdf|md|txt|dxf|dwg|png|yaml|yml|xml|ipynb))(?![\w/\-])",
    re.I,
)


def _truthy(name: str) -> bool:
  return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _num(name: str, default: float) -> float:
  try:
    return float(os.environ.get(name, default))
  except ValueError:
    return default


def extract_candidates(instruction: str, workdir: str = "/") -> list[str]:
  """Returns the absolute paths the instruction seems to ask the agent to write, in order of appearance.

  A token counts when it looks like a path (a slash, plus an extension or a trailing slash) and a delivery word occurs
  within `CONTEXT_CHARS` characters of it. Relative paths are resolved against `workdir`.
  """
  found: list[str] = []
  text = instruction or ""
  for m in _PATH.finditer(text):
    token = m.group(1).rstrip(_TRAIL)
    if len(token) < 4 or token in ("./", "/"):
      continue
    # the words before the token, back to the start of its sentence or line: "write the result to <path>"
    before = text[max(0, m.start() - CONTEXT_CHARS): m.start()]
    cut = max(before.rfind(". "), before.rfind("\n"), before.rfind("? "), before.rfind("! "))
    if not _DELIVERY_WORDS.search(before[cut + 1:] if cut >= 0 else before):
      continue
    path = token if token.startswith("/") else os.path.normpath(os.path.join(workdir, token))
    if token.endswith("/") and not path.endswith("/"):
      path += "/"
    if path not in found:
      found.append(path)
  for m in _BARE.finditer(text):
    token = m.group(1).rstrip(_TRAIL)
    before = text[max(0, m.start() - CONTEXT_CHARS): m.start()]
    cut = max(before.rfind(". "), before.rfind("\n"), before.rfind("? "), before.rfind("! "))
    if not _DELIVERY_WORDS.search(before[cut + 1:] if cut >= 0 else before):
      continue
    path = os.path.normpath(os.path.join(workdir, token))
    if path not in found:
      found.append(path)
  return found[:12]


def _snapshot_command(paths: list[str]) -> str:
  parts = []
  for p in paths:
    q = shlex.quote(p)
    parts.append(
        f"if [ -d {q} ]; then echo \"D $(find {q} -type f 2>/dev/null | wc -l) \"{q}; "
        f"elif [ -s {q} ]; then echo \"F $(stat -c %s {q} 2>/dev/null || echo 1) \"{q}; "
        f"elif [ -e {q} ]; then echo \"E 0 \"{q}; else echo \"M 0 \"{q}; fi"
    )
  return "; ".join(parts)


def parse_snapshot(output: str) -> dict[str, tuple[str, int]]:
  """Parses the output of `_snapshot_command` into {path: (kind, number)}; kind is D, F, E or M."""
  snap: dict[str, tuple[str, int]] = {}
  for line in (output or "").splitlines():
    bits = line.strip().split(None, 2)
    if len(bits) == 3 and bits[0] in ("D", "F", "E", "M") and bits[1].isdigit():
      snap[bits[2].strip()] = (bits[0], int(bits[1]))
  return snap


class Watch:
  """Tracks deliverable candidates, the time phases and the end-of-run checks. Disabled unless DELIVERABLE_AWARE."""

  def __init__(self) -> None:
    self.enabled = _truthy("DELIVERABLE_AWARE")
    self.checkpoint_frac = _num("DELIVERABLE_CHECKPOINT_FRAC", 0.35)
    self.reserve_frac = _num("DELIVERABLE_RESERVE_FRAC", 0.20)
    self.reserve_min = _num("DELIVERABLE_RESERVE_MIN_SEC", 2400)
    self.max_nudges = int(_num("DELIVERABLE_MAX_NUDGES", 3))
    self.candidates: list[str] = []
    self.start_snap: dict[str, tuple[str, int]] = {}
    self.budget: float | None = None
    self.checkpoint_sent = False
    self.assembly_sent = False
    self.nudges = 0
    self.generic_nudged = False
    self.end_reason = "unknown"
    self.last_missing: list[str] = []
    # Phase 1H-L: files created since the run started (needs no path in the instruction)
    self.workdir = "/"
    self.start_epoch: int | None = None

  # ----------------------------------------------------------------------------------------------- snapshots
  async def _snap(self, session: Any, paths: list[str]) -> dict[str, tuple[str, int]]:
    if not paths:
      return {}
    try:
      result = await session.exec(_snapshot_command(paths), 30)
    except Exception:  # noqa: BLE001  (best effort: never break the run)
      return {}
    return parse_snapshot(result.get("output", "") if isinstance(result, dict) else "")

  async def start(self, session: Any, left: float | None) -> None:
    """Finds the candidate paths and records what exists before the agent starts."""
    if not self.enabled:
      return
    self.budget = left
    self.workdir = getattr(session, "workdir", "/") or "/"
    try:
      res = await session.exec("date +%s", 15)
      out = (res.get("output", "") if isinstance(res, dict) else "").strip().split()
      self.start_epoch = int(out[0]) if out and out[0].isdigit() else None
    except Exception:  # noqa: BLE001
      self.start_epoch = None
    cands = extract_candidates(getattr(session, "instruction", ""), getattr(session, "workdir", "/"))
    snap = await self._snap(session, cands)
    # something that already exists as a non-empty file is an input, not a deliverable to create
    self.candidates = [p for p in cands if snap.get(p, ("M", 0))[0] != "F"]
    self.start_snap = {p: snap.get(p, ("M", 0)) for p in self.candidates}
    await session.log(f"V2 deliverables: {len(self.candidates)} candidate path(s) found in the instruction")

  async def new_files(self, session: Any) -> list[str] | None:
    """Non-empty files created or changed under the working directory since the run started.

    Returns None when this cannot be told (no start time, the command failed, an unsupported `find`): a failed probe
    must never read as "no files". Tries `-newermt` first, then `-mmin` (busybox-compatible).
    """
    if self.start_epoch is None:
      return None
    d, e = shlex.quote(self.workdir), int(self.start_epoch)
    flt = "-size +0 -not -path '*/.*' -not -path '*/__pycache__/*' -not -name '*.pyc'"
    cmd = (
        f"now=$(date +%s); out=$(find {d} -xdev -type f -newermt @{e} {flt} 2>/dev/null); rc=$?; "
        f"if [ $rc -ne 0 ]; then m=$(( (now - {e}) / 60 + 1 )); out=$(find {d} -xdev -type f -mmin -$m {flt} 2>/dev/null); rc=$?; fi; "
        'echo "RC $rc"; echo "$out" | head -50'
    )
    try:
      res = await session.exec(cmd, 30)
    except Exception:  # noqa: BLE001
      return None
    lines = (res.get("output", "") if isinstance(res, dict) else "").splitlines()
    if not lines or lines[0].strip() != "RC 0":
      return None
    return [l.strip() for l in lines[1:] if l.strip().startswith("/")]

  async def missing(self, session: Any) -> list[str]:
    """Candidate paths that still hold nothing new."""
    if not self.candidates:
      return []
    now = await self._snap(session, self.candidates)
    out = []
    for p in self.candidates:
      kind, n = now.get(p, ("M", 0))
      k0, n0 = self.start_snap.get(p, ("M", 0))
      if kind == "F":
        continue
      if kind == "D" and n > (n0 if k0 == "D" else 0):
        continue
      out.append(p)
    self.last_missing = out
    return out

  # ----------------------------------------------------------------------------------------------- phases
  async def after_tools(self, session: Any, left: float | None) -> str:
    """Returns a note to append to the newest tool result when a time phase begins, else an empty string."""
    if not self.enabled or left is None or not self.budget:
      return ""
    used = 1.0 - max(left, 0) / self.budget
    reserve = max(self.reserve_min, self.reserve_frac * self.budget)
    if not self.assembly_sent and left <= reserve:
      self.assembly_sent = True
      self.checkpoint_sent = True
      gone = await self.missing(session)
      await session.log(f"V2 phase: assembly (missing {len(gone)} of {len(self.candidates)})")
      where = ("These required locations are still empty: " + ", ".join(gone) + ". ") if gone else ""
      if not self.candidates:
        fresh = await self.new_files(session)
        if fresh is not None:
          await session.log(f"V3 new files since start: {len(fresh)}")
          where = "So far you have created " + (f"{len(fresh)} file(s) under {self.workdir}" if fresh else f"no file under {self.workdir}") + ". "
      return (
          "[ASSEMBLY PHASE] Time is running low. Stop exploring now. " + where + "Within your next few steps, write "
          "every deliverable in the exact location and format the task requires, using your best results so far "
          "(a partial but valid deliverable is far better than none), check each one with ls -l, and only then give "
          "your final summary."
      )
    if not self.checkpoint_sent and used >= self.checkpoint_frac:
      self.checkpoint_sent = True
      gone = await self.missing(session)
      if self.candidates and not gone:
        await session.log("V2 phase: checkpoint skipped (deliverables already present)")
        return ""
      fresh = None if self.candidates else await self.new_files(session)
      if fresh:
        await session.log(f"V3 phase: checkpoint skipped ({len(fresh)} new file(s) exist, no candidate path known)")
        return ""
      await session.log(f"V2 phase: checkpoint (missing {len(gone)} of {len(self.candidates)})")
      where = ("Still empty: " + ", ".join(gone) + ". ") if gone else ""
      return (
          "[CHECKPOINT] About a third of your time is used. " + where + "Write a first version of every deliverable "
          "now, in the exact location and format the task requires, even if it is incomplete; then keep improving it."
      )
    return ""

  # ----------------------------------------------------------------------------------------------- end of run
  async def before_end(self, session: Any) -> str:
    """Called when the agent answers without a tool call. Returns a message that sends it back to work, or ''."""
    if not self.enabled:
      return ""
    gone = await self.missing(session)
    if gone and self.nudges < self.max_nudges:
      self.nudges += 1
      await session.log(f"V2 end check: {len(gone)} deliverable path(s) empty, nudge {self.nudges}/{self.max_nudges}")
      return (
          "You are about to finish, but these required locations are still empty: " + ", ".join(gone)
          + ". Create the deliverables there now (your best current version is fine), check them with ls -l, then "
          "give your final summary."
      )
    if not self.candidates:
      fresh = await self.new_files(session)
      if fresh is not None and not fresh and self.nudges < self.max_nudges:
        self.nudges += 1
        await session.log(f"V3 end check: no candidate paths and no new file under the working directory, nudge {self.nudges}/{self.max_nudges}")
        return (
            "You are about to finish, but no new or changed file exists under " + self.workdir + " since you started. "
            "Create the deliverable the task asks for in the place and format it requires (your best current version "
            "is fine), check it with ls -l, then give your final summary."
        )
    if not self.candidates and not self.generic_nudged:
      self.generic_nudged = True
      await session.log("V2 end check: no candidate paths in the instruction, one generic reminder")
      return (
          "Before you finish: list the files the task requires, confirm with ls -l that each one exists where the "
          "task says and is not empty, and create any that is missing. Then give your final summary."
      )
    return ""

  async def finalize(self, session: Any, final: str, reason: str) -> str:
    """Logs how the run ended and states a missing deliverable in the summary instead of ending silently."""
    if not self.enabled:
      return final
    self.end_reason = reason
    gone = await self.missing(session)
    await session.log(
        f"V2 end: reason={reason} candidates={len(self.candidates)} missing={len(gone)} nudges={self.nudges}"
    )
    if gone:
      return (final or "") + (
          "\n\n[harness note: no deliverable was found at: " + ", ".join(gone) + " when the run ended.]"
      )
    if not self.candidates:
      fresh = await self.new_files(session)
      await session.log(f"V3 end: new files since start={'unknown' if fresh is None else len(fresh)}")
      if fresh is not None and not fresh:
        return (final or "") + (
            "\n\n[harness note: no new or changed file was found under " + self.workdir + " when the run ended.]"
        )
    return final
