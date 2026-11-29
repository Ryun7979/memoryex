"""inbox の単体テスト。ネットワークには接続しない。"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# post.py はモジュール読み込み時に複数の環境変数を要求するため、import 前に
# ダミー値を設定する（実際の API キーは不要）。
os.environ.setdefault("TELEGRAM_TOKEN", "dummy")
os.environ.setdefault("TELEGRAM_CHAT_ID", "dummy")
os.environ.setdefault("GEMINI_API_KEY", "dummy")
os.environ.setdefault("JUGEM_USER", "dummy")
os.environ.setdefault("JUGEM_PASS", "dummy")

import inbox
import post

JST = timezone(timedelta(hours=9))


def ts_of(y, m, d, hh=12, mm=0) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=JST).timestamp())


class InboxDirTestCase(unittest.TestCase):
    """一時ディレクトリを inbox として使う。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def write(self, name, content):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(content, str):
                f.write(content)
            else:
                json.dump(content, f, ensure_ascii=False)
        return path

    def load(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            msgs = inbox.load_messages(self.dir)
        return msgs, buf.getvalue()


class LoadMessagesTest(InboxDirTestCase):

    def test_ディレクトリが無ければ空(self):
        self.assertEqual(inbox.load_messages(os.path.join(self.dir, "none")), [])

    def test_空のディレクトリなら空(self):
        msgs, _ = self.load()
        self.assertEqual(msgs, [])

    def test_メモを読み込む(self):
        self.write("2026-11-19.json", [
            {"ts": ts_of(2026, 11, 19, 9), "date": "2026-11-19", "text": "朝の散歩"},
        ])
        msgs, _ = self.load()
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], "朝の散歩")
        self.assertEqual(msgs[0]["ts"], ts_of(2026, 11, 19, 9))
        self.assertEqual(msgs[0]["date"], "2026-11-19")

    def test_tsが無ければその日付の12時JSTで補う(self):
        self.write("2026-11-19.json", [{"date": "2026-11-19", "text": "メモ"}])
        msgs, _ = self.load()
        self.assertEqual(msgs[0]["ts"], ts_of(2026, 11, 19, 12))

    def test_dateも無ければファイル名の日付で補う(self):
        self.write("2026-11-18.json", [{"text": "メモ"}])
        msgs, _ = self.load()
        self.assertEqual(msgs[0]["date"], "2026-11-18")
        self.assertEqual(msgs[0]["ts"], ts_of(2026, 11, 18, 12))

    def test_位置情報を活かす(self):
        loc = {"lat": 35.68, "lon": 139.76}
        self.write("2026-11-19.json", [{"date": "2026-11-19", "text": "", "location": loc}])
        msgs, _ = self.load()
        self.assertEqual(msgs[0]["location"], loc)

    def test_不正な位置情報は無視して本文は残す(self):
        self.write("2026-11-19.json", [
            {"date": "2026-11-19", "text": "メモ", "location": {"lat": "x"}},
        ])
        msgs, out = self.load()
        self.assertEqual(msgs[0]["text"], "メモ")
        self.assertNotIn("location", msgs[0])
        self.assertIn("[WARN]", out)

    def test_本文も位置情報も無い要素は捨てる(self):
        self.write("2026-11-19.json", [{"date": "2026-11-19"}, "文字列", {"text": "残る"}])
        msgs, _ = self.load()
        self.assertEqual([m["text"] for m in msgs], ["残る"])

    def test_壊れたJSONは警告してそのファイルだけスキップ(self):
        self.write("2026-11-18.json", "[{\"text\": \"壊れ")
        self.write("2026-11-19.json", [{"date": "2026-11-19", "text": "正常"}])
        msgs, out = self.load()
        self.assertEqual([m["text"] for m in msgs], ["正常"])
        self.assertIn("[WARN]", out)
        self.assertIn("2026-11-18.json", out)

    def test_配列でないJSONはスキップ(self):
        self.write("2026-11-19.json", {"text": "オブジェクト"})
        msgs, out = self.load()
        self.assertEqual(msgs, [])
        self.assertIn("[WARN]", out)

    def test_日付名でないファイルは無視する(self):
        self.write("memo.json", [{"text": "対象外"}])
        self.write("2026-11-19.txt", "対象外")
        msgs, _ = self.load()
        self.assertEqual(msgs, [])

    def test_複数ファイルをts昇順で返す(self):
        self.write("2026-11-19.json", [
            {"ts": ts_of(2026, 11, 19, 15), "text": "c"},
            {"ts": ts_of(2026, 11, 19, 8), "text": "b"},
        ])
        self.write("2026-11-18.json", [{"ts": ts_of(2026, 11, 18, 23, 30), "text": "a"}])
        msgs, _ = self.load()
        self.assertEqual([m["text"] for m in msgs], ["a", "b", "c"])

    def test_何度読んでも結果が変わらずファイルも残る(self):
        path = self.write("2026-11-19.json", [{"date": "2026-11-19", "text": "メモ"}])
        with open(path, encoding="utf-8") as f:
            before = f.read()
        first, _ = self.load()
        second, _ = self.load()
        self.assertEqual(first, second)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)


