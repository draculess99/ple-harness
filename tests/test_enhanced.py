#!/usr/bin/env python3
"""Synthetic tests of the enhanced harness with a fake model (Phase 1H-C). No real model, no task, no network beyond
127.0.0.1. Run inside the entry's serve image (it has openai and websockets):

  docker run --rm --pull=never --network none -v ~/ple-harness-enhanced:/e:ro -v ~/ple-harness:/b:ro \
    --entrypoint /opt/harness/venv/bin/python plebench-serve:<tag> /e/tests/test_enhanced.py

Env defaults: BASE=/b/harness.py (the byte-identical baseline), ENH=/e (the enhanced entry).
"""
import asyncio
import hashlib
import http.server
import importlib.util
import json
import os
import sys
import threading
import traceback

ENH = os.environ.get("ENH", "/e")
BASE = os.environ.get("BASE", "/b/harness.py")
PORT = 18765
os.environ.update(MODEL_NAME="fake-model", MODEL_BASE_URL=f"http://127.0.0.1:{PORT}/v1", MODEL_API_KEY="k",
                  REASONING_EFFORT="none", MAX_OUTPUT_TOKENS="8192", COMPACT_AT_TOKENS="48000")
sys.path.insert(0, ENH)
import taskbridge  # noqa: E402,F401


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BASEMOD = load(BASE, "harness_base")
ENHMOD = load(os.path.join(ENH, "harness.py"), "harness_enh")
import loopguard  # noqa: E402

# ---------------------------------------------------------------- fake model server
STATE = {"script": None, "requests": []}


def sse(reply, n):
    def ch(delta, finish=None):
        return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    out = []
    if reply[0] == "text":
        out += [ch({"role": "assistant", "content": reply[1]}), ch({}, "stop")]
    elif reply[0] == "call":
        args = reply[2] if isinstance(reply[2], str) else json.dumps(reply[2])
        out += [ch({"role": "assistant", "tool_calls": [{"index": 0, "id": f"call_{n}", "type": "function",
                                                         "function": {"name": reply[1], "arguments": args}}]}),
                ch({}, "tool_calls")]
    else:  # empty turn
        out += [ch({"role": "assistant", "content": ""}), ch({}, "stop")]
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
        n = len(STATE["requests"])
        reply = STATE["script"](n, body)
        data = sse(reply, n).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Quiet(http.server.ThreadingHTTPServer):
    daemon_threads = True


SERVER = Quiet(("127.0.0.1", PORT), Handler)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()


class FakeSession:
    def __init__(self, runner=None, time_left=None):
        self.workdir, self.instruction, self.limits, self.mcp_servers = "/work", "Synthetic task: do the thing.", {}, []
        self.final_message, self.logs, self.execs, self._left = "", [], [], time_left
        self.usages, self.runner = [], runner or (lambda cmd: (1, "boom") if "fail" in cmd else (0, "ok"))
        self.files = {}

    def time_left(self):
        return self._left

    async def exec(self, command, timeout_sec=120):
        self.execs.append(command)
        code, out = self.runner(command)
        return {"exit_code": code, "output": out, "truncated": False, "timed_out": False}

    async def read_file(self, path):
        return self.files.get(path, b"data")

    async def write_file(self, path, data, append=False, **kw):
        self.files[path] = data
        return len(data)

    async def log(self, text):
        self.logs.append(text)

    async def usage(self, model, p, c, cached):
        self.usages.append((p, c, cached))


def run(mod, script, env=None, session=None):
    """Runs one Agent to completion against the scripted model; returns (final, session, requests, agent)."""
    old = {k: os.environ.get(k) for k in ("LOOP_GUARD", "TELEMETRY") + tuple(env or {})}
    for k in old:
        os.environ.pop(k, None)
    os.environ.update(env or {})
    STATE.update(script=script, requests=[])
    sess = session or FakeSession()
    agent = mod.Agent(sess)
    try:
        final = asyncio.run(asyncio.wait_for(agent.run(), 120))
    finally:
        for k, v in old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
    return final, sess, list(STATE["requests"]), agent


def always(call):
    """A model that keeps issuing one call forever, but answers text when tools are disabled (wrap-up)."""
    def f(n, body):
        return ("text", "wrapped up summary") if body.get("tool_choice") == "none" else call
    return f


