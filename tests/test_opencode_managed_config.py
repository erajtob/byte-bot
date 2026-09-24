from __future__ import annotations

import unittest

from byte_bot.config import parse_config
from byte_bot.onboarding import add_opencode_source, empty_schema2_config


class OpenCodeManagedConfigTests(unittest.TestCase):
    def test_guided_source_defaults_to_managed_discovery(self) -> None:
        raw = add_opencode_source(empty_schema2_config())
        source = raw["sources"][0]
        self.assertEqual(source["adapter"], "opencode-http")
        self.assertNotIn("base_url", source)
        parsed = parse_config(raw)
        self.assertIsNone(parsed.sources[0].base_url)

    def test_legacy_explicit_source_remains_valid(self) -> None:
        raw = add_opencode_source(
            empty_schema2_config(),
            "http://127.0.0.1:49379",
        )
        parsed = parse_config(raw)
        self.assertEqual(parsed.sources[0].base_url, "http://127.0.0.1:49379")

    def test_legacy_password_file_is_not_a_supported_runtime_field(self) -> None:
        raw = empty_schema2_config()
        raw["sources"] = [
            {
                "id": "open-main",
                "adapter": "opencode-http",
                "password_file": "/tmp/obsolete-opencode-secret",
            }
        ]
        with self.assertRaisesRegex(ValueError, "unknown key: password_file"):
            parse_config(raw)