class MergeTest(unittest.TestCase):

    def test_ts昇順でマージする(self):
        a = [{"ts": 1, "text": "a1"}, {"ts": 5, "text": "a5"}]
        b = [{"ts": 3, "text": "b3"}]
        self.assertEqual([m["text"] for m in inbox.merge(a, b)], ["a1", "b3", "a5"])

    def test_同じtsは引数順を保つ(self):
        a = [{"ts": 1, "text": "gist"}]
        b = [{"ts": 1, "text": "inbox"}]
        self.assertEqual([m["text"] for m in inbox.merge(a, b)], ["gist", "inbox"])

    def test_元のリストを変更しない(self):
        a = [{"ts": 2}, {"ts": 1}]
        inbox.merge(a)
        self.assertEqual([m["ts"] for m in a], [2, 1])


class _FixedDatetime(datetime):
    """get_today_messages() の「現在時刻」を固定する。"""
    fixed_now = datetime(2026, 11, 19, 23, 0, tzinfo=JST)

    @classmethod
    def now(cls, tz=None):
        return cls.fixed_now.astimezone(tz) if tz else cls.fixed_now


class GetTodayMessagesWithInboxTest(InboxDirTestCase):
    """inbox/2026-11-19.json のメモが Telegram 由来と一緒に ts 順で返ることを確認する。"""

    def run_get_today(self, telegram_messages, inbox_dir=None):
        with patch.object(post, "datetime", _FixedDatetime), \
             patch.object(post, "INBOX_DIR", inbox_dir or self.dir), \
             patch.object(post, "_fetch_blog_posts",
                          lambda *a, **k: [{"date": "2026-11-18"}]), \
             patch.object(post, "_load_collected_messages",
                          lambda target_date, stats=None: list(telegram_messages)), \
             patch.object(post, "fetch_url_summary",
                          lambda u: {"title": "T", "description": "D", "url": u}), \
             patch.object(post, "reverse_geocode", lambda lat, lon: f"{lat},{lon}"), \
             patch.object(post, "fetch_movie_info", lambda t: {"title": t}), \
             redirect_stdout(io.StringIO()):
            return post.get_today_messages()

    TELEGRAM = [
        {"update_id": 1, "message_id": 1, "ts": ts_of(2026, 11, 18, 10),
         "date": "2026-11-18", "text": "前日の昼（対象外）"},
        {"update_id": 2, "message_id": 2, "ts": ts_of(2026, 11, 19, 9),
         "date": "2026-11-19", "text": "TG 朝"},
        {"update_id": 3, "message_id": 3, "ts": ts_of(2026, 11, 19, 18),
         "date": "2026-11-19", "text": "TG 夕方"},
    ]

    def test_inboxのメモがTelegram由来と一緒にts順で返る(self):
        self.write("2026-11-19.json", [
            {"date": "2026-11-19", "text": "inbox 昼（ts補完）"},
            {"ts": ts_of(2026, 11, 19, 7), "date": "2026-11-19",
             "text": "映画 ショーシャンクの空に\nhttps://example.com/a",
             "location": {"lat": 35.0, "lon": 135.0}},
        ])
        messages, urls, locations, movies, target_date = self.run_get_today(self.TELEGRAM)
        self.assertEqual(target_date, date(2026, 11, 19))
        self.assertEqual(messages, [
            "映画 ショーシャンクの空に\nhttps://example.com/a",
            "TG 朝",
            "inbox 昼（ts補完）",
            "TG 夕方",
        ])
        # URL 抽出・位置情報・映画メモも inbox 由来に効く
        self.assertEqual([u["url"] for u in urls], ["https://example.com/a"])
        self.assertEqual(locations, ["35.0,135.0"])
        self.assertEqual(movies, [{"title": "ショーシャンクの空に"}])

    def test_対象日の0時から24時のinboxメモだけが対象(self):
        self.write("2026-11-18.json", [
            {"date": "2026-11-18", "text": "前日の昼（対象外）"},
            {"ts": ts_of(2026, 11, 18, 23, 30), "text": "前日23時台（対象外）"},
        ])
        self.write("2026-11-19.json", [
            {"ts": ts_of(2026, 11, 19, 0, 0), "text": "当日0時（対象）"},
            {"ts": ts_of(2026, 11, 19, 23, 59), "text": "当日23時台（対象）"},
        ])
        messages, *_ = self.run_get_today([])
        self.assertEqual(messages, ["当日0時（対象）", "当日23時台（対象）"])

    def test_inboxが無ければ従来通り(self):
        missing = os.path.join(self.dir, "missing")
        messages, *_ = self.run_get_today(self.TELEGRAM, inbox_dir=missing)
        self.assertEqual(messages, ["TG 朝", "TG 夕方"])

    def test_再実行しても結果が変わらない(self):
        self.write("2026-11-19.json", [{"date": "2026-11-19", "text": "inbox"}])
        first = self.run_get_today(self.TELEGRAM)
        second = self.run_get_today(self.TELEGRAM)
        self.assertEqual(first, second)

    def test_翌日に遅れて起動しても前日分を対象にし翌日のメモは混ぜない(self):
        late = [*self.TELEGRAM,
                {"update_id": 4, "message_id": 4, "ts": ts_of(2026, 11, 20, 8),
                 "date": "2026-11-20", "text": "翌朝のメモ（対象外）"}]
        _FixedDatetime.fixed_now = datetime(2026, 11, 20, 13, 0, tzinfo=JST)
        try:
            messages, *_, target_date = self.run_get_today(late)
        finally:
            _FixedDatetime.fixed_now = datetime(2026, 11, 19, 23, 0, tzinfo=JST)
        self.assertEqual(target_date, date(2026, 11, 19))
        self.assertEqual(messages, ["TG 朝", "TG 夕方"])


