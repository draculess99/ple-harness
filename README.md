# ple-v2

An entry for the Kaggle competition **Agent Harness on Physical-Engineering's Last Exam (PLE)**: the official
`custom-openai` reference harness (PLE kit commit `5cf736f8`) on **Gemma 4 26B A4B** (`google-cloud/gemma-4-26b`), plus
two optional, generic additions switched on in `submission.yaml`:

| Flag | What it does |
|---|---|
| `LOOP_GUARD=1` | Detects a model that repeats the same tool call with the same output. 2nd identical failing call: a corrective note. 3rd: alternative ways to proceed, plus a local static diagnosis of inline Python that does not parse. A 4th identical call is refused without being run (at most 3 in a row); if the model ignores that, the run ends with the normal final summary, so work already written is kept. Calls that differ in any way are never touched. Thresholds: `LOOP_GUARD_FEEDBACK_AT`, `_STRATEGY_AT`, `_BLOCK_AT`, `_MAX_BLOCKS`, `_SUCCESS_FACTOR`, `_WINDOW`, `_WINDOW_REPEAT`, `_MAX_INTERVENTIONS`, `_HINTS`. |
| `TELEMETRY=1` | One content-free `TEL {...}` log line per model and tool call (seconds, time to first token, tokens, cached tokens, decode rate, container CPU and memory) and a `TEL_SUMMARY` line. No prompts, arguments, outputs or model text. |

With both flags unset the harness sends exactly the requests the baseline sends (verified by `tests/test_enhanced.py`).
Nothing depends on a task, a task ID, a file name or an answer.

**Why:** in the first real local pilot run of the baseline, 172 of 197 tool calls were one identical failing command (166
in a row, about 3.6 hours); the baseline loop has no guard against that.

## Tests

`tests/test_enhanced.py` drives the real `harness.py` against a scripted fake model (no real model, no task). It needs
`openai` and `websockets` (run it in the entry's serve image):

```bash
docker run --rm --pull=never --network none -v <entry>:/e:ro -v <baseline>:/b:ro \
  --entrypoint /opt/harness/venv/bin/python <serve image> /e/tests/test_enhanced.py
```

## License

Apache License 2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).


## Phase 1H-J additions (all off unless set in `submission.yaml`)

| Flag | What it does |
|---|---|
| `MODEL_TIMEOUT_SEC` | Per-call client timeout (the baseline's fixed 900 s abandoned calls a CPU server was still working on). |
| `TOOL_RESULT_CHARS` | Largest tool result kept in the history (head and tail kept, the middle cut) before it is ever sent. |
| `COMPACT_MODE=notes` | Never rewrite old tool results in place (this changes the history prefix and forces a local server to re-read the prompt); replace old turns with model-written notes instead. |
| `DELIVERABLE_AWARE=1` | Finds the paths the instruction asks the agent to write, asks for a first version at a share of the time budget, starts an assembly phase when a reserve is left, sends the agent back to work if it answers while a required location is empty, and records why the run ended. Never writes a deliverable itself. |

`tests/test_v2.py` (12 mock-model tests) shows the mechanisms; with every flag unset the requests equal ple-enhanced's.

## ple-v3 additions (Phase 1H-L; every flag default-off; unset = request-identical to ple-v2)
| Flag | Effect |
|---|---|
| `TOKEN_LIMIT_PARAM=max_tokens` | send the output limit as `max_tokens` (Ollama honours it and silently ignores `max_completion_tokens`) |
| `CALL_MAX_SEC` | wall-clock limit of one streamed model call; the stream is closed (the server sees the disconnect) |
| `STALL_SEC` | silence limit between chunks once a stream has started |
| `CALL_MAX_RETRIES` / `MAX_CALL_FAILURES` | a cut call is retried with a short note; this many consecutive failed calls wrap the run up through the normal summary path |
| (with `DELIVERABLE_AWARE`) | bare file names after a delivery word are candidates; with no candidate path, files created under the working directory since the start (`find -newermt`) drive the checkpoint, the end check and the final note |

The experiment deadline (`TIME_BUDGET_SEC`) already cut an active stream (`asyncio.wait_for(left - reserve)`); V3 tests it with a real clock.
