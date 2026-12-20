"""障害時の振る舞いと入力の揺れに対する回帰テスト。ネットワークには接続しない。"""

import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "JUGEM_USER", "JUGEM_PASS"):
    os.environ.setdefault(_k, "x")

import collect
import coverage
import post

FORM = ('<meta charset="EUC-JP"><form action="?mode=write">'
        '<input type="hidden" name="csrf_token" value="abc">'
        '<select name="year"></select><select name="month"></select>'
        '<select name="day"></select></form>')


def http_error(code, body=b"{}"):
    return urllib.error.HTTPError("https://example.com", code, "err", {}, io.BytesIO(body))


def gemini_raw(text, **extra):
    return json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}, **extra}]}).encode()


class JugemTest(unittest.TestCase):
    """post_to_jugem を偽の管理画面に対して実行する。"""

    def run_post(self, post_result, rss, title="題", body="本文"):
        sent = []

        def fake_open(req, timeout=None):
            res = MagicMock()
            res.__enter__.return_value = res
            res.headers.get.return_value = "text/html"
            if req.get_method() == "POST":
                sent.append(req.data)
                if isinstance(post_result, Exception):
                    raise post_result
                res.read.return_value = post_result.encode()
            else:
                res.read.return_value = FORM.encode()
            res.geturl.return_value = "https://x.jugem.cc/manage/?mode=write"
            return res

        opener = MagicMock()
        opener.open.side_effect = fake_open
        with patch.object(post, "jugem_login", return_value=(opener, "https://x.jugem.cc/manage/")), \
             patch.object(post, "_fetch_rss_eids", side_effect=rss, create=True), \
             patch.object(post.time, "sleep"):
            return post.post_to_jugem(title, body), sent

    def test_emoji_does_not_break_euc_jp_post(self):
        eid, sent = self.run_post('<a href="?eid=9">', [{"8"}], title="楽しい😀", body="①髙い😀")
        self.assertEqual(eid, "9")
        form = urllib.parse.parse_qs(sent[0].decode(), encoding="euc-jp")
        self.assertEqual(form["title"], ["楽しい&#128512;"])

    def test_timeout_after_post_is_recovered_from_rss(self):
        eid, _ = self.run_post(TimeoutError(), [{"8"}, {"8", "9"}])
        self.assertEqual(eid, "9")

    def test_timeout_and_not_in_rss_is_retryable(self):
        with self.assertRaises(Exception) as cm:
            self.run_post(TimeoutError(), [{"8"}, {"8"}])
        self.assertNotIsInstance(cm.exception, post.FatalError)

    def test_unknown_result_is_fatal_to_avoid_duplicate(self):
        with self.assertRaises(post.FatalError):
            self.run_post("<html>", [{"8"}, OSError("rss down")])


class MainTest(unittest.TestCase):
    def run_main(self, **over):
        mocks = dict(
            get_today_messages=MagicMock(return_value=(["メモ"], [], [], [], date(2026, 11, 28))),
            get_weather=MagicMock(return_value=""), get_github_activity=MagicMock(return_value=[]),
            get_gcal_events=MagicMock(return_value=[]), get_news_headlines=MagicMock(return_value=[]),
            format_with_gemini=MagicMock(return_value={
                "title": "題", "body": "<p>これはメモの内容です</p>",
                "coverage": {"M1": "これはメモの内容です"}}),
            post_to_jugem=MagicMock(return_value="1"), check_posted_date=MagicMock(),
        )
        mocks.update(over)
        with patch.multiple(post, **mocks), patch.object(post.time, "sleep") as sleep, \
             patch.dict(os.environ, {"TEST_MODE": "", "TARGET_DATE": "2026-11-28"}), \
             patch("builtins.print") as printed:
            sleep.side_effect = AssertionError("30分待機に入った")
            try:
                post.main()
            finally:
                mocks["printed"] = "\n".join(str(c.args[0]) if c.args else "" for c in printed.call_args_list)
        return mocks

    def test_notification_timeout_does_not_repost(self):
        with patch.object(post.urllib.request, "urlopen", side_effect=TimeoutError("read timed out")):
            m = self.run_main()
        self.assertEqual(m["post_to_jugem"].call_count, 1)

    def test_missing_calendar_item_is_not_published_or_logged(self):
        m = self.run_main(
            get_gcal_events=MagicMock(return_value=["10:00 秘密商事と打合せ"]),
            notify_telegram=MagicMock())
        body = m["post_to_jugem"].call_args.args[1]
        self.assertNotIn("秘密商事", body)
        self.assertNotIn("秘密商事", m["printed"])
        self.assertIn("予定", body)

    def test_fatal_error_stops_immediately(self):
        with self.assertRaises(post.FatalError):
            self.run_main(format_with_gemini=MagicMock(side_effect=post.FatalError("402")))