FAILING = ("call", "bash", {"command": "false_fail_cmd"})
SEMI = ("call", "bash", {"command": 'python3 -c "import math; for d in [1,2]: print(d)"'})

# ---------------------------------------------------------------- tests
RESULTS = []


def test(fn):
    try:
        fn()
        RESULTS.append((fn.__name__, True, ""))
        print("  PASS", fn.__name__, flush=True)
    except Exception:  # noqa: BLE001
        RESULTS.append((fn.__name__, False, traceback.format_exc()))
        print("  FAIL", fn.__name__, "\n", traceback.format_exc(), flush=True)


MIXED = [
    ("call", "bash", {"command": "ls"}), ("call", "bash", {"command": "fail_one"}), ("empty",),
    ("call", "write_file", {"path": "a.txt", "content": "x"}), ("call", "read_file", {"path": "a.txt"}),
    ("call", "bash", "not json{"), ("call", "bash", {"command": "fail_one"}), ("text", "all done"),
]


def scripted(seq):
    return lambda n, body: seq[min(n - 1, len(seq) - 1)]


@test
def flags_off_is_request_identical_to_baseline():
    fb, sb, rb, _ = run(BASEMOD, scripted(MIXED))
    fe, se, re_, _ = run(ENHMOD, scripted(MIXED))
    assert fb == fe == "all done", (fb, fe)
    assert json.dumps(rb, sort_keys=True) == json.dumps(re_, sort_keys=True), "request bodies differ"
    assert sb.execs == se.execs and sb.logs == se.logs and sb.usages == se.usages
    assert len(rb) == len(MIXED)


@test
def flags_off_adds_no_log_lines_and_no_text():
    _, s, reqs, a = run(ENHMOD, scripted(MIXED))
    assert not any(l.startswith("TEL") for l in s.logs)
    assert not any("loop-guard" in json.dumps(r) for r in reqs)
    assert a.guard.cfg.enabled is False and a.tel.enabled is False


@test
def identical_failures_get_feedback_then_block_then_wrap_up():
    final, s, reqs, a = run(ENHMOD, always(FAILING), env={"LOOP_GUARD": "1"})
    assert final == "wrapped up summary", final
    assert len(s.execs) == 3, s.execs                     # run 3 times, never a 4th
    tools = [m["content"] for r in reqs[-1:] for m in r["messages"] if m["role"] == "tool"]
    assert sum("[loop-guard] You have made this exact call 2 times" in t for t in tools) == 1
    assert sum("[loop-guard] You have made this exact call 3 times" in t for t in tools) == 1
    assert sum("Not run: this call is identical" in t for t in tools) == 3
    assert any("Not run." in t for t in tools)
    g = a.guard.summary()
    assert g["blocked"] == 3 and g["wrap_ups"] == 1 and g["max_run"] == 3, g
    assert len(reqs) == 3 + 3 + 1 + 1, len(reqs)         # 3 run, 3 blocked, 1 wrap-up trigger, 1 summary call
    assert reqs[-1]["tool_choice"] == "none"


@test
def inline_python_compound_after_semicolon_is_diagnosed_locally():
    _, s, reqs, a = run(ENHMOD, always(SEMI), env={"LOOP_GUARD": "1"}, session=FakeSession(lambda c: (1, "SyntaxError")))
    tools = [m["content"] for m in reqs[-1]["messages"] if m["role"] == "tool"]
    third = next(t for t in tools if "exact call 3 times" in t)
    assert "does not parse" in third and "cannot follow ';'" in third and "write_file" in third, third
    assert a.guard.summary()["hints"] >= 1


@test
def no_python_hint_for_other_failures():
    _, s, reqs, a = run(ENHMOD, always(FAILING), env={"LOOP_GUARD": "1"})
    tools = [m["content"] for m in reqs[-1]["messages"] if m["role"] == "tool"]
    assert not any("does not parse" in t for t in tools)
    assert a.guard.summary()["hints"] == 0


@test
def model_that_changes_course_is_not_wrapped_up():
    seq = [FAILING, FAILING, ("call", "bash", {"command": "ok_cmd"}), ("text", "done after change")]
    final, s, reqs, a = run(ENHMOD, scripted(seq), env={"LOOP_GUARD": "1"})
    assert final == "done after change" and len(s.execs) == 3
    g = a.guard.summary()
    assert g["blocked"] == 0 and g["wrap_ups"] == 0 and g["notes"] == 1, g


