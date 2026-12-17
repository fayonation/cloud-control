import unittest

from nightshift.config import (
    ConfigError,
    load_lab_config,
    load_models,
    resolve_endpoint,
    validate_lab_config,
    validate_models,
)
from nightshift.paths import LabPaths


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.paths = LabPaths()

    def test_lab_config_merges_profiles(self) -> None:
        config = load_lab_config(self.paths, profile="autonomous", harness="opencode", orchestrator="hats")
        self.assertEqual(config.get("lab.name"), "nightshift-lab")
        self.assertTrue(config.get("profile.watchdog"))
        self.assertEqual(config.get("harnesses.name"), "opencode")
        self.assertEqual(config.get("orchestrators.name"), "hats")
        self.assertFalse(config.get("orchestrators.hats.auto_commit"))
        self.assertEqual(validate_lab_config(config), [])

    def test_models_measured(self) -> None:
        models = load_models(self.paths)
        self.assertEqual(validate_models(models), [])
        self.assertAlmostEqual(models["models"]["deepseek"]["measured_tok_s"], 34.4, places=1)
        self.assertFalse(models["models"]["deepseek"]["cloud_fallback"])

    def test_endpoint_is_loopback(self) -> None:
        self.assertTrue(resolve_endpoint(self.paths, "deepseek").startswith("http://127.0.0.1:"))
        with self.assertRaises(ConfigError):
            resolve_endpoint(self.paths, "nope")

    def test_missing_config(self) -> None:
        with self.assertRaises(ConfigError):
            load_lab_config(self.paths, profile="missing-profile")


if __name__ == "__main__":
    unittest.main()