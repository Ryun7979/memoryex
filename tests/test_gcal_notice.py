"""カレンダー取得の失敗を、公開ログと Telegram で知らせる処理のテスト。"""

import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import date
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "JUGEM_USER", "JUGEM_PASS"):
    os.environ.setdefault(_k, "x")

import post

DAY = date(2026, 11, 28)
CALS = {"items": [{"id": "1", "accessRole": "owner"}, {"id": "2", "accessRole": "owner"}]}
EVENTS = {"items": [{"summary": "歯医者", "start": {"date": "2026-11-28"}}]}
EMPTY = {"items": []}


def http_error(code, body):
    raw = body if isinstance(body, str) else json.dumps(body)
    return urllib.error.HTTPError("https://x", code, "Forbidden", {}, io.BytesIO(raw.encode()))


def denied():
    return http_error(403, {"error": {"message": "SECRET-123",
                                      "errors": [{"reason": "accessNotConfigured"}]}})


def urlopen(*steps):
    """トークン取得 → カレンダー一覧 → 各カレンダーの予定、の順に応答を返す。"""
    it = iter(steps)

    def _open(*a, **k):
        s = next(it)
        if isinstance(s, Exception):
            raise s
        return io.BytesIO(json.dumps(s).encode())
    return patch.object(post.urllib.request, "urlopen", side_effect=_open)


TOKEN = {"access_token": "x"}


def failures():
    return {
        "トークン": [denied()],
        "一覧": [TOKEN, denied(), EVENTS],
        "一部": [TOKEN, CALS, EVENTS, denied()],
    }


class GcalErrorReasonTest(unittest.TestCase):
    def test_状態コードと理由コードだけを返す(self):
        cases = [
            (403, {"error": {"errors": [{"reason": "accessNotConfigured"}],
                             "status": "PERMISSION_DENIED"}}, "403 accessNotConfigured"),
            (403, {"error": {"details": [{"reason": "SERVICE_DISABLED"}],
                             "errors": [{"reason": "forbidden"}]}}, "403 SERVICE_DISABLED"),
            (403, {"error": {"status": "PERMISSION_DENIED"}}, "403 PERMISSION_DENIED"),
            (400, {"error": "invalid_grant"}, "400 invalid_grant"),
            (403, {"error": {"errors": [{"reason": "project 123456"}]}}, "403"),
            (500, "<html>", "500"),
            (500, [], "500"),
            (500, {"error": {"errors": "x", "details": [1]}}, "500"),
            (500, {"error": {"errors": [{"reason": "ok\n"}]}}, "500"),
        ]
        for code, body, want in cases:
            with self.subTest(body=body):
                self.assertEqual(post._gcal_error_reason(http_error(code, body)), want)

    def test_HTTP以外は型名だけを返す(self):
        self.assertEqual(post._gcal_error_reason(TimeoutError("secret")), "TimeoutError")

    def test_ログに理由は出るが応答の本文は出ない(self):
        for name, steps in failures().items():
            with self.subTest(name), urlopen(*steps), patch("builtins.print") as printed:
                post.get_gcal_events("a", "b", "c", DAY, stats={})
                out = str(printed.call_args_list)
                self.assertIn("403 accessNotConfigured", out)
                self.assertNotIn("SECRET-123", out)


