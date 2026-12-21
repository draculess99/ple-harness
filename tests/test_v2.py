#!/usr/bin/env python3
"""Synthetic tests of ple-v2 (Phase 1H-J) with a scripted fake model. No real model, no task, no network beyond 127.0.0.1.
UNOFFICIAL: these show mechanisms work on mock data; they say nothing about scores.

  docker run --rm --pull=never --network none -v ~/ple-harness-v2:/v:ro -v ~/ple-harness-enhanced:/e:ro \
    -v ~/ple-harness:/b:ro --entrypoint /opt/harness/venv/bin/python plebench-serve:<tag> /v/tests/test_v2.py

Env: V2=/v (this entry), ENH=/e (enhanced V1, for the request-identity check), BASE=/b/harness.py (the baseline).
"""
import asyncio
import http.server
import importlib.util
import json
import os
import re
import sys
import threading
import time
import traceback

V2 = os.environ.get("V2", "/v")
ENH = os.environ.get("ENH", "/e")
BASE = os.environ.get("BASE", "/b/harness.py")
PORT = 18766
BASE_ENV = dict(MODEL_NAME="fake-model", MODEL_BASE_URL=f"http://127.0.0.1:{PORT}/v1", MODEL_API_KEY="k",
                REASONING_EFFORT="none", MAX_OUTPUT_TOKENS="8192", COMPACT_AT_TOKENS="48000")
os.environ.update(BASE_ENV)
V2_KEYS = ("TIME_BUDGET_SEC", "MODEL_TIMEOUT_SEC", "TOOL_RESULT_CHARS", "COMPACT_MODE", "DELIVERABLE_AWARE", "DELIVERABLE_CHECKPOINT_FRAC",
           "DELIVERABLE_RESERVE_FRAC", "DELIVERABLE_RESERVE_MIN_SEC", "DELIVERABLE_MAX_NUDGES", "LOOP_GUARD", "TELEMETRY",
           "COMPACT_AT_TOKENS")
sys.path.insert(0, V2)
import taskbridge  # noqa: E402,F401
import deliverables  # noqa: E402

_N = [0]


