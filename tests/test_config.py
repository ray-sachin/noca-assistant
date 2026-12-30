import json
from pathlib import Path
import tempfile
import unittest

from noca_assistant.config import load_key_environment, load_settings


def sample():
    return {"providers": [{"name": "demo", "kind": "openai", "model": "demo-model",
                            "base_url": "https://example.invalid/v1",
                            "keys": [{"env": "DEMO_KEY", "quota_scope": "same-project"}]}]}


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "settings.json"

    def tearDown(self):
        self.directory.cleanup()

    def write(self, content):
        self.path.write_text(json.dumps(content), encoding="utf-8")
        return self.path

    def test_valid_configuration_and_safe_key_references(self):
        settings = load_settings(self.write(sample()))
        self.assertEqual(settings.providers[0].keys[0].env, "DEMO_KEY")
        self.assertEqual(settings.router({"DEMO_KEY": "placeholder"}).status()[0]["configured"], True)

    def test_secret_fields_are_rejected_without_echo(self):
        for location in ("top", "provider", "key"):
            data = sample()
            target = data if location == "top" else data["providers"][0]
            if location == "key":
                target = target["keys"][0]
            target["api_key"] = "private-placeholder-value"
            with self.subTest(location=location), self.assertRaises(ValueError) as error:
                load_settings(self.write(data))
            self.assertNotIn("private-placeholder-value", str(error.exception))

    def test_rejects_duplicate_json_and_duplicate_key_references(self):
        self.path.write_text('{"providers":[],"providers":[]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_settings(self.path)
        data = sample()
        data["providers"][0]["keys"].append({"env": "DEMO_KEY"})
        with self.assertRaises(ValueError):
            load_settings(self.write(data))

    def test_invalid_budgets_and_schema_types_fail_closed(self):
        for field, value in [("timeout", float("nan")), ("max_tokens", 999999),
                             ("max_requests", True), ("max_turns", 2.5), ("strategy", []),
                             ("native_client", "bad\npath")]:
            data = sample()
            data[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                load_settings(self.write(data))
        for key in ["literal-secret", {"env": "DEMO_KEY", "quota_scope": []}, {}]:
            data = sample()
            data["providers"][0]["keys"] = [key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                load_settings(self.write(data))

    def test_oversized_and_invalid_encoding_files_rejected(self):
        for content in (b" " * 65537, b"\xff\xfe\xff"):
            self.path.write_bytes(content)
            with self.assertRaises(ValueError):
                load_settings(self.path)

    def test_environment_precedence_and_only_requested_names(self):
        settings = load_settings(self.write(sample()))
        env_file = self.path.with_suffix(".env")
        env_file.write_text("DEMO_KEY=file-value\nUNRELATED_KEY=private-placeholder\n", encoding="utf-8")
        loaded = load_key_environment(settings, env_file, {"DEMO_KEY": "process-value", "UNRELATED_KEY": "ignored"})
        self.assertEqual(loaded, {"DEMO_KEY": "process-value"})

    def test_env_file_is_data_not_shell_and_does_not_expand_variables(self):
        settings = load_settings(self.write(sample()))
        env_file = self.path.with_suffix(".env")
        env_file.write_text("# comment\nexport DEMO_KEY='$(never-execute)${HOME}'\n", encoding="utf-8")
        self.assertEqual(load_key_environment(settings, env_file, {}), {"DEMO_KEY": "$(never-execute)${HOME}"})

    def test_malformed_env_error_does_not_echo_value(self):
        settings = load_settings(self.write(sample()))
        env_file = self.path.with_suffix(".env")
        env_file.write_text("private-placeholder-without-equals", encoding="utf-8")
        with self.assertRaises(ValueError) as error:
            load_key_environment(settings, env_file, {})
        self.assertNotIn("private-placeholder", str(error.exception))


if __name__ == "__main__":
    unittest.main()