class GcalNoticeTest(unittest.TestCase):
    def run_post(self, *steps, run=None, creds="x", **over):
        def today(d, stats):
            stats.update(memo_count=1, location_count=0)
            return ["メモ"], [], [], [], d

        order = MagicMock()
        order.post_to_jugem.return_value = "77"
        mocks = dict(
            get_today_messages=MagicMock(side_effect=today), get_weather=MagicMock(return_value=""),
            get_github_activity=MagicMock(return_value=[]),
            format_with_gemini=MagicMock(return_value={
                "title": "題", "body": "<p>本文</p>", "coverage": {}}),
            post_to_jugem=order.post_to_jugem, check_posted_date=MagicMock(),
            notify_telegram=MagicMock(), notify_telegram_error=order.notify,
            GCAL_CLIENT_ID=creds, GCAL_CLIENT_SECRET=creds, GCAL_REFRESH_TOKEN=creds,
            GHEALTH_REFRESH_TOKEN="", GIST_ID="", GIST_TOKEN="",
        )
        mocks.update(over)
        with patch.multiple(post, **mocks), urlopen(*steps), patch("builtins.print"), \
             patch.object(post.coverage, "find_missing", return_value=[]), \
             patch.object(post.time, "sleep", side_effect=AssertionError("30分待機に入った")), \
             patch.dict(os.environ, {"TEST_MODE": "", "TARGET_DATE": DAY.isoformat()}):
            (run or (lambda: post.publish_day(DAY)))()
        self.gemini = mocks["format_with_gemini"]
        return order

    def names(self, order):
        return [c[0] for c in order.mock_calls]

    def test_失敗したら投稿後に1回通知する(self):
        for name, steps in failures().items():
            with self.subTest(name):
                order = self.run_post(*steps)
                self.assertEqual(self.names(order), ["post_to_jugem", "notify"])
                order.notify.assert_called_once_with(
                    "記事は投稿済みですが、2026-11-28 のカレンダーの予定を全部または一部取得できませんでした。"
                    "原因は実行ログを確認してください")

    def test_一部の失敗でも取得できた予定は使う(self):
        self.run_post(*failures()["一部"])
        self.assertEqual(self.gemini.call_args.args[3], ["終日 歯医者"])

    def test_成功なら0件でも通知しない(self):
        for ev in (EVENTS, EMPTY):
            self.assertEqual(self.names(self.run_post(TOKEN, CALS, ev, EMPTY)), ["post_to_jugem"])

    def test_認証情報がなければ通知しない(self):
        self.assertEqual(self.names(self.run_post(creds="")), ["post_to_jugem"])

    def test_設定が空の項目は投稿通知に添える(self):
        cases = [
            ("", "", "カレンダーの予定、健康データ"),
            ("x", "", "健康データ"),
            ("", "x", "カレンダーの予定"),
            ("x", "x", None),
        ]
        for gcal, health, want in cases:
            with self.subTest(gcal=gcal, health=health), patch.multiple(
                    post, GCAL_CLIENT_ID=gcal, GCAL_CLIENT_SECRET=gcal, GCAL_REFRESH_TOKEN=gcal,
                    GHEALTH_CLIENT_ID=health, GHEALTH_CLIENT_SECRET=health,
                    GHEALTH_REFRESH_TOKEN=health):
                self.assertEqual(
                    post.unset_note(),
                    f"⚠️ 設定が空のため記事に載せていません: {want}" if want else "")

    def test_投稿通知に注意書きが渡る(self):
        sent = MagicMock()
        self.run_post(creds="", notify_telegram=sent)
        self.assertIn("カレンダーの予定", sent.call_args.kwargs["note"])

    def test_投稿に失敗したら通知しない(self):
        jugem = MagicMock(side_effect=RuntimeError("x"))
        notify = MagicMock()
        with self.assertRaises(RuntimeError):
            self.run_post(denied(), post_to_jugem=jugem, notify_telegram_error=notify)
        jugem.assert_called_once()
        notify.assert_not_called()

    def test_補完でも通知する(self):
        order = self.run_post(denied(), run=lambda: post.publish_day(DAY, MagicMock()))
        self.assertEqual(self.names(order), ["post_to_jugem", "notify"])

    def test_通知が例外を出しても再投稿しない(self):
        notify = MagicMock(side_effect=OSError("down"))
        order = self.run_post(denied(), run=post.main, notify_telegram_error=notify)
        notify.assert_called_once()
        order.post_to_jugem.assert_called_once()


if __name__ == "__main__":
    unittest.main()
