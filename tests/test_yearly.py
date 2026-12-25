"""年間まとめの単体テスト。ネットワークには接続しない。"""

import copy
import json
import os
import re
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for _k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "JUGEM_USER", "JUGEM_PASS"):
    os.environ.setdefault(_k, "x")

import daily_record
import monthly
import post
import yearly


def record(d, posts=1, **metrics):
    return {"date": d.isoformat(),
            "posts": [{"eid": str(i), "title": "題", "summary": "要約", "posted_at": ""}
                      for i in range(posts)],
            "metrics": {k: metrics.get(k) for k in daily_record.METRIC_KEYS}}


def span(start, end, **metrics):
    return {d: record(d, **metrics)
            for d in (start + timedelta(days=i) for i in range((end - start).days + 1))}


def full(year, **metrics):
    return span(date(year, 1, 1), date(year, 12, 31), **metrics)


def to_files(days):
    files = {}
    for d, r in days.items():
        f = files.setdefault(f"memoryex-daily-{d:%Y-%m}.json", {"version": 1, "days": {}})
        f["days"][d.isoformat()] = r
    return files


class ArticleTest(unittest.TestCase):
    def body(self, days, year=2027, text=None):
        return yearly.build_article(days, year, text)[1]

    def row(self, body, month):
        return re.search(rf"<tr><td>{month}月</td>.*?</tr>", body).group(0)

    def test_average_is_not_mean_of_monthly_means(self):
        days = {date(2027, 1, 1): record(date(2027, 1, 1), steps=9000),
                **span(date(2027, 2, 1), date(2027, 2, 2), steps=3000)}
        # (9000+3000+3000)/3。月平均どうしの平均なら 6,000
        self.assertIn("<td>歩数</td><td>15,000歩</td><td>5,000歩</td><td>9,000歩（1/1）</td><td>3日</td>",
                      self.body(days))

    def test_null_zero_and_multiple_posts(self):
        days = {date(2027, 1, 1): record(date(2027, 1, 1), posts=3, steps=0, movies=[]),
                date(2027, 1, 2): record(date(2027, 1, 2), steps=None),
                date(2027, 1, 3): record(date(2027, 1, 3), posts=2, steps=300)}
        body = self.body(days)
        self.assertIn("<td>歩数</td><td>300歩</td><td>150歩</td><td>300歩（1/3）</td><td>2日</td>", body)
        self.assertIn("<td>3/31日</td><td>150歩（2日）</td><td>記録なし</td>", self.row(body, 1))
        self.assertIn("観た映画（記録1日）</h3><p>なし</p>", body)
        self.assertIn("行った場所（記録0日）</h3><p>記録なし</p>", body)

    def test_all_zero_month_is_not_missing(self):
        body = self.body({date(2027, 1, 1): record(date(2027, 1, 1), steps=0)})
        self.assertIn("<td>0歩（1日）</td>", self.row(body, 1))

    def test_missing_months_are_stated(self):
        body = self.body(span(date(2027, 3, 1), date(2027, 12, 31), steps=1))
        self.assertIn("対象は365日で、記録があるのは306日、欠測は59日です。1月・2月は記録がなく、欠測です。", body)
        self.assertEqual(self.row(body, 2).count("欠測"), 3)

    def test_leap_and_common_year(self):
        for year, total, feb in ((2027, 365, 28), (2028, 366, 29)):
            body = self.body(full(year, steps=1), year)
            self.assertIn(f"対象は{total}日で、記録があるのは{total}日、欠測はありません。", body)
            self.assertIn(f"<td>{feb}/{feb}日</td>", self.row(body, 2))

    def test_other_years_are_excluded(self):
        body = self.body(span(date(2026, 12, 31), date(2028, 1, 1), steps=1))
        self.assertIn("<td>歩数</td><td>365歩</td>", body)
        self.assertIn("対象は365日で、記録があるのは365日", body)

    def test_texts_are_escaped_and_ordered(self):
        body = self.body(full(2027, places=["<b>店"], movies=["A & B"]),
                         text={"intro": "<i>よい年", "months": {10: "秋", 2: "<冬>"}})
        self.assertTrue(body.startswith("<p>2027年の年間ダイジェストです（その日の日記とは別の記事です）。"))
        self.assertNotIn("月間ダイジェスト", body)
        self.assertIn("<p>&lt;i&gt;よい年</p>", body)
        self.assertIn("<li>2月: &lt;冬&gt;</li><li>10月: 秋</li>", body)
        self.assertEqual(body.count("<li>&lt;b&gt;店</li>"), 1)
        self.assertIn("<li>A &amp; B</li>", body)

    def test_summaries_are_not_published(self):
        self.assertNotIn("要約", self.body(full(2027)))


