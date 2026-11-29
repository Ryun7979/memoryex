"""日次記録と写真 file_id 保存の単体テスト。ネットワークには接続しない。"""

import copy
import io
import json
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

for _k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "JUGEM_USER", "JUGEM_PASS"):
    os.environ.setdefault(_k, "dummy")

import collect
import daily_record
import gist_store
import post

NAME = "memoryex-daily-2026-11.json"
STATE = {"content": '{"offset": 5, "messages": []}'}


class FakeGist:
    """Gist API の代わり。files を保持し、PATCH されたファイルだけ書き換える。"""

    def __init__(self, files=None, **top):
        self.data = {"files": files or {}, **top}
        self.patches = []

    def request(self, url, token, method="GET", payload=None):
        if method == "PATCH":
            files = json.loads(payload)["files"]
            self.patches.append(files)
            self.data["files"].update(files)
        return copy.deepcopy(self.data)

    def use(self):
        return patch.object(gist_store, "_request", side_effect=self.request)

    def day(self, d="2026-11-28", name=NAME):
        return json.loads(self.data["files"][name]["content"])["days"][d]


def record(eid="1", d="2026-11-28", **metrics):
    return daily_record.build(d, eid, "題", "要約", "2026-11-29T00:20:00+09:00", metrics)


class SaveTest(unittest.TestCase):
    def test_新規作成で状態ファイルに触れない(self):
        g = FakeGist({gist_store.DEFAULT_FILENAME: dict(STATE)})
        with g.use():
            daily_record.save("g", "t", record(steps=100))
            state = gist_store.load_state("g", "t")
        self.assertEqual([list(p) for p in g.patches], [[NAME]])
        self.assertEqual(state["offset"], 5)
        self.assertEqual(g.day()["metrics"]["steps"], 100)

    def test_欠測は0でなくnull(self):
        m = record(memo_count=0)["metrics"]
        self.assertEqual(m["memo_count"], 0)
        self.assertIsNone(m["steps"])
        self.assertEqual(set(m), set(daily_record.METRIC_KEYS))

    def test_同じ日の複数記事は全件残し数値は1組(self):
        g = FakeGist()
        with g.use():
            daily_record.save("g", "t", record("1", steps=100, calories=2000))
            daily_record.save("g", "t", record("2", steps=150))
            daily_record.save("g", "t", record("2", steps=160))
        day = g.day()
        self.assertEqual([p["eid"] for p in day["posts"]], ["1", "2"])
        self.assertEqual(day["metrics"]["steps"], 160)
        self.assertEqual(day["metrics"]["calories"], 2000)

    def test_ほかの日と知らない項目を残す(self):
        g = FakeGist()
        with g.use():
            daily_record.save("g", "t", record(d="2026-11-28"))
            data = json.loads(g.data["files"][NAME]["content"])
            data["days"]["2026-11-28"]["future"] = 1
            g.data["files"][NAME]["content"] = json.dumps(data)
            daily_record.save("g", "t", record(d="2026-11-27"))
            daily_record.save("g", "t", record("9", d="2026-11-28"))
        self.assertEqual(g.day()["future"], 1)
        self.assertEqual(len(g.day("2026-11-27")["posts"]), 1)

    def test_正しく読めないときは書き込まない(self):
        bad = {
            "truncated": {"content": "{}", "truncated": True},
            "empty": {"content": ""},
            "broken": {"content": '{"days": {'},
            "list": {"content": "[]"},
            "no_days": {"content": '{"version": 1}'},
            "days_list": {"content": '{"version": 1, "days": []}'},
            "bad_day": {"content": '{"version": 1, "days": {"2026-11-01": null}}'},
            "other_version": {"content": '{"version": 2, "days": {}}'},
            "null_entry": None,
        }
        for label, entry in bad.items():
            with self.subTest(label):
                g = FakeGist({NAME: entry})
                with g.use(), self.assertRaises(RuntimeError):
                    daily_record.save("g", "t", record())
                self.assertEqual(g.patches, [])

    def test_ファイル一覧が不完全なら新規作成しない(self):
        for g in (FakeGist({"x": {}}, truncated=True), FakeGist()):
            if not g.data.get("truncated"):
                g.data = {}
            with g.use(), self.assertRaises(RuntimeError):
                daily_record.save("g", "t", record())
            self.assertEqual(g.patches, [])

    def test_1日分は1KB以内(self):
        rec = daily_record.build(
            "2026-11-28", "1234", "あ" * 20, "あ" * 110, "2026-11-29T00:20:00+09:00",
            {"steps": 12345, "sleep_minutes": 400, "distance_m": 12345, "calories": 2345,
             "active_minutes": 120, "exercises": [{"type": "Walking", "minutes": 30}],
             "weather": {"location": "Kyoto", "desc": "快晴", "max": 15.4, "min": 6.6},
             "movies": ["映画の題名"], "places": ["京都駅、下京区、京都市"], "location_count": 1,
             "memo_count": 20, "github_count": 10, "event_count": 5})
        size = len(json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode())
        self.assertLess(size, 1024)

    def test_要約は無ければ本文で代用し長さを抑える(self):
        self.assertEqual(daily_record.make_summary("短い 要約", "<p>本文</p>"), "短い 要約")
        for bad in (None, "", ["x"], 1):
            self.assertEqual(daily_record.make_summary(bad, "<p>本文&amp;続き</p>"), "本文&続き")
        self.assertEqual(len(daily_record.make_summary("あ" * 999, "")), daily_record.SUMMARY_MAX)


