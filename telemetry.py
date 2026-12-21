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

"""Content-free run telemetry for the tool-calling loop (Phase 1H-C). Standard library only.

With `TELEMETRY=1` the harness writes one `TEL {...}` line per model call and per tool call through the session log,
and a `TEL_SUMMARY {...}` line at the end. Lines carry only numbers, tool names, finish reasons and short hashes:
never prompts, tool arguments, tool outputs or model text, so they are safe under LOG_CONTENT=0.

Per model call: wall seconds, seconds to the first token, prompt / cached / completion tokens, decode rate, finish
reason, number of tool calls. Per tool call: tool name, guard action, wall seconds, output size. Resource sample
(every line): the serve container's cgroup memory (current, peak, limit), CPU cores used since the previous line,
this process's RSS, and the 1-minute load average. The host-side sampler (`phase1/scripts/pilot_telemetry.py`) covers
Windows CPU and RAM, the Ollama process, and Docker, which a container cannot see.

Everything is best effort: a failure to read a counter yields a null, never an exception.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

_CG = "/sys/fs/cgroup"
BUILTIN_TOOLS = ("bash", "read_file", "write_file", "edit_file", "mcp_find", "mcp_call")


def _read(path: str) -> str | None:
  try:
    with open(path, encoding="utf-8") as f:
      return f.read().strip()
  except OSError:
    return None


def _num(text: str | None) -> int | None:
  try:
    return int(text) if text is not None and text != "max" else None
  except ValueError:
    return None


class Telemetry:
  """Emits TEL lines. Disabled (and silent) unless TELEMETRY is set."""

  def __init__(self) -> None:
    self.enabled = os.environ.get("TELEMETRY", "").strip().lower() in ("1", "true", "yes", "on")
    self.t0 = time.time()
    self.step = 0
    self._cpu_prev: tuple[float, int] | None = None
    self.totals = {
        "model_calls": 0, "model_s": 0.0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0,
        "tool_calls": 0, "tool_s": 0.0, "empty_turns": 0, "max_model_s": 0.0, "max_rss_mb": 0.0, "max_cgroup_mb": 0.0,
    }
    self.by_tool: dict[str, int] = {}

  def resources(self) -> dict[str, Any]:
    now = time.monotonic()
    cpu_us = None
    for line in (_read(f"{_CG}/cpu.stat") or "").splitlines():
      if line.startswith("usage_usec"):
        cpu_us = _num(line.split()[1])
    cores = None
    if cpu_us is not None:
      if self._cpu_prev is not None and now > self._cpu_prev[0]:
        cores = round((cpu_us - self._cpu_prev[1]) / 1e6 / (now - self._cpu_prev[0]), 2)
      self._cpu_prev = (now, cpu_us)
    mem = _num(_read(f"{_CG}/memory.current"))
    peak = _num(_read(f"{_CG}/memory.peak"))
    limit = _num(_read(f"{_CG}/memory.max"))
    rss = None
    for line in (_read("/proc/self/status") or "").splitlines():
      if line.startswith("VmRSS:"):
        rss = int(line.split()[1]) * 1024
    load = (_read("/proc/loadavg") or "").split()
    mb = lambda v: None if v is None else round(v / 1048576, 1)
    out = {"cg_mem_mb": mb(mem), "cg_peak_mb": mb(peak), "cg_limit_mb": mb(limit), "cpu_cores": cores,
           "rss_mb": mb(rss), "load1": float(load[0]) if load else None}
    self.totals["max_rss_mb"] = max(self.totals["max_rss_mb"], out["rss_mb"] or 0)
    self.totals["max_cgroup_mb"] = max(self.totals["max_cgroup_mb"], out["cg_peak_mb"] or out["cg_mem_mb"] or 0)
    return out

  async def _emit(self, session: Any, kind: str, fields: dict[str, Any], summary: bool = False) -> None:
    if not self.enabled:
      return
    rec = {"kind": kind, "t": round(time.time() - self.t0, 1), "step": self.step, **fields, **self.resources()}
    try:
      await session.log(("TEL_SUMMARY " if summary else "TEL ") + json.dumps(rec, separators=(",", ":")))
    except Exception:  # pylint: disable=broad-exception-caught
      self.enabled = False  # telemetry must never break the loop

  async def model(self, agent: Any, reply: Any, seconds: float, started: float) -> None:
    """Records one finished model call (after `Agent.record`)."""
    if not self.enabled:
      return
    self.step += 1
    u = reply.usage
    prompt = int(getattr(u, "prompt_tokens", 0) or 0)
    comp = int(getattr(u, "completion_tokens", 0) or 0)
    cached = int(getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0)
    first = getattr(reply, "first_at", None)
    ttft = None if first is None else round(first - started, 2)
    decode_s = None if first is None else max(1e-6, seconds - (first - started))
    t = self.totals
    t["model_calls"] += 1
    t["model_s"] += seconds
    t["max_model_s"] = max(t["max_model_s"], seconds)
    t["prompt_tokens"] += prompt
    t["cached_tokens"] += cached
    t["completion_tokens"] += comp
    empty = not reply.calls and not (reply.text or "").strip()
    t["empty_turns"] += int(empty)
    await self._emit(agent.session, "model", {
        "s": round(seconds, 2), "ttft_s": ttft, "prompt": prompt, "cached": cached, "completion": comp,
        "decode_tps": None if decode_s is None or not comp else round(comp / decode_s, 2),
        "finish": reply.finish, "calls": len(reply.calls), "empty": empty,
    })

  async def tool(self, agent: Any, name: str, action: str, seconds: float, result: str) -> None:
    """Records one tool call (run, blocked by the loop guard, or refused at wrap-up)."""
    if not self.enabled:
      return
    t = self.totals
    t["tool_calls"] += 1
    t["tool_s"] += seconds
    # the task's own (MCP) tool names are task metadata: log only the built-in names
    name = name if name in BUILTIN_TOOLS else "task_tool"
    self.by_tool[name] = self.by_tool.get(name, 0) + 1
    await self._emit(agent.session, "tool", {
        "tool": name, "action": action, "s": round(seconds, 2), "out_chars": len(result or ""),
    })

  async def summary(self, agent: Any) -> None:
    if not self.enabled:
      return
    guard = getattr(agent, "guard", None)
    t = {k: (round(v, 1) if isinstance(v, float) else v) for k, v in self.totals.items()}
    await self._emit(agent.session, "summary", {
        "wall_s": round(time.time() - self.t0, 1), **t, "by_tool": self.by_tool,
        "guard": guard.summary() if guard else None,
    }, summary=True)
