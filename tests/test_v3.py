#!/usr/bin/env python3
"""Synthetic tests of ple-v3 (Phase 1H-L) with a scripted fake model. No real model, no task, no network beyond 127.0.0.1.
UNOFFICIAL: these show mechanisms work on mock data; they say nothing about scores.

  docker run --rm --pull=never --network none -v ~/ple-harness-v3:/v:ro -v ~/ple-harness-v2:/e:ro \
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
V2_KEYS = ("TOKEN_LIMIT_PARAM", "CALL_MAX_SEC", "STALL_SEC", "CALL_MAX_RETRIES", "MAX_CALL_FAILURES", "TIME_BUDGET_SEC", "MODEL_TIMEOUT_SEC", "TOOL_RESULT_CHARS", "COMPACT_MODE", "DELIVERABLE_AWARE", "DELIVERABLE_CHECKPOINT_FRAC",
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
        reply = STATE["script"](len(STATE["requests"]), body)
        if reply[0] in ("endless", "stall"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def piece(txt):
                c = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": txt}, "finish_reason": None}]}
                return ("data: " + json.dumps(c) + "\n\n").encode()
            try:
                self.wfile.write(piece("x "))
                self.wfile.flush()
                for _ in range(600):
                    time.sleep(0.05 if reply[0] == "endless" else 0.3)
                    self.wfile.write(piece("x ") if reply[0] == "endless" else b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                STATE["disconnects"] = STATE.get("disconnects", 0) + 1
            return
        data = sse(reply, len(STATE["requests"])).encode()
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


TASK = "Analyse the inputs in /in/data.csv. Write the result to /out/report.csv and save a note in /out/notes.txt."
V2_ON = {"DELIVERABLE_AWARE": "1"}

# ================================================================================================ V3 tests (Phase 1H-L)
V3_ON = {"DELIVERABLE_AWARE": "1"}
V3_FLAGS = {"TOKEN_LIMIT_PARAM": "max_tokens"}


class V3Session(FakeSession):
    """FakeSession plus `date +%s` and `find -newermt` (files created through write_file count as new)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.created = []

    async def exec(self, command, timeout_sec=120):
        if command.startswith("date +%s"):
            return {"exit_code": 0, "output": "1000\n", "truncated": False, "timed_out": False}
        if "-newermt" in command and "echo \"RC $rc\"" in command:
            out = ("RC 1" + chr(10)) if getattr(self, "find_fails", False) else ("RC 0" + chr(10) + chr(10).join(self.created))
            return {"exit_code": 0, "output": out, "truncated": False, "timed_out": False}
        return await super().exec(command, timeout_sec)

    async def write_file(self, path, data, append=False, **kw):
        if path not in self.created:
            self.created.append(path if path.startswith("/") else "/work/" + path)
        return await super().write_file(path, data, append=append, **kw)


class Timed(FakeSession):
    """A session whose clock is the real one."""

    def __init__(self, deadline_in, **kw):
        super().__init__(**kw)
        self.deadline = time.monotonic() + deadline_in

    def time_left(self):
        return self.deadline - time.monotonic()


def t_token_limit_param_is_selectable_and_default_is_unchanged():
    seq = [("text", "done")]
    on = load(os.path.join(V2, "harness.py"), V3_FLAGS)
    _, _, reqs, _ = run(on, scripted(seq), env=V3_FLAGS)
    assert "max_tokens" in reqs[0] and "max_completion_tokens" not in reqs[0], list(reqs[0])
    assert reqs[0]["max_tokens"] == 8192
    off = load(os.path.join(V2, "harness.py"))
    _, _, reqs, _ = run(off, scripted(seq))
    assert "max_completion_tokens" in reqs[0] and "max_tokens" not in reqs[0]


def t_flags_off_identical_to_previous_entry():
    seq = [("call", "bash", {"command": "ls"}), ("call", "bash", {"command": "pwd"}), ("text", "done")]
    v3 = load(os.path.join(V2, "harness.py"))
    prev = load(os.path.join(ENH, "harness.py"))
    _, _, r3, _ = run(v3, scripted(seq))
    _, _, r2, _ = run(prev, scripted(seq))
    assert [json.dumps(r, sort_keys=True) for r in r3] == [json.dumps(r, sort_keys=True) for r in r2]


def t_call_limit_cuts_the_call_and_closes_the_connection():
    env = {"CALL_MAX_SEC": "2", "CALL_MAX_RETRIES": "2"}
    mod = load(os.path.join(V2, "harness.py"), env)
    STATE["disconnects"] = 0

    def script(n, body):
        if n <= 3:
            return ("endless",)
        return ("text", "recovered") if n == 5 else ("call", "bash", {"command": "ls"})
    t0 = time.time()
    final, sess, reqs, agent = run(mod, script, env=env)
    took = time.time() - t0
    assert took < 25, took
    time.sleep(1.5)  # the mock notices a closed connection on its next write
    assert STATE["disconnects"] >= 3, f"server saw {STATE['disconnects']} disconnects: the client did not close the stream"
    assert any("model call cut" in x for x in sess.logs)
    assert any("V3 call failure 1/3" in x for x in sess.logs), sess.logs
    # the retries carry a short note; the history itself is not polluted by it
    assert "Your previous reply took too long" in reqs[1]["messages"][-1]["content"]
    assert not any("Your previous reply took too long" in m.get("content", "") for m in reqs[-1]["messages"] if isinstance(m.get("content"), str))
    assert "recovered" in final


