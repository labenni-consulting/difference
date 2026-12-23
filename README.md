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
`files.txt` should also name the old path of a renamed model file, or the old model is listed as removed outside this PR.

## Development

```bash
uv sync --all-extras --dev
uv run pytest
```
