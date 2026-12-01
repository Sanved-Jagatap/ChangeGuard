import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from changeguard.envfile import load_env_file


class EnvFileTests(unittest.TestCase):
    def write(self, text):
        d = tempfile.mkdtemp()
        p = Path(d) / ".env"
        p.write_text(text, encoding="utf-8")
        return p

    def test_loads_names_and_values_and_returns_only_names(self):
        p = self.write(
            "# comment\n\nGEMINI_API_KEY=abc123\nexport CG_LLM_MODEL = m-1\nQ1=\"quoted value\"\nQ2='single'\nT=val # trailing\nBAD LINE\n"
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            names = load_env_file(p)
            self.assertEqual(sorted(names), ["CG_LLM_MODEL", "GEMINI_API_KEY", "Q1", "Q2", "T"])
            self.assertEqual(
                (
                    os.environ["GEMINI_API_KEY"],
                    os.environ["CG_LLM_MODEL"],
                    os.environ["Q1"],
                    os.environ["Q2"],
                    os.environ["T"],
                ),
                ("abc123", "m-1", "quoted value", "single", "val"),
            )
            self.assertNotIn("abc123", " ".join(names))  # values are never returned

    def test_real_environment_always_wins(self):
        p = self.write("GEMINI_API_KEY=from-file\nOTHER=x\n")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "from-shell"}, clear=True):
            self.assertEqual(load_env_file(p), ["OTHER"])
            self.assertEqual(os.environ["GEMINI_API_KEY"], "from-shell")

    def test_missing_file_and_bom_are_fine(self):
        self.assertEqual(load_env_file(Path(tempfile.mkdtemp()) / "nope.env"), [])
        p = self.write("\ufeffA=1\n")  # PowerShell's `Out-File` writes a BOM
        with mock.patch.dict(os.environ, {}, clear=True):
            load_env_file(p)
            self.assertEqual(os.environ["A"], "1")

    def test_importing_the_library_has_no_side_effects(self):
        import changeguard.config  # noqa: F401

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertNotIn("GEMINI_API_KEY", os.environ)  # Settings/tests never read .env implicitly


if __name__ == "__main__":
    unittest.main()
