#!/usr/bin/env python3
"""Builds the enhanced harness.py from the byte-identical baseline by exact-anchor patches (Phase 1H-C).

The baseline (`../ple-harness/harness.py`, sha256 prefix 2346c0a74485) is never modified. This script refuses to run if
the baseline's hash differs, applies each patch only if its anchor occurs exactly once, writes `harness.py` next to
this file and a reviewable diff `harness.patch`. With LOOP_GUARD and TELEMETRY unset, the patched code takes the same
branches as the baseline and sends identical requests (tests/test_enhanced.py proves it against the fake model).
"""
import difflib
import hashlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.join(HERE, "..", "ple-harness", "harness.py")
EXPECT = "2346c0a74485"

PATCHES = [
    # 1 imports
    ("import sys\nimport types\nfrom typing import Any\n\nimport openai\nimport taskbridge\n",
     "import sys\nimport time\nimport types\nfrom typing import Any\n\nimport loopguard\nimport openai\nimport taskbridge\nimport telemetry\n"),
    # 2 agent state
    ("    self.finish_margin = FINISH_MARGIN_SEC\n\n  async def run(self) -> str:",
     "    self.finish_margin = FINISH_MARGIN_SEC\n"
     "    # Phase 1H-C: repetition recovery and telemetry; both are off unless LOOP_GUARD / TELEMETRY are set\n"
     "    self.guard = loopguard.LoopGuard()\n"
     "    self.tel = telemetry.Telemetry()\n\n  async def run(self) -> str:"),
    # 3 model-call timing + telemetry
    ("      try:\n        reply = await self.stream(self.messages, tool_choice, reserve, head)\n"
     "        if reply.finish is None:\n          raise StreamCut(\"the stream ended without a finish reason\")\n"
     "        await self.record(reply)\n        return reply\n",
     "      try:\n        started = time.monotonic()\n"
     "        reply = await self.stream(self.messages, tool_choice, reserve, head)\n"
     "        if reply.finish is None:\n          raise StreamCut(\"the stream ended without a finish reason\")\n"
     "        await self.record(reply)\n"
     "        await self.tel.model(self, reply, time.monotonic() - started, started)\n        return reply\n"),
    # 4 first-token time
    ("        delta = chunk.choices[0].delta\n        reply.finish = chunk.choices[0].finish_reason or reply.finish\n",
     "        delta = chunk.choices[0].delta\n"
     "        if getattr(reply, \"first_at\", None) is None and (delta.content or delta.tool_calls):\n"
     "          reply.first_at = time.monotonic()\n"
     "        reply.finish = chunk.choices[0].finish_reason or reply.finish\n"),
    # 5 tool loop: guard before/after + telemetry
    ("      for call, args in zip(reply.calls.values(), arguments):\n"
     "        result = (\n            await self.run_tool(call[\"name\"], args)\n"
     "            if isinstance(args, dict)\n            else args\n        )\n",
     "      wrap_up = \"\"\n"
     "      for call, args in zip(reply.calls.values(), arguments):\n"
     "        decision = self.guard.before(call[\"name\"], args)\n"
     "        tool_started = time.monotonic()\n"
     "        if decision.action == \"wrap_up\":\n"
     "          wrap_up = wrap_up or decision.message\n"
     "          result = \"[loop-guard] Not run.\"\n"
     "        elif decision.action == \"block\":\n"
     "          result = decision.message\n"
     "        else:\n"
     "          result = (\n              await self.run_tool(call[\"name\"], args)\n"
     "              if isinstance(args, dict)\n              else args\n          )\n"
     "          result += self.guard.after(call[\"name\"], args, result)\n"
     "        await self.tel.tool(\n"
     "            self, call[\"name\"], decision.action, time.monotonic() - tool_started, result\n"
     "        )\n"),
    # 6 wrap-up when a loop ignores every intervention
    ("        self.messages[-1][\"content\"] += f\"\\n[{int(left // 60)} minutes left]\"\n"
     "      if self.prompt_tokens > self.compact_at():\n",
     "        self.messages[-1][\"content\"] += f\"\\n[{int(left // 60)} minutes left]\"\n"
     "      if wrap_up:\n"
     "        await self.session.log(f\"loop guard: ending the run ({wrap_up})\")\n"
     "        return await self.finish(\n"
     "            \"The same tool call kept being repeated without any change, so the run is being wrapped up.\"\n"
     "        )\n"
     "      if self.prompt_tokens > self.compact_at():\n"),
    # 7 summary
    ("  return await Agent(session).run()\n",
     "  agent = Agent(session)\n  try:\n    return await agent.run()\n  finally:\n    await agent.tel.summary(agent)\n"),
]


def main() -> None:
    src = open(BASE, encoding="utf-8", newline="").read()
    sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
    if not sha.startswith(EXPECT):
        sys.exit(f"baseline harness.py hash {sha[:12]} != {EXPECT}: refusing to patch")
    out = src
    for i, (old, new) in enumerate(PATCHES, 1):
        n = out.count(old)
        if n != 1:
            sys.exit(f"patch {i}: anchor occurs {n} times (need exactly 1)")
        out = out.replace(old, new)
    open(os.path.join(HERE, "harness.py"), "w", encoding="utf-8", newline="\n").write(out)
    diff = "".join(difflib.unified_diff(src.splitlines(True), out.splitlines(True), "ple-harness/harness.py", "ple-harness-enhanced/harness.py"))
    open(os.path.join(HERE, "harness.patch"), "w", encoding="utf-8", newline="\n").write(diff)
    print("baseline sha256", sha[:16], "| patches", len(PATCHES), "| diff lines", diff.count("\n"), "| enhanced sha256",
          hashlib.sha256(out.encode()).hexdigest()[:16])


if __name__ == "__main__":
    main()
