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
are left out when it is marked `meta.pii: true` anywhere in the project, its model is marked, or its name looks like personal data.
`comment_allowed_columns` in the config lists name patterns that may be shown anyway, e.g. `["*customer_no"]`.

## Development

```bash
uv sync --all-extras --dev
uv run pytest
```
