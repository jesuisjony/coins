# AGENTS.md

## Commands

- Check everything: `./scripts/verify.sh`. CI runs the same script.

## Gotchas

- `./scripts/verify.sh` runs the `listings/` unit tests and the `research/` dataset checks. CI fetches the full git history, because the dataset checks read older commits.
- Never run the collection pipeline in CI.
- Research scripts run from `research/`. Edit `research/scripts/final_report_template.md`, not `research/docs/FINAL_REPORT.md`.
- This repo is public. Never commit secrets, webhook paths, read tokens, database IDs, wallet or account IDs, runtime logs, deploy scripts, or concrete risk limits and go-live thresholds. Read them from `LISTINGS_*` env vars.

## Decisions not in the repo

- Open PRs ready, not as drafts, and enable auto-merge (`gh pr merge --auto --squash`).
- Never weaken, skip or delete a test to make CI pass. If a test blocks you, stop and report it.
- If `main` is red, fix it first.
- Merge the base into a head branch instead of rebasing, except when restacking a child after its parent merges.
- No code comments.
- Everything committed is in English.
- Agent commits end with an AI co-author trailer.
- A review finding names file:line and a concrete failure scenario. Without a scenario, leave it out.
- Formal verification stays declined unless Jhonny asks for it.
- Never rewrite the published v1 and v2 tables in `research/data/`.
- Never commit `WORKER_*` values.
