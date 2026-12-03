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

## Development

```bash
uv sync --all-extras --dev
uv run pytest
```