class GenerateTest(unittest.TestCase):
    def gen(self, days, *responses):
        with patch.object(post, "_call_gemini", side_effect=[
                r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in responses]) as m:
            self.mock = m
            return yearly.generate_text(days)

    def test_prompt_is_small_and_has_no_metrics(self):
        days = full(2028, steps=987654)
        for r in days.values():
            r["posts"] = [{"title": "捨", "summary": "捨"}, {"title": "題" * 300, "summary": "要" * 900}]
        self.gen(days, {"intro": "よい年", "months": {}})
        prompt = self.mock.call_args[0][0]
        self.assertEqual(len(prompt.split("【日記】\n")[1].split("\n")), 48)
        self.assertLess(len(prompt), 15000)
        self.assertNotIn("987654", prompt)
        self.assertNotIn("捨", prompt)

    def test_sample_days(self):
        picked = yearly.sample_days(full(2027))
        self.assertEqual(sorted(picked), list(range(1, 13)))
        for ds in picked.values():
            self.assertEqual(len(set(ds)), 4)
        few = span(date(2027, 5, 1), date(2027, 5, 3))
        self.assertEqual(yearly.sample_days(few), {5: list(few)})
        self.assertEqual(yearly.sample_days({}), {})

    def test_months_filtered(self):
        out = self.gen(span(date(2027, 1, 1), date(2027, 2, 2)), {"intro": "よい年", "months": {
            "1": " 冬 ", "2": "３回", "3": "記録のない月", "x": "y"}})
        self.assertEqual(out, {"intro": "よい年", "months": {1: "冬"}})

    def test_number_or_bad_format_regenerates_once(self):
        days = full(2027)
        good = {"intro": "よい年", "months": {}}
        for bad in ("x", "[]", "null", {"intro": "よい年", "months": []}, {"intro": "十回", "months": {}},
                    {"intro": 5, "months": {}}, {"intro": "", "months": {}}):
            with self.subTest(bad=bad):
                self.assertEqual(self.gen(days, bad, good)["intro"], "よい年")
                with self.assertRaises(RuntimeError):
                    self.gen(days, bad, bad)
                self.assertEqual(self.mock.call_count, 2)


