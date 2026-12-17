# Handoff: first real-DevilutionX run & finalizing the v1 submission protocol

Written for an AI agent working in the environment that has the **DAPI-enabled DevilutionX build,
the retail `DIABDAT.MPQ`, and a display/headless setup**. The sandbox where this was designed has
none of those, so everything below the "Not yet verified" line has never touched the real engine.

## Context / decisions already made (do not relitigate)

- The **simulator is for training only and is never scored**. Only real DevilutionX runs are submitted.
- **Submissions are self-reported** and auto-validated by CI (no screen recordings, no manual review).
- **5 attempts** per submission, all included (deaths/aborts count). Score = best **max depth
  (L1–L48)**, ties broken by **total XP across the 5 attempts**; mean depth/XP also shown.
- **Retail MPQ only.** Seeds are **hardware-random** (unmodified DevilutionX); no seed pinning in v1.
- `--model` required for LLM-track; `--team` optional (company/individual).
- Strong **versioning**: protocol version, harness version + source hash, MPQ / DevilutionX binary /
  `diablo.ini` hashes, all pinned in `src/dait/submission/protocols/v1.json`.
- Submissions land via PR in `submissions/v1/<YYYY-MM-DD>/<team>__<agent>__<id>/`; GitHub Actions
  validate, comment, auto-merge, and publish a static leaderboard (GitHub Pages).
- Pipeline code: `src/dait/submission/`. Docs: `docs/SUBMISSIONS.md`. Tests: `tests/test_submission.py`.

## Your tasks, in order

1. **Pull `main`** and `pip install -e ".[dev]"`; run `./scripts/test_quiet.sh tests/` (expect 89 passed, 3 skipped without ffmpeg).
2. **Build/verify DevilutionX + DAPI** per `docs/DEVILUTIONX_SETUP.md` (NiteKat PR #7983). Use
   `docker/official_diablo.ini` (read-only) with `--diablo`.
3. **Compute hashes** and add them to `src/dait/submission/protocols/v1.json`:
   ```bash
   sha256sum /path/to/DIABDAT.MPQ            # -> allowed_diabdat_mpq_sha256
   sha256sum /path/to/devilutionx            # -> allowed_engine_binary_sha256
   sha256sum docker/official_diablo.ini      # already listed (da7e1ccac2b8...)
   ```
   Do **not** commit the MPQ or any Diablo assets (`*.mpq` is gitignored). Hashes only.
4. **Do a real run** through the proxy with attestation, a **fresh ledger**:
   ```bash
   dait proxy --engine-port 0 --ledger real_ledger.sqlite --out runs \
     --engine-binary /path/to/devilutionx --diabdat-mpq /path/to/DIABDAT.MPQ \
     --config-ini docker/official_diablo.ini ...   # plus an agent (e.g. examples/ironman_bot, Rogue)
   ```
   Run it 5 times for one agent + class. Expert bot first (cheap/fast); LLM track later.
5. **Package and validate**:
   ```bash
   dait submission package --ledger real_ledger.sqlite --class rogue --agent-id ironman-bot --team <name>
   dait submission validate submissions/v1/<date>/<folder> --layout-root submissions
   ```
6. **Fix whatever the real data breaks** (see risks below), then add/adjust tests.
7. **Finalize the protocol**: bump nothing unless code changed; run
   `dait submission register-release` (registers `dait.__version__` + harness source hash), set
   `"status": "final"` in `v1.json`, commit, push. Re-register after *any* change under `src/dait/`
   (excluding `simulator/` and `submission/`) or validation will flag a "modified harness".
8. **Repo settings (user may need to do these in the GitHub UI):** Pages → Source = *GitHub
   Actions* (the "Publish leaderboard" deploy currently 404s until this is on); allow auto-merge and
   squash merge so the validation bot can merge submission PRs.

## Not yet verified (likely failure points on real data)

- The validator was only tested with **synthetic ledgers/telemetry**. Check on real telemetry:
  - `RUN_TERMINATED` event is present, and `FLOOR_ENTERED.depth` max equals receipt `max_depth`
    (`_check_telemetry` in `validate.py`). Relax if canonical depth differs (e.g. difficulty offsets).
  - `RULE_VIOLATION` events with non-`DISQUALIFIED` status are rejected; confirm that matches real behavior.
  - Real receipt `status` values vs `scoring.allowed_statuses` in `v1.json`
    (`DEATH, VICTORY, STALLED, TIMEOUT, ABORTED, GATE_BLOCKED, DISQUALIFIED`).
  - `mode` must be `official`; `hero_class` casing (ledger stores e.g. `Rogue`, validator lowercases).
  - Wall-time cap (`max_run_wall_seconds` 14400) vs the proxy's 10800 default + LLM think time.
- `engine_version` / `agent_version` must be identical across the 5 attempts or `package` refuses.
- `package` needs the telemetry file paths recorded in the ledger to still exist and match their hash.
- The 5 attempts must be **consecutive receipts** in the ledger (use a dedicated ledger, no stray runs).
- Harness hash is computed from the installed package; make sure the packaging machine runs the
  same commit as the registered release (LF line endings are normalized).
- GitHub workflows (`.github/workflows/`) have never run on a real submission PR. Test with a PR
  from a branch/fork adding one valid folder, and one invalid folder.

## Guardrails

- Keep the simulator fast (>=20x real-time) and single-mode; never reintroduce `realistic=False`.
- Do not weaken the validator to make a run pass without understanding why it failed; if a check is
  wrong for real data, fix the check and add a test.
- Don't commit real ledgers, MPQs, or saves. Commit only the finalized `submissions/` folders you
  intend to publish.
