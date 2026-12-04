# AGENTS.md

## Commands

- Check everything: `./scripts/verify.sh`. CI runs the same script.

## Gotchas

- CI runs only when a change touches `scripts/**`, `data/**`, `row_counts.json` or `.github/workflows/**`, and it fetches the full git history.
- Never run the collection pipeline in CI.
- Edit `scripts/final_report_template.md`, not `docs/FINAL_REPORT.md`.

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
- Never rewrite the published v1 and v2 tables.
- Never commit `WORKER_*` values.
