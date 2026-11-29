"""月間まとめの単体テスト。ネットワークには接続しない。"""

import copy
import io
import json
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "JUGEM_USER", "JUGEM_PASS"):
    os.environ.setdefault(_k, "x")

import daily_record
import monthly
import post

DEC = (date(2026, 12, 1), date(2026, 12, 31))


def record(d, posts=1, **metrics):
    return {"date": d.isoformat(),
            "posts": [{"eid": str(i), "title": "題", "summary": "要約", "posted_at": ""}
                      for i in range(posts)],
            "metrics": {k: metrics.get(k) for k in daily_record.METRIC_KEYS}}


def span(start, end, **metrics):
    n = (end - start).days + 1
    return {d: record(d, **metrics) for d in (start + timedelta(days=i) for i in range(n))}


def gist_month(days):
    return {"version": 1, "days": {d.isoformat(): r for d, r in days.items()}}


class AggregateTest(unittest.TestCase):
    def test_null_is_missing_and_zero_is_counted(self):
        days = {date(2026, 12, 1): record(date(2026, 12, 1), steps=0),
                date(2026, 12, 2): record(date(2026, 12, 2), steps=None),
                date(2026, 12, 3): record(date(2026, 12, 3), steps=300)}
        a = monthly.aggregate(days, *DEC)
        n = a["numeric"]["steps"]
        self.assertEqual((n["days"], n["total"], n["average"], n["max"], n["max_date"]),
                         (2, 300, 150, 300, date(2026, 12, 3)))
        self.assertIsNone(a["numeric"]["calories"])
        self.assertEqual((a["recorded_days"], a["missing_days"]), (3, 28))

    def test_all_zero_is_not_missing(self):
        n = monthly.aggregate({DEC[0]: record(DEC[0], steps=0)}, *DEC)["numeric"]["steps"]
        self.assertEqual((n["days"], n["total"]), (1, 0))

    def test_multiple_posts_count_once(self):
        a = monthly.aggregate({DEC[0]: record(DEC[0], posts=3, steps=500,
                                              exercises=[{"type": "Run", "minutes": 10}])}, *DEC)
        self.assertEqual(a["numeric"]["steps"]["total"], 500)
        self.assertEqual(a["exercises"]["types"]["Run"], {"count": 1, "minutes": 10, "unknown": 0})

    def test_period_excludes_outside_days(self):
        days = span(date(2026, 11, 30), date(2027, 1, 1), steps=1)
        self.assertEqual(monthly.aggregate(days, *DEC)["numeric"]["steps"]["total"], 31)

    def test_empty_list_differs_from_null(self):
        days = {DEC[0]: record(DEC[0], movies=[], places=None)}
        a = monthly.aggregate(days, *DEC)
        self.assertEqual((a["movies"]["days"], a["places"]["days"]), (1, 0))
        _, body = monthly.build_article(days, *DEC, None)
        self.assertIn("<h3>観た映画（記録1日）</h3><p>なし</p>", body)
        self.assertIn("<h3>行った場所（記録0日）</h3><p>記録なし</p>", body)

    def test_exercise_without_minutes(self):
        days = {DEC[0]: record(DEC[0], exercises=[{"type": "Run", "minutes": None},
                                                  {"type": "Run", "minutes": 70}])}
        _, body = monthly.build_article(days, *DEC, None)
        self.assertIn("Run: 2回、1時間10分（うち1回は時間の記録なし）", body)

    def test_temperature_keeps_negative_and_zero(self):
        days = {DEC[0]: record(DEC[0], weather={"max": 0, "min": -3.5}),
                date(2026, 12, 2): record(date(2026, 12, 2), weather={"max": None, "min": None})}
        _, body = monthly.build_article(days, *DEC, None)
        self.assertIn("最高気温: 0℃（12/1）", body)
        self.assertIn("最低気温: -3.5℃（12/1）", body)
        self.assertIn("天気（記録1日）", body)


