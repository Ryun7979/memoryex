"""投稿した日の記録（投稿台帳と集計用の数値）を Secret Gist に月別ファイルで残す。

1日1レコード。記事は posts に eid ごとに全件残し、数値は日単位で metrics に1組だけ持つ。
集計は metrics を日ごとに1回読めばよく、同じ日に複数記事があっても二重計上にならない。
metrics の None（JSON の null）は「取得できなかった」で、0 や空リストとは区別する。

Gist は URL を知る人なら読めるため、メモ原文・座標・URL・予定名は入れない。
"""

import html
import re

import gist_store

VERSION = 1
SUMMARY_MAX = 200

# metrics の項目。取得できなかったものは None になる
METRIC_KEYS = (
    "steps",           # 歩
    "sleep_minutes",   # 分
    "distance_m",      # メートル
    "calories",        # kcal
    "active_minutes",  # 分
    "exercises",       # [{"type", "minutes"}]
    "weather",         # {"location", "desc", "max", "min"}
    "movies",          # 題名のリスト
    "places",          # 場所名のリスト
    "location_count",  # 位置情報の件数（場所名にできなかったものも含む）
    "memo_count",
    "github_count",    # 公開分しか取れなかった場合はその件数
    "event_count",     # カレンダーの予定（映画の予定も含む）
)


def filename(date_iso: str) -> str:
    return f"memoryex-daily-{date_iso[:7]}.json"


def make_summary(summary, body: str) -> str:
    """Gemini が返した要約。無ければ本文の冒頭で代用する。"""
    if isinstance(summary, str) and summary.strip():
        text = summary
    else:
        text = re.sub(r"<[^>]+>", " ", body)[:1000]
    return re.sub(r"\s+", " ", html.unescape(text)).strip()[:SUMMARY_MAX]


def build(date_iso: str, eid: str, title: str, summary: str, posted_at: str, metrics: dict) -> dict:
    """1回の投稿分のレコードを作る。"""
    return {
        "date": date_iso,
        "posts": [{"eid": str(eid), "title": title, "summary": summary, "posted_at": posted_at}],
        "metrics": {k: metrics.get(k) for k in METRIC_KEYS},
    }


def merge(prev, new: dict) -> dict:
    """同じ日のレコードに追記する。数値は新しい値を優先し、欠測なら前の値を残す。"""
    if prev is None:
        return new
    eids = {p["eid"] for p in new["posts"]}
    posts = [p for p in prev["posts"] if p.get("eid") not in eids] + new["posts"]
    metrics = {**prev["metrics"], **{k: v for k, v in new["metrics"].items() if v is not None}}
    return {**prev, "posts": posts, "metrics": metrics}


def _is_day(day) -> bool:
    return (isinstance(day, dict) and isinstance(day.get("metrics"), dict)
            and isinstance(day.get("posts"), list)
            and all(isinstance(p, dict) for p in day["posts"]))


def load(gist_id: str, token: str, name: str):
    """月別ファイルを読む。無ければ None、正しく読めなければ例外。"""
    data = gist_store.load_json(gist_id, token, name)
    if data is None:
        return None
    days = data.get("days") if isinstance(data, dict) else None
    if (not isinstance(days, dict) or data.get("version") != VERSION
            or not all(_is_day(d) for d in days.values())):
        raise RuntimeError(f"Gist の {name} が想定した形式ではありません")
    return data


def save(gist_id: str, token: str, record: dict) -> None:
    """月別ファイルに1日分を書き加える。

    既存ファイルを正しく読めないときは例外を送出し、書き込まない（空で上書きしないため）。
    """
    name = filename(record["date"])
    data = load(gist_id, token, name) or {"version": VERSION, "days": {}}
    days = data["days"]
    days[record["date"]] = merge(days.get(record["date"]), record)
    data["days"] = dict(sorted(days.items()))
    gist_store.save_json(gist_id, token, name, data)
