# ple-gated-pi

Entry for the Kaggle competition "Google - Agent Harness on Physical-Engineering's Last Exam" (PLE).

Based on the official submission template `physical-engineerings-last-exam/submission-template`
(Pi 1.1.0 coding agent). License: Apache-2.0 (see `LICENSE`).

## Model

`submission.yaml` declares `google-cloud/gemini-4-neon` for Stage 2.

## Changes over the template

1. **Deliverable gate** (`gate.py`, run inside the task container after the first pass):
   finds the deliverables named in the task instruction and checks that each exists, is non-empty
   and opens in its format (zip/docx/xlsx CRC test, JSON parse, Python compile, IFC STEP header, PDF header/EOF).
2. **Repair rounds**: if the gate finds a problem, or the first pass ended without a final summary
   (e.g. stopped mid tool call), Pi is resumed in the same session (context kept) with a review/repair
   prompt, up to 2 rounds; the gate runs again after each round.
3. **Reserved review time**: the first pass is stopped `REVIEW_RESERVE_SEC` (2700 s, at most 25% of the
   budget) before the deadline so the gate and repair rounds have time.
4. **MCP access**: task MCP servers are configured with `exposure: direct`, so their tools are declared
   to the model (`mcp__<server>__<tool>`). The prompt tells the model to use these authenticated MCP
   tools for project apps (OpenProject, Nextcloud, wiki, mail) instead of unauthenticated curl.
5. **Working rules in the prompt**: write a first complete deliverable early; keep a checkpoint file
   `/tmp/ple_checkpoint.md`; list hard constraints and check them with a script, fixing units; do not
   end while a deliverable is missing or a check fails.

## artifacts/

`artifacts/` is the official template's bundled dev-set run of the unmodified Pi template on
`google-cloud/claude-opus-5-5` (manifest created 2026-10-20, mean reward 0.4912 over 29 dev tasks as
recorded in `artifacts/manifest.json`). It was **not** produced by this modified harness: no dev-set run
of this harness has been made. The kit reports this as a warning ("the harness changed after these
artifacts were made").

## Checks

From the competition kit (`google-research/ple`):

```bash
uv run python -m kit check ../ple-gated-pi
uv run python -m kit artifacts ../ple-gated-pi
```

## Prefinish verification (2026-12-18)

- `prefinish/run_all.py`: stdlib-only verifier run inside the task container. Checks the deliverable manifest (existence, non-empty, SHA256, real format parsing for zip/docx/xlsx/pdf/ifc/dxf/csv/json/py, zip members, re-extract and re-check zip contents), a hard-constraint registry (`/tmp/ple_prefinish/constraints.json`, PASS/FAIL/UNKNOWN; UNKNOWN never counts as PASS), MCP confirmation log, unchanged starter files and deliverables written to the wrong path. Exit codes: 0 all mandatory checks pass, 1 hard constraint failure, 2 missing/invalid deliverable, 3 unresolved UNKNOWN, 4 checker error.
- `prefinish/checkpoint.py`: atomic JSON checkpoint of the verified state.
- `prefinish/test_faults.py`: synthetic fault-injection suite F01-F10 plus a repair check, no model calls.
- `harness.py`: the deliverable gate now runs `run_all.py` (falls back to `gate.py`), snapshots deliverables before the first pass, and repair prompts ask for targeted fixes only.
