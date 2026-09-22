"""Safety guards for published compatibility-research fixtures."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODEX_01551 = ROOT / "docs/fixtures/codex-0.155.1-exec-minimal.jsonl"


class CodexResearchFixtureTests(unittest.TestCase):
    def test_codex_01551_fixture_is_minimal_content_free_contract(self) -> None:
        data = CODEX_01551.read_bytes()
        self.assertLessEqual(len(data), 64 * 1024)

        records = [
            json.loads(line)
            for line in data.decode("utf-8").splitlines()
            if line
        ]
        self.assertEqual(
            [record["type"] for record in records],
            ["thread.started", "turn.started", "turn.completed"],
        )
        self.assertLessEqual(len(records), 32)
        self.assertEqual(
            set(records[0]),
            {"type", "thread_id"},
        )
        self.assertTrue(records[0]["thread_id"].startswith("thread_synthetic_"))
        self.assertEqual(set(records[1]), {"type"})
        self.assertEqual(set(records[2]), {"type", "usage"})

        usage = records[2]["usage"]
        self.assertEqual(
            set(usage),
            {
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
            },
        )
        for value in usage.values():
            self.assertIs(type(value), int)
            self.assertGreaterEqual(value, 0)

        forbidden = {
            "prompt",
            "text",
            "reasoning",
            "command",
            "aggregated_output",
            "arguments",
            "result",
            "path",
            "directory",
            "project",
            "model",
            "provider",
            "cost",
        }
        self.assertFalse(
            any(
                key in forbidden
                for record in records
                for key in record
            )
        )


if __name__ == "__main__":
    unittest.main()