class MainTest(unittest.TestCase):
    def run_main(self, env=None, **over):
        def weather(loc, d, stats):
            stats["weather"] = {"location": "Kyoto", "desc": "晴れ", "max": 15.4, "min": 6.6}
            return "Kyoto: 晴れ"

        def today(d, stats):
            stats.update(memo_count=1, location_count=0)
            return ["メモ"], [], [], [{"title": "映画A", "overview": "x"}], d

        mocks = dict(
            get_today_messages=MagicMock(side_effect=today), get_weather=MagicMock(side_effect=weather),
            get_github_activity=MagicMock(return_value=[]),
            get_gcal_events=MagicMock(return_value=["10:00 秘密商事と打合せ"]),
            format_with_gemini=MagicMock(return_value={
                "title": "題", "body": "<p>これはメモの内容です</p>", "summary": "要約です",
                "coverage": {"M1": "これはメモの内容です"}}),
            post_to_jugem=MagicMock(return_value="77"), check_posted_date=MagicMock(),
            notify_telegram=MagicMock(), notify_telegram_error=MagicMock(),
            GIST_ID="g", GIST_TOKEN="t", GHEALTH_REFRESH_TOKEN="r",
            get_health_data=MagicMock(return_value={"steps": 1234, "distance_km": 1.2}),
        )
        mocks.update(over)
        with patch.multiple(post, **mocks), patch("builtins.print") as printed, \
             patch.object(post.time, "sleep", side_effect=AssertionError("30分待機に入った")), \
             patch.dict(os.environ, {"TEST_MODE": "", "TARGET_DATE": "2026-11-28", **(env or {})}):
            post.main()
        mocks["printed"] = "\n".join(str(c.args[0]) if c.args else "" for c in printed.call_args_list)
        return mocks

    def test_投稿後に整形前の値を保存する(self):
        g = FakeGist()
        with g.use():
            m = self.run_main()
        day = g.day()
        self.assertEqual(day["posts"][0]["eid"], "77")
        self.assertEqual(day["posts"][0]["summary"], "要約です")
        self.assertEqual(day["metrics"]["steps"], 1234)
        self.assertEqual(day["metrics"]["weather"]["max"], 15.4)
        self.assertEqual(day["metrics"]["movies"], ["映画A"])
        self.assertEqual(day["metrics"]["places"], [])
        # 取得の成否が分からない項目は 0 にしない
        for k in ("github_count", "event_count", "sleep_minutes", "distance_m"):
            self.assertIsNone(day["metrics"][k], k)
        self.assertNotIn("秘密商事", json.dumps(g.data, ensure_ascii=False))
        self.assertNotIn("要約です", m["printed"])

    def test_保存に失敗しても投稿は成功扱いで再投稿しない(self):
        for err in (OSError("gist down"), RuntimeError("broken"), post.FatalError("x")):
            with self.subTest(err=err), patch.object(gist_store, "_request", side_effect=err):
                m = self.run_main(notify_telegram_error=MagicMock(side_effect=OSError("notify down")))
            self.assertEqual(m["post_to_jugem"].call_count, 1)
            self.assertEqual(m["notify_telegram"].call_count, 1)
            self.assertEqual(m["notify_telegram_error"].call_count, 1)

    def test_壊れた記録を上書きしない(self):
        g = FakeGist({NAME: {"content": "{broken"}})
        with g.use():
            m = self.run_main()
        self.assertEqual(g.patches, [])
        self.assertEqual(m["post_to_jugem"].call_count, 1)

    def test_要約が無くても記事は作り直さない(self):
        g = FakeGist()
        with g.use():
            m = self.run_main(format_with_gemini=MagicMock(return_value={
                "title": "題", "body": "<p>これはメモの内容です</p>",
                "coverage": {"M1": "これはメモの内容です"}}),
                get_gcal_events=MagicMock(return_value=[]), get_health_data=MagicMock(return_value={}),
                get_today_messages=MagicMock(return_value=(["メモ"], [], [], [], date(2026, 11, 28))),
                get_weather=MagicMock(return_value=""))
        self.assertEqual(m["format_with_gemini"].call_count, 1)
        self.assertEqual(g.day()["posts"][0]["summary"], "これはメモの内容です")
        self.assertTrue(all(v is None for v in g.day()["metrics"].values()))

    def test_TEST_MODEでは記録しない(self):
        g = FakeGist()
        with g.use() as req:
            self.run_main(env={"TEST_MODE": "true"})
        req.assert_not_called()

    def test_投稿に失敗したら記録しない(self):
        g = FakeGist()
        with g.use() as req, self.assertRaises(post.FatalError):
            self.run_main(post_to_jugem=MagicMock(side_effect=post.FatalError("不明")))
        req.assert_not_called()


