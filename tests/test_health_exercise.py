"""post._fetch_exercises() の単体テスト。HTTP はモックし、ネットワークには接続しない。

Google Health API v4 の exercise 型は filter に interval.civil_start_time しか
使えない（civil_end_time は sleep 専用で 400 INVALID_DATA_POINT_FILTER になる）。
その回帰を防ぐ。
"""

import datetime as dt
import io
import json
import os
import sys
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("TELEGRAM_TOKEN", "dummy")
os.environ.setdefault("TELEGRAM_CHAT_ID", "dummy")
os.environ.setdefault("GEMINI_API_KEY", "dummy")
os.environ.setdefault("JUGEM_USER", "dummy")
os.environ.setdefault("JUGEM_PASS", "dummy")

import post

TARGET = dt.date(2026, 11, 26)
AUTH = {"Authorization": "Bearer x"}


def civil(y, m, d, hh=0, mm=0):
    return {"date": {"year": y, "month": m, "day": d}, "time": {"hours": hh, "minutes": mm}}


def point(start, end, civil_start, civil_end, ex_type="WALKING",
          display="Walking", active=None):
    ex = {
        "exerciseType": ex_type,
        "displayName": display,
        "interval": {
            "startTime": start, "startUtcOffset": "32400s",
            "endTime": end, "endUtcOffset": "32400s",
            "civilStartTime": civil_start, "civilEndTime": civil_end,
        },
    }
    if active is not None:
        ex["activeDuration"] = active
    return {"name": "users/me/dataTypes/exercise/dataPoints/1", "exercise": ex}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(pages):
    calls = []

    def _open(req, timeout=None):
        calls.append(req.full_url)
        return FakeResponse(json.dumps(pages[len(calls) - 1]).encode())

    return _open, calls


def query_of(url):
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


class FetchExercisesTest(unittest.TestCase):

    def test_filter_uses_civil_start_time_only(self):
        opener, calls = fake_urlopen([{"dataPoints": []}])
        with patch("post.urllib.request.urlopen", opener):
            self.assertEqual(post._fetch_exercises(AUTH, TARGET), [])
        self.assertEqual(len(calls), 1)
        self.assertIn("/dataTypes/exercise/dataPoints?", calls[0])
        f = query_of(calls[0])["filter"][0]
        self.assertNotIn("civil_end_time", f)
        self.assertEqual(
            f,
            'exercise.interval.civil_start_time >= "2026-11-25"'
            ' AND exercise.interval.civil_start_time < "2026-11-27"',
        )

    def test_keeps_only_sessions_ending_on_target_date(self):
        pts = [
            # 降順（開始時刻の新しい順）で返る
            point("2026-11-26T10:00:00Z", "2026-11-26T10:20:00Z",
                  civil(2026, 11, 26, 19), civil(2026, 11, 26, 19, 20),
                  ex_type="RUNNING", display="Running"),
            point("2026-11-25T23:00:00.123456789Z", "2026-11-25T23:45:00Z",
                  civil(2026, 11, 26, 8), civil(2026, 11, 26, 8, 45), active="2400s"),
            # 前日に開始・終了したもの → 除外
            point("2026-11-25T03:00:00Z", "2026-11-25T03:30:00Z",
                  civil(2026, 11, 25, 12), civil(2026, 11, 25, 12, 30)),
        ]
        opener, _ = fake_urlopen([{"dataPoints": pts}])
        with patch("post.urllib.request.urlopen", opener):
            got = post._fetch_exercises(AUTH, TARGET)
        # activeDuration（40分）を優先、なければ endTime - startTime（20分）
        self.assertEqual(got, ["Walking（40分）", "Running（20分）"])

    def test_session_crossing_midnight_counts_for_end_date(self):
        pts = [point("2026-11-25T14:40:00Z", "2026-11-25T15:10:00Z",
                     civil(2026, 11, 25, 23, 40), civil(2026, 11, 26, 0, 10))]
        opener, _ = fake_urlopen([{"dataPoints": pts}])
        with patch("post.urllib.request.urlopen", opener):
            self.assertEqual(post._fetch_exercises(AUTH, TARGET), ["Walking（30分）"])

    def test_falls_back_to_end_time_and_offset_without_civil_end(self):
        p = point("2026-11-25T14:40:00Z", "2026-11-25T15:10:00Z", None, None,
                  display="", ex_type="OUTDOOR_BIKE")
        del p["exercise"]["interval"]["civilEndTime"]
        opener, _ = fake_urlopen([{"dataPoints": [p]}])
        with patch("post.urllib.request.urlopen", opener):
            self.assertEqual(post._fetch_exercises(AUTH, TARGET), ["Outdoor Bike（30分）"])

    def test_follows_next_page_token(self):
        p1 = point("2026-11-26T10:00:00Z", "2026-11-26T10:20:00Z",
                   civil(2026, 11, 26, 19), civil(2026, 11, 26, 19, 20))
        p2 = point("2026-11-26T01:00:00Z", "2026-11-26T01:10:00Z",
                   civil(2026, 11, 26, 10), civil(2026, 11, 26, 10, 10))
        opener, calls = fake_urlopen([
            {"dataPoints": [p1], "nextPageToken": "abc"},
            {"dataPoints": [p2]},
        ])
        with patch("post.urllib.request.urlopen", opener):
            got = post._fetch_exercises(AUTH, TARGET)
        self.assertEqual(len(calls), 2)
        self.assertEqual(query_of(calls[1])["pageToken"], ["abc"])
        self.assertEqual(got, ["Walking（10分）", "Walking（20分）"])


if __name__ == "__main__":
    unittest.main()
