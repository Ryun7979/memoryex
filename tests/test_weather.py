"""get_weather() / _get_json() / _format_http_error() の単体テスト。HTTP はモックする。"""

import datetime as dt
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("TELEGRAM_TOKEN", "dummy")
os.environ.setdefault("TELEGRAM_CHAT_ID", "dummy")
os.environ.setdefault("GEMINI_API_KEY", "dummy")
os.environ.setdefault("JUGEM_USER", "dummy")
os.environ.setdefault("JUGEM_PASS", "dummy")

import post

GEO = {"results": [{"latitude": 35.0, "longitude": 135.7}]}
FORECAST = {"daily": {"weather_code": [1], "temperature_2m_max": [15.4],
                      "temperature_2m_min": [6.6]}}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def scripted_urlopen(steps):
    """steps の各要素が例外ならそれを送出し、dict なら JSON レスポンスを返す。"""
    calls = []

    def _open(req, timeout=None):
        step = steps[len(calls)]
        calls.append(req.full_url)
        if isinstance(step, BaseException):
            raise step
        return FakeResponse(json.dumps(step).encode())

    return _open, calls


class FormatHttpErrorTest(unittest.TestCase):

    def test_empty_message_shows_type_name(self):
        self.assertEqual(post._format_http_error(TimeoutError()), "TimeoutError")

    def test_message_is_prefixed_with_type_name(self):
        self.assertEqual(post._format_http_error(KeyError("daily")), "KeyError: 'daily'")


@patch("post.time.sleep", lambda s: None)
class GetWeatherTest(unittest.TestCase):

    def test_success(self):
        opener, _ = scripted_urlopen([GEO, FORECAST])
        with patch("post.urllib.request.urlopen", opener):
            got = post.get_weather("Kyoto", dt.date(2026, 11, 27))
        self.assertEqual(got, "Kyoto: 晴れ、最高 15℃／最低 7℃")

    def test_retries_after_timeout(self):
        opener, calls = scripted_urlopen([TimeoutError(), GEO, FORECAST])
        with patch("post.urllib.request.urlopen", opener):
            got = post.get_weather("Kyoto", dt.date(2026, 11, 27))
        self.assertTrue(got.startswith("Kyoto: 晴れ"))
        self.assertEqual(len(calls), 3)

    def test_retries_after_5xx(self):
        err = urllib.error.HTTPError("u", 503, "Service Unavailable", {}, io.BytesIO(b""))
        opener, calls = scripted_urlopen([GEO, err, FORECAST])
        with patch("post.urllib.request.urlopen", opener):
            got = post.get_weather("Kyoto", dt.date(2026, 11, 27))
        self.assertTrue(got.startswith("Kyoto: 晴れ"))
        self.assertEqual(len(calls), 3)

    def test_4xx_is_not_retried(self):
        err = urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(b"bad"))
        opener, calls = scripted_urlopen([err])
        with patch("post.urllib.request.urlopen", opener), \
             patch("builtins.print") as p:
            self.assertEqual(post.get_weather("Kyoto", dt.date(2026, 11, 27)), "")
        self.assertEqual(len(calls), 1)
        self.assertIn("400 Bad Request", str(p.call_args))

    def test_gives_up_after_3_timeouts_and_logs_cause(self):
        opener, calls = scripted_urlopen([TimeoutError()] * 3)
        with patch("post.urllib.request.urlopen", opener), \
             patch("builtins.print") as p:
            self.assertEqual(post.get_weather("Kyoto", dt.date(2026, 11, 27)), "")
        self.assertEqual(len(calls), 3)
        self.assertIn("天気取得失敗: TimeoutError", str(p.call_args))


if __name__ == "__main__":
    unittest.main()
