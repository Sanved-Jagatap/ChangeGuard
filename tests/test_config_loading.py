"""Configuration loading: .env vs the real environment, API initialisation, and secret hygiene.

API-initialisation tests run in a SUBPROCESS with a scrubbed environment and an explicit CG_ENV_FILE, so a
developer's real .env / shell variables can never leak into (or be changed by) the test process."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from changeguard.config import Settings
from changeguard.envfile import (
    bootstrap_environment,
    load_env_file_report,
    variable_source,
)
from changeguard.errors import LLMError
from changeguard.llm.factory import make_llm
from changeguard.llm.http import post_json

FAKE_KEY = "AIzaFAKE-KEY-for-tests-0123456789"
SRC = str(Path(__file__).resolve().parents[1] / "src")

_PROBE = r"""
import json, logging, sys
logging.basicConfig(level=logging.INFO, stream=sys.stderr)   # make the config log lines visible
import changeguard.api.main as m
from changeguard.llm.factory import make_llm
llm = make_llm(m.settings)
print(json.dumps({"health": m.health(), "llm_model": llm.model, "llm_provider": llm.provider}))
"""


def write_env(text: str) -> Path:
    p = Path(tempfile.mkdtemp()) / ".env"
    p.write_text(text, encoding="utf-8")
    return p


class EnvLoadingTests(unittest.TestCase):
    def test_provider_and_model_load_from_env_file(self):
        p = write_env("CG_LLM_PROVIDER=gemini\nCG_LLM_MODEL=model-from-file\n")
        with mock.patch.dict(os.environ, {}, clear=True):
            report = load_env_file_report(p)
            s = Settings.from_env()
        self.assertEqual((s.llm_provider, s.llm_model), ("gemini", "model-from-file"))
        self.assertEqual(sorted(report.applied), ["CG_LLM_MODEL", "CG_LLM_PROVIDER"])
        self.assertEqual(report.shadowed, ())

    def test_process_environment_beats_env_file_and_the_override_is_reported(self):
        p = write_env("CG_LLM_PROVIDER=gemini\nCG_LLM_MODEL=model-from-file\n")
        with mock.patch.dict(os.environ, {"CG_LLM_MODEL": "model-from-shell"}, clear=True):
            report = load_env_file_report(p)
            s = Settings.from_env()
            sources = {
                n: variable_source(n, report) for n in ("CG_LLM_PROVIDER", "CG_LLM_MODEL", "CG_MAX_STEPS")
            }
        self.assertEqual(s.llm_model, "model-from-shell")  # precedence rule preserved
        self.assertEqual(s.llm_provider, "gemini")  # the rest of the file still applies
        self.assertEqual(report.shadowed, ("CG_LLM_MODEL",))
        self.assertEqual(
            sources,
            {"CG_LLM_PROVIDER": "env_file", "CG_LLM_MODEL": "process_environment", "CG_MAX_STEPS": "default"},
        )

    def test_identical_value_is_not_reported_as_shadowed(self):
        p = write_env("CG_LLM_MODEL=same\n")
        with mock.patch.dict(os.environ, {"CG_LLM_MODEL": "same"}, clear=True):
            self.assertEqual(load_env_file_report(p).shadowed, ())

    def test_report_holds_names_never_values(self):
        p = write_env(f"GEMINI_API_KEY={FAKE_KEY}\nCG_LLM_MODEL=m-file\n")
        with mock.patch.dict(os.environ, {"CG_LLM_MODEL": "m-shell"}, clear=True):
            report = load_env_file_report(p)
        text = repr(report)
        for secret in (FAKE_KEY, "m-file", "m-shell"):
            self.assertNotIn(secret, text)

    def test_bootstrap_uses_cg_env_file_then_cwd_dotenv(self):
        explicit = write_env("CG_LLM_MODEL=from-explicit-file\n")
        with mock.patch.dict(os.environ, {"CG_ENV_FILE": str(explicit)}, clear=True):
            report = bootstrap_environment()
            self.assertEqual(os.environ["CG_LLM_MODEL"], "from-explicit-file")
            self.assertEqual(report.path, str(explicit.resolve()))
        cwd_dir = Path(tempfile.mkdtemp())
        (cwd_dir / ".env").write_text("CG_LLM_MODEL=from-cwd\n", encoding="utf-8")
        old = os.getcwd()
        try:
            os.chdir(cwd_dir)
            with mock.patch.dict(os.environ, {}, clear=True):
                bootstrap_environment()
                self.assertEqual(os.environ["CG_LLM_MODEL"], "from-cwd")
        finally:
            os.chdir(old)

    def test_missing_file_is_not_an_error(self):
        with mock.patch.dict(
            os.environ, {"CG_ENV_FILE": str(Path(tempfile.mkdtemp()) / "nope.env")}, clear=True
        ):
            report = bootstrap_environment()
        self.assertIsNone(report.path)
        self.assertEqual(report.applied, ())

    def test_entry_points_load_configuration_through_the_shared_bootstrap(self):
        import changeguard.cli as cli

        with mock.patch.object(cli, "bootstrap_environment") as boot:
            with self.assertRaises(SystemExit):
                cli.main(["--help"])
        boot.assert_called_once_with()
        api_src = (Path(SRC) / "changeguard" / "api" / "main.py").read_text(encoding="utf-8")
        self.assertIn("bootstrap_environment()", api_src)


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "fastapi (the api extra) is not installed")
class ApiInitialisationTests(unittest.TestCase):
    """Import changeguard.api.main exactly as uvicorn does, in a clean process."""

    def run_probe(self, env_file_text: str | None, process_env: dict[str, str] | None = None):
        d = Path(tempfile.mkdtemp())
        env_path = d / "test.env"
        if env_file_text is not None:
            env_path.write_text(env_file_text, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CG_", "GEMINI_", "OPENAI_"))}
        env.update(
            {
                "PYTHONPATH": SRC,
                "CG_ENV_FILE": str(env_path),
                "CG_DATABASE_URL": f"sqlite:///{(d / 'api.db').as_posix()}",
            }
        )
        env.update(process_env or {})
        proc = subprocess.run(
            [sys.executable, "-c", _PROBE],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(d),
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return json.loads(proc.stdout.strip().splitlines()[-1]), proc

    def test_api_uses_provider_and_model_from_env_file(self):
        out, proc = self.run_probe(
            f"CG_LLM_PROVIDER=gemini\nCG_LLM_MODEL=model-from-file\nGEMINI_API_KEY={FAKE_KEY}\n"
        )
        h = out["health"]
        self.assertEqual((h["llm_provider"], h["llm_model"]), ("gemini", "model-from-file"))
        self.assertEqual(h["config_source"], {"llm_provider": "env_file", "llm_model": "env_file"})
        # health reports exactly what a real run would use
        self.assertEqual((out["llm_provider"], out["llm_model"]), (h["llm_provider"], h["llm_model"]))
        self.assertIn("model-from-file", proc.stderr)  # startup log names the effective model

    def test_api_prefers_process_environment_and_warns_about_the_override(self):
        out, proc = self.run_probe(
            f"CG_LLM_PROVIDER=gemini\nCG_LLM_MODEL=model-from-file\nGEMINI_API_KEY={FAKE_KEY}\n",
            {"CG_LLM_MODEL": "model-from-shell"},
        )
        h = out["health"]
        self.assertEqual(h["llm_model"], "model-from-shell")
        self.assertEqual(out["llm_model"], "model-from-shell")
        self.assertEqual(h["config_source"], {"llm_provider": "env_file", "llm_model": "process_environment"})
        self.assertIn("override the .env file: CG_LLM_MODEL", proc.stderr)

    def test_api_defaults_when_nothing_is_configured(self):
        out, _ = self.run_probe(None)
        h = out["health"]
        self.assertEqual((h["llm_provider"], h["llm_model"]), ("mock", None))
        self.assertEqual(h["config_source"], {"llm_provider": "default", "llm_model": "default"})

    def test_no_secret_in_health_logs_or_stdout(self):
        out, proc = self.run_probe(
            f"CG_LLM_PROVIDER=gemini\nCG_LLM_MODEL=m\nGEMINI_API_KEY={FAKE_KEY}\nCG_DEMO_TOKENS=a:admin:tok-SECRET-123\n",
            {"OPENAI_API_KEY": "sk-OTHER-SECRET-456"},
        )
        everything = proc.stdout + proc.stderr + json.dumps(out)
        for secret in (FAKE_KEY, "tok-SECRET-123", "sk-OTHER-SECRET-456"):
            self.assertNotIn(secret, everything)


class SecretHygieneTests(unittest.TestCase):
    def test_missing_model_and_missing_key_errors_do_not_leak(self):
        s = Settings(llm_provider="gemini", llm_model="")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}, clear=True):
            with self.assertRaises(LLMError) as cm:
                make_llm(s)
        self.assertNotIn(FAKE_KEY, str(cm.exception))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(LLMError) as cm:
                make_llm(Settings(llm_provider="gemini", llm_model="m"))
        self.assertIn("GEMINI_API_KEY is not set", str(cm.exception))

    def test_upstream_error_that_repeats_the_key_is_redacted(self):
        class Resp:
            status_code = 400
            text = f"API key not valid: {FAKE_KEY}. Bearer {FAKE_KEY}"

            def json(self):
                return {}

        for headers in ({"x-goog-api-key": FAKE_KEY}, {"Authorization": f"Bearer {FAKE_KEY}"}):
            with mock.patch("requests.post", return_value=Resp()), mock.patch("time.sleep"):
                with self.assertRaises(LLMError) as cm:
                    post_json("http://x", headers, {}, retries=0)
            self.assertNotIn(FAKE_KEY, str(cm.exception))
            self.assertIn("HTTP 400", str(cm.exception))

    def test_upstream_503_is_passed_through_as_an_upstream_error(self):
        class Resp:
            status_code = 503
            text = "This model is currently experiencing high demand."

            def json(self):
                return {}

        with mock.patch("requests.post", return_value=Resp()), mock.patch("time.sleep"):
            with self.assertRaises(LLMError) as cm:
                post_json("http://x", {"x-goog-api-key": FAKE_KEY}, {}, retries=1)
        self.assertIn("HTTP 503", str(cm.exception))
        self.assertIn("high demand", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