class ResolveTargetDateTest(unittest.TestCase):
    def test_夜の起動は当日(self):
        self.assertEqual(post.resolve_target_date(datetime(2026, 11, 27, 23, 0, tzinfo=JST)),
                         date(2026, 11, 27))

    def test_翌朝や昼に遅れた起動は前日(self):
        for h in (0, 7, 13, 17):
            self.assertEqual(post.resolve_target_date(datetime(2026, 11, 28, h, 0, tzinfo=JST)),
                             date(2026, 11, 27))

    def test_18時以降は当日(self):
        self.assertEqual(post.resolve_target_date(datetime(2026, 11, 28, 18, 0, tzinfo=JST)),
                         date(2026, 11, 28))

    def test_指定があればそれを優先(self):
        self.assertEqual(
            post.resolve_target_date(datetime(2026, 11, 28, 1, 0, tzinfo=JST), "2026-11-20"),
            date(2026, 11, 20))


class BlogPostDatetimeTest(unittest.TestCase):
    def test_対象日が終わった後なら対象日の23時59分(self):
        got = post.blog_post_datetime(date(2026, 11, 27), datetime(2026, 11, 28, 9, 30, 12, tzinfo=JST))
        self.assertEqual(got, datetime(2026, 11, 27, 23, 59, tzinfo=JST))

    def test_対象日中なら現在時刻で未来日時にしない(self):
        got = post.blog_post_datetime(date(2026, 11, 27), datetime(2026, 11, 27, 20, 5, 40, tzinfo=JST))
        self.assertEqual(got, datetime(2026, 11, 27, 20, 5, tzinfo=JST))


