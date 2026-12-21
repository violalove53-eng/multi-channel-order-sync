"""Tests for .github/scripts/review_tier.py (the CI review tier picker)."""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "review_tier", ROOT / ".github" / "scripts" / "review_tier.py"
)
review_tier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(review_tier)

RULES = review_tier.parse_rules(
    """
    # comment
    connectors/**     high
    core/writer.py    high
    docs/**           low
    *.md              low
    """
)


class GlobTest(unittest.TestCase):
    def match(self, glob, path):
        return bool(review_tier.glob_to_regex(glob).match(path))

    def test_double_star_matches_any_depth(self):
        self.assertTrue(self.match("connectors/**", "connectors/shopify_connector.py"))
        self.assertTrue(self.match("connectors/**", "connectors/a/b/c.py"))
        self.assertFalse(self.match("connectors/**", "core/connector.py"))

    def test_single_star_stays_in_one_directory(self):
        self.assertTrue(self.match("core/*.py", "core/writer.py"))
        self.assertFalse(self.match("core/*.py", "core/sub/writer.py"))

    def test_glob_without_slash_matches_file_name_anywhere(self):
        self.assertTrue(self.match("*.md", "README.md"))
        self.assertTrue(self.match("*.md", "docs/design.md"))
        self.assertFalse(self.match("*.md", "docs/design.mdx"))

    def test_trailing_slash_means_whole_directory(self):
        self.assertTrue(self.match("db/", "db/schema.sql"))

    def test_question_mark_is_one_character(self):
        self.assertTrue(self.match("core/?.py", "core/a.py"))
        self.assertFalse(self.match("core/?.py", "core/ab.py"))

    def test_dots_are_literal(self):
        self.assertTrue(self.match("docker-compose.yml", "docker-compose.yml"))
        self.assertFalse(self.match("docker-compose.yml", "docker-composeXyml"))


class TierTest(unittest.TestCase):
    def test_docs_only_pr_is_low(self):
        tier, _ = review_tier.pr_tier(["README.md", "docs/design.md"], RULES)
        self.assertEqual(tier, "low")

    def test_unmatched_file_is_standard(self):
        tier, _ = review_tier.pr_tier(["core/retry.py", "docs/design.md"], RULES)
        self.assertEqual(tier, "standard")

    def test_highest_file_wins(self):
        tier, _ = review_tier.pr_tier(["docs/design.md", "core/writer.py"], RULES)
        self.assertEqual(tier, "high")

    def test_low_rule_cannot_lower_a_high_rule(self):
        rules = review_tier.parse_rules("connectors/** high\n*.md low\n")
        self.assertEqual(review_tier.tier_for("connectors/notes.md", rules)[0], "high")

    def test_ci_and_rules_file_are_always_high(self):
        rules = review_tier.parse_rules("** low\n")
        self.assertEqual(review_tier.tier_for(".review-tiers", rules)[0], "high")
        self.assertEqual(review_tier.tier_for(".github/workflows/ci.yml", rules)[0], "high")
        self.assertEqual(review_tier.tier_for("main.py", rules)[0], "low")

    def test_missing_rules_means_everything_high(self):
        tier, rows = review_tier.pr_tier(["docs/design.md"], None)
        self.assertEqual(tier, "high")
        self.assertIn("no .review-tiers", rows[0][2])

    def test_unknown_tier_counts_as_high(self):
        rules = review_tier.parse_rules("docs/** lowish\n")
        self.assertEqual(review_tier.tier_for("docs/design.md", rules)[0], "high")

    def test_bad_lines_are_skipped(self):
        rules = review_tier.parse_rules("just-one-word\ndocs/** low\n")
        self.assertEqual(len(rules), 1)

    def test_no_changed_files_is_low(self):
        self.assertEqual(review_tier.pr_tier([], RULES)[0], "low")

    def test_repo_rules_file_parses(self):
        rules = review_tier.parse_rules((ROOT / ".review-tiers").read_text())
        self.assertTrue(rules)
        self.assertEqual(review_tier.tier_for("connectors/shopify_mapping.py", rules)[0], "high")
        self.assertEqual(review_tier.tier_for("core/retry.py", rules)[0], "standard")
        self.assertEqual(review_tier.tier_for("docs/design.md", rules)[0], "low")


class MainTest(unittest.TestCase):
    def run_main(self, rules_text, changed):
        with tempfile.TemporaryDirectory() as d:
            rules = os.path.join(d, "rules")
            if rules_text is not None:
                with open(rules, "w") as f:
                    f.write(rules_text)
            changed_path = os.path.join(d, "changed.txt")
            with open(changed_path, "w") as f:
                f.write("\n".join(changed) + "\n")
            output = os.path.join(d, "github_output")
            out = io.StringIO()
            old = os.environ.get("GITHUB_OUTPUT")
            os.environ["GITHUB_OUTPUT"] = output
            try:
                with contextlib.redirect_stdout(out):
                    review_tier.main(["review_tier.py", rules, changed_path])
            finally:
                if old is None:
                    del os.environ["GITHUB_OUTPUT"]
                else:
                    os.environ["GITHUB_OUTPUT"] = old
            with open(output) as f:
                return out.getvalue(), f.read()

    def test_writes_tier_and_summary(self):
        summary, output = self.run_main("docs/** low\n", ["docs/design.md"])
        self.assertEqual(output, "tier=low\n")
        self.assertIn("| `docs/design.md` | low | `docs/**` |", summary)

    def test_missing_rules_file_is_high(self):
        summary, output = self.run_main(None, ["docs/design.md"])
        self.assertEqual(output, "tier=high\n")
        self.assertIn("No `.review-tiers` on the base branch", summary)


if __name__ == "__main__":
    unittest.main()
