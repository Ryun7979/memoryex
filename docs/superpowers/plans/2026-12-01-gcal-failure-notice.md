# Calendar 取得失敗の通知 実装計画

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Calendar の取得に失敗した日に、投稿後に Telegram へ 1 回知らせ、原因を公開ログに安全な形で残す。

**Architecture:** `get_gcal_events` は取得だけを担い、引数・戻り値・`stats` の約束は変えない。失敗の判定は小さな関数に切り出し、`ensure_material` と通知で共用する。通知は `publish_day` の最後で行う。

**Tech Stack:** Python 3.12 標準ライブラリのみ、unittest。ローカルは `py`。

**Spec:** [2026-12-01-gcal-failure-notice-design.md](../specs/2026-12-01-gcal-failure-notice-design.md)

## Global Constraints

- 追加費用 0 円。Google API の呼び出しを増やさない。
- 変更するのは `post.py` と `tests/test_gcal_notice.py` だけ。既存テストとワークフローは変えない。
- ログに応答の本文、プロジェクト番号、カレンダー ID、認証情報を出さない。
- 通知で例外を外に出さない（再試行で二重投稿になる）。
- コミットとプッシュはユーザーが行う。

## Review Focus

1. エラー本文が JSON でない、または想定外の形 → 状態コードだけを出し、処理は続く（Task 1）
2. 理由コードの位置に ID や文章が入る → 出さない（Task 1）
3. 一部のカレンダーだけ失敗 → 取得できた予定で投稿し、通知する（Task 2）
4. 予定が 0 件の日 → 通知しない（Task 2）
5. 通知が例外を出す → 再投稿しない（Task 2）

---

### Task 0: 準備

- [ ] `git pull --ff-only`（手元の未追跡ファイルは `docs/` だけで、衝突しない）
- [ ] `git switch -c feat/gcal-failure-notice`
- [ ] `py -m unittest discover -s tests` の結果を基準として控える。失敗があれば、実装前に報告する

### Task 1: 原因をログに残す

**Files:** `post.py`（`_format_http_error` の直後に追加、`get_gcal_events` の `[WARN]` 3 か所を変更）、`tests/test_gcal_notice.py`

**Interfaces:** Produces `_gcal_error_reason(e: Exception) -> str`（例外を出さない）

- [ ] 失敗するテスト `GcalErrorReasonTest` を書く

| 入力 | 期待値 |
|---|---|
| 403、`{"error": {"errors": [{"reason": "accessNotConfigured"}], "status": "PERMISSION_DENIED"}}` | `403 accessNotConfigured` |
| 403、`{"error": {"details": [{"reason": "SERVICE_DISABLED"}], "errors": [{"reason": "forbidden"}]}}` | `403 SERVICE_DISABLED` |
| 403、`{"error": {"status": "PERMISSION_DENIED"}}` | `403 PERMISSION_DENIED` |
| 400、`{"error": "invalid_grant"}` | `400 invalid_grant` |
| 403、`{"error": {"errors": [{"reason": "project 123456"}]}}` | `403` |
| 500、本文 `<html>` ／ `[]` ／ `{"error": {"errors": "x", "details": [1]}}` | `500` |
| `TimeoutError("secret")` | `TimeoutError` |

- [ ] 同じテストファイルで、トークン／一覧／イベントの各失敗について、`get_gcal_events` の出力に理由コードが含まれ、応答本文の `message` に入れた `SECRET-123` が含まれないことを確かめる
- [ ] `py -m unittest tests.test_gcal_notice` → 失敗
- [ ] 実装する。理由コードは `details[].reason` → `errors[].reason` → `status`（`error` が文字列ならそれ自体）の順に見て、`[A-Za-z_]+` に完全一致する最初のものを使う
- [ ] 同じコマンド → 成功

### Task 2: 投稿後に通知する

**Files:** `post.py`（`ensure_material`、`publish_day` の `return post_id` の直前）、`tests/test_gcal_notice.py`

**Interfaces:** Produces
- `gcal_failed(stats: dict) -> bool`: `GCAL_*` が 3 つとも設定済みで、`stats` に `event_count` がない。`ensure_material` の同じ条件式もこれに置き換える
- `notify_gcal_failure(target_date, stats: dict) -> None`: 失敗なら `notify_telegram_error` を 1 回呼ぶ。例外は出さない

文面（固定）:

```
記事は投稿済みですが、{target_date} のカレンダーの予定を全部または一部取得できませんでした。原因は Actions のログを確認してください
```

- [ ] 失敗するテスト `GcalNoticeTest` を書く。`publish_day` を、Telegram・Gemini・JUGEM・Gist をすべてモックして実行する
  - `test_失敗したら投稿後に1回通知する`: トークン／一覧／一部カレンダーの失敗それぞれで `post_to_jugem` 1 回、`notify_telegram_error` 1 回。呼び出し順は投稿が先。文面が一致
  - `test_一部の失敗でも取得できた予定は使う`: `format_with_gemini` に渡る予定に、成功した分が含まれる
  - `test_成功なら0件でも通知しない`
  - `test_認証情報がなければ通知しない`
  - `test_投稿に失敗したら通知しない`
  - `test_補完でも通知する`
  - `test_通知が例外を出しても再投稿しない`: `main()` を通し、`notify_telegram_error` が `OSError` でも `post_to_jugem` は 1 回
- [ ] `py -m unittest tests.test_gcal_notice` → 失敗
- [ ] 実装する
- [ ] `py -m unittest discover -s tests` → すべて成功

### Task 3: ドライラン

**Files:** スクラッチパッドの `dryrun.py`（リポジトリに入れない）

- [ ] `dryrun.py` を書く。`git show origin/main:post.py` と作業ブランチの `post.py` を別モジュールとして読み込み、引数の対象日で `get_gcal_events` と `get_health_data` を呼ぶ
  - GET と、トークン取得・Health の dailyRollUp の POST だけを許し、宛先は `oauth2.googleapis.com` / `www.googleapis.com` / `health.googleapis.com` に限る。ほかの通信は例外にする
  - 標準出力は抑止し、一致の可否、件数、`event_count` の有無だけを出す。認証情報がない、または取得に失敗したときは「一致」とせず失敗で終わる
- [ ] 通信をモックした環境で、一致・不一致・取得失敗・禁止された宛先の 4 通りを確かめる
- [ ] ユーザーが自分のターミナルで認証情報を設定して実行する

### Task 4: 確認と反映

- [ ] `git diff origin/main --stat` が `post.py` とテストだけ（未追跡の docs を除く）であることを確かめ、差分を説明する
- [ ] ドライランの成功とユーザーの確認を待つ。main への反映、コミット、プッシュはユーザーが行う
