"""settle's wait rule against desktop/settle-rules.json, the shared list of xdotool argv to fast or press."""

import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_settle():
    loader = importlib.machinery.SourceFileLoader("settle", str(HERE / "settle"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("settle", loader))
    loader.exec_module(module)
    return module


class SettleRuleTests(unittest.TestCase):
    def test_every_case_in_the_shared_file(self):
        settle = load_settle()
        cases = json.loads((HERE / "settle-rules.json").read_text())["cases"]
        self.assertGreater(len(cases), 50)
        for case in cases:
            with self.subTest(argv=case["argv"]):
                self.assertIn(case["rule"], ("fast", "press"))
                self.assertEqual(settle.rule_for(case["argv"]), case["rule"])

    def test_no_command_times_from_settle_alone(self):
        self.assertEqual(load_settle().rule_for([]), "fast")


if __name__ == "__main__":
    unittest.main()
