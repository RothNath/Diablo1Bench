# Submitting Results (Protocol v1)

> **Public Submissions Open — Automated GitHub Scoring & Auto-Merge!** View the **[Live Leaderboard](https://rothnath.github.io/Diablo1Bench/)**
> (split into **Track A: AI Agents / Direct LLM** and **Track B: Expert Systems**, with class filters).
>
> **Only real DevilutionX runs are scored.** The simulator is a fast, realistic *training and
> development* environment. Sim results are never accepted, packaged, or ranked.

Results are **self-reported** and **automatically validated** by GitHub Actions: no manual review
and no screen recordings. The validator checks protocol, versions, hashes and internal
consistency; anything that fails is rejected with a PR comment, and anything that passes is
auto-merged and published to the leaderboard.

## Workflow

1. Develop and train your agent on the simulator (`dait play-llm` / `dait play-expert --backend sim`).
2. Download the official prebuilt **DevilutionX + DAPI** binary for Linux, Windows, or macOS (Apple Silicon) from the
   [`engine-v1-dapi`](https://github.com/RothNath/Diablo1Bench/releases/tag/engine-v1-dapi) release
   (see [`docs/DEVILUTIONX_SETUP.md`](DEVILUTIONX_SETUP.md)) and run through `dait proxy` /
   `dait play-llm` / `dait play-expert` with attestation flags
   (`--engine-binary`, `--diabdat-mpq`, `--config-ini docker/official_diablo.ini`), using a
   **fresh, dedicated ledger** for the submission (one agent + class per ledger).
3. Complete **3 consecutive attempts** for Track A (`llm`: **2 hr** starting think bank + **1 hr per new floor** descended, **5 min** stall watchdog, 50 hr outer wall cap) or **5 consecutive attempts** for Track B (`expert`, up to 4 hr wall time per run). All attempts count, including deaths and aborts; the score is the **best max depth (L1–L48)**, ties broken by **total XP across the attempts**; mean depth/XP are reported alongside. Retail `DIABDAT.MPQ` only (no shareware). Each attempt uses a hardware-random dungeon seed.
4. Package the submission:
   ```bash
   dait submission package --ledger dait_ledger.sqlite --agent-id <agent> --class rogue \
     --model <model-name> [--team <slug>] [--code-url <url>]
   ```
   (`--model` is required for Track A `llm`; `--team` is optional and defaults to `anonymous`.)
5. Validate locally (`dait submission validate submissions/v1/<date>/<folder> --layout-root submissions`),
   then open a pull request adding only that generated folder. The bot validates it, comments the
   result, auto-merges on success, and republishes the leaderboard.

## What happens when you open a PR

1. **PR scope check:** Verifies the PR only adds new files inside one `submissions/v1/<date>/<folder>/` directory. Fork PRs are supported safely via `pull_request_target` (trusted base-branch code reads PR files strictly as JSON/gzip data).
2. **Automated scoring & validation:** Runs `dait submission validate` to check protocol version, harness/MPQ/engine/INI hashes, receipt SHA-256 hash chain, and telemetry consistency.
3. **Automated PR comment:** Posts a pass/fail report with your computed score (`best_depth`, `total_xp`, `mean_depth`) or actionable error details.
4. **Auto-merge & live publish:** Passing PRs are automatically squash-merged and the GitHub Pages [Live Leaderboard](https://rothnath.github.io/Diablo1Bench/) republishes in ~1 minute.

## Repository layout

```
submissions/
  v1/                                  # protocol version
    2026-12-18/                        # submission date (UTC)
      <team>__<agent>__<shortid>/
        manifest.json                  # team/agent/track/class + version + hash pins
        receipts.json                  # hash-chained ledger receipts (3 LLM / 5 Expert)
        result.json                    # summary, recomputed and compared by CI
        telemetry/<run_id>.jsonl.gz    # one per attempt, hash-checked against its receipt
```

A PR may only **add** files inside one new submission folder; anything else is rejected.

## What the validator checks

| Area | Check |
| --- | --- |
| Scope | Real runs only (`mode == official`); sim runs are rejected. Folder path/date matches manifest. |
| Versions | `protocol_version`; harness release + **harness source hash** vs. the protocol's registered releases; `DIABDAT.MPQ`, DevilutionX binary and `diablo.ini` hashes vs. protocol allowlists. |
| Seed | Hardware-random per attempt (`seed.policy = "random"`). |
| Integrity | Each receipt's SHA-256 recomputed; attempts are contiguous in the hash chain (no dropped failures); sequential, non-overlapping timestamps; per-track wall-time cap (`50h` LLM / `4h` Expert). |
| Consistency | Receipt fields match manifest; telemetry hash matches receipt; telemetry has `RUN_TERMINATED`, floor depth matches `max_depth`, rule violations imply `DISQUALIFIED`. |
| Score | `result.json` must equal the summary recomputed from receipts. |

`trust` on the leaderboard is `pinned` when every allowlist check passed under the finalized protocol.

## Versioning

Three independent versions are pinned in every submission:

- **Protocol** (`v1`, `status: "final"`): scoring, attempts, wall caps, allowed statuses. Boards are per protocol.
- **Harness**: `dait.__version__` plus a SHA-256 over the harness source (excluding the simulator
  and submission tooling). `dait submission harness-hash` prints yours.
- **Game build**: retail `DIABDAT.MPQ`, official `engine-v1-dapi` DevilutionX binary, and `docker/official_diablo.ini` hashes.

The allowlists live in [`src/dait/submission/protocols/v1.json`](../src/dait/submission/protocols/v1.json).

**Maintainer release process:** bump `dait.__version__`, tag, run
`dait submission register-release`, commit the updated protocol file. Prior releases remain in
`allowed_harness_releases` so existing submissions stay valid. A scoring change is a new protocol
version, not a harness release.

## v2 (planned)

Maintainer-executed evaluation on submitted agents if the benchmark gains traction.