class StatsTest(unittest.TestCase):
    """取得元ごとに、成功時だけ値が入り、失敗時は何も書かれないこと。"""

    def urlopen(self, *steps):
        it = iter(steps)

        def _open(*a, **k):
            s = next(it)
            if isinstance(s, Exception):
                raise s
            return io.BytesIO(json.dumps(s).encode())
        return patch.object(post.urllib.request, "urlopen", side_effect=_open)

    def github(self, *steps, day=None):
        stats = {}
        with self.urlopen(*steps):
            post.get_github_activity("a", "", day or datetime.now(post.JST).date(), stats=stats)
        return stats

    def test_github(self):
        self.assertEqual(self.github([]), {"github_count": 0})
        self.assertEqual(self.github(OSError("down")), {})
        self.assertEqual(self.github([], day=date(2020, 1, 1)), {})
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        full = [{"created_at": now, "type": "WatchEvent"}] * 100
        self.assertEqual(self.github(full), {})

    def gcal(self, *steps):
        stats = {}
        with self.urlopen({"access_token": "x"}, *steps):
            post.get_gcal_events("a", "b", "c", date(2026, 11, 28), stats=stats)
        return stats

    def test_カレンダー(self):
        cals = {"items": [{"id": "1", "accessRole": "owner"}, {"id": "2", "accessRole": "owner"}]}
        ev = {"items": [{"summary": "x", "start": {"date": "2026-11-28"}}]}
        self.assertEqual(self.gcal(cals, ev, {"items": []}), {"event_count": 1})
        self.assertEqual(self.gcal(cals, ev, OSError("down")), {})
        self.assertEqual(self.gcal(OSError("down"), ev), {})

    def test_距離は丸める前のメートルで運動は分数(self):
        def rollup(token, kind, *a):
            return [{"v": 1}] if kind == "distance" else []

        def exercises(h, d, sessions):
            sessions.append({"type": "Walking", "minutes": 30})
            return ["Walking（30分）"]
        stats = {}
        with self.urlopen({"access_token": "x"}, OSError("sleep down")), \
             patch.object(post, "_health_rollup", side_effect=rollup), \
             patch.object(post, "_rollup_point_value", return_value=1_234_567), \
             patch.object(post, "_fetch_exercises", side_effect=exercises):
            h = post.get_health_data("a", "b", "c", date(2026, 11, 28), stats=stats)
        self.assertEqual(h, {"distance_km": 1.2, "exercises": ["Walking（30分）"]})
        self.assertEqual(stats, {"distance_m": 1235, "exercises": [{"type": "Walking", "minutes": 30}]})

    def test_運動の取得失敗は空リストにしない(self):
        stats = {}
        with self.urlopen({"access_token": "x"}, {}), \
             patch.object(post, "_health_rollup", side_effect=OSError("down")), \
             patch.object(post, "_fetch_exercises", side_effect=OSError("down")):
            post.get_health_data("a", "b", "c", date(2026, 11, 28), stats=stats)
        self.assertEqual(stats, {})


TODAY = datetime.now(post.JST).date()
NOON = int(datetime(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=post.JST).timestamp())


def photo_update(uid, mid, key="message", caption=None, group=None, fid="big", ts=NOON):
    msg = {"message_id": mid, "chat": {"id": 1}, "date": ts, "photo": [
        {"file_id": "s", "file_unique_id": "us", "width": 90, "height": 60},
        {"file_id": fid, "file_unique_id": "ub", "width": 1280, "height": 853, "file_size": 9},
        {"file_id": "m", "file_unique_id": "um", "width": 320, "height": 213}]}
    if caption:
        msg["caption"] = caption
    if group:
        msg["media_group_id"] = group
    return {"update_id": uid, key: msg}


def text_update(uid, mid, text):
    return {"update_id": uid, "message": {
        "message_id": mid, "chat": {"id": 1}, "date": NOON, "text": text}}


