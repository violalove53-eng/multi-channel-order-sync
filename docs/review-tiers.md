# Review tiers

Every pull request gets a **review tier** from the paths it changes. Riskier
paths get more checks, so a PR that touches order status mapping or the
database needs more evidence than one that fixes a typo in the docs.

CI: `.github/workflows/review-tiers.yml` (job `checks`).

## Tiers and checks

| Tier | What it covers | Checks |
| --- | --- | --- |
| low | Docs only (`docs/**`, `*.md`) | pytest |
| standard | Anything not listed in the rules (for example `core/retry.py`, `main.py`, `tests/**`) | pytest, diff coverage, bandit |
| high | Money and order status mapping, the Shopify token, DB schema and writes, the watermark, dependencies, local infra, `.gitignore`, CI and the rules file | everything in standard, plus mutation testing and a size warning |

- **pytest** runs the whole suite, including the Postgres tests (CI starts a
  `postgres:16` service and sets `ORDER_SYNC_TEST_DSN`).
- **Diff coverage** (`diff-cover`): at least 80% of the changed lines must be
  covered by tests. Fails the build.
- **Bandit** scans the changed Python files and compares them with the same
  files on the base branch. Only *new* findings of medium or high severity fail
  the build, so old findings in a file you touch don't block you.
- **Mutation testing** (`mutmut`) changes small things in the changed source
  files (not tests) and checks that some test fails. Surviving mutants mean the
  tests didn't notice a change. **Report only** for now: it shows in the job
  summary and never fails the build.
- **Size warning**: a high-tier PR over 400 changed lines gets a warning
  suggesting it be split. It doesn't fail the build.

The job summary on each run shows the tier, the tier of every changed file and
which rule decided it.

## The rules file

`.review-tiers` at the repo root, one rule per line:

```
<glob> <tier>
```

- `**` matches any number of directories; `*` and `?` stay within one
  directory. A glob with no `/` (like `*.md`) matches that file name in any
  directory. A glob ending in `/` means everything under that directory.
- A file gets the **highest** tier of every rule it matches. So a `low` rule
  can never lower a file that a `high` rule also matches.
- A file that matches no rule is `standard`.
- The PR's tier is the highest tier of all the files it changes, deleted files
  included.
- `#` starts a comment. An unknown tier name counts as `high`.

## Why a PR can't lower its own tier

CI reads `.review-tiers` and the tier script
(`.github/scripts/review_tier.py`) from the **base branch** with
`git show origin/<base>:<path>`, not from the PR. Changing the rules in a PR
only takes effect for later PRs, after it is merged.

Two more guards:

- Changes to `.review-tiers` or anything under `.github/` are always `high`,
  whatever the rules say.
- If the base branch has no `.review-tiers` (the first PR that adds it), every
  file counts as `high`.

The workflow file itself runs from the PR branch (that is how `pull_request`
workflows work), so a PR could edit the workflow to skip checks. That is what
`.github/CODEOWNERS` and branch protection are for: changes to `.review-tiers`
and `.github/` need the repo owner's approval before they can merge.

## Changing the rules

1. Edit `.review-tiers` in a PR. That PR will be `high`.
2. Merge it. The new rules apply to PRs checked after that.

To change thresholds (diff coverage %, size limit), edit the `env` block at the
top of the workflow. Tool versions are pinned in `.github/requirements-ci.txt`.

## Running the checks locally

```bash
pip install -r requirements.txt -r .github/requirements-ci.txt
python -m pytest --cov=. --cov-report=xml
diff-cover coverage.xml --compare-branch=origin/main
bandit -ll path/to/changed_file.py
```

For mutation testing, put a `[mutmut]` section in `setup.cfg` with
`source_paths` (the files to mutate) and `also_copy` (the other top-level
folders the tests need), then run `mutmut run` and `mutmut results`. CI writes
that section for you; see the workflow.