class RunTest(unittest.TestCase):
    """Gist・JUGEM・Gemini・Telegram を偽物にして run() を動かす。"""

    def setUp(self):
        self.files = to_files(full(2027, steps=1000))
        self.saves, self.events, self.loads = [], [], []
        self.save_fail_at = set()
        self.now = datetime(2028, 1, 8, 12, 23, tzinfo=post.JST)

        def save(g, t, name, value):
            self.events.append("save")
            if self.events.count("save") in self.save_fail_at:
                raise RuntimeError("save failed")
            self.saves.append(name)
            self.files[name] = copy.deepcopy(value)

        def load(g, t, name):
            self.loads.append(name)
            v = self.files.get(name)
            if isinstance(v, Exception):
                raise v
            return copy.deepcopy(v)

        def rss(start, end):
            return [{"url": "https://example.com/?eid=77", "title": self.post.call_args[0][0],
                     "date": self.post.call_args[1]["post_at"].date().isoformat()}]

        def start_patch(target, **kw):
            p = patch(target, **kw)
            self.addCleanup(p.stop)
            return p.start()

        start_patch("gist_store.load_json", side_effect=load)
        start_patch("gist_store.save_json", side_effect=save)
        start_patch("yearly._now", side_effect=lambda: self.now)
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
                                  return_value='{"intro": "よい年でした", "months": {"1": "冬"}}')
        start_patch("urllib.request.urlopen", side_effect=AssertionError("外部通信"))

    def record_post(self, *a, **k):
        self.events.append("post")
        # 送信前に「投稿中」が保存されていること
        self.assertEqual(self.entry()["status"], yearly.POSTING)
        return "77"

    def entry(self, year="2027"):
        return self.files[yearly.FILENAME]["years"][year]

    def keep(self, n):
        self.files = to_files(span(date(2027, 1, 1), date(2027, 1, 1) + timedelta(days=n - 1)))

    def at(self, day, hour=12):
        self.now = self.now.replace(day=day, hour=hour)

    def test_posts_once(self):
        yearly.run()
        self.assertEqual(self.entry()["status"], yearly.POSTED)
        self.assertEqual(self.events, ["save", "post", "save"])
        self.assertEqual(self.post.call_args[0][0], "2027年の年間ダイジェスト")
        self.assertEqual(self.post.call_args[1]["post_at"],
                         datetime(2027, 12, 31, 23, 59, tzinfo=post.JST))
        self.assertEqual(len([n for n in self.loads if n.startswith("memoryex-daily-")]), 12)
        self.notify.assert_called_once()
        self.error.assert_not_called()
        for day in (8, 9, 11, 31):
            self.at(day)
            yearly.run(retry_unknown=True)
        self.post.assert_called_once()
        self.gemini.assert_called_once()
        self.assertEqual(set(self.saves), {yearly.FILENAME})

    def test_article_date_is_last_recorded_day(self):
        del self.files["memoryex-daily-2027-12.json"]["days"]["2027-12-31"]
        yearly.run()
        self.assertEqual(self.post.call_args[1]["post_at"].date(), date(2027, 12, 30))

    def test_outside_period_does_nothing(self):
        for now in (datetime(2028, 1, 1, 12), datetime(2028, 1, 7, 18), datetime(2028, 2, 1, 12),
                    datetime(2027, 12, 31, 12)):
            self.now = now.replace(tzinfo=post.JST)
            yearly.run(retry_unknown=True)
        self.assertEqual((self.loads, self.events), ([], []))

    def test_2026_is_not_made(self):
        self.files = to_files(full(2026))
        self.now = datetime(2027, 1, 9, 12, 23, tzinfo=post.JST)
        yearly.run(retry_unknown=True)
        self.assertEqual((self.loads, self.events), ([], []))

    def test_next_year_keeps_previous_state(self):
        yearly.run()
        self.files.update(to_files(full(2028)))
        self.now = datetime(2029, 1, 8, 12, 23, tzinfo=post.JST)
        self.post.side_effect = None
        self.post.return_value = "78"
        yearly.run()
        self.assertEqual(self.post.call_args[0][0], "2028年の年間ダイジェスト")
        self.assertIn("対象は366日", self.post.call_args[0][1])
        self.assertEqual(self.entry()["eid"], "77")
        self.assertEqual(self.entry("2028")["eid"], "78")

    def test_manual_run_late_january(self):
        self.at(31)
        yearly.run()
        self.assertEqual(self.entry()["status"], yearly.POSTED)

    def test_crossing_into_february_does_not_post(self):
        self.at(31, 22)

        def login():
            self.now = datetime(2028, 2, 1, 12, 0, tzinfo=post.JST)
        self.login.side_effect = login
        with self.assertRaises(RuntimeError):
            yearly.run()
        self.assertEqual(self.events, [])

    def test_too_few_records_skips_once(self):
        self.keep(119)
        yearly.run()
        yearly.run(retry_unknown=True)
        self.assertEqual(self.entry(), {"status": yearly.SKIPPED, "days": 119})
        self.post.assert_not_called()
        self.gemini.assert_not_called()
        self.error.assert_called_once()

    def test_120_records_post_with_missing_months(self):
        self.keep(120)
        yearly.run()
        self.post.assert_called_once()
        self.assertIn("5月・6月・7月・8月・9月・10月・11月・12月は記録がなく", self.post.call_args[0][1])

    def test_no_files_skips(self):
        self.files = {}
        yearly.run()
        self.assertEqual(self.entry()["status"], yearly.SKIPPED)

    def test_missing_month_file_is_missing(self):
        del self.files["memoryex-daily-2027-06.json"]
        yearly.run()
        self.assertIn("6月は記録がなく、欠測です。", self.post.call_args[0][1])

    def test_any_broken_month_does_not_post(self):
        for m in (1, 6, 12):
            name = f"memoryex-daily-2027-{m:02}.json"
            good = self.files[name]
            for bad in ({"version": 9}, [], {"version": 1, "days": []}, RuntimeError("切り詰め")):
                self.files[name] = bad
                with self.subTest(m=m, bad=bad), self.assertRaises(RuntimeError):
                    yearly.run()
            self.files[name] = good
        self.assertEqual(self.events, [])
        self.gemini.assert_not_called()

    def test_broken_state_does_not_post(self):
        for bad in ({"version": 9, "years": {}}, [], {"version": 1}, {"version": 1, "years": []},
                    {"version": 1, "years": {"2027": {"status": "?"}}},
                    {"version": 1, "years": {"27": {"status": "posted"}}},
                    {"version": 1, "years": {"2027": None}}, RuntimeError("切り詰め")):
            self.files[yearly.FILENAME] = bad
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                yearly.run()
        self.assertEqual(self.events, [])

    def test_cannot_save_posting_does_not_post(self):
        self.save_fail_at = {1}
        with self.assertRaises(RuntimeError):
            yearly.run()
        self.post.assert_not_called()

    def test_unknown_result_is_never_reposted(self):
        for exc in (post.FatalError("不明"), RuntimeError("失敗"), TimeoutError()):
            with self.subTest(exc=exc):
                self.files.pop(yearly.FILENAME, None)
                self.post.reset_mock()
                self.error.reset_mock()
                self.post.side_effect = exc
                with self.assertRaises(yearly.AlreadyNotified):
                    yearly.run()
                yearly.run()
                yearly.run()
                self.assertEqual(self.entry()["status"], yearly.POSTING)
                self.post.assert_called_once()
                self.error.assert_called_once()

    def test_killed_while_posting_notifies_once(self):
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            yearly.run()
        yearly.run()
        yearly.run()
        self.post.assert_called_once()
        self.error.assert_called_once()

    def test_manual_retry_of_unknown(self):
        self.post.side_effect = post.FatalError("不明")
        with self.assertRaises(yearly.AlreadyNotified):
            yearly.run()
        self.post.side_effect = self.record_post
        yearly.run(retry_unknown=True)
        self.assertEqual(self.entry()["status"], yearly.POSTED)
        self.assertEqual(self.post.call_count, 2)

    def test_retry_with_few_records_keeps_unknown(self):
        self.files = {yearly.FILENAME: {"version": 1, "years": {"2027": {"status": "posting"}}}}
        with self.assertRaises(RuntimeError):
            yearly.run(retry_unknown=True)
        self.assertEqual(self.entry()["status"], yearly.POSTING)

    def test_cannot_save_posted_does_not_repost(self):
        self.save_fail_at = {2}
        yearly.run()
        self.notify.assert_called_once()
        yearly.run()
        self.post.assert_called_once()
        self.assertEqual(self.entry()["status"], yearly.POSTING)

    def test_login_failure_can_retry(self):
        self.login.side_effect = RuntimeError("login")
        with self.assertRaises(RuntimeError):
            yearly.run()
        self.assertEqual(self.events, [])
        self.login.side_effect = None
        yearly.run()
        self.post.assert_called_once()

    def test_gemini_failure_retries_then_posts_without_text(self):
        self.gemini.side_effect = post.FatalError("down")
        for day, hour in ((8, 12), (9, 18), (10, 15)):
            self.at(day, hour)
            yearly.run()
        self.assertEqual(self.events, [])
        self.at(10, 18)
        yearly.run()
        self.assertIn("365,000歩", self.post.call_args[0][1])
        self.assertNotIn("月ごとの出来事", self.post.call_args[0][1])

    def test_gemini_failure_on_backup_day_posts(self):
        self.gemini.side_effect = RuntimeError("down")
        self.at(11)
        yearly.run()
        self.post.assert_called_once()

    def test_gemini_recovers_next_run(self):
        self.gemini.side_effect = RuntimeError("down")
        yearly.run()
        self.gemini.side_effect = None
        yearly.run()
        self.assertIn("よい年でした", self.post.call_args[0][1])
        self.assertIn("<li>1月: 冬</li>", self.post.call_args[0][1])

    def test_busy_defers_before_reading(self):
        self.busy.return_value = True
        yearly.run()
        self.gemini.assert_not_called()
        self.assertEqual((self.events, self.loads), ([], [yearly.FILENAME]))
        self.at(11, 18)
        with self.assertRaises(RuntimeError):
            yearly.run()

    def test_daily_starting_during_generation_defers(self):
        self.busy.side_effect = [False] + [True] * monthly.IDLE_POLLS
        yearly.run()
        self.assertEqual(self.events, [])

    def test_busy_check_failure_does_not_post(self):
        self.busy.side_effect = OSError("api")
        with self.assertRaises(OSError):
            yearly.run()
        self.assertEqual(self.events, [])

    def test_outside_hours(self):
        for hour in (0, 3, 10, 23):
            self.at(8, hour)
            yearly.run()
        self.assertEqual(self.events, [])

    def test_verify_reports_wrong_eid_or_date(self):
        for posts in ([], [{"url": "/?eid=77", "title": "別の記事", "date": "2027-12-31"}],
                      [{"url": "/?eid=77", "title": "2027年の年間ダイジェスト", "date": "2028-01-08"}],
                      [{"url": "/?eid=777", "title": "2027年の年間ダイジェスト", "date": "2027-12-31"}]):
            with self.subTest(posts=posts):
                self.files.pop(yearly.FILENAME, None)
                self.error.reset_mock()
                self.rss.side_effect = None
                self.rss.return_value = posts
                yearly.run()
                self.error.assert_called_once()
                self.assertEqual(self.entry()["status"], yearly.POSTED)

    def test_no_gist_settings(self):
        with patch.object(post, "GIST_ID", ""), self.assertRaises(RuntimeError):
            yearly.run()