def t_stalled_stream_is_detected():
    env = {"STALL_SEC": "2"}
    mod = load(os.path.join(V2, "harness.py"), env)
    STATE["disconnects"] = 0

    def script(n, body):
        return ("stall",) if n == 1 else ("text", "after the stall")
    t0 = time.time()
    final, sess, reqs, _ = run(mod, script, env=env)
    assert time.time() - t0 < 20
    time.sleep(1.0)
    assert any("stall limit" in x for x in sess.logs), sess.logs
    assert STATE["disconnects"] >= 1
    assert "after the stall" in final


def t_repeated_failures_end_the_run_with_partial_text():
    env = {"CALL_MAX_SEC": "1", "CALL_MAX_RETRIES": "0", "MAX_CALL_FAILURES": "2"}
    mod = load(os.path.join(V2, "harness.py"), env)
    t0 = time.time()
    final, sess, reqs, agent = run(mod, lambda n, b: ("endless",), env=env)
    assert time.time() - t0 < 25
    assert agent.end_reason == "call_failures", agent.end_reason
    assert "x" in final  # the partial text that arrived is kept as the fallback summary
    assert sum("V3 call failure" in x for x in sess.logs) == 2


def t_deadline_is_enforced_during_an_active_request():
    mod = load(os.path.join(V2, "harness.py"))
    STATE["disconnects"] = 0

    def script(n, b):
        return ("text", "summary at the deadline") if b.get("tool_choice") == "none" else ("endless",)
    t0 = time.time()
    final, sess, reqs, agent = run(mod, script, session=Timed(8))
    took = time.time() - t0
    assert took < 14, took
    time.sleep(1.0)
    assert agent.end_reason == "time_cutoff", agent.end_reason
    assert STATE["disconnects"] >= 1
    assert "summary at the deadline" in final


def t_no_candidate_path_uses_new_files_signal():
    env = {**V3_ON}
    mod = load(os.path.join(V2, "harness.py"), env)
    # the agent says it is done without creating anything: sent back, then the summary names the gap
    final, sess, reqs, agent = run(mod, lambda n, b: ("text", "done"), env=env,
                                   session=V3Session(instruction="Please complete the analysis."))
    assert any("no new or changed file exists" in r["messages"][-1]["content"] for r in reqs[1:]), [r["messages"][-1]["content"][:80] for r in reqs]
    assert "[harness note: no new or changed file was found" in final, final
    assert any("V3 end: new files since start=0" in x for x in sess.logs)
    # the agent creates a file after the nudge: accepted, no note
    seq = [("text", "done"), ("call", "write_file", {"path": "/work/out.bin", "content": "data"}), ("text", "done"), ("text", "done")]
    final, sess, reqs, _ = run(mod, scripted(seq), env=env, session=V3Session(instruction="Please complete the analysis."))
    assert "harness note" not in final, final


def t_failed_probe_is_unknown_not_empty():
    env = {**V3_ON}
    mod = load(os.path.join(V2, "harness.py"), env)
    s = V3Session(instruction="Please complete the analysis.")
    s.find_fails = True
    final, sess, reqs, _ = run(mod, lambda n, b: ("text", "done"), env=env, session=s)
    # a failing find means "unknown": no 'no new file' nudge and no false claim in the summary
    assert not any("no new or changed file exists" in r["messages"][-1]["content"] for r in reqs), "false nudge on a failed probe"
    assert "no new or changed file was found" not in final, final
    assert any("new files since start=unknown" in x for x in sess.logs), sess.logs


def t_bare_file_names_are_candidates():
    got = deliverables.extract_candidates("Write your answer to solution.py and save the report as /out/report.pdf. Read data.csv for inputs.", "/work")
    assert "/out/report.pdf" in got and any(p.endswith("solution.py") for p in got), got
    assert not any(p.endswith("data.csv") for p in got), got


def t_v3_adds_lines_only_to_previous_entry():
    import difflib
    a = open(os.path.join(ENH, "harness.py"), encoding="utf-8").read().splitlines()
    b = open(os.path.join(V2, "harness.py"), encoding="utf-8").read().splitlines()
    removed = [l[1:].strip() for l in difflib.unified_diff(a, b, lineterm="", n=0) if l.startswith("-") and not l.startswith("---")]
    allowed = ('self.token_limit = "max_completion_tokens"', "nudges, head = 0, \"\"", "reserve = self.finish_margin if reserve is None else reserve",
               "waits = iter(RETRY_WAITS)", "reply = await self.stream(self.messages, tool_choice, reserve, head)",
               "await asyncio.wait_for(read(), None if left is None else left - reserve)", "async for chunk in stream:",
               "raise StreamBadRequest(said[\"message\"]) from exc", "except (CutOff, openai.OpenAIError, OutOfTime):",
               "arguments = [parse_arguments(call) for call in reply.calls.values()]", "raise CutOff() from None",
               "except CutOff:", "return await self.finish(\"Time is almost up.\")", "class StreamBadRequest(openai.OpenAIError):",
               "if isinstance(exc, asyncio.CancelledError):", "raise", "left = self.session.time_left()", "arguments = [parse_arguments(call) for call in reply.calls.values()]",
               "mcp = await self.connect_mcp()")
    assert len(removed) <= 14, removed
    for l in removed:
        assert l == "" or l in allowed, l


for f in (t_token_limit_param_is_selectable_and_default_is_unchanged, t_flags_off_identical_to_previous_entry,
          t_call_limit_cuts_the_call_and_closes_the_connection, t_stalled_stream_is_detected,
          t_repeated_failures_end_the_run_with_partial_text, t_deadline_is_enforced_during_an_active_request,
          t_no_candidate_path_uses_new_files_signal, t_failed_probe_is_unknown_not_empty, t_bare_file_names_are_candidates,
          t_v3_adds_lines_only_to_previous_entry):
    test(f)

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed" + (f"; FAILED: {bad}" if bad else ""))
sys.exit(1 if bad else 0)