class FindDateFieldsTest(unittest.TestCase):
    def test_年月日時分を見つける(self):
        names = ["csrf_token", "title", "description", "year", "month", "day", "hour", "minute", "state"]
        self.assertEqual(post.find_date_fields(names), {
            "year": "year", "month": "month", "day": "day", "hour": "hour", "minute": "minute"})

    def test_接頭辞付きの項目名にも対応(self):
        names = ["entry_year", "entry_mon", "entry_day", "entry_hour", "entry_min"]
        self.assertEqual(post.find_date_fields(names), {
            "year": "entry_year", "month": "entry_mon", "day": "entry_day",
            "hour": "entry_hour", "minute": "entry_min"})

    def test_無関係な項目に誤反応しない(self):
        names = ["admin_id", "mode", "comment", "today_flag", "category_id"]
        self.assertEqual(post.find_date_fields(names), {})

    def test_年月日が揃わなければ使わない(self):
        self.assertEqual(post.find_date_fields(["year", "month", "hour"]), {})


class PostedDateTest(unittest.TestCase):
    RSS = """<?xml version="1.0" encoding="utf-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
  xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<item><title>同じ題名</title><link>https://nadaryu.jugem.cc/?eid=3870</link>
<dc:date>2026-11-28T08:28:13+09:00</dc:date></item>
<item><title>同じ題名</title><link>https://nadaryu.jugem.cc/?eid=3868</link>
<dc:date>2026-11-27T22:53:30+09:00</dc:date></item>
</rdf:RDF>""".encode("utf-8")

    def _check(self, post_id):
        with mock.patch.object(post.urllib.request, "urlopen") as urlopen, \
             mock.patch.object(post, "notify_telegram_error") as notify_error:
            urlopen.return_value.__enter__.return_value.read.return_value = self.RSS
            post.check_posted_date(post_id, "同じ題名", date(2026, 11, 27))
        return notify_error

    def test_同じ題名の別記事があってもずれを検知する(self):
        self._check("3870").assert_called_once()

    def test_日付が一致していれば通知しない(self):
        self._check("3868").assert_not_called()


class SetDateTest(unittest.TestCase):
    def test_日時欄を送りset_dateは0にする(self):
        form = ('<meta charset="utf-8"><form action="?mode=write">'
                + "".join(f'<input type="text" name="{n}" value="x">'
                          for n in ("year", "month", "day", "hour", "minute"))
                + "</form>")
        form_res, done_res = mock.MagicMock(), mock.MagicMock()
        for res, body, url in ((form_res, form, "https://x.jugem.cc/manage/?mode=entry"),
                               (done_res, "", "https://x.jugem.cc/manage/?eid=1")):
            res.__enter__.return_value.read.return_value = body.encode()
            res.__enter__.return_value.geturl.return_value = url
            res.__enter__.return_value.headers.get.return_value = "text/html; charset=utf-8"
        opener = mock.MagicMock()
        opener.open.side_effect = [form_res, done_res]
        with mock.patch.object(post, "jugem_login", return_value=(opener, "https://x.jugem.cc/manage/")), \
             mock.patch.object(post, "_fetch_rss_eids", return_value=set()):
            post.post_to_jugem("t", "b", post_at=datetime(2026, 11, 28, 23, 59, tzinfo=JST))
        sent = dict(post.urllib.parse.parse_qsl(opener.open.call_args_list[1].args[0].data.decode()))
        self.assertEqual(sent["set_date"], "0")
        self.assertEqual([sent[k] for k in ("year", "month", "day", "hour", "minute")],
                         ["2026", "11", "28", "23", "59"])


if __name__ == "__main__":
    unittest.main()
