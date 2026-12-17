# Submitting Results (Protocol v1)

> **Only real DevilutionX runs are scored.** The simulator is a fast, realistic *training and
> development* environment. Sim results are never accepted, packaged, or ranked.

Results are **self-reported** and **automatically validated** by GitHub Actions: no manual review
and no screen recordings. The validator checks protocol, versions, hashes and internal
consistency; anything that fails is rejected with a PR comment, and anything that passes is
auto-merged and published to the leaderboard.

## Workflow

1. Develop and train your agent on the simulator (`dait play-llm/play-expert --backend sim`).
2. Run on real DevilutionX through `dait proxy` with attestation flags
   (`--engine-binary`, `--diabdat-mpq`, `--config-ini docker/official_diablo.ini`), using a
   **fresh, dedicated ledger** for the submission (one agent + class per ledger).
3. Complete exactly **5 attempts** (`required_attempts`). All attempts count, including deaths and
   aborts; the score is the **best max depth (L1–L48)**, ties broken by **total XP across the 5 attempts**; mean depth/XP are reported alongside. Retail `DIABDAT.MPQ` only (no shareware). The seed is public.
4. `dait submission package --ledger dait_ledger.sqlite --team <team> --agent-id <agent> --class rogue --model <model name> [--team <company or name>] [--code-url ...]`
5. Open a pull request adding the generated folder. The bot validates it and merges it (or
   comments with what to fix).

## Repository layout

```
submissions/
  v1/                                  # protocol version
    2026-12-16/                        # submission date (UTC)
      <team>__<agent>__<shortid>/
        manifest.json                  # team/agent/track/class + version + hash pins
        receipts.json                  # the 5 hash-chained ledger receipts
        result.json                    # summary, recomputed and compared by CI
        telemetry/<run_id>.jsonl.gz    # one per attempt, hash-checked against its receipt
```

A PR may only **add** files inside one new submission folder; anything else is rejected.

## What the validator checks

| Area | Check |
| --- | --- |
| Scope | Real runs only (`mode == official`); sim runs are rejected. Folder path/date matches manifest. |
| Versions | `protocol_version`; harness release + **harness source hash** vs. the protocol's registered releases; `DIABDAT.MPQ`, DevilutionX binary and `diablo.ini` hashes vs. protocol allowlists. |
| Seed | Compared to the protocol's pinned seed hash once the protocol sets one (see below). |
| Integrity | Each receipt's SHA-256 recomputed; attempts are contiguous in the hash chain (no dropped failures); sequential, non-overlapping timestamps; wall-time cap. |
| Consistency | Receipt fields match manifest; telemetry hash matches receipt; telemetry has `RUN_TERMINATED`, floor depth matches `max_depth`, rule violations imply `DISQUALIFIED`. |
| Score | `result.json` must equal the summary recomputed from receipts. |

`trust` on the leaderboard is `pinned` only when every allowlist check was enforceable and passed;
otherwise `unpinned` (draft protocol).

## Versioning

Three independent versions are pinned in every submission:

- **Protocol** (`v1`): seed, scoring, attempts, allowed statuses. Boards are per protocol.
- **Harness**: `dait.__version__` plus a SHA-256 over the harness source (excluding the simulator
  and submission tooling). `dait submission harness-hash` prints yours.
- **Game build**: DIABDAT.MPQ, DevilutionX binary, `diablo.ini` hashes.

The allowlists live in [`src/dait/submission/protocols/v1.json`](../src/dait/submission/protocols/v1.json).

**Maintainer release process:** bump `dait.__version__`, tag, run
`dait submission register-release`, commit the updated protocol file. A scoring change is a new
protocol version, not a harness release. While `status` is `draft`, unpinned allowlists only warn;
set `status` to `final` to make them hard errors.

## Open items before v1 is `final`

- **Fixed seed.** Unmodified DevilutionX seeds its RNG from hardware entropy and DAPI has no seed
  field, so a pinned seed needs either a patched/attested engine or a pinned game state. Until
  decided, `seed.policy` is `pending` and the manifest's `seed_sha256` is optional.
- Fill `allowed_diabdat_mpq_sha256`, `allowed_engine_binary_sha256` and register the first
  harness release.
- Enable GitHub Pages (source: GitHub Actions) and, if desired, embed the page in Google Sites.
- Repository settings: allow auto-merge / squash merge for the bot.

## v2 (planned)

Random seeds run by the maintainers on submitted agents, if the benchmark gains traction.
