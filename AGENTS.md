# AGENTS.md

## Commands

- Check everything: `./scripts/verify.sh`. CI runs the same script.

## Gotchas

- CI runs only when a change touches `scripts/**`, `data/**`, `row_counts.json` or `.github/workflows/**`, and it fetches the full git history.
- Never run the collection pipeline in CI.
- Edit `scripts/final_report_template.md`, not `docs/FINAL_REPORT.md`.

## Decisions not in the repo

- Never rewrite the published v1 and v2 tables.
- Never commit `WORKER_*` values.
- When opening a PR, enable auto-merge (`gh pr merge --auto --squash`).
