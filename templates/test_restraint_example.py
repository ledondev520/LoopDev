"""Template: encode non-negotiable UI / product redlines as fast unit tests.

Copy into your repo as `tests/test_ui_restraint.py` and list it in
`ADDITIVE_ONLY_FILES` inside `.github/workflows/ci.yml`.
Stitch Loop PRs can only ADD assertions here; deleting or editing existing lines
automatically holds the PR for human review.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"


class ProductRedlineTests(unittest.TestCase):
    def test_required_elements_stay_present(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        # Example: lock key entry points so automated UI refactors never hide them.
        self.assertIn('id="primary-cta"', html)

    def test_button_copy_stays_concise(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        labels = re.findall(r"<button[^>]*>([^<]+)</button>", html)
        for label in labels:
            clean = re.sub(r"\s+", "", label)
            if clean:
                self.assertLessEqual(len(clean), 8, f"Button label too verbose: {clean!r}")


if __name__ == "__main__":
    unittest.main()
