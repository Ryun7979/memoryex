"""記事のない日の検知と補完のテスト。ネットワークには接続しない。"""

import calendar
import copy
import io
import os
import sys
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "JUGEM_USER", "JUGEM_PASS"):
    os.environ.setdefault(_k, "x")

import backfill
import post

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 10, 7, 10, tzinfo=JST)
TARGET = date(2026, 12, 9)
MISSING = date(2026, 12, 5)


def page(year, month, posted):
    """JUGEM のカレンダーと同じ構造の HTML。"""
    first, last = calendar.monthrange(year, month)
    cells = ["&nbsp;"] * ((first + 1) % 7)
    cells += [f'<a href="./?day={year}{month:02d}{n:02d}">{n}</a>' if n in posted else str(n)
              for n in range(1, last + 1)]
    cells += ["&nbsp;"] * (-len(cells) % 7)
    prev = date(year, month, 1) - timedelta(days=1)
    nxt = date(year, month, last) + timedelta(days=1)
    head = "".join(f'<td class="cell" style="color:#000">{c}</td>' for c in "SMTWTFS")
    body = "".join(f'<td class="cell">{c}</td>' for c in cells)
    return (f'<a href="./?day=20200101">x</a><div class="calendar">\n<table><tr>{head}</tr></table>'
            f'<table><tr>{body}</tr><tr><td colspan="7"><div style="text-align: center;" '
            f'class="calendar_month"><a href="./?month={prev:%Y%m}">&lt;&lt;</a> '
            f'{calendar.month_name[month]} {year} <a href="./?month={nxt:%Y%m}">&gt;&gt;</a></div>'
            f'</td></tr></table></div><a href="./?month=202001">x</a>')