class GeminiTest(unittest.TestCase):
    def test_all_models_402_is_fatal(self):
        with patch.object(post, "_urlopen_with_deadline", side_effect=lambda *a, **k: (_ for _ in ()).throw(http_error(402))):
            with self.assertRaises(post.FatalError):
                post._call_gemini("p")

    def test_429_is_not_fatal(self):
        with patch.object(post, "_urlopen_with_deadline", side_effect=lambda *a, **k: (_ for _ in ()).throw(http_error(429))):
            with self.assertRaises(Exception) as cm:
                post._call_gemini("p")
        self.assertNotIsInstance(cm.exception, post.FatalError)

    def test_timeouts_switch_model_before_burning_quota(self):
        models = []

        def call(req, deadline_sec):
            models.append(req.full_url.split("/models/")[1].split(":")[0])
            if models[-1] == post.GEMINI_MODELS[-1]:
                return gemini_raw("ok")
            raise TimeoutError("応答なし")

        with patch.object(post, "_gemini_deadline", None), patch.object(post.time, "sleep"), \
             patch.object(post, "_urlopen_with_deadline", side_effect=call):
            self.assertEqual(post._call_gemini("p"), "ok")
        for model in post.GEMINI_MODELS[:-1]:
            self.assertEqual(models.count(model), post.GEMINI_TIMEOUT_ATTEMPTS)

    def test_stops_waiting_past_deadline(self):
        with patch.object(post, "_gemini_deadline", datetime.now(post.JST) - timedelta(seconds=1)), \
             patch.object(post, "_urlopen_with_deadline") as call:
            with self.assertRaises(post.FatalError):
                post._call_gemini("p")
        call.assert_not_called()

    def test_empty_candidate_falls_back_to_next_model(self):
        with patch.object(post, "_urlopen_with_deadline",
                          side_effect=[json.dumps({"promptFeedback": {}}).encode(), gemini_raw("ok")]):
            self.assertEqual(post._call_gemini("p"), "ok")

    def test_multiple_parts_are_joined_without_thoughts(self):
        raw = json.dumps({"candidates": [{"content": {"parts": [
            {"text": "考え中", "thought": True}, {"text": "前半"}, {"text": "後半"}]}}]}).encode()
        with patch.object(post, "_urlopen_with_deadline", return_value=raw):
            self.assertEqual(post._call_gemini("p"), "前半後半")

    def test_invalid_json_is_regenerated_immediately(self):
        good = '{"title": "題", "body": "<p>改\n行</p>", "coverage": {}}'
        with patch.object(post, "_call_gemini", side_effect=["こわれた", '{"title": "題"}', good]):
            self.assertEqual(post.format_with_gemini(["m"], target_date=date(2026, 11, 8))["title"], "題")

    def test_invalid_json_error_does_not_contain_article(self):
        with patch.object(post, "_call_gemini", return_value="秘密の本文"):
            with self.assertRaises(RuntimeError) as cm:
                post.format_with_gemini(["m"], target_date=date(2026, 11, 8))
        self.assertNotIn("秘密", str(cm.exception))


class HealthTest(unittest.TestCase):
    def health(self, **points):
        def rollup(token, data_type, start, end):
            return points.get(data_type.replace("-", "_"), [])
        res = MagicMock()
        res.__enter__.return_value = res
        res.read.return_value = b'{"access_token": "t"}'
        with patch.object(post.urllib.request, "urlopen", return_value=res), \
             patch.object(post, "_health_rollup", side_effect=rollup):
            return post.get_health_data("a", "b", "c", date(2026, 11, 28))

    def test_short_distance_is_not_read_as_meters(self):
        h = self.health(distance=[{"distance": {"millimetersSum": "130000"}}])
        self.assertEqual(h["distance_km"], 0.1)

    def test_active_minutes_sums_levels(self):
        h = self.health(active_minutes=[{"activeMinutes": {"activeMinutesRollupByActivityLevel": [
            {"activityLevel": "MODERATE", "activeMinutesSum": "20"},
            {"activityLevel": "VIGOROUS", "activeMinutesSum": "15"}]}}])
        self.assertEqual(h["active_minutes"], 35)