class PhotoTest(unittest.TestCase):
    def extract(self, *updates):
        return collect.extract_messages(list(updates), "1")

    def test_最大サイズの写真情報を残す(self):
        got = self.extract(photo_update(1, 1, group="grp"))
        self.assertEqual(got[0]["photo"], {
            "file_id": "big", "file_unique_id": "ub", "width": 1280, "height": 853,
            "media_group_id": "grp"})
        self.assertEqual(got[0]["text"], "")
        self.assertFalse(collect.is_memo(got[0]))

    def test_キャプション付きはメモでもある(self):
        got = self.extract(photo_update(1, 1, caption="ラーメン"))
        self.assertTrue(collect.is_memo(got[0]))
        self.assertIn("photo", got[0])

    def test_写真のないメモの形は変わらない(self):
        self.assertNotIn("photo", self.extract(text_update(1, 1, "a"))[0])

    def test_壊れた写真情報は捨てる(self):
        u = photo_update(1, 1)
        u["message"]["photo"] = [{"width": 1}]
        self.assertEqual(self.extract(u), [])

    def test_編集のマージ(self):
        old = self.extract(photo_update(1, 1), photo_update(2, 2, group="g"), photo_update(3, 3, group="g"))
        new = self.extract(photo_update(4, 1, key="edited_message", caption="追記", fid="new"))
        got = {m["message_id"]: m for m in collect.merge_messages(old, new, TODAY)}
        self.assertEqual(len(got), 3)
        self.assertEqual((got[1]["text"], got[1]["photo"]["file_id"]), ("追記", "new"))
        self.assertEqual(got[3]["photo"]["media_group_id"], "g")

    def test_14日で消える(self):
        item = self.extract(photo_update(1, 1))
        kept = TODAY + timedelta(days=collect.KEEP_DAYS - 1)
        self.assertEqual(len(collect.merge_messages(item, [], kept)), 1)
        self.assertEqual(collect.merge_messages(item, [], kept + timedelta(days=1)), [])

    def test_状態ファイルへの保存で写真情報が落ちない(self):
        g = FakeGist()
        with g.use(), patch.object(collect, "fetch_updates", return_value=[photo_update(1, 1)]), \
             patch("builtins.print"):
            collect.collect_once("t", "1", "g", "t")
            state = gist_store.load_state("g", "t")
        self.assertEqual(state["messages"][0]["photo"]["file_id"], "big")

    def run_post(self, updates):
        """収集から読み出しまでを通し、(戻り値, ログ, 記録用の値) を返す。"""
        stats, g = {}, FakeGist()
        with g.use(), patch.object(collect, "fetch_updates", return_value=updates), \
             patch.object(post, "GIST_ID", "g"), patch.object(post, "GIST_TOKEN", "t"), \
             patch.object(post, "TELEGRAM_CHAT_ID", "1"), \
             patch.object(post.inbox, "load_messages", return_value=[]), \
             patch("builtins.print") as printed:
            out = post.get_today_messages(TODAY, stats=stats)
        log = [c.args[0] for c in printed.call_args_list
               if "更新" not in c.args[0] and "offset" not in c.args[0]]
        return out, log, stats

    def test_写真だけのメッセージは記事の材料に影響しない(self):
        memo = [text_update(1, 1, "散歩")]
        photos = [photo_update(2, 2), photo_update(3, 3, group="g")]
        self.assertEqual(self.run_post(memo + photos), self.run_post(memo))
        # 写真しかない日は、従来どおりメモなしの日として扱う
        self.assertEqual(self.run_post(photos), self.run_post([]))
        self.assertEqual(self.run_post(photos)[2], {"memo_count": 0, "location_count": 0})

    def test_Telegram直読みでも影響せず件数は記録しない(self):
        stats = {}
        with patch.object(post, "GIST_ID", ""), patch.object(post, "TELEGRAM_CHAT_ID", "1"), \
             patch.object(collect, "fetch_updates", return_value=[photo_update(1, 1)]), \
             patch.object(post.inbox, "load_messages", return_value=[]), patch("builtins.print"):
            out = post.get_today_messages(TODAY, stats=stats)
        self.assertEqual(out[0], [])
        self.assertNotIn("memo_count", stats)

    def test_保持期間を過ぎた日の件数は記録しない(self):
        stats = {}
        with patch.object(post, "_load_collected_messages", return_value=[]), \
             patch.object(post.inbox, "load_messages", return_value=[]), patch("builtins.print"):
            post.get_today_messages(TODAY - timedelta(days=collect.KEEP_DAYS), stats=stats)
        self.assertEqual(stats, {})

    def test_file_idをログに出さない(self):
        _, log, _ = self.run_post([photo_update(1, 1, fid="SECRET_FILE_ID")])
        self.assertNotIn("SECRET_FILE_ID", "\n".join(log))


if __name__ == "__main__":
    unittest.main()