@test
def alternating_failure_loop_gets_window_note():
    a_, b_ = FAILING, ("call", "bash", {"command": "other_fail"})
    seq = [a_, b_] * 8 + [("text", "gave up")]
    final, s, reqs, a = run(ENHMOD, scripted(seq), env={"LOOP_GUARD": "1"})
    assert final == "gave up"
    assert a.guard.summary()["window_notes"] >= 1, a.guard.summary()
    assert len(s.execs) == 16                              # alternating calls are never blocked, only noted


@test
def identical_successes_need_more_repeats():
    seq = [("call", "bash", {"command": "ls"})] * 5 + [("text", "ok")]
    _, s, reqs, a = run(ENHMOD, scripted(seq), env={"LOOP_GUARD": "1"})
    g = a.guard.summary()
    assert g["notes"] == 2 and g["blocked"] == 0, g      # first note at repeat 4 (2 * success_factor), again at 5


@test
def malformed_arguments_loop_is_blocked_too():
    seq = [("call", "bash", "not json{")] * 12
    final, s, reqs, a = run(ENHMOD, lambda n, b: ("text", "summary") if b.get("tool_choice") == "none" else seq[0],
                            env={"LOOP_GUARD": "1"})
    assert final == "summary" and a.guard.summary()["blocked"] == 3 and a.guard.summary()["wrap_ups"] == 1


@test
def intervention_cap_makes_guard_silent_and_loop_still_ends_by_script():
    seq = [FAILING] * 9 + [("text", "end")]
    final, s, reqs, a = run(ENHMOD, scripted(seq), env={"LOOP_GUARD": "1", "LOOP_GUARD_MAX_INTERVENTIONS": "2"})
    assert final == "end"
    assert a.guard.summary()["notes"] + a.guard.summary()["blocked"] == 2


@test
def fails_open_on_internal_error():
    g = loopguard.LoopGuard(loopguard.Config(enabled=True))
    g.history = None  # corrupt the state: any access raises
    assert g.after("bash", {"command": "x"}, "exit code 1\nboom") == ""
    assert g.broken and g.before("bash", {"command": "x"}).action == "run"
    assert g.after("bash", {"command": "x"}, "exit code 1") == "" and g.summary()["errors"] == 1


@test
def telemetry_lines_are_content_free_and_complete():
    marker = "SECRET_MARKER_9f3a"
    seq = [("call", "bash", {"command": f"echo {marker}"}), ("call", "read_file", {"path": f"{marker}.txt"}),
           ("text", f"final {marker}")]
    sess = FakeSession(lambda c: (0, f"output {marker}"))
    os.environ.update(LOOP_GUARD="1", TELEMETRY="1")
    STATE.update(script=scripted(seq), requests=[])
    try:
        final = asyncio.run(asyncio.wait_for(ENHMOD.solve(sess), 120))   # solve() also writes TEL_SUMMARY
    finally:
        os.environ.pop("LOOP_GUARD"), os.environ.pop("TELEMETRY")
    s = sess
    tel = [l for l in s.logs if l.startswith("TEL")]
    assert marker in final
    assert not any(marker in l for l in tel), "telemetry leaked content"
    recs = [json.loads(l.split(" ", 1)[1]) for l in tel]
    kinds = [r["kind"] for r in recs]
    assert kinds.count("model") == 3 and kinds.count("tool") == 2 and kinds[-1] == "summary", kinds
    m = next(r for r in recs if r["kind"] == "model")
    for k in ("s", "ttft_s", "prompt", "cached", "completion", "finish", "calls", "empty", "t", "step", "rss_mb", "load1"):
        assert k in m, k
    assert m["prompt"] > 0 and m["completion"] == 20 and m["cached"] == 900 and m["ttft_s"] is not None
    summ = recs[-1]
    assert summ["model_calls"] == 3 and summ["tool_calls"] == 2 and summ["by_tool"] == {"bash": 1, "read_file": 1}
    assert summ["guard"]["enabled"] is True and "max_run" in summ["guard"]
    assert tel[-1].startswith("TEL_SUMMARY")