class LoadTest(unittest.TestCase):
    def load(self, files, start=DEC[0], end=DEC[1]):
        with patch("gist_store.load_json", side_effect=lambda g, t, n: copy.deepcopy(files.get(n))):
            return monthly.load_days("g", "t", start, end)

    def test_across_months(self):
        files = {"memoryex-daily-2026-11.json": gist_month({date(2026, 11, 30): record(date(2026, 11, 30))}),
                 "memoryex-daily-2026-12.json": gist_month({DEC[0]: record(DEC[0]), DEC[1]: record(DEC[1])})}
        self.assertEqual(list(self.load(files, date(2026, 11, 30), date(2026, 12, 30))),
                         [date(2026, 11, 30), DEC[0]])

    def test_missing_file_is_no_record(self):
        self.assertEqual(self.load({}), {})

    def test_broken_records_raise(self):
        name = "memoryex-daily-2026-12.json"
        good = gist_month({DEC[0]: record(DEC[0])})
        cases = [[], {}, {"version": 2, "days": {}}, {"version": 1, "days": []}]
        for key, value in (("steps", "5"), ("steps", -1), ("steps", True), ("movies", "x"),
                           ("places", [1]), ("exercises", [{}]), ("weather", {"max": "a"})):
            bad = copy.deepcopy(good)
            bad["days"]["2026-12-01"]["metrics"][key] = value
            cases.append(bad)
        for field, value in (("posts", []), ("posts", None), ("date", "2026-12-02"), ("metrics", {})):
            bad = copy.deepcopy(good)
            bad["days"]["2026-12-01"][field] = value
            cases.append(bad)
        for key in ("2026-11-30", "x"):
            cases.append({"version": 1, "days": {key: record(DEC[0])}})
        for bad in cases:
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                self.load({name: bad})


class GenerateTest(unittest.TestCase):
    days = {DEC[0]: record(DEC[0]), DEC[1]: record(DEC[1])}

    def gen(self, *responses):
        with patch.object(post, "_call_gemini", side_effect=[
                r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in responses]) as m:
            self.mock = m
            return monthly.generate_text(self.days)

    def test_numbers_detected(self):
        for s in ("5歩", "５歩", "五千歩", "第②回", "三回", "十分"):
            self.assertTrue(monthly.has_number(s), s)
        for s in ("楽しい月", "一緒に過ごした", "一番"):
            self.assertFalse(monthly.has_number(s), s)

    def test_highlights_filtered_and_sorted(self):
        text = self.gen({"intro": "よい月", "highlights": [
            {"date": "2026-12-31", "text": "年の瀬"}, {"date": "2026-12-01", "text": "始まり"},
            {"date": "2026-12-02", "text": "記録のない日"}, {"date": "2026-12-01", "text": "3回目"},
            {"date": ["x"], "text": "不正"}, "x"]})
        self.assertEqual(text["highlights"], [(DEC[0], "始まり"), (DEC[1], "年の瀬")])

    def test_number_regenerates_once(self):
        ok = {"intro": "よい月", "highlights": []}
        self.assertEqual(self.gen({"intro": "8000歩", "highlights": []}, ok)["intro"], "よい月")
        self.assertEqual(self.mock.call_count, 2)
        with self.assertRaises(RuntimeError):
            self.gen({"intro": "8000歩", "highlights": []}, {"intro": "八千歩", "highlights": []})

    def test_broken_format(self):
        with self.assertRaises(RuntimeError):
            self.gen("not json", "[]")

    def test_prompt_has_no_metrics(self):
        with patch.object(self, "days", {DEC[0]: record(DEC[0], steps=98765, places=["秘密の場所"])}):
            self.gen({"intro": "よい月", "highlights": []})
        prompt = self.mock.call_args[0][0]
        self.assertNotIn("98765", prompt)
        self.assertNotIn("秘密の場所", prompt)


class ArticleTest(unittest.TestCase):
    def test_body(self):
        days = span(*DEC, steps=1000, distance_m=1500, sleep_minutes=430,
                    movies=["A&B"], places=["駅", "駅"])
        title, body = monthly.build_article(
            days, *DEC, {"intro": "<b>月", "highlights": [(DEC[0], "散歩")]})
        self.assertEqual(title, "2026年12月の月間ダイジェスト")
        self.assertTrue(body.startswith("<p>2026年12月の月間ダイジェストです（その日の日記とは別の記事です）。"))
        for s in ("31,000歩", "46.50km", "1.50km", "7時間10分", "A&amp;B", "&lt;b&gt;月",
                  "<li>駅</li></ul>", "12/1: 散歩", "欠測はありません"):
            self.assertIn(s, body)
        self.assertEqual(body.count("駅"), 1)

    def test_missing_days_are_stated(self):
        _, body = monthly.build_article(span(DEC[0], date(2026, 12, 20)), *DEC, None)
        self.assertIn("記録があるのは20日、欠測は11日です", body)

    def test_leap_february(self):
        start, end = date(2028, 2, 1), date(2028, 2, 29)
        a = monthly.aggregate(span(start, end, steps=10), start, end)
        self.assertEqual((a["total_days"], a["missing_days"], a["numeric"]["steps"]["total"]),
                         (29, 0, 290))