class ParseCalendarTest(unittest.TestCase):
    def test_各月を読める(self):
        for y, m in ((2026, 11), (2026, 12), (2027, 1), (2027, 2), (2028, 2)):
            self.assertEqual(backfill.parse_calendar(page(y, m, {1, 15}), y, m),
                             {date(y, m, 1), date(y, m, 15)})

    def test_構造が変わったら例外(self):
        ok = page(2026, 12, {1, 2})
        broken = {
            "空": "", "エラーページ": "<html>maintenance</html>",
            "別の月": page(2026, 11, {1, 2}),
            "記事が1件もない": page(2026, 12, set()),
            "日付が足りない": ok.replace('<td class="cell">31</td>', ""),
            "日付の重複": ok.replace('<td class="cell">31</td>', '<td class="cell">30</td>'),
            "リンクの形が違う": ok.replace("?day=202612", "archive/202612"),
            "リンク先の日が違う": ok.replace("day=20261202", "day=20261203"),
            "知らないセル": ok.replace('<td class="cell">31</td>', '<td class="cell"><b>31</b></td>'),
            "見出しがない": ok.replace("December 2026", ""),
            "class が違う": ok.replace('class="calendar"', 'class="cal"'),
            "途中で切れた": ok[:len(ok) // 2],
            "2つある": ok + ok,
        }
        for name, html in broken.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                backfill.parse_calendar(html, 2026, 12)


class FakeWorld(unittest.TestCase):
    """Gist・公開カレンダー・投稿を偽物にして run_backfill を動かす。"""

    def setUp(self):
        self.files = {"memoryex-backfill.json": self.state()}
        all_days = [date(2026, 11, 20) + timedelta(days=i) for i in range(20)]
        self.record([d for d in all_days if d != MISSING])
        self.posted = {d for d in all_days if d != MISSING}
        self.fail_save = lambda n: False
        self.saves = 0
        self.urls = []
        self.sleeps = []
        self.publish = MagicMock(side_effect=self.submit)

    @staticmethod
    def state(days=None, since="2026-11-20", **over):
        return {"version": 1, "since": since, "last_date": "", "failures": 0,
                "days": days or {}, **over}

    def record(self, days):
        for d in days:
            f = self.files.setdefault(f"memoryex-daily-{d:%Y-%m}.json", {"version": 1, "days": {}})
            f["days"][d.isoformat()] = {"posts": [{"eid": "1"}], "metrics": {}}

    def submit(self, day, before_submit):
        before_submit()
        self.assertEqual(self.entry(day)["status"], "posting")  # 送信前に保存済み
        return "9"

    def entry(self, day=MISSING):
        return self.files["memoryex-backfill.json"]["days"].get(day.isoformat())

    def load(self, gist_id, token, name):
        return copy.deepcopy(self.files.get(name))

    def save(self, gist_id, token, name, value):
        self.assertEqual(name, "memoryex-backfill.json")  # ほかのファイルには書かない
        self.saves += 1
        if self.fail_save(self.saves):
            raise OSError("gist down")
        self.files[name] = copy.deepcopy(value)

    def urlopen(self, req, timeout=None):
        self.urls.append(req.full_url)
        self.assertTrue(self.sleeps and self.sleeps[-1] >= 10)
        self.assertEqual(len(self.sleeps), len(self.urls))
        y, m = int(req.full_url[-6:-2]), int(req.full_url[-2:])
        html = self.page(y, m)
        res = MagicMock()
        res.__enter__.return_value.read.return_value = html.encode("euc-jp")
        return res

    def page(self, y, m):
        return page(y, m, {d.day for d in self.posted if (d.year, d.month) == (y, m)})

    def run_it(self, now=NOW, target=TARGET, started=None):
        fake_dt = MagicMock(wraps=datetime)
        fake_dt.now.return_value = now
        self.notify = MagicMock()
        with patch.object(post, "datetime", fake_dt), \
             patch.multiple(post, GIST_ID="g", GIST_TOKEN="t", publish_day=self.publish,
                            notify_telegram_error=self.notify), \
             patch.object(post.time, "sleep", self.sleeps.append), \
             patch.object(backfill.gist_store, "load_json", self.load), \
             patch.object(backfill.gist_store, "save_json", self.save), \
             patch.object(backfill.urllib.request, "urlopen", self.urlopen), patch("builtins.print"):
            post.run_backfill(target, started or now)

    def not_published(self):
        self.publish.assert_not_called()


class DetectTest(FakeWorld):
    def test_欠落日を1日だけ補完する(self):
        self.record([])
        del self.files["memoryex-daily-2026-12.json"]["days"]["2026-12-07"]
        self.posted.discard(date(2026, 12, 7))
        self.run_it()
        self.assertEqual([c.args[0] for c in self.publish.call_args_list], [MISSING])
        self.assertEqual(self.entry(), {"status": "posted", "attempts": 1})
        self.notify.assert_not_called()

    def test_同じ暦日に再実行しても2件目は補完しない(self):
        del self.files["memoryex-daily-2026-12.json"]["days"]["2026-12-07"]
        self.posted.discard(date(2026, 12, 7))
        self.run_it()
        self.run_it()
        self.assertEqual(self.publish.call_count, 1)

    def test_全日に記録があればカレンダーを読まない(self):
        self.record([MISSING])
        self.run_it()
        self.assertEqual(self.urls, [])
        self.not_published()

    def test_記録がなくてもカレンダーにあれば欠落としない(self):
        self.posted.add(MISSING)
        self.run_it()
        self.not_published()
        self.assertIsNone(self.entry())

    def test_月をまたいで2件だけ読む(self):
        day = date(2026, 11, 29)
        self.record([MISSING])
        del self.files["memoryex-daily-2026-11.json"]["days"][day.isoformat()]
        self.posted.discard(day)
        self.run_it()
        self.assertEqual([u[-6:] for u in self.urls], ["202611", "202612"])
        self.assertEqual(self.publish.call_args.args[0], day)

    def test_年をまたぐ(self):
        self.files = {"memoryex-backfill.json": self.state()}
        days = [date(2026, 12, 18) + timedelta(days=i) for i in range(16)]
        gap = date(2026, 12, 31)
        self.record([d for d in days if d != gap])
        self.posted = {d for d in days if d != gap}
        self.run_it(now=datetime(2027, 1, 3, 7, tzinfo=JST), target=date(2027, 1, 2))
        self.assertEqual(self.publish.call_args.args[0], gap)

    def test_対象範囲(self):
        days = backfill.candidate_days("2026-11-01", TARGET, NOW.date())
        self.assertEqual((days[0], days[-1]), (date(2026, 11, 27), date(2026, 12, 8)))
        days = backfill.candidate_days("2026-12-07", TARGET, NOW.date())
        self.assertEqual(days, [date(2026, 12, 7), date(2026, 12, 8)])

    def test_導入前の欠落は補完しない(self):
        self.files["memoryex-backfill.json"] = self.state(since="2026-12-06")
        self.run_it()
        self.not_published()

    def test_初回は導入日を記録するだけ(self):
        del self.files["memoryex-backfill.json"]
        self.run_it()
        self.assertEqual(self.files["memoryex-backfill.json"]["since"], "2026-12-09")
        self.assertEqual(self.urls, [])
        self.not_published()

    def failed(self):
        self.not_published()
        self.assertEqual(self.files["memoryex-backfill.json"]["failures"], 1)
        self.notify.assert_not_called()

    def test_カレンダーの取得失敗なら補完しない(self):
        self.page = MagicMock(side_effect=OSError("down"))
        self.run_it()
        self.failed()

    def test_カレンダーの構造が変わったら補完しない(self):
        self.page = lambda y, m: page(y, m, {1, 9}).replace("?day=", "day/")
        self.run_it()
        self.failed()

    def test_月またぎの片方だけ読めないときも補完しない(self):
        del self.files["memoryex-daily-2026-11.json"]["days"]["2026-11-29"]
        good = self.page
        self.page = lambda y, m: good(y, m) if m == 11 else "<html></html>"
        self.run_it()
        self.failed()

    def test_今回の記事が未反映なら補完しない(self):
        self.posted.discard(TARGET)
        self.run_it()
        self.failed()

    def test_今回の日次記録がなければ補完しない(self):
        del self.files["memoryex-daily-2026-12.json"]["days"][TARGET.isoformat()]
        self.run_it()
        self.failed()
        self.assertEqual(self.urls, [])

    def test_前月の日次記録がなければ補完しない(self):
        del self.files["memoryex-daily-2026-11.json"]
        self.run_it()
        self.failed()

    def test_日次記録が壊れていれば補完しない(self):
        self.files["memoryex-daily-2026-12.json"] = {"version": 1, "days": {"2026-12-01": "x"}}
        self.run_it()
        self.failed()

    def test_確認の失敗は3回目に1度だけ通知する(self):
        self.page = MagicMock(side_effect=OSError("down"))
        counts = []
        for _ in range(5):
            self.run_it()
            counts.append(self.notify.call_count)
        self.assertEqual(counts, [0, 0, 1, 0, 0])

    def test_状態が壊れていれば補完も上書きもしない(self):
        for bad in ({}, [], self.state({"2026-12-05": {"status": "?", "attempts": 0}}),
                    self.state({"2026-12-05": None}), self.state(since="x"), self.state(failures="1")):
            with self.subTest(bad):
                self.files["memoryex-backfill.json"] = copy.deepcopy(bad)
                with self.assertRaises(RuntimeError):
                    self.run_it()
                self.assertEqual(self.files["memoryex-backfill.json"], bad)
        self.not_published()

    def test_残り時間が足りなければ補完しない(self):
        self.run_it(started=NOW - timedelta(minutes=120))
        self.not_published()
        self.assertEqual((self.urls, self.saves), ([], 0))
        self.run_it(started=NOW - timedelta(minutes=119))
        self.publish.assert_called_once()

    def test_制限時間の合計がジョブの上限に収まる(self):
        self.assertLess(post.BACKFILL_START_LIMIT + post.BACKFILL_TIME_LIMIT, timedelta(minutes=190))


class AttemptTest(FakeWorld):
    def next_day(self, n=1):
        now, target = NOW + timedelta(days=n), TARGET + timedelta(days=n)
        days = [TARGET + timedelta(days=i) for i in range(n + 1)]
        self.record(days)
        self.posted.update(days)
        self.run_it(now=now, target=target)

    def test_試行は2回までで打ち切りを1度だけ通知する(self):
        self.publish.side_effect = RuntimeError("Gemini 失敗")
        counts = []
        self.run_it()
        counts.append(self.notify.call_count)
        self.assertEqual(self.entry()["status"], "pending")
        for n in (1, 2, 3):
            self.next_day(n)
            counts.append(self.notify.call_count)
        self.assertEqual(self.publish.call_count, 2)
        self.assertEqual(counts, [0, 1, 0, 0])
        self.assertEqual(self.entry(), {"status": "gave_up", "attempts": 2})

    def test_試行中に強制終了しても回数に数える(self):
        self.files["memoryex-backfill.json"] = self.state({"2026-12-05": {"status": "pending", "attempts": 2}})
        self.run_it()
        self.not_published()
        self.notify.assert_called_once()
        self.assertEqual(self.entry()["status"], "gave_up")

    def test_材料不足なら1回で打ち切って通知する(self):
        self.publish.side_effect = backfill.ThinMaterial("材料がありません")
        self.run_it()
        self.assertEqual(self.entry(), {"status": "gave_up", "attempts": 1})
        self.notify.assert_called_once()

    def test_送信後に結果不明なら二度と投稿しない(self):
        for error in (post.FatalError("不明"), RuntimeError("未投稿のはず")):
            with self.subTest(error):
                self.setUp()

                def submit(day, before_submit):
                    before_submit()
                    raise error

                self.publish.side_effect = submit
                self.run_it()
                self.notify.assert_called_once()
                self.assertEqual(self.entry()["status"], "posting")
                self.next_day(1)
                self.notify.assert_not_called()
                self.assertEqual(self.publish.call_count, 1)

    def test_送信中に強制終了したら次回1度だけ通知する(self):
        self.files["memoryex-backfill.json"] = self.state({"2026-12-05": {"status": "posting", "attempts": 1}})
        self.run_it()
        self.notify.assert_called_once()
        self.next_day(1)
        self.notify.assert_not_called()
        self.not_published()

    def test_結果不明の日は後から記事が見つかれば投稿済みにする(self):
        self.files["memoryex-backfill.json"] = self.state({"2026-12-05": {"status": "posting", "attempts": 1}})
        self.posted.add(MISSING)
        self.run_it()
        self.notify.assert_not_called()
        self.assertEqual(self.entry()["status"], "posted")

    def test_試行の記録を保存できなければ補完しない(self):
        self.fail_save = lambda n: True
        with self.assertRaises(OSError):
            self.run_it()
        self.not_published()

    def test_送信直前の状態を保存できなければ送信しない(self):
        sent = []

        def submit(day, before_submit):
            before_submit()
            sent.append(day)

        self.publish.side_effect = submit
        self.fail_save = lambda n: n == 2
        self.run_it()
        self.assertEqual(sent, [])
        self.assertEqual(self.entry(), {"status": "pending", "attempts": 1})

    def test_投稿後の保存に失敗しても再投稿しない(self):
        self.fail_save = lambda n: n == 3
        self.run_it()
        self.assertEqual(self.entry()["status"], "posting")
        self.fail_save = lambda n: False
        self.next_day(1)
        self.assertEqual(self.publish.call_count, 1)

    def test_Geminiの設定は終了後に戻す(self):
        seen = []

        def submit(day, before_submit):
            seen.append((post._gemini_deadline, post._gemini_stop_on_429))
            raise RuntimeError("x")

        self.publish.side_effect = submit
        before = (post._gemini_deadline, post._gemini_stop_on_429)
        self.run_it()
        self.assertEqual(seen, [(NOW + timedelta(minutes=30), True)])
        self.assertEqual((post._gemini_deadline, post._gemini_stop_on_429), before)

    def test_古い状態は捨てる(self):
        state = self.state({"2026-10-01": {"status": "posted", "attempts": 1},
                            "2026-12-01": {"status": "posted", "attempts": 1}})
        backfill_saved = []
        with patch.object(backfill.gist_store, "save_json", lambda *a: backfill_saved.append(a[3])):
            backfill.save_state("g", "t", state, NOW.date())
        self.assertEqual(list(backfill_saved[0]["days"]), ["2026-12-01"])


class MainTest(unittest.TestCase):
    def run_main(self, env=None, backfill_error=None, **over):
        self.backfill = MagicMock(side_effect=backfill_error)
        mocks = dict(publish_day=MagicMock(return_value="1"), run_backfill=self.backfill,
                     post_to_jugem=MagicMock(return_value="1"), notify_telegram=MagicMock(),
                     notify_telegram_error=MagicMock())
        mocks.update(over)
        self.addCleanup(setattr, post, "_gemini_deadline", post._gemini_deadline)
        with patch.multiple(post, **mocks), patch("builtins.print"), \
             patch.object(post.time, "sleep"), \
             patch.dict(os.environ, {"TEST_MODE": "", "TARGET_DATE": "", **(env or {})}):
            post.main()
        return mocks

    def test_通常投稿の成功後に補完する(self):
        m = self.run_main()
        self.backfill.assert_called_once()
        self.assertEqual(self.backfill.call_args.args[0], m["publish_day"].call_args.args[0])

    def test_補完の失敗で通常投稿を失敗扱いにしない(self):
        for e in (RuntimeError("x"), post.FatalError("x"), OSError("x")):
            m = self.run_main(backfill_error=e)
            m["publish_day"].assert_called_once()
            m["notify_telegram_error"].assert_not_called()

    def test_手動の対象日指定では補完しない(self):
        self.run_main(env={"TARGET_DATE": "2026-11-28"})
        self.backfill.assert_not_called()

    def test_TEST_MODEでは補完しない(self):
        self.run_main(env={"TEST_MODE": "true"})
        self.backfill.assert_not_called()

    def test_FatalErrorでは補完しない(self):
        with self.assertRaises(post.FatalError):
            self.run_main(publish_day=MagicMock(side_effect=post.FatalError("x")))
        self.backfill.assert_not_called()

    def test_通常投稿の失敗では補完しない(self):
        with patch.object(post, "RETRY_WINDOW", timedelta(minutes=10)), self.assertRaises(RuntimeError):
            self.run_main(publish_day=MagicMock(side_effect=RuntimeError("x")))
        self.backfill.assert_not_called()


class PublishTest(unittest.TestCase):
    DAY = date(2026, 11, 5)

    def publish(self, memos=("メモの本文です",), stats=None, missing=(), **over):
        st = {"memo_count": len(memos), "location_count": 0} if stats is None else stats

        def today(d, stats):
            stats.update(st)
            return list(memos), [], [], [], d

        def empty(key):
            def f(*a, stats):
                stats[key] = 0
                return []
            return f

        self.m = dict(
            get_today_messages=MagicMock(side_effect=today), get_weather=MagicMock(return_value="晴れ"),
            get_github_activity=empty("github_count"), get_gcal_events=empty("event_count"),
            get_health_data=MagicMock(return_value={"steps": 1}), GHEALTH_REFRESH_TOKEN="r",
            GCAL_CLIENT_ID="a", GCAL_CLIENT_SECRET="b", GCAL_REFRESH_TOKEN="c", GITHUB_USERNAME="u",
            get_week_posts=MagicMock(return_value=[]), get_news_headlines=MagicMock(return_value=[]),
            format_with_gemini=MagicMock(return_value={
                "title": "題", "body": "<p>本文</p>", "coverage": {}}),
            post_to_jugem=MagicMock(return_value="77"), check_posted_date=MagicMock(),
            notify_telegram=MagicMock(), save_daily_record=MagicMock())
        self.m.update(over)
        with patch.multiple(post, **self.m), patch("builtins.print"), \
             patch.object(post.coverage, "find_missing", return_value=list(missing)):
            return post.publish_day(self.DAY, self.hook)

    hook = staticmethod(lambda: None)

    def test_補完記事の投稿(self):
        self.assertEqual(self.publish(), "77")
        call = self.m["post_to_jugem"].call_args
        self.assertTrue(call.args[1].startswith(f"<p>{post.BACKFILL_NOTE}</p>"))
        self.assertEqual(call.kwargs["post_at"], datetime(2026, 11, 5, 23, 59, tzinfo=JST))
        self.assertIs(call.kwargs["before_submit"], self.hook)
        self.assertEqual(self.m["save_daily_record"].call_args.args[0], self.DAY)
        self.assertTrue(self.m["notify_telegram"].call_args.args[0].startswith("【補完】2026-11-05"))
        self.assertTrue(self.m["format_with_gemini"].call_args.kwargs["backfilling"])

    def test_メモがなくても予定があればニュースなしで書く(self):
        def gcal(*a, stats):
            stats["event_count"] = 1
            return ["10:00 予定"]

        self.publish(memos=(), get_gcal_events=gcal)
        self.m["get_news_headlines"].assert_not_called()
        self.m["post_to_jugem"].assert_called_once()

    def test_天気と健康データだけなら材料不足(self):
        with self.assertRaises(backfill.ThinMaterial):
            self.publish(memos=())
        self.m["format_with_gemini"].assert_not_called()

    def test_取得失敗で空のときは材料不足としない(self):
        for over in ({"get_gcal_events": lambda *a, stats: []},
                     {"get_github_activity": lambda *a, stats: []},
                     {"stats": {"memo_count": 0, "location_count": 2}}):
            with self.subTest(over), self.assertRaises(RuntimeError) as c:
                self.publish(memos=(), **over)
            self.assertNotIsInstance(c.exception, backfill.ThinMaterial)

    def test_メモを正しく読めなければ投稿しない(self):
        with self.assertRaises(RuntimeError):
            self.publish(stats={})
        self.m["post_to_jugem"].assert_not_called()

    def test_再生成は1回まで(self):
        self.publish(missing=["メモ: x"])
        self.assertEqual(self.m["format_with_gemini"].call_count, 2)


class PromptTest(unittest.TestCase):
    def prompt(self, memos, backfilling):
        with patch.object(post, "_call_gemini", return_value='{"title":"a","body":"b"}') as g:
            post.format_with_gemini(memos, target_date=date(2026, 12, 5), backfilling=backfilling)
        return g.call_args.args[0]

    def test_メモ投稿がなかったと書かせない(self):
        p = self.prompt([], True)
        self.assertNotIn("メモ投稿がなかった", p)
        self.assertNotIn("【メモ】がないため", p)
        for memos in ([], ["メモ"]):
            self.assertIn("メモやその投稿の有無", self.prompt(memos, True))

    def test_通常の記事は変わらない(self):
        p = self.prompt([], False)
        self.assertIn("メモ投稿がなかった", p)
        self.assertNotIn("メモやその投稿の有無", p)


class SubmitTest(unittest.TestCase):
    FORM = '<form action="?mode=write"><select name="year"></select><select name="month"></select><select name="day"></select></form>'

    def submit(self, form, hook):
        self.posted = 0

        def opened(req, timeout=None):
            if req.get_method() == "POST":
                self.posted += 1
            res = MagicMock()
            res.__enter__.return_value = res
            res.read.return_value = form.encode()
            res.headers.get.return_value = "text/html; charset=utf-8"
            res.geturl.return_value = "https://x.jugem.cc/manage/?eid=9"
            return res

        opener = MagicMock()
        opener.open.side_effect = opened
        with patch.object(post, "jugem_login", return_value=(opener, "https://x.jugem.cc/manage/")), \
             patch.object(post, "_fetch_rss_eids", return_value=set()), patch("builtins.print"):
            return post.post_to_jugem("t", "b", post_at=datetime(2026, 12, 5, 23, 59, tzinfo=JST),
                                      before_submit=hook)

    def test_送信の前に呼ぶ(self):
        hook = MagicMock(side_effect=lambda: self.assertEqual(self.posted, 0))
        self.assertEqual(self.submit(self.FORM, hook), "9")
        hook.assert_called_once()
        self.assertEqual(self.posted, 1)

    def test_フックが失敗したら送信しない(self):
        with self.assertRaises(OSError):
            self.submit(self.FORM, MagicMock(side_effect=OSError("gist")))
        self.assertEqual(self.posted, 0)

    def test_日付を指定できないなら送信しない(self):
        hook = MagicMock()
        with self.assertRaises(RuntimeError):
            self.submit('<form action="?mode=write"></form>', hook)
        hook.assert_not_called()
        self.assertEqual(self.posted, 0)


class QuotaTest(unittest.TestCase):
    def test_補完中の429では別モデルを試さない(self):
        for stop, calls in ((True, 1), (False, len(post.GEMINI_MODELS))):
            err = lambda *a, **k: (_ for _ in ()).throw(
                urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO(b"")))
            with patch.object(post, "_gemini_stop_on_429", stop), patch("builtins.print"), \
                 patch.object(post, "_gemini_deadline", None), \
                 patch.object(post, "_urlopen_with_deadline", side_effect=err) as u:
                with self.assertRaises(RuntimeError):
                    post._call_gemini("p")
            self.assertEqual(u.call_count, calls)


if __name__ == "__main__":
    unittest.main()