class WorkflowTest(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(ROOT, ".github", "workflows", name), encoding="utf-8") as f:
            return f.read()

    def group(self, name):
        return re.search(r"^  group: (\S+)", self.read(name), re.M).group(1)

    def test_never_runs_with_monthly_and_never_cancels_daily(self):
        self.assertEqual(self.group("yearly_post.yml"), self.group("monthly_post.yml"))
        self.assertNotIn(self.group("yearly_post.yml"),
                         (self.group("daily_post.yml"), self.group("collect.yml")))
        # 同じグループの待機中の実行まで待つと、互いに進めなくなる
        self.assertEqual(monthly.WATCHED_WORKFLOWS, ("daily_post.yml", "collect.yml"))

    def test_scheduled_only_on_tablet(self):
        # 投稿はタブレットから行う。Actions の定期実行も動くと二重に走る
        for name in ("daily_post.yml", "monthly_post.yml", "yearly_post.yml"):
            with self.subTest(name):
                self.assertNotRegex(self.read(name), r"(?m)^\s*(schedule:|- cron:)")
        with open(os.path.join(ROOT, "tablet", "crontab"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertIn("CRON_TZ=Asia/Tokyo", lines)
        self.assertIn("23 12,15,18 8-11 1 * $HOME/memoryex/tablet/run.sh yearly", lines)


if __name__ == "__main__":
    unittest.main()
