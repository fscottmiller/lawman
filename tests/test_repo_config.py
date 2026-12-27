import configparser
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class RepositoryConfiguration(unittest.TestCase):
    def test_dev_config_excludes_venv_and_pins_lxml(self):
        ignores = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn(".venv/", ignores)

        config = configparser.ConfigParser()
        config.read(ROOT / "setup.cfg", encoding="utf-8")
        self.assertIn(".venv", [item.strip() for item in config["flake8"]["exclude"].split(",")])

        requirements = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("lxml==6.2.1", requirements)

    def test_codeowners_protects_gate_and_workflows(self):
        lines = (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8").splitlines()
        owners = {pattern: entries for pattern, *entries in (line.split() for line in lines if line.strip())}
        for path in (
            "/.github/",
            "/lawman/pr_gate.py",
            "/lawman/_junit_adapter/sitecustomize.py",
            "/.lawman/",
        ):
            with self.subTest(path=path):
                self.assertIn("@fscottmiller", owners.get(path, []))