class InputTest(unittest.TestCase):
    def today(self, text):
        ts = int(datetime(2026, 11, 28, 12, tzinfo=post.JST).timestamp())
        with patch.object(post, "_load_collected_messages",
                          return_value=[{"ts": ts, "date": "2026-11-28", "text": text}]), \
             patch.object(post.inbox, "load_messages", return_value=[]), \
             patch.object(post, "fetch_movie_info", side_effect=lambda t: {"title": t}), \
             patch.object(post, "fetch_url_summary",
                          side_effect=lambda u: {"url": u, "title": "t", "description": ""}):
            return post.get_today_messages(date(2026, 11, 28))

    def test_url_stops_at_japanese_text(self):
        _, urls, *_ = self.today("（https://example.com/a?b=1）を読んだ https://example.com/c、良い")
        self.assertEqual([u["url"] for u in urls], ["https://example.com/a?b=1", "https://example.com/c"])

    def test_movie_detection(self):
        for text, want in (("映画 国宝", ["国宝"]), ("映画もののけ姫", ["もののけ姫"]),
                           ("映画館へ行った", []), ("映画を観た", []), ("映画鑑賞した", [])):
            with self.subTest(text):
                self.assertEqual([m["title"] for m in self.today(text)[3]], want)

    def test_coverage_ignores_html_entities(self):
        self.assertEqual(coverage.find_missing(
            {"M1": "x"}, "<p>Q&amp;Aの資料をまとめて提出</p>", {"M1": "Q&Aの資料をまとめて提出"}), [])

    def test_url_page_meta_charset_and_entities(self):
        res = MagicMock()
        res.__enter__.return_value = res
        res.headers.get.return_value = "text/html"
        res.read.return_value = '<meta charset="Shift_JIS"><title>日本語&amp;題</title>'.encode("cp932")
        with patch.object(post.urllib.request, "urlopen", return_value=res):
            self.assertEqual(post.fetch_url_summary("https://e.com")["title"], "日本語&題")

    def test_github_events_without_title_or_ref(self):
        events = [
            {"type": "PullRequestEvent", "created_at": "2026-11-28T03:00:00Z", "repo": {"name": "a/r"},
             "payload": {"action": "opened", "number": 7, "pull_request": {"number": 7}}},
            {"type": "CreateEvent", "created_at": "2026-11-28T03:00:00Z", "repo": {"name": "a/r"},
             "payload": {"ref_type": "repository", "ref": None}}]
        res = MagicMock()
        res.__enter__.return_value = res
        res.read.return_value = json.dumps(events).encode()
        with patch.object(post.urllib.request, "urlopen", return_value=res):
            out = post.get_github_activity("a", "", date(2026, 11, 28))
        self.assertEqual(out, ["r の PR 「#7」を opened", "リポジトリ r を作成"])

    def test_notification_fits_telegram_limit(self):
        with patch.object(post.urllib.request, "urlopen") as call:
            post.notify_telegram("題", "<p>" + "あ" * 6000 + "&amp;</p>", "https://x/?eid=1")
        text = json.loads(call.call_args.args[0].data)["text"]
        self.assertLessEqual(len(text), 4096)
        self.assertTrue(text.endswith("https://x/?eid=1"))


class RetentionTest(unittest.TestCase):
    ITEM = {"message_id": 1, "update_id": 1, "ts": 1, "date": "2026-11-15", "text": "a"}

    def test_memo_survives_multi_day_outage(self):
        self.assertEqual(len(collect.merge_messages([self.ITEM], [], date(2026, 11, 20))), 1)

    def test_future_target_date_does_not_purge_memos(self):
        with patch.object(post, "GIST_ID", "g"), patch.object(post, "GIST_TOKEN", "t"), \
             patch.object(post.collect, "collect_once", return_value={"messages": []}) as c:
            post._load_collected_messages(date(2099, 1, 1))
        self.assertLessEqual(c.call_args.kwargs["today"], datetime.now(post.JST).date())


if __name__ == "__main__":
    unittest.main()
