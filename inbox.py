"""リポジトリ直下の inbox/ から記事ソースのメモを読み込む。

Telegram を経由せずに、外部の AI アシスタント等が作ったメモを
その日の記事に取り込むための投入口。

ファイル: inbox/YYYY-MM-DD.json（JST の日付）
中身   : [{"ts": unix秒, "date": "YYYY-MM-DD", "text": "本文"}, ...]
         "ts" が無ければその日付の 12:00 JST とみなす。
         "location": {"lat": float, "lon": float} があればそのまま使う。

inbox は読み取り専用で、取り込み済みフラグ等の状態を持たない。
同じファイルに対して何度読んでも同じ結果になる（冪等）。
対象日の絞り込みは呼び出し側（post.py の cutoff）に任せる。
外部ライブラリ不要（標準ライブラリのみ）。
"""

import json
import os
import re
from datetime import date, datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

# ts が無いメモに補う時刻（JST）
DEFAULT_HOUR = 12

_FILENAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")


def _warn(msg: str) -> None:
    print(f"  [WARN] inbox: {msg}")


def _parse_date(s) -> date | None:
    if not isinstance(s, str):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _noon_ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, DEFAULT_HOUR, tzinfo=JST).timestamp())


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _valid_location(loc) -> bool:
    return isinstance(loc, dict) and _is_number(loc.get("lat")) and _is_number(loc.get("lon"))


def normalize(item, file_date: date, source: str) -> dict | None:
    """inbox の1要素を post.py が扱うメモ形式に揃える。使えない要素は None。

    - "date" が無い/不正ならファイル名の日付を使う
    - "ts" が無い/不正なら "date" の 12:00 JST を補う
    - "location" は lat/lon が数値のときだけ残す
    """
    if not isinstance(item, dict):
        _warn(f"{source}: オブジェクトでない要素をスキップ: {type(item).__name__}")
        return None

    text = item.get("text")
    text = text if isinstance(text, str) else ""
    loc = item.get("location")
    if loc is not None and not _valid_location(loc):
        _warn(f"{source}: location の形式が不正なため無視")
        loc = None
    if not text and loc is None:
        _warn(f"{source}: 本文も位置情報も無い要素をスキップ")
        return None

    d = _parse_date(item.get("date")) or file_date
    ts = item.get("ts")
    ts = int(ts) if _is_number(ts) else _noon_ts(d)

    msg = {"ts": ts, "date": d.isoformat(), "text": text, "source": "inbox"}
    if loc is not None:
        msg["location"] = loc
    return msg


def load_file(path: str) -> list[dict]:
    """inbox ファイル1つを読む。壊れていれば警告して空リストを返す。"""
    name = os.path.basename(path)
    m = _FILENAME_RE.match(name)
    file_date = _parse_date(m.group(1)) if m else None
    if file_date is None:
        _warn(f"{name}: ファイル名が YYYY-MM-DD.json ではないためスキップ")
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        _warn(f"{name}: 読み込めないためスキップ: {e}")
        return []
    if not isinstance(data, list):
        _warn(f"{name}: トップレベルが配列ではないためスキップ")
        return []
    out = []
    for item in data:
        msg = normalize(item, file_date, name)
        if msg is not None:
            out.append(msg)
    return out


def load_messages(inbox_dir: str) -> list[dict]:
    """inbox ディレクトリ内の全 YYYY-MM-DD.json を読み、ts 昇順で返す。

    ディレクトリが無ければ空リスト。
    """
    if not os.path.isdir(inbox_dir):
        return []
    out: list[dict] = []
    for name in sorted(os.listdir(inbox_dir)):
        if not name.endswith(".json"):
            continue
        out.extend(load_file(os.path.join(inbox_dir, name)))
    return sorted(out, key=lambda m: m["ts"])


def merge(*sources: list[dict]) -> list[dict]:
    """複数のメモ列を ts 昇順で1本にまとめる（同 ts は引数順を保つ）。"""
    combined: list[dict] = []
    for s in sources:
        combined.extend(s)
    return sorted(combined, key=lambda m: m.get("ts", 0))
