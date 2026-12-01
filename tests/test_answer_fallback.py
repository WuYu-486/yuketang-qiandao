# -*- coding: utf-8 -*-
"""离线验证主服务商不可用时自动切换备用服务商。"""
import json
import os
import sys
import unittest
from unittest import mock

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "yuketang"))

import ai_answer  # noqa: E402

PROBLEM = {
    "problemType": 1,
    "body": "1+1 等于几？",
    "options": [{"key": "A", "value": "1"}, {"key": "B", "value": "2"}],
}
OK_BODY = json.dumps({"choices": [{"message": {"content": '{"answers": ["B"]}'}}]})
FALLBACK = {
    "api_key": "fallback-key",
    "base_url": "https://fallback.test/v1",
    "model": "deepseek-chat",
}


def reply(status, body):
    return ai_answer._Reply(status, body)


class FailoverTest(unittest.TestCase):
    def test_quota_error_switches_to_fallback(self):
        calls = []

        def fake_post(url, headers, payload, timeout):
            calls.append((url, headers["Authorization"], payload["model"]))
            if "primary.test" in url:
                return reply(402, '{"error":{"code":"Arrearage","message":"余额不足"}}')
            return reply(200, OK_BODY)

        with mock.patch.object(ai_answer, "_post_json", fake_post):
            answers, note = ai_answer.solve_problem(
                PROBLEM, "primary-key", "https://primary.test/v1",
                "qwen3.8-flash", timeout=5, fallback=FALLBACK)

        self.assertEqual(answers, ["B"])
        self.assertIn("切换", note)
        self.assertIn("deepseek-chat", note)
        self.assertEqual(
            [call[2] for call in calls],
            ["qwen3.8-flash", "qwen3.8-flash", "deepseek-chat"])
        self.assertTrue(all("fallback.test" in call[0] for call in calls[2:]))
        self.assertEqual(calls[2][1], "Bearer fallback-key")

    def test_plain_400_does_not_switch(self):
        calls = []

        def fake_post(url, headers, payload, timeout):
            calls.append(url)
            return reply(400, '{"error":{"message":"Prompt must contain json"}}')

        with mock.patch.object(ai_answer, "_post_json", fake_post):
            answers, note = ai_answer.solve_problem(
                PROBLEM, "primary-key", "https://primary.test/v1",
                "qwen3.8-flash", timeout=5, fallback=FALLBACK)

        self.assertIsNone(answers)
        self.assertIn("400", note)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("primary.test" in url for url in calls))

    def test_network_error_switches_to_fallback(self):
        def fake_post(url, headers, payload, timeout):
            if "primary.test" in url:
                raise requests.exceptions.ConnectionError("boom")
            return reply(200, OK_BODY)

        with mock.patch.object(ai_answer, "_post_json", fake_post):
            answers, note = ai_answer.solve_problem(
                PROBLEM, "primary-key", "https://primary.test/v1",
                "qwen3.8-flash", timeout=5, fallback=FALLBACK)

        self.assertEqual(answers, ["B"])
        self.assertIn("切换", note)

    def test_without_fallback_returns_primary_error(self):
        def fake_post(url, headers, payload, timeout):
            return reply(401, '{"error":{"message":"invalid api key"}}')

        with mock.patch.object(ai_answer, "_post_json", fake_post):
            answers, note = ai_answer.solve_problem(
                PROBLEM, "primary-key", "https://primary.test/v1",
                "qwen3.8-flash", timeout=5)

        self.assertIsNone(answers)
        self.assertIn("401", note)


if __name__ == "__main__":
    unittest.main(verbosity=2)
