import tempfile
import unittest
from pathlib import Path

from app.production_rules import add_production_rule, load_production_rules


class ProductionRuleTests(unittest.TestCase):
    def test_correction_is_persisted_and_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rules.json"
            first = add_production_rule(
                category="标题",
                trigger="标题挡脸",
                rule="标题自动降级到下方安全卡",
                source_job_id="job-1",
                path=path,
            )
            second = add_production_rule(
                category="标题",
                trigger="再次挡脸",
                rule="标题自动降级到下方安全卡",
                source_job_id="job-2",
                path=path,
            )
            library = load_production_rules(path)

        self.assertEqual(first["rule_id"], second["rule_id"])
        self.assertEqual(library["custom_count"], 1)
        self.assertGreaterEqual(len(library["rules"]), 7)


if __name__ == "__main__":
    unittest.main()
