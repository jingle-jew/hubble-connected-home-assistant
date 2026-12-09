"""Keep Repairs translations compatible with Hassfest's issue schema."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "hubble_connected"


class RepairTranslationTests(unittest.TestCase):
    def test_issue_description_and_fix_flow_are_mutually_exclusive(self):
        for path in (
            ROOT / "strings.json",
            *sorted((ROOT / "translations").glob("*.json")),
        ):
            for key, issue in (
                json.loads(path.read_text(encoding="utf-8")).get("issues", {}).items()
            ):
                with self.subTest(file=path.name, issue=key):
                    self.assertEqual(
                        sum(field in issue for field in ("description", "fix_flow")),
                        1,
                    )

    def test_identity_migration_preserves_confirmation_preview(self):
        for path in (
            ROOT / "strings.json",
            ROOT / "translations/en.json",
            ROOT / "translations/fr.json",
        ):
            with self.subTest(file=path.name):
                issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
                self.assertIn("description", issues["identity_review"])
                migration = issues["identity_migration"]
                description = migration["fix_flow"]["step"]["confirm"]["description"]
                self.assertIn("{count}", description)
                self.assertIn("{entities}", description)
                self.assertIn("identity_plan_changed", migration["fix_flow"]["abort"])
                self.assertIn("identity_reload_failed", migration["fix_flow"]["abort"])
