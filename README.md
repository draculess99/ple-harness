# ple-v3

An entry for the Kaggle competition **Agent Harness on Physical-Engineering's Last Exam (PLE)**. It is the official
`custom-openai` reference harness (PLE kit commit `5cf736f8`) with generic, individually switchable additions. The declared
model is **Gemini 4 Neon** (`model_api: google-cloud/gemini-4-neon`). All of our own runs used **Gemma 4 26B A4B** on a
local CPU; **we have not run Neon** (see "Declared model and provenance").

> **Status, stated plainly.** Only one of the 29 dev tasks has been attempted with this harness (`data-hall-mep-routing`,
> official run `eval/run.py`, score **0.0**; the agent did write and the evaluator did collect a deliverable). The other
> 28 dev tasks count 0 in `artifacts/`. This repository documents a failure analysis and the fixes it led to; it does
> not claim a score gain. All other measurements mentioned in the Writeup (mock-model tests, synthetic episodes,
> hardware benchmarks) are unofficial and are labelled as such there.

## What is in the repository

| Path | Purpose |
|---|---|
| `submission.yaml` | Entry spec: `model_api`, install and serve commands, and the settings (`env:`) of every flag below |
| `serve.py`, `taskbridge.py` | Kit entry point and kit protocol helpers (`taskbridge.py` is the kit's file, unchanged) |
| `harness.py` | The baseline harness plus the hooks for the additions; the diff to the baseline harness is in `harness.patch` and `harness_v2.patch`, and the V3 changes are in the git history |
| `loopguard.py`, `telemetry.py`, `deliverables.py` | Standard-library-only modules added by us |
| `tests/` | Mock-model tests (a scripted fake model, no real model and no task data) |
| `artifacts/` | Dev-set artifacts exported by `eval/run.py` for the exact harness commit (see below) |
| `LICENSE`, `NOTICE` | Apache License 2.0 and attribution to the kit's sample harness |

## Architecture

The harness is a loop between a model and the task container's tools over the kit's WebSocket protocol. Every
addition is behind an environment flag; with all flags unset the entry sends exactly the requests the previous entry
sends (checked by the tests). Nothing depends on a task, a task ID, a file name or an answer. The harness never reads
graders, reference files or its own `artifacts/`.

| Flag(s) | What it does |
|---|---|
| `LOOP_GUARD` | After the second identical failing tool call adds feedback, after the third offers alternatives and a local diagnosis, and refuses a fourth |
| `TELEMETRY` | One content-free log line per model and tool call (seconds, tokens, cache share, container resources); no prompts, arguments or outputs |
| `COMPACT_MODE=notes`, `COMPACT_AT_TOKENS`, `TOOL_RESULT_CHARS` | Large tool results are clipped before entering the history; old turns are replaced by model-written notes, never edited in place (editing in place breaks a local server's prompt cache) |
| `MODEL_TIMEOUT_SEC`, `TIME_BUDGET_SEC` | A per-call client timeout and an internal time budget shorter than the evaluator's limit |
| `DELIVERABLE_AWARE` and `DELIVERABLE_*` | Reads the paths the instruction asks for, asks for a first version early, starts an assembly phase when time is short, refuses a final answer while a required location is empty, and says so in the summary if one is. It never writes a deliverable itself |
| `TOKEN_LIMIT_PARAM=max_tokens`, `CALL_MAX_SEC`, `STALL_SEC`, `CALL_MAX_RETRIES`, `MAX_CALL_FAILURES` | Each streamed call is bounded by tokens and by wall-clock time; the stream is closed when a limit is hit; cut calls are retried a bounded number of times |

**Profile.** `submission.yaml` holds the hosted profile: reasoning `xhigh`, `max_completion_tokens` 32,000 (the code default
key), tool results clipped at 30,000 characters and compaction at 150,000 tokens (code defaults), a 5 h 30 min internal
budget, and per-call limits below the egress proxy's 30-minute idle cutoff. The local-CPU profile used for our runs
(`reasoning_effort` none, `max_tokens` 8,192, clip 6,000, compaction 28,000, budget 4 h) is in this repository's history
(commit `af08d1f9`). With the local values, a hosted Gemini model would receive `reasoning_effort: none`, which is not one of
its levels. A synthetic offline check of the request shape (no model, no task data) passed for the hosted profile.

## Provenance of `artifacts/`

`artifacts/` was written by `eval/run.py` (not edited by hand) from this harness at commit `7640f0d1` (recorded in
`artifacts/manifest.json`; later commits change documentation and the artifact folder only). The model was **not**
served by Vertex AI: it was the official Gemma 4 26B A4B QAT GGUF (SHA-256 identical to the Kaggle model's GGUF) served
by a local Ollama behind the kit's model gate, through a derived Ollama model with a second output cap of 8,192 tokens.
The declared `model_api` is unchanged. The artifact folder holds the one collected deliverable, the final message and `manifest.json` (and `trajectory.json` where present).

## Declared model and provenance

- **Declared:** `google-cloud/gemini-4-neon`, chosen from the organizers' public leaderboard (model choice moves PLE scores far more
  than harness choice; Gemma 4 26B stays at or below 0.046 there with every reference harness). **We have not evaluated this
  harness on Neon or on any hosted model**; no Neon score is claimed anywhere.
- **Artifacts:** `artifacts/` and `artifacts/manifest.json` are kept exactly as `eval/run.py` exported them. The manifest
  records `model_api: google-cloud/gemma-4-26b` and harness commit `7640f0d1`; `harness.py` is byte-identical to that run.
  After the export, only `submission.yaml` (declared model and hosted limits) and `README.md` changed, so `kit artifacts`
  warns that the harness changed after the artifacts were made. This is disclosed here and in the Writeup.
- **Model switch:** allowed by the organizers when documented (Kaggle staff, threads 761330 and 765747; FAQ 771070).

## Setup and reproduction

You need Docker and [uv](https://docs.astral.sh/uv/); the dev tasks are in a gated Hugging Face dataset whose terms you
must accept (`HF_TOKEN` in your environment). From a checkout of the PLE kit (`github.com/google-research/ple`,
commit `5cf736f8`) with this repository cloned beside it:

```bash
uv tool install harbor==0.20.0 --with websockets
uv run python -m kit validate ../ple-harness          # submission.yaml only, no Docker
uv run python -m kit check ../ple-harness --cancel-test
uv run python eval/run.py ../ple-harness --env-file local.env --tasks <task-id>   # writes ../ple-harness/artifacts/
uv run python -m kit artifacts ../ple-harness
```

`local.env` must give the kit's model gate an upstream (`MODEL_PROXY_URL`, `MODEL_PROXY_KEY`): either the kit's Vertex AI
proxy (`kit/model_proxy/start.sh`) or any OpenAI-compatible chat-completions server that serves the declared model.

## Tests

`tests/test_enhanced.py`, `tests/test_v2.py` and `tests/test_v3.py` drive the real `harness.py` against a scripted fake
model. They need `openai` and `websockets`, so run them in the entry's serve image:

```bash
docker run --rm --network none -v <entry>:/e:ro -v <baseline>:/b:ro \
  --entrypoint /opt/harness/venv/bin/python <serve image> /e/tests/test_v3.py
```

Mock tests show that the mechanisms work on mock data, not that the agent solves a task.

## License

Apache License 2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).
