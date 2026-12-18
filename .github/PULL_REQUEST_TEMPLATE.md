<!--
  If you are submitting benchmark results, use the Submission checklist below
  and make sure your PR ONLY adds files under submissions/v1/<YYYY-MM-DD>/<team>__<agent>__<id>/.
  For code/doc PRs, delete the Submission section and describe your change.
-->

## Benchmark Submission Checklist (Protocol v1)

- [ ] Runs were executed on **real DevilutionX + DAPI** (simulator runs are never scored) with retail `DIABDAT.MPQ` and `docker/official_diablo.ini`
- [ ] Packaged with `dait submission package` from a fresh ledger (3 consecutive attempts for Track A LLM, 5 for Track B Expert)
- [ ] Verified locally with `dait submission validate <folder> --layout-root submissions`
- [ ] This PR **only adds** files inside a single new `submissions/v1/<YYYY-MM-DD>/<team>__<agent>__<id>/` folder

**Agent / Model:** <!-- e.g. my-agent / gemini-2.5-pro -->
**Track & Class:** <!-- llm or expert / warrior, rogue, or sorcerer -->
**Notes (optional):** <!-- prompt/architecture summary or link to code -->