class BusyTest(unittest.TestCase):
    def busy(self, *statuses):
        res = [MagicMock(**{"__enter__.return_value": io.BytesIO(json.dumps(
            {"workflow_runs": [{"status": s}]}).encode())}) for s in statuses]
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r", "GH_API_TOKEN": "t"}), \
                patch("urllib.request.urlopen", side_effect=res):
            return monthly.is_busy()

    def test_status(self):
        self.assertFalse(self.busy("completed", "completed"))
        for s in ("in_progress", "queued", "pending", "waiting"):
            self.assertTrue(self.busy(s))
            self.assertTrue(self.busy("completed", s))

    def test_outside_actions_raises(self):
        with patch.dict(os.environ), self.assertRaises(KeyError):
            os.environ.pop("GITHUB_REPOSITORY", None)
            monthly.is_busy()


class RunTest(unittest.TestCase):
    """Gist・JUGEM・Gemini・Telegram を偽物にして run() を動かす。"""

    def setUp(self):
        self.files = {"memoryex-daily-2026-12.json": gist_month(span(*DEC, steps=1000))}
        self.saves, self.events = [], []
        self.save_fail_at = set()
        self.now = datetime(2027, 1, 1, 12, 23, tzinfo=post.JST)

        def save(g, t, name, value):
            self.events.append("save")
            if len([e for e in self.events if e == "save"]) in self.save_fail_at:
                raise RuntimeError("save failed")
            self.saves.append(name)
            self.files[name] = copy.deepcopy(value)

        def load(g, t, name):
            v = self.files.get(name)
            if isinstance(v, Exception):
                raise v
            return copy.deepcopy(v)

        def rss(start, end):
            eid, (title, _), at = "77", self.post.call_args[0], self.post.call_args[1]["post_at"]
            return [{"url": f"https://example.com/?eid={eid}", "title": title,
                     "date": at.date().isoformat()}]

        def start_patch(target, **kw):
            p = patch(target, **kw)
            self.addCleanup(p.stop)
            return p.start()

        start_patch("gist_store.load_json", side_effect=load)
        start_patch("gist_store.save_json", side_effect=save)
        start_patch("monthly._now", side_effect=lambda: self.now)
        start_patch("time.sleep")
        start_patch("post.GIST_ID", new="g")
        start_patch("post.GIST_TOKEN", new="t")
        start_patch("post._gemini_deadline", new=None)
        self.busy = start_patch("monthly.is_busy", return_value=False)
        self.login = start_patch("post.jugem_login")
        self.post = start_patch("post.post_to_jugem", side_effect=self.record_post)
        self.rss = start_patch("post._fetch_blog_posts", side_effect=rss)
        self.error = start_patch("post.notify_telegram_error")
        self.notify = start_patch("post.notify_telegram")
        self.gemini = start_patch("post._call_gemini",
                                  return_value='{"intro": "よい月でした", "highlights": []}')
        start_patch("urllib.request.urlopen", side_effect=AssertionError("外部通信"))

    def record_post(self, *a, **k):
        self.events.append("post")
        # 送信前に「投稿中」が保存されていること
        self.assertEqual(self.entry()["status"], monthly.POSTING)
        return "77"

    def entry(self):
        return self.files[monthly.FILENAME]["months"]["2026-12"]

    def keep(self, n):
        self.files["memoryex-daily-2026-12.json"] = gist_month(
            span(DEC[0], DEC[0] + timedelta(days=n - 1), steps=1000))

    def test_complete_month_posts_once(self):
        monthly.run()
        self.assertEqual(self.entry()["status"], monthly.POSTED)
        self.assertEqual(self.events, ["save", "post", "save"])
        self.assertEqual(self.post.call_args[1]["post_at"],
                         datetime(2026, 12, 31, 23, 59, tzinfo=post.JST))
        self.notify.assert_called_once()
        self.error.assert_not_called()
        for _ in range(3):
            monthly.run(retry_unknown=True)
        self.post.assert_called_once()
        self.gemini.assert_called_once()
        self.assertEqual(set(self.saves), {monthly.FILENAME})

    def test_waits_until_day_three(self):
        self.keep(30)
        for day in (1, 2):
            self.now = self.now.replace(day=day, hour=18)
            monthly.run()
        self.post.assert_not_called()
        self.gemini.assert_not_called()
        self.now = self.now.replace(day=3, hour=12)
        monthly.run()
        self.post.assert_called_once()
        # 記録のない日（12/31）を記事の日付にしない
        self.assertEqual(self.post.call_args[1]["post_at"].date(), date(2026, 12, 30))
        self.assertIn("欠測は1日", self.post.call_args[0][1])

    def test_backup_day(self):
        self.keep(30)
        self.now = self.now.replace(day=4)
        monthly.run()
        self.post.assert_called_once()

    def test_too_few_records_skips_once(self):
        self.keep(9)
        self.now = self.now.replace(day=3)
        monthly.run()
        monthly.run()
        self.assertEqual(self.entry()["status"], monthly.SKIPPED)
        self.post.assert_not_called()
        self.gemini.assert_not_called()
        self.error.assert_called_once()

    def busy_once_then_keep(self, n):
        """1回目の確認では実行中で、待っている間に n 日分の記録が揃う。"""
        calls = []

        def busy(*a):
            calls.append(1)
            if len(calls) == 1:
                return True
            self.keep(n)
            return False
        self.busy.side_effect = busy

    def test_record_added_while_waiting_is_used(self):
        self.keep(30)
        self.now = self.now.replace(day=3)
        self.busy_once_then_keep(31)
        monthly.run()
        self.assertEqual(self.post.call_args[1]["post_at"].date(), DEC[1])
        self.assertIn("欠測はありません", self.post.call_args[0][1])

    def test_tenth_record_added_while_waiting_posts(self):
        self.keep(9)
        self.now = self.now.replace(day=3)
        self.busy_once_then_keep(10)
        monthly.run()
        self.assertEqual(self.entry()["status"], monthly.POSTED)

    def test_record_added_during_generation_is_used(self):
        self.keep(30)
        self.now = self.now.replace(day=3)

        def generate(*a, **k):
            self.keep(31)
            return '{"intro": "よい月でした", "highlights": []}'
        self.gemini.side_effect = generate
        monthly.run()
        self.assertEqual(self.post.call_args[1]["post_at"].date(), DEC[1])
        self.assertIn("欠測はありません", self.post.call_args[0][1])

    def test_retry_unknown_is_not_overwritten_by_skip(self):
        self.keep(9)
        self.now = self.now.replace(day=3)
        before = {"version": 1, "months": {"2026-12": {"status": monthly.POSTING, "notified": True}}}
        self.files[monthly.FILENAME] = copy.deepcopy(before)
        with self.assertRaises(RuntimeError):
            monthly.run(retry_unknown=True)
        self.assertEqual(self.files[monthly.FILENAME], before)
        self.post.assert_not_called()
        self.assertEqual(self.events, [])

    def test_ten_records_post(self):
        self.keep(10)
        self.now = self.now.replace(day=3)
        monthly.run()
        self.post.assert_called_once()

    def test_no_daily_file_skips(self):
        self.files.clear()
        self.now = self.now.replace(day=3)
        monthly.run()
        self.assertEqual(self.entry()["status"], monthly.SKIPPED)

    def test_before_first_month(self):
        self.now = datetime(2026, 12, 3, 12, 23, tzinfo=post.JST)
        monthly.run()
        self.assertEqual(self.events, [])

    def test_broken_or_truncated_gist_does_not_post(self):
        for name in ("memoryex-daily-2026-12.json", monthly.FILENAME):
            good = self.files.get(name)
            for bad in ({"version": 9}, [], RuntimeError("切り詰め"),
                        {"version": 1, "months": {"2026-12": {"status": "?"}}, "days": []}):
                self.files[name] = bad
                with self.subTest(name=name, bad=bad), self.assertRaises(RuntimeError):
                    monthly.run()
            self.files[name] = good
        self.assertEqual(self.events, [])

    def test_cannot_save_posting_does_not_post(self):
        self.save_fail_at = {1}
        with self.assertRaises(RuntimeError):
            monthly.run()
        self.post.assert_not_called()

    def test_unknown_result_is_never_reposted(self):
        for exc in (post.FatalError("不明"), RuntimeError("失敗"), TimeoutError()):
            with self.subTest(exc=exc):
                self.files.pop(monthly.FILENAME, None)
                self.post.reset_mock()
                self.error.reset_mock()
                self.post.side_effect = exc
                with self.assertRaises(monthly.AlreadyNotified):
                    monthly.run()
                monthly.run()
                monthly.run()
                self.assertEqual(self.entry()["status"], monthly.POSTING)
                self.post.assert_called_once()
                self.error.assert_called_once()

    def test_killed_while_posting_notifies_once(self):
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            monthly.run()
        monthly.run()
        monthly.run()
        self.post.assert_called_once()
        self.error.assert_called_once()

    def test_manual_retry_of_unknown(self):
        self.post.side_effect = post.FatalError("不明")
        with self.assertRaises(monthly.AlreadyNotified):
            monthly.run()
        self.post.side_effect = self.record_post
        monthly.run(retry_unknown=True)
        self.assertEqual(self.entry()["status"], monthly.POSTED)
        self.assertEqual(self.post.call_count, 2)

    def test_cannot_save_posted_does_not_repost(self):
        self.save_fail_at = {2}
        monthly.run()
        self.notify.assert_called_once()
        monthly.run()
        self.post.assert_called_once()
        self.assertEqual(self.entry()["status"], monthly.POSTING)

    def test_login_failure_can_retry(self):
        self.login.side_effect = RuntimeError("login")
        with self.assertRaises(RuntimeError):
            monthly.run()
        self.assertEqual(self.events, [])
        self.login.side_effect = None
        monthly.run()
        self.post.assert_called_once()

    def test_gemini_failure_retries_then_posts_without_text(self):
        self.gemini.side_effect = post.FatalError("down")
        for day, hour in ((1, 12), (2, 18), (3, 15)):
            self.now = self.now.replace(day=day, hour=hour)
            monthly.run()
            self.post.assert_not_called()
        self.now = self.now.replace(day=3, hour=18)
        monthly.run()
        self.post.assert_called_once()
        self.assertIn("31,000歩", self.post.call_args[0][1])

    def test_gemini_recovers_next_run(self):
        self.gemini.side_effect = RuntimeError("down")
        monthly.run()
        self.gemini.side_effect = None
        monthly.run()
        self.assertIn("よい月でした", self.post.call_args[0][1])

    def test_busy_defers_before_gemini(self):
        self.busy.return_value = True
        monthly.run()
        self.gemini.assert_not_called()
        self.assertEqual(self.events, [])
        self.now = self.now.replace(day=4, hour=18)
        with self.assertRaises(RuntimeError):
            monthly.run()

    def test_daily_starting_during_generation_defers(self):
        self.busy.side_effect = [False] + [True] * monthly.IDLE_POLLS
        monthly.run()
        self.assertEqual(self.events, [])

    def test_busy_check_failure_does_not_post(self):
        self.busy.side_effect = OSError("api")
        with self.assertRaises(OSError):
            monthly.run()
        self.assertEqual(self.events, [])

    def test_outside_hours(self):
        for hour in (0, 3, 10, 23):
            self.now = self.now.replace(hour=hour)
            monthly.run()
        self.assertEqual(self.events, [])

    def test_verify_reports_wrong_eid_or_date(self):
        for posts in ([], [{"url": "/?eid=77", "title": "別の記事", "date": "2026-12-31"}],
                      [{"url": "/?eid=77", "title": "2026年12月の月間ダイジェスト", "date": "2027-01-01"}],
                      [{"url": "/?eid=777", "title": "2026年12月の月間ダイジェスト", "date": "2026-12-31"}]):
            with self.subTest(posts=posts):
                self.files.pop(monthly.FILENAME, None)
                self.error.reset_mock()
                self.rss.side_effect = None
                self.rss.return_value = posts
                monthly.run()
                self.error.assert_called_once()
                self.assertEqual(self.entry()["status"], monthly.POSTED)

    def test_leap_february_waits_for_29th(self):
        end = date(2028, 2, 29)
        self.files["memoryex-daily-2028-02.json"] = gist_month(span(date(2028, 2, 1), date(2028, 2, 28)))
        self.now = datetime(2028, 3, 1, 12, 23, tzinfo=post.JST)
        monthly.run()
        self.assertEqual(self.events, [])
        self.files["memoryex-daily-2028-02.json"] = gist_month(span(date(2028, 2, 1), end))
        self.post.side_effect = None
        self.post.return_value = "77"
        monthly.run()
        self.assertEqual(self.post.call_args[1]["post_at"].date(), end)

    def test_no_gist_settings(self):
        with patch.object(post, "GIST_ID", ""), self.assertRaises(RuntimeError):
            monthly.run()


if __name__ == "__main__":
    unittest.main()
