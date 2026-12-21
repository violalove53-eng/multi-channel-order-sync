"""Work out a pull request's review tier from the files it changes.

Usage:
    python review_tier.py RULES_FILE CHANGED_FILES_LIST

RULES_FILE is the .review-tiers file taken from the base branch. If it is
missing or empty, every file is treated as "high". CHANGED_FILES_LIST has one
path per line (as printed by `git diff --name-only`).

Prints a Markdown table for the job summary. When GITHUB_OUTPUT is set, also
writes `tier=<low|standard|high>` to it for later steps.

Rules (see docs/review-tiers.md):
- Each line is "<glob> <tier>". "#" starts a comment.
- "**" matches any number of directories, "*" and "?" stay within one
  directory. A glob without "/" matches the file name in any directory.
- A file gets the highest tier of all rules it matches; no match = standard.
- Changes to .review-tiers or anything under .github/ are always high,
  whatever the rules say.
- An unknown tier name counts as high.
"""

import os
import re
import sys
from pathlib import Path

TIERS = ["low", "standard", "high"]
DEFAULT_TIER = "standard"
ALWAYS_HIGH = re.compile(r"^(\.review-tiers$|\.github/)")


def glob_to_regex(glob):
    """Translate a path glob into a regex that matches the whole path."""
    if glob.endswith("/"):
        glob += "**"
    if "/" not in glob:
        glob = "**/" + glob
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def parse_rules(text):
    """Return a list of (glob, tier, regex). Bad lines are reported and skipped."""
    rules = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            print(f"::warning::.review-tiers line {n} ignored: {line!r}", file=sys.stderr)
            continue
        glob, tier = parts
        if tier not in TIERS:
            print(f"::warning::.review-tiers line {n}: unknown tier {tier!r}, using high", file=sys.stderr)
            tier = "high"
        rules.append((glob, tier, glob_to_regex(glob)))
    return rules


def tier_for(path, rules):
    """Return (tier, reason) for one changed file."""
    if ALWAYS_HIGH.match(path):
        return "high", "always high (CI and tier rules)"
    if rules is None:
        return "high", "no .review-tiers on base branch"
    best, reason = DEFAULT_TIER, "no rule matched"
    hit = False
    for glob, tier, regex in rules:
        if regex.match(path) and (not hit or TIERS.index(tier) > TIERS.index(best)):
            best, reason, hit = tier, glob, True
    return best, reason


def pr_tier(paths, rules):
    """Return (overall tier, [(path, tier, reason), ...])."""
    rows = [(p, *tier_for(p, rules)) for p in paths]
    if not rows:
        return "low", rows
    overall = max((r[1] for r in rows), key=TIERS.index)
    return overall, rows


def main(argv):
    rules_path, changed_path = Path(argv[1]), Path(argv[2])
    rules_text = rules_path.read_text() if rules_path.exists() else ""
    rules = parse_rules(rules_text) if rules_text.strip() else None
    paths = [p.strip() for p in changed_path.read_text().splitlines() if p.strip()]

    overall, rows = pr_tier(paths, rules)

    print(f"## Review tier: **{overall}**\n")
    if rules is None:
        print("No `.review-tiers` on the base branch, so every file counts as high.\n")
    print("| File | Tier | Why |")
    print("| --- | --- | --- |")
    for path, tier, reason in rows:
        print(f"| `{path}` | {tier} | `{reason}` |")

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"tier={overall}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