@test
def telemetry_never_logs_a_task_tool_name():
    """A task's own tool name must never be logged: only built-in names or the generic label."""
    sess = FakeSession()
    STATE.update(script=scripted([("call", "apps__secret_word_SENSITIVE", {"x": 1}), ("text", "ok")]), requests=[])
    os.environ.update(TELEMETRY="1")
    try:
        asyncio.run(asyncio.wait_for(ENHMOD.solve(sess), 60))
    finally:
        os.environ.pop("TELEMETRY")
    tel = [l for l in sess.logs if l.startswith("TEL")]
    assert tel and not any("SENSITIVE" in l for l in tel) and any('"task_tool"' in l for l in tel), tel


@test
def telemetry_on_does_not_change_requests():
    _, _, r0, _ = run(ENHMOD, scripted(MIXED))
    _, _, r1, _ = run(ENHMOD, scripted(MIXED), env={"TELEMETRY": "1"})
    assert json.dumps(r0, sort_keys=True) == json.dumps(r1, sort_keys=True)


@test
def guard_on_without_repetition_is_request_identical():
    _, _, r0, _ = run(ENHMOD, scripted(MIXED))
    _, _, r1, _ = run(ENHMOD, scripted(MIXED), env={"LOOP_GUARD": "1"})
    assert json.dumps(r0, sort_keys=True) == json.dumps(r1, sort_keys=True), "guard changed a non-repeating run"


@test
def baseline_loops_until_the_script_ends_while_enhanced_stops_after_three_executions():
    """The first real pilot run in miniature: a model that repeats one failing call. The baseline keeps executing it
    (here until the fake model gives up at request 60); the enhanced harness executes it 3 times and wraps up."""
    def model(n, body):
        if body.get("tool_choice") == "none":
            return ("text", "summary")
        return FAILING if n < 60 else ("text", "model finally gave up")
    fb, sb, rb, _ = run(BASEMOD, model)
    fe, se, re_, ae = run(ENHMOD, model, env={"LOOP_GUARD": "1"})
    assert len(sb.execs) == 59 and fb == "model finally gave up", (len(sb.execs), fb)
    assert len(se.execs) == 3 and fe == "summary" and len(re_) == 8, (len(se.execs), fe, len(re_))
    assert ae.guard.summary()["wrap_ups"] == 1


@test
def loopguard_unit_helpers():
    f = loopguard.is_failure
    assert f("bash", "exit code 1\nx") and f("bash", "exit code 0 (timed out)\nx")
    assert not f("bash", "exit code 0\nfine") and f("read_file", "error: no such file") and not f("read_file", "text")
    ip = loopguard.inline_python
    assert ip({"command": "python3 -c 'print(1)'"}) == "print(1)"
    assert ip({"command": "/usr/bin/python3.11 -c \"x=1\""}) == "x=1"
    assert ip({"command": "ls -c foo"}) is None and ip({"command": "python3 script.py"}) is None and ip("x") is None
    assert loopguard.diagnose_inline_python({"command": "python3 -c 'print(1)'"}) == ""
    assert "line 1" in loopguard.diagnose_inline_python({"command": "python3 -c 'x=1; if x: print(x)'"})
    # [N minutes left] suffix must not make two identical outputs differ
    assert loopguard.result_key("exit code 1\nboom\n[12 minutes left]") == loopguard.result_key("exit code 1\nboom\n[9 minutes left]")


@test
def guard_is_generic_no_task_knowledge():
    src = open(os.path.join(ENH, "loopguard.py"), encoding="utf-8").read().lower()
    for word in ("cooling", "flush", "conveyance", "mv-", "pcw", "task.md", "tests/", "solution", "reward"):
        assert word not in src, word


@test
def enhanced_harness_differs_from_baseline_only_by_flagged_hooks():
    b = open(BASE, encoding="utf-8").read().splitlines()
    e = open(os.path.join(ENH, "harness.py"), encoding="utf-8").read().splitlines()
    import difflib
    removed = [l for l in difflib.unified_diff(b, e, lineterm="", n=0) if l.startswith("-") and not l.startswith("---")]
    assert len(removed) == 5, removed                       # only the 4-line result expression and the `return` line
    assert hashlib.sha256(open(BASE, "rb").read()).hexdigest().startswith("2346c0a74485"), "baseline changed"


if __name__ == "__main__":
    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)} passed, {len(bad)} failed")
    sys.exit(1 if bad else 0)
