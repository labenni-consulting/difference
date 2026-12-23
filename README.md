# difference (`ci_impact`)

CI impact analysis, row-level data diff, AI change summaries, and static HTML workspace for dbt pull requests.

## Installation

```bash
uv add "difference[all] @ git+https://github.com/labenni-consulting/difference.git@<sha>"
```

## CLI

```bash
python -m ci_impact <subcommand> [args...]
# or
ci-impact <subcommand> [args...]
```

### Data diff as a PR comment

```bash
python -m ci_impact datadiff-comment --input ci_impact.json --changed-files files.txt \
  --page-url https://... --output comment.md
```

Writes a Dutch markdown comment: the models the PR changes (their file is in `files.txt`) open, everything
else folded with the reason. A comment is readable without the login of the impact page, so values of a column
are left out when it is marked `meta.pii: true` anywhere in the project (on prod or in the PR), its model is marked, or its name looks like personal data.
`comment_allowed_columns` in the config lists name patterns that may be shown anyway, e.g. `["*customer_no"]`.
Codes that point to an employee (`salesperson_code`, `purchaser_code`, `buyer_code`, `user_id`) are shown, unless marked.
A model, seed or source marked as a whole hides the columns its YAML names in every model. `comment_allowed_columns` can show such
a column again in other models, not in the marked model itself. A `ci_impact.json` without a PII list gives counts only.
Each table gets one line per column with its most common change (and the total of an amount when no change covers half of the changed
rows), then a few whole example rows next to each other, new rows marked ➕ and dropped rows ➖.
`files.txt` should also name the old path of a renamed model file, or the old model is listed as removed outside this PR.

### The whole PR comment in CI

```bash
if [ -s ci_impact.json ]; then
  rc=0; python -m ci_impact check-report --input ci_impact.json --head-sha "$PR_HEAD_SHA" || rc=$?
  case $rc in 0) ;; 3) rm -f ci_impact.json ;; *) exit "$rc" ;; esac
fi
python -m ci_impact pr-comment --pr 123 --input ci_impact.json --page-url https://... --output comment.md
```

`check-report` exits 3 when the report is of another commit than the PR head; any other non-zero code is a failure.
`pr-comment` reads the PR's files from
GitHub (`GITHUB_TOKEN`, `GITHUB_REPOSITORY`) and writes the comment above. If that fails it writes only the link; without
a report it writes a short note. It sets the step output `only_update`: `true` for that note, which should replace an
older comment but not start a new one.

## Development

```bash
uv sync --all-extras --dev
uv run pytest
```