def load(path, env=None):
    """Loads a harness.py with the given env set while it is imported (module constants read env at import)."""
    for k in V2_KEYS:
        os.environ.pop(k, None)
    os.environ["COMPACT_AT_TOKENS"] = "48000"
    os.environ.update(env or {})
    _N[0] += 1
    spec = importlib.util.spec_from_file_location(f"h{_N[0]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STATE = {"script": None, "requests": []}


def sse(reply, n):
    def ch(delta, finish=None):
        return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if reply[0] == "text":
        out = [ch({"role": "assistant", "content": reply[1]}), ch({}, "stop")]
    else:
        args = reply[2] if isinstance(reply[2], str) else json.dumps(reply[2])
        out = [ch({"role": "assistant", "tool_calls": [{"index": 0, "id": f"call_{n}", "type": "function",
                                                       "function": {"name": reply[1], "arguments": args}}]}),
               ch({}, "tool_calls")]
    out.append({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake", "choices": [],
                "usage": {"prompt_tokens": 1000 + 50 * n, "completion_tokens": 20, "total_tokens": 1020 + 50 * n,
                          "prompt_tokens_details": {"cached_tokens": 900}}})
    return "".join(f"data: {json.dumps(c)}\n\n" for c in out) + "data: [DONE]\n\n"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        STATE["requests"].append(body)
        data = sse(STATE["script"](len(STATE["requests"]), body), len(STATE["requests"])).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Quiet(http.server.ThreadingHTTPServer):
    daemon_threads = True


threading.Thread(target=Quiet(("127.0.0.1", PORT), Handler).serve_forever, daemon=True).start()


class FakeSession:
    """A session with a tiny fake file system, so the deliverable checks can be exercised."""

    def __init__(self, instruction="Synthetic task: do the thing.", fs=None, big=0, clock=None):
        self.workdir, self.instruction, self.limits, self.mcp_servers = "/work", instruction, {}, []
        self.final_message, self.logs, self.execs = "", [], []
        self.fs = dict(fs or {})  # path -> size
        self.big, self.clock = big, clock  # clock = [budget_seconds, seconds_per_exec]
        self.elapsed = 0.0
        self.files = {}

    def time_left(self):
        return None if self.clock is None else self.clock[0] - self.elapsed

    async def exec(self, command, timeout_sec=120):
        self.execs.append(command)
        if "stat -c" in command:  # the harness's deliverable snapshot
            lines = []
            for p in re.findall(r"\[ -d (\S+) \]", command):
                if p in self.fs:
                    lines.append(f"F {self.fs[p]} {p}")
                else:
                    lines.append(f"M 0 {p}")
            return {"exit_code": 0, "output": "\n".join(lines), "truncated": False, "timed_out": False}
        if self.clock:
            self.elapsed += self.clock[1]
        return {"exit_code": 0, "output": "x" * self.big if self.big else "ok", "truncated": False, "timed_out": False}

    async def read_file(self, path):
        return b"data"

    async def write_file(self, path, data, append=False, **kw):
        self.files[path] = data
        self.fs[path] = max(1, len(data))
        if self.clock:
            self.elapsed += self.clock[1]
        return len(data)

    async def log(self, text):
        self.logs.append(text)

    async def usage(self, model, p, c, cached):
        pass


def run(mod, script, env=None, session=None):
    for k in V2_KEYS:
        os.environ.pop(k, None)
    os.environ["COMPACT_AT_TOKENS"] = "48000"
    os.environ.update(env or {})
    STATE.update(script=script, requests=[])
    sess = session or FakeSession()
    agent = mod.Agent(sess)
    final = asyncio.run(asyncio.wait_for(agent.run(), 120))
    if hasattr(agent, "dw"):
        final = asyncio.run(agent.dw.finalize(sess, final, agent.end_reason))
    return final, sess, list(STATE["requests"]), agent


def scripted(seq):
    return lambda n, body: seq[min(n - 1, len(seq) - 1)]


RESULTS = []


def test(fn):
    try:
        fn()
        RESULTS.append((fn.__name__, True))
        print("  PASS", fn.__name__, flush=True)
    except Exception:  # noqa: BLE001
        RESULTS.append((fn.__name__, False))
        print("  FAIL", fn.__name__, "\n", traceback.format_exc(), flush=True)


def messages_text(req):
    return json.dumps(req["messages"])


TASK = "Analyse the inputs in /in/data.csv. Write the result to /out/report.csv and save a note in /out/notes.txt."
V2_ON = {"DELIVERABLE_AWARE": "1"}

# ------------------------------------------------------------------------------------------------ unit tests


def t_candidates_generic():
    text = ("Read /in/data.csv and /in/spec/. Deliver your answer as /out/final/solution.py and place any extra files in "
            "out/extras/. The check runs in /tests/runner.sh a long time after anything else is said here and nothing "
            + "x " * 120 + "mentions it near a delivery word.")
    got = deliverables.extract_candidates(text, "/work")
    assert "/out/final/solution.py" in got, got
    assert "/work/out/extras/" in got, got
    assert not any(p.startswith("/tests") for p in got), got  # far from every delivery word


def t_existing_input_is_not_a_deliverable():
    class S(FakeSession):
        pass
    s = S(instruction=TASK, fs={"/in/data.csv": 10})
    w = deliverables.Watch()
    w.enabled = True
    asyncio.run(w.start(s, 100))
    assert "/in/data.csv" not in w.candidates and "/out/report.csv" in w.candidates, w.candidates


# ------------------------------------------------------------------------------------------------ harness tests
V1 = None


def t_off_is_request_identical_to_enhanced():
    seq = [("call", "bash", {"command": "ls"}), ("call", "bash", {"command": "pwd"}),
           ("call", "write_file", {"path": "a.txt", "content": "x"}), ("text", "all done")]
    v2 = load(os.path.join(V2, "harness.py"))
    enh = load(os.path.join(ENH, "harness.py"))
    _, s2, r2, _ = run(v2, scripted(seq))
    _, s1, r1, _ = run(enh, scripted(seq))
    assert len(r1) == len(r2) == 4
    assert [json.dumps(r, sort_keys=True) for r in r1] == [json.dumps(r, sort_keys=True) for r in r2]
    assert not any("V2" in x for x in s2.logs), "V2 logged something with every flag off"
    assert not any("stat -c" in c for c in s2.execs), "deliverable probe ran with the flag off"
    assert v2.client.timeout == 900


def t_timeout_is_configurable():
    mod = load(os.path.join(V2, "harness.py"), {"MODEL_TIMEOUT_SEC": "1700"})
    assert mod.client.timeout == 1700


def t_tool_results_are_capped_before_entering_history():
    seq = [("call", "bash", {"command": "cat big"}), ("call", "bash", {"command": "cat big2"}), ("text", "done")]
    capped = load(os.path.join(V2, "harness.py"), {"TOOL_RESULT_CHARS": "6000"})
    _, _, reqs, _ = run(capped, scripted(seq), session=FakeSession(big=40000))
    tool_msgs = [m for m in reqs[-1]["messages"] if m["role"] == "tool"]
    assert tool_msgs and all(len(m["content"]) < 6400 for m in tool_msgs), [len(m["content"]) for m in tool_msgs]
    assert "characters cut" in tool_msgs[0]["content"]
    plain = load(os.path.join(V2, "harness.py"))
    _, _, reqs, _ = run(plain, scripted(seq), session=FakeSession(big=40000))
    assert max(len(m["content"]) for m in reqs[-1]["messages"] if m["role"] == "tool") > 20000


def _long_script(n, body):
    if body.get("tool_choice") == "none":
        return ("text", "NOTES: progress so far")
    return ("call", "bash", {"command": f"step {n}"}) if n < 30 else ("text", "done")


def t_notes_mode_never_rewrites_history():
    # prompt_tokens in the fake usage grows 1000+50n, so a 1600-token threshold compacts after about 12 calls
    notes = load(os.path.join(V2, "harness.py"), {"COMPACT_MODE": "notes", "COMPACT_AT_TOKENS": "1600", "TOOL_RESULT_CHARS": "6000"})
    _, sess, reqs, _ = run(notes, _long_script, env={"COMPACT_MODE": "notes", "COMPACT_AT_TOKENS": "1600"},
                           session=FakeSession(big=3000))
    assert any("Your notes on the work so far" in messages_text(r) for r in reqs), "no notes replacement happened"
    assert not any("run the tool again if needed" in messages_text(r) for r in reqs), "old results were rewritten in place"
    # append-only before the replacement: each request starts with the previous request's messages
    for a, b in zip(reqs, reqs[1:]):
        if "Your notes on the work so far" in messages_text(b) and "Your notes on the work so far" not in messages_text(a):
            break
        if b.get("tool_choice") == "none" or a.get("tool_choice") == "none":
            continue
        assert b["messages"][: len(a["messages"])] == a["messages"], "history prefix changed before a replacement"
    v1 = load(os.path.join(V2, "harness.py"), {"COMPACT_AT_TOKENS": "1600"})
    _, _, reqs1, _ = run(v1, _long_script, env={"COMPACT_AT_TOKENS": "1600"}, session=FakeSession(big=3000))
    assert any("run the tool again if needed" in messages_text(r) for r in reqs1), "control: V1 mode should cut in place"


def t_missing_deliverable_sends_agent_back_to_work():
    seq = [("text", "all done"), ("call", "write_file", {"path": "/out/report.csv", "content": "a,b"}),
           ("call", "write_file", {"path": "/out/notes.txt", "content": "n"}), ("text", "done")]
    mod = load(os.path.join(V2, "harness.py"), V2_ON)
    final, sess, reqs, _ = run(mod, scripted(seq), env=V2_ON, session=FakeSession(instruction=TASK))
    assert len(reqs) == 4, len(reqs)
    assert "/out/report.csv" in reqs[1]["messages"][-1]["content"] and "/out/notes.txt" in reqs[1]["messages"][-1]["content"]
    assert "harness note" not in final, final  # both required locations hold a file now


def t_cannot_finish_silently():
    mod = load(os.path.join(V2, "harness.py"), {**V2_ON, "DELIVERABLE_MAX_NUDGES": "2"})
    final, sess, reqs, agent = run(mod, lambda n, b: ("text", "all done"), env={**V2_ON, "DELIVERABLE_MAX_NUDGES": "2"},
                                   session=FakeSession(instruction=TASK))
    assert len(reqs) == 3, len(reqs)  # first answer, then two sends back to work
    assert "[harness note: no deliverable was found at: /out/report.csv, /out/notes.txt" in final, final
    assert any("V2 end: reason=text_reply" in x and "missing=2" in x for x in sess.logs), sess.logs
    assert agent.end_reason == "text_reply"


def t_no_paths_in_instruction_gets_one_generic_reminder():
    mod = load(os.path.join(V2, "harness.py"), V2_ON)
    final, sess, reqs, _ = run(mod, lambda n, b: ("text", "done"), env=V2_ON, session=FakeSession(instruction="Do the thing."))
    assert len(reqs) == 2 and "list the files the task requires" in reqs[1]["messages"][-1]["content"]


def t_time_phases_and_assembly():
    env = {**V2_ON, "DELIVERABLE_CHECKPOINT_FRAC": "0.35", "DELIVERABLE_RESERVE_MIN_SEC": "2400"}
    mod = load(os.path.join(V2, "harness.py"), env)
    wrote = {"v": False}

    def script(n, body):
        if body.get("tool_choice") == "none":
            return ("text", "summary")
        text = messages_text(body)
        if "[ASSEMBLY PHASE]" in text and not wrote["v"]:
            wrote["v"] = 1
            return ("call", "write_file", {"path": "/out/report.csv", "content": "best so far"})
        if wrote["v"] == 1:
            wrote["v"] = 2
            return ("call", "write_file", {"path": "/out/notes.txt", "content": "notes"})
        if wrote["v"]:
            return ("text", "final summary")
        return ("call", "bash", {"command": f"explore {n}"})
    sess = FakeSession(instruction=TASK, clock=[10000, 700])
    final, sess, reqs, agent = run(mod, script, env=env, session=sess)
    joined = [messages_text(r) for r in reqs]
    assert sum("[CHECKPOINT]" in j for j in joined[-1:]) == 1 and joined[-1].count("[CHECKPOINT]") == 1, "checkpoint not sent exactly once"
    assert "[ASSEMBLY PHASE]" in joined[-1]
    first_ckpt = next(i for i, j in enumerate(joined) if "[CHECKPOINT]" in j)
    first_asm = next(i for i, j in enumerate(joined) if "[ASSEMBLY PHASE]" in j)
    assert first_ckpt < first_asm
    assert "/out/report.csv" in sess.files and "harness note" not in final
    assert agent.end_reason == "text_reply"


def t_deadline_without_deliverable_is_reported():
    env = {**V2_ON, "DELIVERABLE_RESERVE_MIN_SEC": "2400"}
    mod = load(os.path.join(V2, "harness.py"), env)

    def script(n, body):
        return ("text", "summary") if body.get("tool_choice") == "none" else ("call", "bash", {"command": f"explore {n}"})
    sess = FakeSession(instruction=TASK, clock=[6000, 700])
    final, sess, reqs, agent = run(mod, script, env=env, session=sess)
    assert agent.end_reason == "time", agent.end_reason
    assert "harness note: no deliverable was found at: /out/report.csv, /out/notes.txt" in final, final
    assert any("V2 end: reason=time" in x for x in sess.logs)
    assert any("V2 phase: assembly" in x for x in sess.logs)


def t_repetition_guard_still_works():
    env = {"LOOP_GUARD": "1", "TELEMETRY": "1", **V2_ON}
    mod = load(os.path.join(V2, "harness.py"), env)
    call = ("call", "bash", {"command": "false_fail_cmd"})

    class S(FakeSession):
        async def exec(self, command, timeout_sec=120):
            if "stat -c" in command:
                return await super().exec(command, timeout_sec)
            self.execs.append(command)
            return {"exit_code": 1, "output": "boom", "truncated": False, "timed_out": False}
    final, sess, reqs, agent = run(mod, lambda n, b: ("text", "wrapped up") if b.get("tool_choice") == "none" else call,
                                   env=env, session=S(instruction=TASK))
    assert any("loop guard: ending the run" in x for x in sess.logs), sess.logs[-5:]
    assert len(reqs) < 20
    assert agent.end_reason == "guard"


def t_time_budget_caps_the_harness_deadline_only():
    import time as _t

    class Timed(FakeSession):
        def __init__(self, deadline_in, **kw):
            super().__init__(**kw)
            self.deadline = _t.monotonic() + deadline_in

        def time_left(self):
            return self.deadline - _t.monotonic()
    seq = [("call", "bash", {"command": "ls"}), ("text", "done")]
    on = load(os.path.join(V2, "harness.py"), {"TIME_BUDGET_SEC": "600"})
    t0 = _t.monotonic()
    _, sess, reqs, _ = run(on, scripted(seq), env={"TIME_BUDGET_SEC": "600"}, session=Timed(21600))
    assert sess.deadline - t0 <= 601, sess.deadline - t0  # evaluator said 6 h; harness lowered its own to 10 min
    assert "10 minutes" in reqs[0]["messages"][0]["content"] or "9 minutes" in reqs[0]["messages"][0]["content"]
    # never raises a deadline that is already sooner
    _, sess, _, _ = run(on, scripted(seq), env={"TIME_BUDGET_SEC": "600"}, session=Timed(300))
    assert sess.deadline - _t.monotonic() <= 300
    # unlimited evaluator deadline (None) is capped too
    class NoLimit(Timed):
        def __init__(self, **kw):
            super().__init__(100, **kw)
            self.deadline = None

        def time_left(self):
            return None if self.deadline is None else self.deadline - _t.monotonic()
    _, sess, _, _ = run(on, scripted(seq), env={"TIME_BUDGET_SEC": "600"}, session=NoLimit())
    assert sess.deadline is not None
    # flag off: deadline untouched
    off = load(os.path.join(V2, "harness.py"))
    t1 = _t.monotonic()
    _, sess, _, _ = run(off, scripted(seq), session=Timed(21600))
    assert sess.deadline - t1 > 21000


def t_v2_differs_from_enhanced_only_by_flagged_lines():
    import difflib
    a = open(os.path.join(ENH, "harness.py"), encoding="utf-8").read().splitlines()
    b = open(os.path.join(V2, "harness.py"), encoding="utf-8").read().splitlines()
    removed = [l[1:] for l in difflib.unified_diff(a, b, lineterm="", n=0) if l.startswith("-") and not l.startswith("---")]
    assert len(removed) <= 8, removed
    allowed = ("TOOL_RESULT_CHARS = 30_000", "    timeout=900,", "    for n, m in results if force else results[:-KEEP_RECENT_RESULTS]:",
               "      if left is not None and left < self.finish_margin:", "        return await self.finish(\"Time is almost up.\")",
               "        return await self.finish(", "            \"Time is almost up, and the model is not answering.\"",
               "        if visible(reply.text) or nudges >= 2:", "          return text or self.session.final_message",
               "        return await self.finish(\"Time is almost up.\")", "        return await self.finish(", "    return await agent.run()",
               "      if left is not None and left < self.finish_margin:")
    for l in removed:
        assert l.strip() == "" or any(l.strip() == x.strip() for x in allowed) or "return await" in l or "Time is almost" in l or "agent.run()" in l or "for n, m in results" in l, l


for f in (t_candidates_generic, t_existing_input_is_not_a_deliverable, t_off_is_request_identical_to_enhanced,
          t_timeout_is_configurable, t_tool_results_are_capped_before_entering_history,
          t_notes_mode_never_rewrites_history, t_missing_deliverable_sends_agent_back_to_work, t_cannot_finish_silently,
          t_no_paths_in_instruction_gets_one_generic_reminder, t_time_phases_and_assembly,
          t_deadline_without_deliverable_is_reported, t_repetition_guard_still_works,
          t_time_budget_caps_the_harness_deadline_only,
          t_v2_differs_from_enhanced_only_by_flagged_lines):
    test(f)

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed" + (f"; FAILED: {bad}" if bad else ""))
sys.exit(1 if bad else 0)
