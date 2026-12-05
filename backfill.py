"""記事のない日の検知と、補完の進み具合の管理。記事の生成・投稿は post.py が行う。

状態は Secret Gist の memoryex-backfill.json に残す。
  {"version", "since", "last_date", "failures", "days": {日付: {"status", "attempts", ...}}}
status:
  pending  試行を始めた（まだ投稿は送信していない）
  posting  投稿を送信する直前に記録。結果が不明なまま終わってもこのまま残り、二度と投稿しない
  posted   投稿済み
  gave_up  打ち切り
"""

import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import daily_record
import gist_store

FILENAME = "memoryex-backfill.json"
VERSION = 1
MAX_ATTEMPTS = 2
WINDOW_DAYS = 13      # メモの保持（collect.KEEP_DAYS = 14日）に収まる範囲
KEEP_STATE_DAYS = 60
NOTIFY_FAILURES = 3   # 確認の失敗がこの回数続いたら1度だけ通知する

PENDING, POSTING, POSTED, GAVE_UP = "pending", "posting", "posted", "gave_up"
_STATUSES = (PENDING, POSTING, POSTED, GAVE_UP)
JST = timezone(timedelta(hours=9))


class ThinMaterial(RuntimeError):
    """記事にする材料がほとんどない。"""


# ── 状態 ────────────────────────────────────────────────

def load_state(gist_id: str, token: str):
    """状態を読む。まだ無ければ None。壊れていれば例外（空で上書きしないため）。"""
    state = gist_store.load_json(gist_id, token, FILENAME)
    if state is None:
        return None
    try:
        ok = (state["version"] == VERSION and isinstance(state["failures"], int)
              and isinstance(state["last_date"], str))
        date.fromisoformat(state["since"])
        for day, entry in state["days"].items():
            date.fromisoformat(day)
            ok = ok and entry["status"] in _STATUSES and isinstance(entry["attempts"], int)
    except (KeyError, TypeError, AttributeError, ValueError):
        ok = False
    if not ok:
        raise RuntimeError(f"Gist の {FILENAME} が想定した形式ではありません")
    return state


def new_state(since) -> dict:
    return {"version": VERSION, "since": since.isoformat(), "last_date": "",
            "failures": 0, "days": {}}


def save_state(gist_id: str, token: str, state: dict, today) -> None:
    limit = (today - timedelta(days=KEEP_STATE_DAYS)).isoformat()
    state["days"] = {d: e for d, e in sorted(state["days"].items()) if d >= limit}
    gist_store.save_json(gist_id, token, FILENAME, state)


def candidate_days(since: str, target_date, today) -> list:
    """補完の対象になり得る日を古い順に返す。今回の対象日以降（進行中の日）は含めない。"""
    d = max(date.fromisoformat(since), today - timedelta(days=WINDOW_DAYS))
    days = []
    while d < target_date:
        days.append(d)
        d += timedelta(days=1)
    return days


# ── 検知 ────────────────────────────────────────────────

def parse_rss(raw: bytes) -> set:
    """ブログの RSS から、記事のある日（JST）を返す。

    記事が1件もない、または日付を読めない記事が1件でもあれば例外にする。
    読めなかった記事の日を欠落と取り違えないため。
    """
    items = ET.fromstring(raw).findall(".//{*}item")
    if not items:
        raise RuntimeError("ブログの RSS に記事がありません")
    days = set()
    for item in items:
        text = (item.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip()
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = None
        if dt is None or dt.tzinfo is None:
            raise RuntimeError(f"ブログの RSS の記事の日付を読めません: {text!r}")
        days.add(dt.astimezone(JST).date())
    return days


def fetch_rss(base_url: str) -> set:
    # 月別ページ（?month=）は GitHub Actions からだと 404 になるため RSS を使う
    req = urllib.request.Request(f"{base_url}/?mode=rss", headers={"User-Agent": "memoryex/1.0"})
    with urllib.request.urlopen(req, timeout=20) as res:
        return parse_rss(res.read())


def _months(days) -> list:
    return sorted({(d.year, d.month) for d in days})


def recorded_days(gist_id: str, token: str, days) -> set:
    """日次記録に記事が残っている日。月別ファイルが無い・壊れているときは例外。"""
    found = set()
    for year, month in _months(days):
        name = daily_record.filename(f"{year}-{month:02d}")
        data = daily_record.load(gist_id, token, name)
        if data is None:
            raise RuntimeError(f"日次記録 {name} がありません")
        found |= {date.fromisoformat(d) for d, rec in data["days"].items() if rec["posts"]}
    return found


def find_days_without_post(candidates, target_date, state, gist_id, token, base_url, sleep) -> list:
    """記事がないと、日次記録とブログの RSS の両方で確かめられた日を古い順に返す。

    どちらかを確認できなければ例外。たった今投稿した target_date が両方に載っていることも
    条件にし、保存の失敗や反映の遅れを欠落と取り違えないようにする。
    記事が見つかった日は state にも反映する（保存は呼び出し側）。
    """
    if not candidates:
        return []
    recorded = recorded_days(gist_id, token, [*candidates, target_date])
    if target_date not in recorded:
        raise RuntimeError(f"今回の対象日 {target_date} が日次記録にありません")

    def settle(days, posted):
        for d in days:
            entry = state["days"].get(d.isoformat())
            if d in posted and entry:
                entry["status"] = POSTED

    def is_open(d):
        entry = state["days"].get(d.isoformat(), {})
        return not (entry.get("status") in (POSTED, GAVE_UP)
                    or (entry.get("status") == POSTING and entry.get("notified")))

    settle(candidates, recorded)
    left = [d for d in candidates if d not in recorded and is_open(d)]
    if not left:
        return []
    sleep(10)  # robots.txt の Crawl-delay
    feed = fetch_rss(base_url)
    if target_date not in feed:
        raise RuntimeError(f"今回の対象日 {target_date} がブログの RSS に反映されていません")
    # RSS は新しい記事から一定件数だけ。最も古い候補日まで届いていなければ、載っていない日を欠落と判断できない
    if min(feed) > left[0]:
        raise RuntimeError(f"ブログの RSS が {left[0]} まで届いていません（最も古い記事は {min(feed)}）")
    settle(left, feed)
    return [d for d in left if d not in feed]
