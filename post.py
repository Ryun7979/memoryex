"""
Telegram の今日のメモを Gemini で整形して JUGEM ブログに投稿するスクリプト。
外部ライブラリ不要（標準ライブラリのみ）。
"""

import os
import re
import html
import json
import time
import threading
import http.cookiejar
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
import email.utils
from datetime import datetime, timezone, timedelta

import backfill
import collect
import coverage
import daily_record
import inbox
import notify
import privacy

# ── 設定 ────────────────────────────────────────────────
TELEGRAM_TOKEN   = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
GEMINI_API_KEY   = os.environ["GEMINI_API_KEY"]
JUGEM_USER       = os.environ["JUGEM_USER"]
JUGEM_PASS       = os.environ["JUGEM_PASS"]

JST              = timezone(timedelta(hours=9))
BLOG_BASE_URL    = "https://nadaryu.jugem.cc"
GEMINI_MODELS    = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]
# 1回の応答を待つ上限。混雑時は60秒を超えることがあり、短いと見切った分だけ無料枠を浪費する
GEMINI_TIMEOUT_SEC = 180
# 応答なし・通信エラー時に同じモデルを試す回数。見切ったリクエストも無料枠を消費するため少なくする
GEMINI_TIMEOUT_ATTEMPTS = 2
DEBUG            = os.environ.get("DEBUG_MODE", "").lower() in ("1", "true", "yes")

WEATHER_LOCATION   = os.environ.get("WEATHER_LOCATION", "")
GITHUB_USERNAME    = os.environ.get("GITHUB_USERNAME", "")
GH_API_TOKEN       = os.environ.get("GH_API_TOKEN", "")
GCAL_CLIENT_ID        = os.environ.get("GCAL_CLIENT_ID", "")
GCAL_CLIENT_SECRET    = os.environ.get("GCAL_CLIENT_SECRET", "")
GCAL_REFRESH_TOKEN    = os.environ.get("GCAL_REFRESH_TOKEN", "")
TMDB_API_KEY          = os.environ.get("TMDB_API_KEY", "")
GIST_ID               = os.environ.get("GIST_ID", "")
GIST_TOKEN            = os.environ.get("GIST_TOKEN", "")
# Google Fit（Fitbit Air）健康データ用 — クライアントID/SECRETはGCALと同じでも可
GHEALTH_CLIENT_ID     = os.environ.get("GHEALTH_CLIENT_ID", GCAL_CLIENT_ID)
GHEALTH_CLIENT_SECRET = os.environ.get("GHEALTH_CLIENT_SECRET", GCAL_CLIENT_SECRET)
GHEALTH_REFRESH_TOKEN = os.environ.get("GHEALTH_REFRESH_TOKEN", "")
# Telegram を経由しない記事ソースの投入口（inbox/YYYY-MM-DD.json）
RETRY_WINDOW          = timedelta(minutes=170)
INBOX_DIR             = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inbox")
# ────────────────────────────────────────────────────────


class FatalError(RuntimeError):
    """待って再試行しても回復しない（または再試行すると二重投稿になり得る）失敗。"""


# Gemini の呼び出しを打ち切る時刻。main() が起動時に設定する
_gemini_deadline = None
# 429 で別モデルへ切り替えずに諦めるか。補完で無料枠を使い切らないため
_gemini_stop_on_429 = False

_WMO_WEATHER = {
    0: "快晴", 1: "晴れ", 2: "晴れ時々曇り", 3: "曇り",
    45: "霧", 48: "霧",
    51: "霧雨", 53: "霧雨", 55: "霧雨", 56: "着氷性の霧雨", 57: "着氷性の霧雨",
    61: "小雨", 63: "雨", 65: "大雨", 66: "着氷性の雨", 67: "着氷性の雨",
    71: "小雪", 73: "雪", 75: "大雪", 77: "霧雪",
    80: "にわか雨", 81: "にわか雨", 82: "激しいにわか雨",
    85: "にわか雪", 86: "激しいにわか雪",
    95: "雷雨", 96: "雹を伴う雷雨", 99: "雹を伴う雷雨",
}


def _get_json(url: str, timeout: float = 15, attempts: int = 3):
    """GET して JSON を返す。タイムアウト・接続エラー・5xx は少し待って再試行する。"""
    req = urllib.request.Request(url, headers={"User-Agent": "memoryex/1.0"})
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == attempts - 1:
                raise
            reason = _format_http_error(e)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if i == attempts - 1:
                raise
            reason = _format_http_error(e)
        print(f"  [WARN] {urllib.parse.urlparse(url).netloc} 取得失敗（{i + 1}回目）: {reason} → 再試行")
        time.sleep(2 * (i + 1))


def get_weather(location: str, target_date=None, stats: dict | None = None) -> str:
    """Open-Meteo から対象日（JST）の天気の日別まとめを取得する（APIキー不要）。

    投稿は対象日が終わった後に行うため、「現在の天気」ではなく対象日の実績を使う。
    stats を渡すと、整形前の値を日次記録用に書き込む（失敗時は書き込まない）。
    """
    if not location:
        return ""
    if target_date is None:
        target_date = datetime.now(JST).date()
    try:
        geo = _get_json(
            "https://geocoding-api.open-meteo.com/v1/search?"
            + urllib.parse.urlencode({"name": location, "count": 1})
        )
        place = (geo.get("results") or [None])[0]
        if not place:
            print(f"  [WARN] 天気: 地点「{location}」が見つかりません")
            return ""
        day = target_date.isoformat()
        data = _get_json(
            "https://api.open-meteo.com/v1/forecast?"
            + urllib.parse.urlencode({
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "daily": "weather_code,temperature_2m_max,temperature_2m_min",
                "timezone": "Asia/Tokyo",
                "start_date": day,
                "end_date": day,
            })
        )
        daily = data["daily"]
        desc = _WMO_WEATHER.get(daily["weather_code"][0], "不明")
        t_max = round(daily["temperature_2m_max"][0])
        t_min = round(daily["temperature_2m_min"][0])
        if stats is not None:
            stats["weather"] = {"location": location, "desc": desc,
                                "max": daily["temperature_2m_max"][0],
                                "min": daily["temperature_2m_min"][0]}
        return f"{location}: {desc}、最高 {t_max}℃／最低 {t_min}℃"
    except Exception as e:
        print(f"  [WARN] 天気取得失敗: {_format_http_error(e)}")
        return ""


def _fetch_push_commits(repo_full: str, before: str, head: str, token: str = "") -> list[str]:
    """PushEvent のコミットメッセージ一覧を取得する。

    Events API の PushEvent payload には commits が含まれない（ref/head/before のみ）ため、
    compare API で before...head の差分を引いて補う。public リポジトリなら認証不要。
    """
    if not head:
        return []
    if before and before != "0" * 40:
        url = f"https://api.github.com/repos/{repo_full}/compare/{before}...{head}"
    else:
        # 新規ブランチの push は compare できないので head の1コミットだけ取る
        url = f"https://api.github.com/repos/{repo_full}/commits/{head}"

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "memoryex"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read())
    except Exception as e:
        # 他リポジトリでは GITHUB_TOKEN が 403 になるため認証なしで再試行する
        if token:
            headers.pop("Authorization", None)
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=10) as res:
                    data = json.loads(res.read())
            except Exception as e2:
                print(f"  [WARN] コミット取得失敗 ({repo_full}): {_format_http_error(e2)}")
                return []
        else:
            print(f"  [WARN] コミット取得失敗 ({repo_full}): {_format_http_error(e)}")
            return []

    commits = data.get("commits") if isinstance(data.get("commits"), list) else [data]
    messages: list[str] = []
    for c in commits:
        msg = (c.get("commit", {}).get("message") or "").splitlines()
        if msg and msg[0].strip():
            messages.append(msg[0].strip())
    return messages


def get_github_activity(username: str, token: str = "", target_date=None,
                        stats: dict | None = None) -> list[str]:
    """GitHub API から対象日（JST）のアクティビティを取得する。

    stats を渡すと、対象日を取りこぼしなく見られた場合だけ件数を書き込む。
    """
    if not username:
        return []
    url = f"https://api.github.com/users/{username}/events?per_page=100"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "memoryex"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            events = json.loads(res.read())
    except Exception as e:
        # Actions の GITHUB_TOKEN はリポジトリ限定のインストールトークンで、
        # /users/{user}/events のようなユーザー系エンドポイントでは 403 になる。
        # その場合は認証なし（公開イベントのみ）で再試行する。
        if token and "Authorization" in headers:
            print(f"  [WARN] GitHub 認証付き取得失敗。認証なしで再試行: {_format_http_error(e)}")
            headers.pop("Authorization")
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=10) as res:
                    events = json.loads(res.read())
            except Exception as e2:
                print(f"  [WARN] GitHub アクティビティ取得失敗: {_format_http_error(e2)}")
                return []
        else:
            print(f"  [WARN] GitHub アクティビティ取得失敗: {_format_http_error(e)}")
            return []

    # 記事の対象日に合わせる（深夜実行では前日が対象になるため now では合わない）
    if target_date is None:
        target_date = datetime.now(JST).date()
    activities: list[str] = []
    seen: set[str] = set()

    for event in events:
        created_at = datetime.strptime(
            event["created_at"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=timezone.utc).astimezone(JST)
        if created_at.date() != target_date:
            continue

        etype = event.get("type", "")
        repo_full = event.get("repo", {}).get("name", "")
        repo = repo_full.split("/")[-1]
        payload = event.get("payload", {})

        if etype == "PushEvent":
            # payload に commits があればそれを使い、無ければ compare API で引く
            msgs = [c.get("message", "").splitlines()[0]
                    for c in payload.get("commits", []) if c.get("message")]
            if not msgs:
                msgs = _fetch_push_commits(
                    repo_full, payload.get("before", ""), payload.get("head", ""), token
                )
            if not msgs:
                # メッセージが取れなくても push した事実は記録に残す
                key = f"push:{repo}:{payload.get('head', '')}"
                if key not in seen:
                    activities.append(f"{repo} にコミットをプッシュ")
                    seen.add(key)
            for msg in msgs:
                key = f"push:{repo}:{msg}"
                if key not in seen:
                    activities.append(f"{repo} にコミット: {msg}")
                    seen.add(key)
        elif etype == "PullRequestEvent":
            pr = payload.get("pull_request", {})
            action = payload.get("action", "")
            # Events API の payload には title が含まれないことがある
            title = pr.get("title") or f"#{pr.get('number') or payload.get('number', '')}"
            key = f"pr:{repo}:{title}:{action}"
            if key not in seen:
                activities.append(f"{repo} の PR 「{title}」を {action}")
                seen.add(key)
        elif etype == "IssuesEvent":
            issue = payload.get("issue", {})
            action = payload.get("action", "")
            title = issue.get("title", "")
            key = f"issue:{repo}:{title}:{action}"
            if key not in seen:
                activities.append(f"{repo} の Issue 「{title}」を {action}")
                seen.add(key)
        elif etype == "CreateEvent":
            ref_type = payload.get("ref_type", "")
            ref = payload.get("ref", "")
            key = f"create:{repo}:{ref}"
            if key not in seen:
                # リポジトリ自体の作成では ref が null になる
                activities.append(f"{repo} に {ref_type} 「{ref}」を作成" if ref
                                  else f"リポジトリ {repo} を作成")
                seen.add(key)

    if stats is not None:
        # API が返すのは直近30日・最大100件。対象日がその外なら 0 件でも「なし」とは言えない
        oldest = min((e["created_at"] for e in events), default="")
        day_start = datetime(target_date.year, target_date.month, target_date.day,
                             tzinfo=JST).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = (datetime.now(JST).date() - target_date).days < 30
        if recent and (len(events) < 100 or oldest < day_start):
            stats["github_count"] = len(activities)
    return activities


def get_gcal_events(client_id: str, client_secret: str, refresh_token: str, target_date=None,
                    stats: dict | None = None) -> list[str]:
    """Google Calendar API から指定日（JST）の予定を取得する。

    stats を渡すと、全カレンダーを読めた場合だけ件数を書き込む。
    """
    if not all([client_id, client_secret, refresh_token]):
        return []

    # アクセストークンを取得
    token_payload = json.dumps({
        "client_id":     client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type":    "refresh_token",
    }).encode()
    try:
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=token_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            access_token = json.loads(res.read())["access_token"]
    except Exception as e:
        print(f"  [WARN] Google Calendar トークン取得失敗: {_gcal_error_reason(e)}")
        return []

    # カレンダー一覧を取得し、自分が書き込めるもの（owner/writer）を全て対象にする
    # （primary だけだと家族用・TeamOn などの別カレンダーの予定が漏れるため）
    # 祝日や購読フィード（accessRole=reader）は自分の行動記録ではないので除外する
    try:
        req = urllib.request.Request(
            "https://www.googleapis.com/calendar/v3/users/me/calendarList",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            cal_items = json.loads(res.read()).get("items", [])
        calendar_ids = [c["id"] for c in cal_items
                        if c.get("accessRole") in ("owner", "writer")]
        if privacy.show_private():
            for c in cal_items:
                mark = "○" if c.get("accessRole") in ("owner", "writer") else "×"
                print(f"  [DEBUG] カレンダー {mark} {c.get('summary')} ({c.get('accessRole')})")
    except Exception as e:
        print(f"  [WARN] カレンダー一覧取得失敗（primary のみ使用）: {_gcal_error_reason(e)}")
        calendar_ids = []
        stats = None
    if not calendar_ids:
        calendar_ids = ["primary"]

    # 対象日の開始・終了を ISO 8601 で生成
    if target_date is None:
        target_date = datetime.now(JST).date()
    today_start = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=JST)
    today_end   = today_start + timedelta(days=1)
    params = urllib.parse.urlencode({
        "timeMin":       today_start.isoformat(),
        "timeMax":       today_end.isoformat(),
        "singleEvents":  "true",
        "orderBy":       "startTime",
    })

    # 全カレンダーの予定を集めて時刻順に並べる（終日予定は先頭）
    collected: list[tuple[str, str]] = []
    for cal_no, cal_id in enumerate(calendar_ids, 1):
        try:
            req = urllib.request.Request(
                f"https://www.googleapis.com/calendar/v3/calendars/"
                f"{urllib.parse.quote(cal_id)}/events?{params}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            with urllib.request.urlopen(req, timeout=10) as res:
                items = json.loads(res.read()).get("items", [])
        except Exception as e:
            print(f"  [WARN] Google Calendar イベント取得失敗（{cal_no} 件目）: {_gcal_error_reason(e)}")
            stats = None
            continue
        for item in items:
            if item.get("status") == "cancelled":
                continue
            summary = item.get("summary", "(無題)")
            start = item.get("start", {})
            if "dateTime" in start:
                dt = datetime.fromisoformat(start["dateTime"]).astimezone(JST)
                collected.append((dt.isoformat(), f"{dt.strftime('%H:%M')} {summary}"))
            else:
                collected.append(("", f"終日 {summary}"))

    # 同一予定が複数カレンダーに載っている場合の重複を除去
    events: list[str] = []
    seen: set[str] = set()
    for _, text in sorted(collected, key=lambda x: x[0]):
        if text not in seen:
            events.append(text)
            seen.add(text)
    if stats is not None:
        stats["event_count"] = len(events)
    return events


def fetch_url_summary(url: str) -> dict:
    """URL のタイトルと meta description を取得する。"""
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; memoryex/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            content_type = res.headers.get("Content-Type", "")
            if "text/html" not in content_type:
                return {"url": url, "title": "", "description": ""}
            raw = res.read(50000)  # 最大 50KB だけ読む
        # エンコーディング判定
        charset = ""
        for part in content_type.split(";"):
            if "charset=" in part:
                charset = part.split("=")[-1].strip()
                break
        if not charset:
            m = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', raw, re.IGNORECASE)
            charset = m.group(1).decode("ascii", "ignore") if m else "utf-8"
        try:
            page = raw.decode(charset, errors="replace")
        except LookupError:
            page = raw.decode("utf-8", errors="replace")
        # title
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.IGNORECASE | re.DOTALL)
        title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip() if m else ""
        # meta description
        m = re.search(
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
            page, re.IGNORECASE,
        )
        if not m:
            m = re.search(
                r'<meta[^>]+content=["\'](.*?)["\'][^>]+name=["\']description["\']',
                page, re.IGNORECASE,
            )
        description = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()[:200] if m else ""
        return {"url": url, "title": title, "description": description}
    except Exception as e:
        if privacy.show_private():
            print(f"  [DEBUG] URL取得失敗 {url}: {e}")
        return {"url": url, "title": "", "description": ""}


def fetch_movie_info(title: str) -> dict:
    """TMDB API で映画情報を取得する。"""
    if not TMDB_API_KEY:
        return {"title": title}
    tmdb_headers = {
        "User-Agent": "memoryex/1.0",
        "Authorization": f"Bearer {TMDB_API_KEY}",
    }
    # 映画検索
    search_url = (
        f"https://api.themoviedb.org/3/search/movie"
        f"?query={urllib.parse.quote(title)}&language=ja&page=1"
    )
    try:
        req = urllib.request.Request(search_url, headers=tmdb_headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            results = json.loads(res.read()).get("results", [])
        if not results:
            return {"title": title}
        movie_id = results[0]["id"]
        ja_title = results[0].get("title", title)
        # 映画詳細（上映時間・ジャンル）を取得
        detail_url = (
            f"https://api.themoviedb.org/3/movie/{movie_id}"
            f"?language=ja"
        )
        req2 = urllib.request.Request(detail_url, headers=tmdb_headers)
        with urllib.request.urlopen(req2, timeout=10) as res2:
            detail = json.loads(res2.read())
        runtime = detail.get("runtime")  # 分
        genres = [g["name"] for g in detail.get("genres", [])]
        overview = detail.get("overview", "")[:150]
        return {
            "title":    ja_title,
            "runtime":  f"{runtime}分" if runtime else "",
            "genres":   "・".join(genres) if genres else "",
            "overview": overview,
        }
    except Exception as e:
        if privacy.show_private():
            print(f"  [DEBUG] TMDB取得失敗 '{title}': {e}")
        return {"title": title}


def reverse_geocode(lat: float, lon: float) -> str:
    """緯度・経度から場所名を取得する（OpenStreetMap Nominatim）。"""
    url = (
        f"https://nominatim.openstreetmap.org/reverse"
        f"?lat={lat}&lon={lon}&format=json&accept-language=ja"
    )
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "memoryex/1.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read())
        addr = data.get("address", {})
        # 施設名 > 観光地 > 町名 > 区 の優先順で場所名を組み立てる
        name = (
            data.get("name")
            or addr.get("tourism")
            or addr.get("amenity")
            or addr.get("shop")
            or addr.get("leisure")
        )
        city = addr.get("city") or addr.get("town") or addr.get("village") or ""
        suburb = addr.get("suburb") or addr.get("quarter") or ""
        parts = [p for p in [name, suburb, city] if p]
        return "、".join(parts) if parts else data.get("display_name", "")[:50]
    except Exception as e:
        if privacy.show_private():
            print(f"  [DEBUG] 逆ジオコーディング失敗: {e}")
        return ""


def get_news_headlines(count: int = 5, target_date=None) -> list[dict]:
    """Yahoo!ニュース RSS から上位 n 件のヘッドラインを取得する。

    target_date を渡すと、配信日（JST）がその日のものに限る。
    """
    url = "https://news.yahoo.co.jp/rss/topics/top-picks.xml"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; memoryex/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            raw = res.read()
        root = ET.fromstring(raw)
        items: list[dict] = []
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link  = (item.findtext("link")  or "").strip()
            desc  = (item.findtext("description") or "").strip()
            # description に HTML タグが含まれる場合は除去
            desc  = re.sub(r"<[^>]+>", "", desc).strip()
            if target_date is not None:
                try:
                    pub = email.utils.parsedate_to_datetime(item.findtext("pubDate") or "")
                    if pub.astimezone(JST).date() != target_date:
                        continue
                except (TypeError, ValueError):
                    continue
            if title and link:
                items.append({"title": title, "url": link, "description": desc})
            if len(items) >= count:
                break
        return items
    except Exception as e:
        print(f"  [WARN] ニュース取得失敗: {e}")
        return []


def _format_http_error(e: Exception) -> str:
    """HTTPError の場合はレスポンスボディ（APIのエラー詳細）も含めて文字列化する。"""
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode("utf-8", errors="replace")[:500]
            return f"{e.code} {e.reason}: {body}"
        except Exception:
            return f"{e.code} {e.reason}"
    # TimeoutError() など str() が空になる例外でも原因が分かるよう、型名を必ず付ける
    msg = str(e)
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


def _gcal_error_reason(e: Exception) -> str:
    """Google API の失敗を、状態コードと理由コードだけの文字列にする。

    ログは公開されるため、プロジェクト番号などを含み得る応答の本文は出さない。
    """
    if not isinstance(e, urllib.error.HTTPError):
        return type(e).__name__
    try:
        error = json.loads(e.read())["error"]
        if isinstance(error, dict):
            candidates = [item.get("reason") for key in ("details", "errors")
                          for item in (error.get(key) or []) if isinstance(item, dict)]
            candidates.append(error.get("status"))
        else:
            candidates = [error]
        for c in candidates:
            if isinstance(c, str) and re.fullmatch(r"[A-Za-z_]+", c):
                return f"{e.code} {c}"
    except Exception:
        pass
    return str(e.code)


def _civil_datetime(d, hours=0, minutes=0, seconds=0) -> dict:
    """Google Health API の CivilDateTime 形式を生成する。"""
    return {
        "date": {"year": d.year, "month": d.month, "day": d.day},
        "time": {"hours": hours, "minutes": minutes, "seconds": seconds, "nanos": 0},
    }


def _first_number(obj):
    """ネストした値オブジェクトから最初の数値を取り出す（型・キー名の揺れに対応）。"""
    if isinstance(obj, bool):
        return None
    if isinstance(obj, (int, float)):
        return float(obj)
    if isinstance(obj, str):
        try:
            return float(obj)
        except ValueError:
            return None
    if isinstance(obj, dict):
        for v in obj.values():
            n = _first_number(v)
            if n is not None:
                return n
    return None


def _health_rollup(access_token: str, data_type: str, start_date, end_date) -> list[dict]:
    """dailyRollUp で日別集計を取得し、rollup ポイントのリストを返す。"""
    payload = json.dumps({
        "range": {
            "start": _civil_datetime(start_date),
            "end":   _civil_datetime(end_date, 23, 59, 59),
        },
        "windowSizeDays": 1,
    }).encode()
    req = urllib.request.Request(
        f"https://health.googleapis.com/v4/users/me/dataTypes/{data_type}/dataPoints:dailyRollUp",
        data=payload,
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        data = json.loads(res.read())
    if privacy.show_private():
        print(f"  [DEBUG] {data_type} レスポンス: {json.dumps(data, ensure_ascii=False)[:300]}")
    return data.get("rollupDataPoints") or data.get("dataPoints") or []


def _rollup_point_date(pt: dict) -> str:
    """rollup ポイントの日付を YYYY-MM-DD 形式で返す。"""
    d = pt.get("civilStartTime", {}).get("date", {})
    if d:
        return f"{d.get('year', 0):04d}-{d.get('month', 0):02d}-{d.get('day', 0):02d}"
    return ""


def _rollup_point_value(pt: dict):
    """rollup ポイントからデータ値（数値）を取り出す。"""
    # アクティブ時間だけは強度別の配列で返るので合計する
    levels = (pt.get("activeMinutes") or {}).get("activeMinutesRollupByActivityLevel")
    if isinstance(levels, list):
        values = [_first_number(lv.get("activeMinutesSum")) for lv in levels]
        return sum(v for v in values if v is not None)
    for k, v in pt.items():
        if k in ("civilStartTime", "civilEndTime"):
            continue
        n = _first_number(v)
        if n is not None:
            return n
    return None


def _parse_rfc3339(s: str) -> datetime:
    """RFC 3339 のタイムスタンプ（Z 付き・小数秒 0〜9 桁）を aware datetime にする。"""
    s = s.strip().replace("Z", "+00:00").replace("z", "+00:00")
    m = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", s)
    if m and m.group(2):
        # Python の fromisoformat が扱えるよう小数秒を 6 桁に揃える
        s = m.group(1) + m.group(2)[:7].ljust(7, "0") + m.group(3)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_duration_seconds(s) -> float | None:
    """protobuf Duration 文字列（例: "1800s", "3.5s"）を秒数にする。"""
    if not isinstance(s, str) or not s.endswith("s"):
        return None
    try:
        return float(s[:-1])
    except ValueError:
        return None


def _exercise_end_date(interval: dict):
    """運動セッションの終了日（ローカル日付）を返す。判定できなければ None。"""
    d = (interval.get("civilEndTime") or {}).get("date") or {}
    if d.get("year") and d.get("month") and d.get("day"):
        return datetime(d["year"], d["month"], d["day"]).date()
    end_time = interval.get("endTime")
    if not end_time:
        return None
    end = _parse_rfc3339(end_time)
    offset = _parse_duration_seconds(interval.get("endUtcOffset"))
    if offset is not None:
        return (end + timedelta(seconds=offset)).date()
    return end.astimezone(JST).date()


def _fetch_exercises(auth_header: dict, target_date, sessions: list | None = None) -> list[str]:
    """target_date（JST）中に終了した運動セッションを「種類（N分）」のリストで返す。

    sessions を渡すと、整形前の種類と分数を追加する。
    """
    prev_date = target_date - timedelta(days=1)
    next_date = target_date + timedelta(days=1)
    ex_filter = (
        f'exercise.interval.civil_start_time >= "{prev_date.isoformat()}"'
        f' AND exercise.interval.civil_start_time < "{next_date.isoformat()}"'
    )
    points: list[dict] = []
    page_token = ""
    for _ in range(5):  # exercise は 1 ページ最大 25 件。念のため上限を設ける
        params = {"filter": ex_filter, "pageSize": 25}
        if page_token:
            params["pageToken"] = page_token
        req = urllib.request.Request(
            "https://health.googleapis.com/v4/users/me/dataTypes/exercise/dataPoints?"
            + urllib.parse.urlencode(params),
            headers=auth_header,
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read())
        if privacy.show_private():
            print(f"  [DEBUG] 運動レスポンス: {json.dumps(data, ensure_ascii=False)[:300]}")
        points.extend(data.get("dataPoints", []))
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            break

    exercises: list[str] = []
    # レスポンスは開始時刻の降順なので、時系列（昇順）に並べ直す
    for pt in reversed(points):
        ex = pt.get("exercise", {})
        interval = ex.get("interval", {})
        try:
            if _exercise_end_date(interval) != target_date:
                continue
        except Exception:
            continue
        ex_type = str(ex.get("displayName") or "").strip()
        if not ex_type:
            ex_type = str(ex.get("exerciseType") or "運動").replace("_", " ").title()
        mins = None
        secs = _parse_duration_seconds(ex.get("activeDuration"))
        if secs is None:
            try:
                secs = (_parse_rfc3339(interval["endTime"])
                        - _parse_rfc3339(interval["startTime"])).total_seconds()
            except Exception:
                secs = None
        if secs is not None:
            mins = int(secs / 60)
        exercises.append(f"{ex_type}（{mins}分）" if mins else ex_type)
        if sessions is not None:
            sessions.append({"type": ex_type, "minutes": mins})
    return exercises


def get_health_data(client_id: str, client_secret: str, refresh_token: str, target_date=None,
                    stats: dict | None = None) -> dict:
    """Google Health API v4 から健康データ（歩数・睡眠時間）を取得する。
    Fitbit Air のデータは Google Health アプリ経由で同期される。
    stats を渡すと、戻り値では丸め・整形されている距離と運動の元の値を書き込む。
    """
    if not all([client_id, client_secret, refresh_token]):
        return {}

    # アクセストークンを取得
    token_payload = json.dumps({
        "client_id":     client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type":    "refresh_token",
    }).encode()
    try:
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=token_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            access_token = json.loads(res.read())["access_token"]
    except Exception as e:
        print(f"  [WARN] Google Health アクセストークン取得失敗: {_format_http_error(e)}")
        return {}

    if target_date is None:
        target_date = datetime.now(JST).date()

    auth_header = {"Authorization": f"Bearer {access_token}"}
    result: dict = {}

    # ── 歩数（過去7日分をまとめて取得し、当日値と週平均を算出）──
    try:
        points = _health_rollup(access_token, "steps", target_date - timedelta(days=7), target_date)
        today_key = target_date.isoformat()
        prev_values: list[float] = []
        for pt in points:
            val = _rollup_point_value(pt)
            if val is None or val <= 0:
                continue
            if _rollup_point_date(pt) == today_key:
                result["steps"] = int(val)
            else:
                prev_values.append(val)
        if prev_values:
            result["steps_week_avg"] = int(sum(prev_values) / len(prev_values))
        if privacy.show_private() and "steps" in result:
            avg_note = f"（直近7日平均 {result['steps_week_avg']:,} 歩）" if "steps_week_avg" in result else ""
            print(f"  [DEBUG] Google Health 歩数: {result['steps']:,} 歩{avg_note}")
    except Exception as e:
        print(f"  [WARN] Google Health 歩数取得失敗: {_format_http_error(e)}")

    # ── 移動距離・消費カロリー・アクティブ時間（当日分）──
    rollup_targets = (
        ("distance",       "distance_km"),
        ("total-calories", "calories"),
        ("active-minutes", "active_minutes"),
    )
    for data_type, key in rollup_targets:
        try:
            points = _health_rollup(access_token, data_type, target_date, target_date)
            total = 0.0
            for pt in points:
                v = _rollup_point_value(pt)
                if v is not None:
                    total += v
            if total <= 0:
                continue
            if key == "distance_km":
                # 単位は常にミリメートル（DistanceRollupValue.millimetersSum）
                result[key] = round(total / 1_000_000, 1)
                if stats is not None:
                    stats["distance_m"] = round(total / 1000)
            else:
                result[key] = int(total)
        except Exception as e:
            print(f"  [WARN] Google Health {data_type} 取得失敗: {_format_http_error(e)}")

    # ── 運動セッション（Fitbit が自動検出したウォーキング等）──
    # exercise 型の filter で使えるのは interval.civil_start_time だけ
    # （civil_end_time は sleep 専用で、exercise に使うと INVALID_DATA_POINT_FILTER の 400 になる）。
    # 前日開始〜当日終了のセッションも拾うため開始日で前日〜当日を取得し、
    # 終了日（ローカル日付）が対象日のものだけを Python 側で残す。
    try:
        sessions: list[dict] = []
        exercises = _fetch_exercises(auth_header, target_date, sessions)
        if stats is not None:
            stats["exercises"] = sessions
        if exercises:
            result["exercises"] = exercises
    except Exception as e:
        print(f"  [WARN] Google Health 運動セッション取得失敗: {_format_http_error(e)}")

    # ── 睡眠（当日に終了したセッションを取得）──
    # civil_end_time で当日中に終わった睡眠セッションをフィルタ
    next_date = target_date + timedelta(days=1)
    sleep_filter = (
        f'sleep.interval.civil_end_time >= "{target_date.isoformat()}"'
        f' AND sleep.interval.civil_end_time < "{next_date.isoformat()}"'
    )
    sleep_params = urllib.parse.urlencode({"filter": sleep_filter})
    try:
        req = urllib.request.Request(
            f"https://health.googleapis.com/v4/users/me/dataTypes/sleep/dataPoints?{sleep_params}",
            headers=auth_header,
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read())
        if privacy.show_private():
            print(f"  [DEBUG] 睡眠レスポンス: {json.dumps(data, ensure_ascii=False)[:500]}")
        sleep_sec = 0
        for pt in data.get("dataPoints", []):
            for stage in pt.get("sleep", {}).get("stages", []):
                # AWAKE 以外（LIGHT / DEEP / REM）を睡眠時間としてカウント
                if stage.get("type", "AWAKE") != "AWAKE":
                    s = datetime.fromisoformat(stage["startTime"])
                    e = datetime.fromisoformat(stage["endTime"])
                    sleep_sec += max(0, (e - s).total_seconds())
        if sleep_sec > 0:
            result["sleep_minutes"] = int(sleep_sec / 60)
            if privacy.show_private():
                h, m = divmod(result["sleep_minutes"], 60)
                print(f"  [DEBUG] Google Health 睡眠: {h}時間{m}分")
    except Exception as e:
        print(f"  [WARN] Google Health 睡眠データ取得失敗: {_format_http_error(e)}")

    return result


def _fetch_blog_posts(start_date, end_date) -> list[dict]:
    """JUGEM の RSS から指定期間の記事一覧を取得する。失敗時は例外を送出する。"""
    url = f"{BLOG_BASE_URL}/?mode=rss"
    req = urllib.request.Request(url, headers={"User-Agent": "memoryex/1.0"})
    with urllib.request.urlopen(req, timeout=10) as res:
        raw = res.read()
    root = ET.fromstring(raw)
    posts: list[dict] = []
    # RSS 1.0 (RDF) / 2.0 どちらでも拾えるよう名前空間はワイルドカードで探す
    for item in root.findall(".//{*}item"):
        title = (item.findtext("{*}title") or "").strip()
        desc = re.sub(r"<[^>]+>", " ", item.findtext("{*}description") or "")
        desc = re.sub(r"\s+", " ", desc).strip()[:200]
        pub = (item.findtext("{*}date") or item.findtext("{*}pubDate") or "").strip()
        d = None
        if pub:
            try:
                d = datetime.fromisoformat(pub).astimezone(JST).date()
            except ValueError:
                try:
                    d = email.utils.parsedate_to_datetime(pub).astimezone(JST).date()
                except Exception:
                    pass
        if d is None or not (start_date <= d <= end_date):
            continue
        link = (item.findtext("{*}link") or "").strip()
        posts.append({"date": d.isoformat(), "title": title, "summary": desc, "url": link})
    posts.sort(key=lambda p: p["date"])
    return posts


def _fetch_rss_eids() -> set[str]:
    """JUGEM の RSS に載っている記事の eid を返す。失敗時は例外を送出する。"""
    req = urllib.request.Request(f"{BLOG_BASE_URL}/?mode=rss", headers={"User-Agent": "memoryex/1.0"})
    with urllib.request.urlopen(req, timeout=10) as res:
        root = ET.fromstring(res.read())
    links = [item.findtext("{*}link") or "" for item in root.findall(".//{*}item")]
    return {m.group(1) for m in (re.search(r"[?&]eid=(\d+)", u) for u in links) if m}


def get_week_posts(start_date, end_date) -> list[dict]:
    """JUGEM の RSS から指定期間の記事一覧を取得する（週間ダイジェスト用）。"""
    try:
        return _fetch_blog_posts(start_date, end_date)
    except Exception as e:
        print(f"  [WARN] 週間記事の取得失敗: {e}")
        return []


def _load_collected_messages(target_date, stats: dict | None = None) -> list[dict]:
    """収集を1回実行し、Gist から保存済みメモを読む。

    Gist が使えない場合は Telegram を直接読む。その際は offset を渡さないため
    サーバー側の更新は確定されず、次回の収集で取り直せる。
    """
    if GIST_ID and GIST_TOKEN:
        try:
            state = collect.collect_once(
                TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, GIST_ID, GIST_TOKEN,
                # today は古いメモを捨てる基準日。未来の対象日を渡すと全メモが消えてしまう
                today=min(target_date, datetime.now(JST).date()),
            )
            return state["messages"]
        except Exception as e:
            partial = getattr(e, "partial_state", None)
            if partial is not None:
                # 取得自体は成功しており、Gist への保存だけが失敗したケース。
                # Telegram の getUpdates は offset=0 で呼び直しても同じ結果が
                # 返るとは限らないため、ここで取得済みのメモを捨てて再取得すると
                # 取りこぼす。保存できなかった分は次回に持ち越しつつ、今回は
                # 取得済みのメモをそのまま使う
                print(f"  [WARN] Gist への保存に失敗: {e}")
                print("  [WARN] 収集は次回に持ち越しますが、今回取得したメモはそのまま使います")
                return partial["messages"]
            print(f"  [WARN] Gist の読み書きに失敗: {e}")
            print("  [WARN] Telegram を直接読み出します（収集は次回に持ち越し）")
    else:
        print("  [WARN] GIST_ID / GIST_TOKEN が未設定のため Telegram を直接読み出します")

    # 収集済みのメモを読めていないので、件数を実数とみなせない
    if stats is not None:
        stats["memos_incomplete"] = True
    fetch_limit = 100
    updates = collect.fetch_updates(TELEGRAM_TOKEN, 0, limit=fetch_limit)
    if len(updates) >= fetch_limit:
        print(f"  [WARN] Telegram の取得が上限{fetch_limit}件に達しました。この経路はキューの古い側から返すため、")
        print("  [WARN] 当日分のメモを取りこぼした可能性があります。Gist の復旧を優先してください")
    return collect.extract_messages(updates, TELEGRAM_CHAT_ID)


TARGET_DAY_SWITCH_HOUR = 18


def resolve_target_date(now_jst, override: str = ""):
    """記事の対象日を決める。

    定期実行は日付が変わった後に起動して前日分を書く。GitHub 側の遅延で昼頃まで
    ずれ込むことがあるため、18:00 より前の起動は前日分とみなす。
    override（YYYY-MM-DD）が指定されていればそれを優先する（手動での取り直し用）。
    """
    if override:
        return datetime.strptime(override, "%Y-%m-%d").date()
    if now_jst.hour < TARGET_DAY_SWITCH_HOUR:
        return (now_jst - timedelta(days=1)).date()
    return now_jst.date()


# 「映画 ○○」「映画○○」を拾う。「映画館」「映画を」「映画鑑賞」は題名ではない
_MOVIE_TITLE_RE = r"映画(?!館|を|鑑賞)[　 :：、,]?\s*(.+)"
_MOVIE_PATTERN = re.compile("^" + _MOVIE_TITLE_RE, re.MULTILINE)


def get_today_messages(target_date=None, stats: dict | None = None):
    """収集済みメモから対象日のメモ・URL・位置情報・映画を取り出す。

    stats を渡すと、メモを欠けなく読めた場合だけ件数を日次記録用に書き込む。
    """
    if target_date is None:
        target_date = resolve_target_date(datetime.now(JST))

    # 取得ウィンドウは対象日の 0:00〜24:00（JST）。投稿は対象日が終わってから行うため、
    # 暦日どおりに区切れば出来事の日付と記事の日付が一致し、取りこぼしも出ない。
    cutoff = datetime(target_date.year, target_date.month, target_date.day, tzinfo=JST)
    cutoff_ts = int(cutoff.timestamp())
    upper_ts = int((cutoff + timedelta(days=1)).timestamp())

    # 写真だけのメッセージは保存のみ。記事・件数・診断ログには含めない
    collected = [m for m in _load_collected_messages(target_date, stats) if collect.is_memo(m)]
    # inbox のメモも同じ取得ウィンドウで絞り込むため、先に ts 昇順でマージしておく
    inbox_messages = inbox.load_messages(INBOX_DIR)
    stored = inbox.merge(collected, inbox_messages)
    target = [m for m in stored if cutoff_ts <= m.get("ts", 0) < upper_ts]

    messages: list[str] = []
    url_pattern = re.compile(r"https?://[!-~]+")  # 続く日本語を巻き込まないよう ASCII のみ
    found_urls: list[str] = []
    found_locations: list[dict] = []
    found_movies: list[str] = []

    for item in target:
        text = item.get("text", "")
        if text:
            messages.append(text)
            for u in url_pattern.findall(text):
                # 括弧で囲まれた URL や文末の句読点を URL に含めない
                u = u.rstrip(".,;:!?\"'>")
                if u.endswith(")") and "(" not in u:
                    u = u.rstrip(")")
                if u not in found_urls:
                    found_urls.append(u)
            for m in _MOVIE_PATTERN.findall(text):
                t = m.strip()
                if t and t not in found_movies:
                    found_movies.append(t)
        loc = item.get("location")
        if loc:
            found_locations.append(loc)

    if stats is not None:
        # 保持期間を過ぎた日のメモは消えているので、0 件でも「なし」とは言えない
        expired = (datetime.now(JST).date() - target_date).days >= collect.KEEP_DAYS
        if not (expired or stats.pop("memos_incomplete", False)):
            stats["memo_count"] = len(messages)
            stats["location_count"] = len(found_locations)

    # 診断ログ: 保存済みメモが何件あり、そのうち何件が対象日かを毎回出力する
    diag_dates: dict[str, int] = {}
    for m in stored:
        d = m.get("date", "不明")
        diag_dates[d] = diag_dates.get(d, 0) + 1
    date_summary = ", ".join(f"{d}: {n}件" for d, n in sorted(diag_dates.items())) or "なし"
    print(f"  [診断] 保存済みメモ: {len(stored)} 件（うち inbox {len(inbox_messages)} 件）/ 対象日: {target_date}")
    print(f"  [診断] 取得範囲: {cutoff.strftime('%m/%d %H:%M')} 〜 {(cutoff + timedelta(days=1)).strftime('%m/%d %H:%M')} → {len(target)} 件")
    print(f"  [診断] 日付別の内訳: {date_summary}")

    # URL のタイトル・概要を取得（最大5件）
    url_summaries: list[dict] = []
    for u in found_urls[:5]:
        summary = fetch_url_summary(u)
        if summary["title"] or summary["description"]:
            url_summaries.append(summary)
            if privacy.show_private():
                print(f"  [DEBUG] URL取得: {summary['title']} - {u}")

    # 位置情報を逆ジオコーディング
    location_names: list[str] = []
    for loc in found_locations[:5]:
        name = reverse_geocode(loc["lat"], loc["lon"])
        if name:
            location_names.append(name)
            if privacy.show_private():
                print(f"  [DEBUG] 位置情報: {name} ({loc['lat']}, {loc['lon']})")

    # 映画情報を TMDB から取得（最大3件）
    movie_infos: list[dict] = []
    for t in found_movies[:3]:
        info = fetch_movie_info(t)
        movie_infos.append(info)
        if privacy.show_private():
            print(f"  [DEBUG] 映画: {info}")

    return messages, url_summaries, location_names, movie_infos, target_date


def _strip_code_fences(text: str) -> str:
    """```json ... ``` コードブロックを除去する。"""
    text = text.strip()
    if text.startswith("```"):
        text = "\n".join(
            l for l in text.splitlines() if not l.startswith("```")
        ).strip()
    return text


def _thinking_config(model: str, effort: str) -> dict:
    """モデル世代ごとに thinking の指定方法が異なるため吸収する。

    2.5 系: thinkingBudget（thinking トークン上限の整数）
    3.x 系: thinkingLevel（minimal/low/medium/high の列挙）
    両者は非互換で、2.5 用の指定を 3.x に送ると 400 になる。
    """
    if model.startswith("gemini-2."):
        return {"thinkingBudget": 5000 if effort == "high" else 2000}
    return {"thinkingLevel": "medium" if effort == "high" else "low"}


def _urlopen_with_deadline(req, deadline_sec: int):
    """urlopen をバックグラウンドスレッドで実行し、deadline_sec 秒で見切りをつける。

    Gemini のようにチャンクを小刻みに送りながら生成に長時間かかる相手だと、
    urlopen の timeout は「1回の recv ごと」にしか効かず、リクエスト全体が
    数十分ハングしても timeout エラーにならないことがある。ここでは全体の
    上限時間を別スレッドの join で強制する。スレッドは daemon にし、期限切れ後は
    結果を待たずに諦める（プロセス終了時に道連れで消える）。
    """
    result = {}

    def worker():
        try:
            with urllib.request.urlopen(req, timeout=deadline_sec) as res:
                result["data"] = res.read()
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(deadline_sec)
    if t.is_alive():
        raise TimeoutError(f"Gemini API が {deadline_sec} 秒以内に応答しませんでした")
    if "error" in result:
        raise result["error"]
    return result["data"]


def _call_gemini(prompt: str, effort: str = "high") -> str:
    """Gemini API を呼び出して生成テキストを返す（モデルフォールバック付き）。"""
    last_error = None
    text = None
    permanent = True  # 全モデルが「待っても直らない」エラーだったか
    for model in GEMINI_MODELS:
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 1.0,      # thinking 有効時は 1.0 が推奨
                "thinkingConfig": _thinking_config(model, effort),
            },
        }).encode()
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        req = urllib.request.Request(
            url, data=payload,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": GEMINI_API_KEY,
            },
            method="POST"
        )
        print(f"  Gemini モデル: {model}")
        timeouts = 0
        for attempt in range(5):
            if _gemini_deadline and datetime.now(JST) >= _gemini_deadline:
                raise FatalError(f"Gemini の応答待ちで制限時間を超えました。最後のエラー: {last_error}")
            try:
                raw = _urlopen_with_deadline(req, deadline_sec=GEMINI_TIMEOUT_SEC)
                data = json.loads(raw)
                cand = (data.get("candidates") or [{}])[0]
                parts = (cand.get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts if not p.get("thought")) or None
                if text is None:
                    reason = cand.get("finishReason") or data.get("promptFeedback")
                    last_error = RuntimeError(f"Gemini の応答が空でした（{reason}）")
                    permanent = False
                break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode(errors="replace")
                # 400/401/402/403/404 は設定・課金・モデル名の問題で、待っても回復しない
                if e.code not in (400, 401, 402, 403, 404):
                    permanent = False
                if e.code == 429 and _gemini_stop_on_429:
                    raise FatalError("Gemini の利用枠を超えました（429）")
                if e.code == 429:
                    # 日次クォータ超過: リトライしても解決しないので即フォールバック
                    print(f"  Gemini 429 クォータ超過。次のモデルへフォールバック...")
                    last_error = RuntimeError(f"Gemini API エラー {e.code}: {err_body}")
                    break
                if e.code == 503 and attempt < 4:
                    wait = 30 * (attempt + 1)  # 30, 60, 90, 120 秒
                    print(f"  Gemini 503 一時エラー。{wait}秒待機後リトライ ({attempt+1}/4)...")
                    time.sleep(wait)
                    continue
                last_error = RuntimeError(f"Gemini API エラー {e.code}: {err_body}")
                break
            except (TimeoutError, urllib.error.URLError, ConnectionError) as e:
                permanent = False
                timeouts += 1
                if timeouts < GEMINI_TIMEOUT_ATTEMPTS and attempt < 4:
                    wait = 30
                    print(f"  Gemini 応答なし/通信エラー ({e})。{wait}秒待機後リトライ...")
                    time.sleep(wait)
                    continue
                last_error = RuntimeError(f"Gemini API 呼び出し失敗: {e}")
                break
        if text is not None:
            break
        print(f"  {model} が利用不可。次のモデルへフォールバック...")
    if text is None:
        if permanent:
            raise FatalError(f"Gemini が全モデルで利用できません（API キー・課金残高・モデル名を確認）: {last_error}")
        raise last_error

    return _strip_code_fences(text)


def format_with_gemini(
    messages: list[str],
    weather: str = "",
    github_activity: list[str] = [],
    gcal_events: list[str] = [],
    url_summaries: list[dict] = [],
    location_names: list[str] = [],
    movie_infos: list[dict] = [],
    news_headlines: list[dict] = [],
    health_data: dict = {},
    week_posts: list[dict] = [],
    target_date=None,
    missing_feedback: list[str] = [],
    backfilling: bool = False,
) -> dict:
    """Gemini API でメモをブログ記事に整形する。"""
    if target_date is None:
        target_date = datetime.now(JST).date()
    today_str = f"{target_date.year}年{target_date.month}月{target_date.day}日"
    has_memo = bool(messages)

    # 追加情報セクションを構築
    extra_sections = ""
    if weather:
        extra_sections += f"\n【天気】\n{weather}\n"
    if gcal_events:
        lines = [f"[C{i}] {e}" for i, e in enumerate(gcal_events, 1)]
        extra_sections += "\n【今日の予定】\n" + "\n".join(lines) + "\n"
    if github_activity:
        lines = [f"[G{i}] {a}" for i, a in enumerate(github_activity, 1)]
        extra_sections += "\n【GitHub 活動】\n" + "\n".join(lines) + "\n"
    if url_summaries:
        lines = []
        for i, s in enumerate(url_summaries, 1):
            line = f"[U{i}] タイトル: {s['title']}"
            if s["description"]:
                line += f"\n  紹介: {s['description']}"
            line += f"\n  URL: {s['url']}"
            lines.append(line)
        extra_sections += "\n【共有URL】\n" + "\n".join(lines) + "\n"
    if location_names:
        lines = [f"[L{i}] {n}" for i, n in enumerate(location_names, 1)]
        extra_sections += "\n【訪問場所】\n" + "\n".join(lines) + "\n"
    if movie_infos:
        lines = []
        for i, m in enumerate(movie_infos, 1):
            line = f"[V{i}] {m['title']}"
            if m.get("runtime"):
                line += f"（{m['runtime']}）"
            if m.get("genres"):
                line += f" [{m['genres']}]"
            if m.get("overview"):
                line += f" — {m['overview']}"
            lines.append(line)
        extra_sections += "\n【鑑賞した映画】\n" + "\n".join(lines) + "\n"
    if health_data:
        lines = []
        steps = health_data.get("steps")
        week_avg = health_data.get("steps_week_avg")
        sleep_min = health_data.get("sleep_minutes")
        if steps is not None:
            if steps >= 8000:
                steps_comment = "よく動いた一日"
            elif steps >= 5000:
                steps_comment = "まずまずの活動量"
            elif steps > 0:
                steps_comment = "あまり動けなかった一日"
            else:
                steps_comment = ""
            line = f"・歩数: {steps:,}歩"
            if steps_comment:
                line += f"（{steps_comment}）"
            # 直近7日平均との比較コメント（±15% を同程度とみなす）
            if week_avg:
                if steps >= week_avg * 1.15:
                    line += f"。直近7日平均（{week_avg:,}歩）より多め"
                elif steps <= week_avg * 0.85:
                    line += f"。直近7日平均（{week_avg:,}歩）より少なめ"
                else:
                    line += f"。直近7日平均（{week_avg:,}歩）と同程度"
            lines.append(line)
        if sleep_min is not None:
            h, m = divmod(sleep_min, 60)
            sleep_str = f"{h}時間{m}分" if m else f"{h}時間"
            if sleep_min >= 420:
                sleep_comment = "しっかり眠れた"
            elif sleep_min >= 360:
                sleep_comment = "まあまあの睡眠"
            else:
                sleep_comment = "少し睡眠が短め"
            lines.append(f"・睡眠時間: {sleep_str}（{sleep_comment}）")
        if health_data.get("distance_km"):
            lines.append(f"・移動距離: {health_data['distance_km']}km")
        if health_data.get("calories"):
            lines.append(f"・消費カロリー: 約{health_data['calories']:,}kcal")
        if health_data.get("active_minutes"):
            lines.append(f"・アクティブ時間: {health_data['active_minutes']}分")
        if health_data.get("exercises"):
            lines.append("・検出された運動: " + "、".join(health_data["exercises"]))
        if lines:
            lines = [f"[H{i}] {line.lstrip('・')}" for i, line in enumerate(lines, 1)]
            extra_sections += "\n【健康データ（Fitbit）】\n" + "\n".join(lines) + "\n"
    if week_posts:
        lines = [f"・{p['date']} 「{p['title']}」: {p['summary']}" for p in week_posts]
        extra_sections += "\n【今週の記事一覧】\n" + "\n".join(lines) + "\n"
    if news_headlines:
        lines = []
        for n in news_headlines:
            line = f"・{n['title']}"
            if n.get("description"):
                line += f"\n  概要: {n['description']}"
            line += f"\n  URL: {n['url']}"
            lines.append(line)
        extra_sections += "\n【本日のニュース】\n" + "\n".join(lines) + "\n"

    if has_memo:
        combined = "\n".join(f"[M{i}] {m}" for i, m in enumerate(messages, 1))
        memo_section = f"\n【メモ】\n{combined}\n"
        requirements = """\
- 【メモ】の各行は一つ残らず記事に反映する。一部だけを取り上げて他を省略しない。短いメモや些細なメモも必ず一文以上で触れる
- 【今日の予定】【GitHub 活動】【訪問場所】【鑑賞した映画】など、提供された補足情報も各項目を全て本文のどこかで必ず記述する。要約して間引いたり、項目を省略したりしない
- メモの内容を自然な日記文に仕上げる。過度な装飾・大げさな表現・接続詞の多用は避ける
- 話題が変わるごとに <p> タグで段落を分け、読みやすくする
- 大きく話題が変わる箇所のみ <h3> タグでサブタイトルをつける。細かい話題ごとにはつけない
- 補足情報（カレンダー・GitHub・訪問場所・映画・健康データ）はメモとは独立した段落として記述する。メモの話題と無理につなげない
- 天気は冒頭に一文で添える程度でよい
- 【共有URL】がある場合は、本文とは別に「本日の気になったインターネット」セクションを設ける
  - 形式: <p><b>本日の気になったインターネット</b></p><ul><li><a href="URL">タイトル</a> - 紹介文</li>...</ul>
  - 各リンクには必ず1文の紹介文を添える（「紹介文」という語をそのまま書かない）
- カレンダーの予定に含まれる著名な会社名・組織名・個人名は、そのまま記載せず「ある会社」「ある団体」「知人」などの曖昧な表現に置き換える"""
    else:
        memo_section = ""
        requirements = """\
- 【メモ】がないため、天気・予定・健康データ・ニュースを中心にまとめる
- 冒頭付近で「今日はtelegramへのメモ投稿がなかった」旨に一文だけさらっと触れる。エラーや異常があったかのような書き方はせず、「特に記録することもなく過ぎた一日だった」のような、日記として自然な軽いトーンにする
- 【今日の予定】【GitHub 活動】【訪問場所】【鑑賞した映画】など、提供された補足情報は各項目を全て本文のどこかで必ず記述する。項目を省略しない
- 天気は短く触れる程度でよい
- 【健康データ（Fitbit）】がある場合は、歩数や睡眠について本文中で必ず触れる
- 【本日のニュース】がある場合は「本日のニュースピックアップ」セクションを設ける
  - 形式: <p><b>本日のニュースピックアップ</b></p><ul><li><a href="URL">タイトル</a> - 概要</li>...</ul>
  - ニュースは事実のみ掲載し、個人的な意見や感想は加えない
- カレンダーの予定に含まれる著名な会社名・組織名・個人名は、そのまま記載せず「ある会社」「ある団体」「知人」などの曖昧な表現に置き換える"""

    if backfilling:
        # 保持期間や障害でメモが失われていることがあるので、無かったとは書かせない
        requirements = re.sub(
            r"- 【メモ】がないため.*\n- 冒頭付近で.*\n",
            "- 天気・予定・健康データなど、提供された情報を中心にまとめる\n", requirements)
        requirements += "\n- メモやその投稿の有無、記録が残っていないことには触れない"

    feedback_section = ""
    if missing_feedback:
        fb = "\n".join(f"・{x}" for x in missing_feedback)
        feedback_section = f"""
【前回の生成で漏れていた項目】
前回の生成では以下の項目が記事に反映されていませんでした。今回は必ず全て本文に反映してください。
{fb}
"""

    weekly_req = ""
    if week_posts:
        weekly_req = """
- 今日は日曜のため、本文の末尾（「本日のよかったこと」の直前）に <h3>今週のダイジェスト</h3> セクションを設ける
  - 【今週の記事一覧】をもとに、1週間の出来事の流れが分かる文章を3〜5文でまとめる
  - 記事タイトルの羅列にせず、印象的な出来事を拾って自然な振り返りの文章にする"""

    prompt = f"""\
以下は{today_str}の情報です。これをブログ記事としてまとめてください。

【文体の参考例】
以下は理想とする文体・トーンのサンプルです。この雰囲気に合わせて書いてください。

---
今日の京都は朝から雲が多めで、気温も少し肌寒かった。

午前中は仕事の打ち合わせが立て続けにあって、気づいたらお昼を回っていた。お腹もすいたし、気分転換に以前から気になっていたタコスの店へ。見た目はかわいいんだけど、これで1,000円かあ……というのが正直なところ。おいしかったけど、もう少しボリュームがほしかった。

帰宅してからはむちゅこの宿泊学習の準備を少し手伝った。要項がYouTube動画で届くのは今どきだなと思いつつ、AIに書き出してもらったら持ち物リストが5分で完成。便利な時代になったものだ。

夜はモンハンを少しやったけど、最近なんとなく集中できていない。そろそろ潮時かもしれない。
---

【用語の解釈】（メモに以下の用語が登場した場合のみ、括弧内の意味として解釈する）
- コスパ → スポーツクラブでの運動
- ブラサカ → ブラインドサッカー（子どもの習い事）
- みやこきっず → 合唱（子どもの習い事）
- まーちゃん → 妻

【絶対に守るルール】
- メモ・補足情報に記載のない事実・行動・感情は一切追加しない
- 時間帯（午前・午後・朝・夜など）はメモに明記されている場合のみ記述する
- メモに「昨日」「一昨日」「先週」「さっき」「明日」「来週」などの時間表現がある場合は、その時間関係をそのまま保って記事にする。{today_str}の出来事に置き換えない
  - 過去を指すメモは過去の出来事として書く。悪い例：「昨日は久しぶりに走った」というメモを「今日は久しぶりに走った」と書く
  - 未来を指すメモは予定・見込みとして書き、済んだ出来事にしない。悪い例：「明日は病院」というメモを「病院に行った」と書く
  - 本文でも「昨日」「明日」などの相対表現をそのまま使ってよい。具体的な日付に言い換える必要はない
- 上記の用語解釈はメモに該当の用語が含まれる場合にのみ使用する。メモにない話題を補うために使わない
- メモの出来事と補足情報（カレンダー・GitHub・天気など）を因果関係・時系列・感想でつなげた文を作らない
  - 悪い例：「お腹が空いたので、午後のコスパで運動しようと思います」（メモとカレンダーを無理に結合）
  - 悪い例：「天気が良かったので外出が楽しめた」（メモに記載がない場合）
- メモの内容と補足情報は、話題ごとに独立した段落として別々に記述する
- 【最重要】提供されたデータ（メモの各行・予定の各件・その他セクションの各項目）は全て記事に反映する。出力する前に、各セクションの全項目が本文に含まれているかを一つずつ確認し、漏れがあれば追記してから出力する
- 各データ項目の先頭にある [M1] [C1] のような ID は本文には書かない。本文に ID を含めてはならない
- coverage には、提供された全ての ID をキーとして必ず含める。値はその項目に触れている箇所を
  本文から連続する15文字以上そのまま写した文字列にする
  - 本文に存在しない文字列を coverage に書いてはならない。要約・言い換えも不可
  - 該当箇所が本文に無い場合は、まず本文にその内容を書き足してから抜粋を写すこと
{feedback_section}
【要件】
{requirements}{weekly_req}
- 【健康データ（Fitbit）】がある場合は、メモの有無にかかわらず、記載のある項目（歩数・睡眠時間・移動距離・消費カロリー・アクティブ時間・検出された運動）は全て本文中で触れる。歩数と睡眠には一言感想を添える（例：「今日はよく歩いた」「あまり動けなかったので明日は意識したい」「しっかり眠れた」など）。大げさにせず、さらっと触れる程度でよい
- ポジティブな出来事は少しだけ前向きに表現してよいが、大げさにしない
- タイトルは 20 字以内で簡潔に
- 本文の末尾に「本日のよかったこと」セクションを必ず追加する
  - メモ・補足情報に実際に登場するポジティブな要素を 3 つ選ぶ。なければ記載された出来事を前向きに解釈して補う
  - 形式: <p><b>本日のよかったこと</b></p><ul><li>...</li><li>...</li><li>...</li></ul>
- マークダウン不可
- 使用する文字は JIS X 0208 の範囲に限る。en ダッシュ（–）・em ダッシュ（—）・カーリークォート（' ' " "）・黒丸（•）などの欧文特殊記号は使用しない
- summary には、本文に書いた主な出来事を100字程度の1段落でまとめる。本文にない事柄や固有名詞は書かない
- 必ず以下の JSON 形式のみで返す（コードブロック不要）:
{{"title": "記事タイトル", "body": "<h3>...</h3><p>...</p>...<p><b>本日のよかったこと</b></p><ul><li>...</li></ul>", "coverage": {{"M1": "本文からそのまま写した抜粋", "C1": "..."}}, "summary": "本文の要約"}}
{memo_section}
{extra_sections}"""

    # 形式が崩れた応答は作り直せば直ることが多いので、30分待たずにその場で再生成する
    # （Actions のログは公開されるため、応答の本文はエラーに含めない）
    reason = ""
    for i in range(3):
        raw_text = _call_gemini(prompt)
        try:
            article = json.loads(raw_text, strict=False)  # 文字列中の生の改行を許す
        except json.JSONDecodeError as e:
            reason = f"JSON として不正（{e.msg}、{len(raw_text)} 文字）"
        else:
            if (isinstance(article, dict)
                    and all(isinstance(article.get(k), str) and article[k].strip()
                            for k in ("title", "body"))):
                return article
            reason = "title / body がない"
        print(f"  [WARN] Gemini の応答形式が不正（{i + 1}/3）: {reason}")
    raise RuntimeError(f"Gemini の応答形式が不正: {reason}")


def notify_telegram_error(message: str) -> None:
    """エラー発生時に Telegram へ失敗通知を送る。"""
    notify.send_error(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, message)


def normalize_for_legacy_encoding(text: str) -> str:
    """EUC-JP / Shift-JIS で表現できない Unicode 文字を近似文字に置換する。
    Gemini が生成するテキストに含まれる欧文記号をブログ投稿前に正規化する。
    """
    replacements = {
        '\u2013': 'ー',   # en dash → 長音符
        '\u2014': '―',   # em dash → 水平線（JIS X 0208 に存在）
        '\u2015': '―',   # horizontal bar（念のため）
        '\u2018': "'",   # left single quotation mark
        '\u2019': "'",   # right single quotation mark
        '\u201c': '"',   # left double quotation mark
        '\u201d': '"',   # right double quotation mark
        '\u2022': '・',  # bullet → 中点
        '\u00b7': '・',  # middle dot → 中点
        '\u00d7': '×',  # multiplication sign（JIS X 0208 に存在）
        '\u00f7': '÷',  # division sign（JIS X 0208 に存在）
        '\u00a0': ' ',   # non-breaking space → 通常スペース
    }
    for char, replacement in replacements.items():
        text = text.replace(char, replacement)
    return text


JUGEM_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36")


def jugem_login() -> tuple:
    """JUGEM にログインし (opener, manage_base_url) を返す。"""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    # CSRF トークン取得
    req = urllib.request.Request(
        "https://jugem.jp/login", headers={"User-Agent": JUGEM_UA})
    with opener.open(req, timeout=20) as res:
        login_html = res.read().decode("utf-8", errors="ignore")
    token_m = (
        re.search(r'<input[^>]+name=["\']_token["\'][^>]+value=["\']([^"\']+)["\']', login_html)
        or re.search(r'<input[^>]+value=["\']([^"\']+)["\'][^>]+name=["\']_token["\']', login_html)
    )
    csrf_token = token_m.group(1) if token_m else ""
    if not csrf_token:
        for c in jar:
            if c.name == "XSRF-TOKEN":
                csrf_token = urllib.parse.unquote(c.value)
                break
    # ログイン POST
    data = urllib.parse.urlencode({
        "_token": csrf_token, "account_name": JUGEM_USER,
        "password": JUGEM_PASS, "is_sub_user": "0",
        "redirect_url": "", "isSavePass": "0",
    }).encode()
    req = urllib.request.Request(
        "https://jugem.jp/login", data=data,
        headers={"User-Agent": JUGEM_UA,
                 "Content-Type": "application/x-www-form-urlencoded",
                 "Referer": "https://jugem.jp/login"},
        method="POST"
    )
    with opener.open(req, timeout=20) as res:
        manage_url = res.geturl()
    if "jugem.jp/login" in manage_url:
        raise RuntimeError(f"JUGEM ログイン失敗（ログインページに留まった）: {manage_url}")
    manage_base = manage_url.split("?")[0]
    return opener, manage_base


def _decode_jugem_response(raw: bytes, content_type: str) -> str:
    """JUGEM レスポンスを Content-Type に応じてデコードする。"""
    ct = content_type.lower()
    if "shift_jis" in ct or "shift-jis" in ct:
        return raw.decode("shift_jis", errors="replace")
    if "euc" in ct:
        return raw.decode("euc-jp", errors="replace")
    return raw.decode("utf-8", errors="ignore")



_DATE_FIELD_PATTERNS = (
    ("year",   re.compile(r"year", re.IGNORECASE)),
    ("month",  re.compile(r"month|(^|_)mon($|_)", re.IGNORECASE)),
    ("day",    re.compile(r"(^|_)day($|_)", re.IGNORECASE)),
    ("hour",   re.compile(r"hour", re.IGNORECASE)),
    ("minute", re.compile(r"minute|(^|_)min($|_)", re.IGNORECASE)),
)


def find_date_fields(field_names: list[str]) -> dict[str, str]:
    """投稿フォームの項目名から日時指定用の年・月・日・時・分の項目を探す。

    年・月・日のいずれかが見つからなければ空 dict（日時指定は使わない）。
    """
    found: dict[str, str] = {}
    for key, pat in _DATE_FIELD_PATTERNS:
        for name in field_names:
            if name not in found.values() and pat.search(name):
                found[key] = name
                break
    if not all(k in found for k in ("year", "month", "day")):
        return {}
    return found


def post_to_jugem(title: str, body: str, post_at=None, before_submit=None) -> str:
    """JUGEM ブログ管理画面フォームで記事を投稿する。

    post_at（JST の datetime）を渡すと、記事の投稿日時をその日時に指定する。
    before_submit を渡すと、日時を指定できない場合は投稿せず、送信の直前に呼び出す。
    """
    opener, manage_base = jugem_login()
    print(f"  → ログイン成功: {manage_base}")

    def do_get(url):
        req = urllib.request.Request(url, headers={
            "User-Agent": JUGEM_UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "ja,en;q=0.9",
        })
        with opener.open(req, timeout=20) as res:
            raw = res.read()
            ct = res.headers.get("Content-Type", "")
            text = _decode_jugem_response(raw, ct)
            if DEBUG:
                print(f"  [DEBUG] GET {url}")
                print(f"  [DEBUG]   → final: {res.geturl()}")
                print(f"  [DEBUG]   → Content-Type: {ct}")
            return text, res.geturl()

    def do_post(url, params, encoding="utf-8", extra_headers=None):
        # EUC-JP / Shift-JIS の場合、表現できない Unicode 文字を正規化してからエンコード
        if encoding in ("euc-jp", "euc_jp", "shift_jis", "shift-jis"):
            params = {k: normalize_for_legacy_encoding(v) if isinstance(v, str) else v
                      for k, v in params.items()}
        # 絵文字や機種依存文字など表現できない文字は、ブラウザのフォーム送信と同じく数値文字参照にする
        data = urllib.parse.urlencode(
            params, encoding=encoding, errors="xmlcharrefreplace").encode('ascii')
        h = {
            "User-Agent": JUGEM_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "ja,en;q=0.9",
        }
        if extra_headers:
            h.update(extra_headers)
        if DEBUG:
            print(f"  [DEBUG] POST {url}")
            print(f"  [DEBUG]   encoding={encoding}, keys={list(params.keys())}")
        req = urllib.request.Request(url, data=data, headers=h, method="POST")
        with opener.open(req, timeout=20) as res:
            raw = res.read()
            ct = res.headers.get("Content-Type", "")
            text = _decode_jugem_response(raw, ct)
            if DEBUG:
                print(f"  [DEBUG]   → final: {res.geturl()}")
                print(f"  [DEBUG]   → Content-Type: {ct}")
                if privacy.show_private():
                    print(f"  [DEBUG]   → body[:500]: {text[:500]!r}")
            return text, res.geturl()

    # ── 記事投稿フォームを取得（rich view: csrf_token が含まれる）──
    entry_html, entry_final = do_get(f"{manage_base}?mode=entry&view=rich")
    if "jugem.jp/login" in entry_final:
        raise RuntimeError(f"セッション未確立: {entry_final}")
    print(f"  → 投稿フォームURL: {entry_final}")

    # フォームの action を取得
    form_action_m = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', entry_html, re.IGNORECASE)
    form_action = urllib.parse.urljoin(entry_final, form_action_m.group(1) if form_action_m else "")

    # フォームのエンコーディングを meta charset から推定
    charset_m = re.search(r'charset=["\']?([^"\'\s;>]+)', entry_html, re.IGNORECASE)
    form_encoding = "utf-8"
    if charset_m:
        cs = charset_m.group(1).lower().replace("-", "_")
        if "shift_jis" in cs or "sjis" in cs:
            form_encoding = "shift_jis"
        elif "euc_jp" in cs or "euc-jp" in cs:
            form_encoding = "euc-jp"

    # form_action の URL から view= パラメータを除去する
    # （view=rich はエディタ表示用であり、POST 時に残っていると insert が無視される）
    parsed = urllib.parse.urlparse(form_action)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    qs.pop('view', None)
    form_action = parsed._replace(query=urllib.parse.urlencode(qs, doseq=True)).geturl()

    if privacy.show_private():
        print(f"  [DEBUG] form_action={form_action!r}")
        print(f"  [DEBUG] form_encoding={form_encoding}")

    # hidden fields を収集（name/value 順序どちらでも対応）
    hidden = {}
    for m in re.finditer(
        r'<input[^>]+(?:type=["\']hidden["\'][^>]*name=["\']([^"\']+)["\'][^>]*value=["\']([^"\']*)["\']'
        r'|name=["\']([^"\']+)["\'][^>]*type=["\']hidden["\'][^>]*value=["\']([^"\']*)["\']'
        r'|value=["\']([^"\']*)["\'][^>]*name=["\']([^"\']+)["\'][^>]*type=["\']hidden["\'])',
        entry_html, re.IGNORECASE
    ):
        g = m.groups()
        if g[0]:   name, value = g[0], g[1]
        elif g[2]: name, value = g[2], g[3]
        elif g[5]: name, value = g[5], g[4]
        else: continue
        hidden[name] = value

    # select 要素のデフォルト値を収集（category_id など）
    selects = {}
    for m in re.finditer(
        r'<select[^>]+name=["\']([^"\']+)["\'][^>]*>(.*?)</select>',
        entry_html, re.IGNORECASE | re.DOTALL
    ):
        sel_name = m.group(1)
        sel_body = m.group(2)
        # selected="selected" のオプションを優先
        sel_m = re.search(r'<option[^>]+value=["\']([^"\']*)["\'][^>]*selected', sel_body, re.IGNORECASE)
        if not sel_m:
            # なければ最初のオプション
            sel_m = re.search(r'<option[^>]+value=["\']([^"\']*)["\']', sel_body, re.IGNORECASE)
        selects[sel_name] = sel_m.group(1) if sel_m else ""

    if privacy.show_private():
        print(f"  [DEBUG] hidden: {hidden}")
        print(f"  [DEBUG] selects: {selects}")

    # 投稿日時の指定欄（値は出さず項目名のみログに残す）
    field_names = list(dict.fromkeys(re.findall(
        r'<(?:input|select)\b[^>]*\bname=["\']([^"\']+)["\']', entry_html, re.IGNORECASE)))
    date_params: dict[str, str] = {}
    if post_at is not None:
        date_fields = find_date_fields(field_names)
        if date_fields:
            values = {"year": str(post_at.year), "month": f"{post_at.month:02d}",
                      "day": f"{post_at.day:02d}", "hour": f"{post_at.hour:02d}",
                      "minute": f"{post_at.minute:02d}"}
            date_params = {name: values[key] for key, name in date_fields.items()}
            print(f"  → 投稿日時を {post_at.strftime('%Y-%m-%d %H:%M')} に指定（項目: {date_fields}）")
        elif before_submit is not None:
            raise RuntimeError("投稿フォームに日時指定欄が見つからないため補完できません")
        else:
            print("  [WARN] 投稿フォームに日時指定欄が見つからないため、現在時刻で投稿します")
            print(f"  [WARN] フォームの項目名: {field_names}")

    # POST 前のフォーム HTML に含まれる eid を記録（比較用）
    pre_eids = set(re.findall(r'eid=(\d+)', entry_html))

    # ── 4. 全フィールド + action=insert で POST ──
    insert_params = {
        **hidden,
        # select フィールド（category_id など）を個別に追加（hidden との重複を避ける）
        "category_id": selects.get("category_id", "0"),
        "theme_id":    selects.get("theme_id", "0"),
        "accept_cm":   selects.get("accept_cm", "0"),
        "ping_state":  selects.get("ping_state", "1"),
        "title":       title,
        "description": body,
        "sequel":      "",
        "state":       "1",   # 1=公開, 0=下書き（JUGEM の実際の仕様に合わせる）
        "set_date":    "0",   # 1 にすると年月日時分の指定が無視され、投稿した瞬間の日時になる
        **date_params,
        "action":      "insert",
    }
    try:
        pre_rss = _fetch_rss_eids()
    except Exception as e:
        print(f"  [WARN] 投稿前の RSS 取得失敗: {_format_http_error(e)}")
        pre_rss = None

    def find_posted_eid(reason: str) -> str:
        """投稿の成否が不明なとき、RSS に増えた記事があればその eid を返す。

        確かめられなければ FatalError。再試行すると二重投稿になり得るため。
        """
        print(f"  [WARN] 投稿結果が不明（{reason}）。RSS で確認します")
        time.sleep(10)
        # 古い日付の記事は RSS（最新30件）に載らないので、増えていなくても未投稿とは言えない
        checkable = (pre_rss is not None
                     and (post_at is None or datetime.now(JST) - post_at < timedelta(days=14)))
        new: set[str] = set()
        try:
            new = _fetch_rss_eids() - (pre_rss or set())
        except Exception as e:
            print(f"  [WARN] RSS 取得失敗: {_format_http_error(e)}")
            checkable = False
        if checkable and new:
            return max(new, key=int)
        if checkable:
            raise RuntimeError(f"JUGEM 投稿失敗: {reason}")
        raise FatalError(f"JUGEM に投稿できたか確認できません。二重投稿を避けるため再試行しません: {reason}")

    if before_submit is not None:
        before_submit()
    try:
        done_html, done_final = do_post(
            form_action,
            insert_params,
            encoding=form_encoding,
            extra_headers={"Referer": entry_final},
        )
    except Exception as e:
        return find_posted_eid(_format_http_error(e))
    print(f"  → POST 完了 URL: {done_final}")

    # 成功判定1: リダイレクト先 URL に eid が含まれている場合
    eid_m = re.search(r'eid=(\d+)', done_final)
    if eid_m:
        return eid_m.group(1)

    # 成功判定2: JUGEM はフォームを再表示する場合がある
    # POST 後の HTML に現れた新規 eid（= POST 前に存在しなかった eid）を新記事とみなす
    post_eids = set(re.findall(r'eid=(\d+)', done_html))
    new_eids = post_eids - pre_eids
    if DEBUG:
        print(f"  [DEBUG] pre_eids={sorted(pre_eids, key=int)}")
        print(f"  [DEBUG] post_eids={sorted(post_eids, key=int)}")
        print(f"  [DEBUG] new_eids={sorted(new_eids, key=int)}")
    if new_eids:
        new_eid = max(new_eids, key=int)
        print(f"  → 新規 eid 検出: {new_eid}")
        return new_eid

    return find_posted_eid(f"新規 eid を検出できませんでした (URL={done_final})")


def notify_telegram(title: str, body: str, blog_url: str, note: str = "") -> None:
    """ブログ記事の内容を Telegram に通知する（HTML タグを平文変換）。note は末尾に添える。"""
    text = body
    text = re.sub(r'<li[^>]*>', '・', text, flags=re.IGNORECASE)
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</p>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<h\d[^>]*>', '\n【', text, flags=re.IGNORECASE)
    text = re.sub(r'</h\d>', '】\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n{3,}', '\n\n', html.unescape(text)).strip()
    # sendMessage の上限は 4096 文字。超えると通知自体が届かないので本文を切り詰める
    if len(text) > 3500:
        text = text[:3500] + "…（続きはブログで）"

    message = f"📝 {title}\n\n{text}\n\n🔗 {blog_url}" + (f"\n\n{note}" if note else "")

    payload = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID,
        "text":    message,
    }).encode()
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            result = json.loads(res.read())
        if not result.get("ok"):
            print(f"  [WARN] Telegram 通知失敗: {result}")
    except Exception as e:
        # 投稿は済んでいるので、ここで例外を出すと再試行で二重投稿になる
        print(f"  [WARN] Telegram 通知エラー: {_format_http_error(e)}")


def blog_post_datetime(target_date, now=None):
    """ブログ上の投稿日時。対象日の 23:59 とし、未来日時（予約投稿扱い）にはしない。"""
    now = (now or datetime.now(JST)).replace(second=0, microsecond=0)
    end_of_day = datetime(target_date.year, target_date.month, target_date.day, 23, 59, tzinfo=JST)
    return min(now, end_of_day)


def check_posted_date(post_id: str, title: str, target_date) -> None:
    """投稿された記事の日付が対象日になっているかを RSS で確かめ、ずれていれば警告する。"""
    try:
        posts = _fetch_blog_posts(target_date, datetime.now(JST).date())
    except Exception as e:
        print(f"  [WARN] 投稿日の確認に失敗: {e}")
        return
    # 同じ題名の別記事と取り違えないよう eid で照合する
    dates = [p["date"] for p in posts if re.search(rf"[?&]eid={post_id}(?!\d)", p["url"])]
    if not dates:
        print("  [WARN] RSS に投稿した記事がまだ見つからないため、投稿日を確認できませんでした")
    elif target_date.isoformat() not in dates:
        msg = f"記事「{title}」の日付が対象日 {target_date} ではなく {dates[0]} になっています"
        print(f"  [WARN] {msg}")
        notify_telegram_error(msg)
    else:
        print(f"  → 記事の日付が対象日 {target_date} であることを確認")


def save_daily_record(target_date, post_id: str, article: dict, stats: dict,
                      location_names: list[str], movie_infos: list[dict], health_data: dict) -> None:
    """投稿した日の記録を Gist に残す。

    投稿は済んでいるので、失敗しても例外を出さない（出すと再試行で二重投稿になる）。
    """
    if not (GIST_ID and GIST_TOKEN):
        print("  [WARN] GIST_ID / GIST_TOKEN が未設定のため日次記録を保存しません")
        return
    try:
        memos_known = "memo_count" in stats
        movies = [m["title"] for m in movie_infos if m.get("title")]
        metrics = {
            **stats,
            **{k: health_data.get(k)
               for k in ("steps", "sleep_minutes", "calories", "active_minutes")},
            # 空リストを「なし」とみなせるのは、元データを読めているときだけ
            "movies": movies if movies or (memos_known and "event_count" in stats) else None,
            "places": location_names if location_names or stats.get("location_count") == 0 else None,
        }
        record = daily_record.build(
            target_date.isoformat(), post_id, article["title"],
            daily_record.make_summary(article.get("summary"), article["body"]),
            datetime.now(JST).isoformat(timespec="seconds"), metrics,
        )
        daily_record.save(GIST_ID, GIST_TOKEN, record)
        print("  → 日次記録を保存")
    except Exception as e:
        msg = f"記事は投稿済みですが、{target_date} の日次記録を保存できませんでした: {_format_http_error(e)}"
        print(f"  [WARN] {msg}")
        try:
            notify_telegram_error(msg)
        except Exception:
            pass


BACKFILL_NOTE = "この記事は、後日あらためてまとめたものです。"


def gcal_failed(stats: dict) -> bool:
    """カレンダーを全部または一部読めなかったか。未設定なら失敗とみなさない。"""
    return (all([GCAL_CLIENT_ID, GCAL_CLIENT_SECRET, GCAL_REFRESH_TOKEN])
            and "event_count" not in stats)


def unset_note() -> str:
    """設定が空のため記事に載らない項目を知らせる文。設定漏れに気づけるよう投稿通知に添える。"""
    parts = []
    if not all([GCAL_CLIENT_ID, GCAL_CLIENT_SECRET, GCAL_REFRESH_TOKEN]):
        parts.append("カレンダーの予定")
    if not all([GHEALTH_CLIENT_ID, GHEALTH_CLIENT_SECRET, GHEALTH_REFRESH_TOKEN]):
        parts.append("健康データ")
    return f"⚠️ 設定が空のため記事に載せていません: {'、'.join(parts)}" if parts else ""


def notify_gcal_failure(target_date, stats: dict) -> None:
    """カレンダーを読めなかったことを知らせる。

    投稿は済んでいるので、失敗しても例外を出さない（出すと再試行で二重投稿になる）。
    """
    if not gcal_failed(stats):
        return
    try:
        notify_telegram_error(
            f"記事は投稿済みですが、{target_date} のカレンダーの予定を全部または一部取得できませんでした。"
            "原因は実行ログを確認してください")
    except Exception as e:
        print(f"  [WARN] カレンダー取得失敗の通知に失敗: {type(e).__name__}")


def ensure_material(stats: dict, messages, gcal_events, github_activity,
                    location_names, movie_infos) -> None:
    """補完記事の材料があるかを確かめる。天気・健康データだけでは記事にしない。

    取得に失敗して空になっている可能性があれば、材料不足とせず通常の失敗として扱う。
    """
    if any((messages, gcal_events, github_activity, location_names, movie_infos)):
        return
    unknown = (
        gcal_failed(stats)
        or (GITHUB_USERNAME and "github_count" not in stats)
        or stats.get("location_count") != 0
    )
    if unknown:
        raise RuntimeError("記事の材料を取得できませんでした")
    raise backfill.ThinMaterial("メモ・予定などの材料がありません")


def publish_day(run_target_date, before_submit=None) -> str:
    """1日分の記事を生成して投稿し、eid を返す。

    before_submit を渡すと補完として扱う。投稿を送信する直前に呼び、例外なら投稿しない。
    """
    backfilling = before_submit is not None
    stats: dict = {}  # 日次記録用の整形前の値。試行ごとに作り直す

    # 1. Telegram からメモ取得
    print("📨 Telegram からメッセージを取得中...")
    messages, url_summaries, location_names, movie_infos, target_date = get_today_messages(
        run_target_date, stats=stats)

    if messages:
        print(f"✅  {len(messages)} 件取得")
        for i, m in enumerate(messages if privacy.show_private() else [], 1):
            print(f"   {i}. {m[:60]}{'...' if len(m) > 60 else ''}")
        if url_summaries:
            print(f"   URL: {len(url_summaries)} 件取得")
        if location_names:
            print(f"   位置情報: {len(location_names)} 件取得")
        if movie_infos:
            print(f"   映画: {len(movie_infos)} 件取得")
    elif not backfilling:
        print("📰 今日のメモなし。ニュースピックアップ記事を生成します。")

    if backfilling and "memo_count" not in stats:
        raise RuntimeError("保存済みのメモを正しく読めませんでした")

    # 2. 補足情報を収集
    print("\n🌤️  補足情報を収集中...")
    weather = get_weather(WEATHER_LOCATION, target_date, stats=stats)
    if weather:
        print(f"   天気: {weather}")
    github_activity = get_github_activity(GITHUB_USERNAME, GH_API_TOKEN, target_date, stats=stats)
    if github_activity:
        print(f"   GitHub: {len(github_activity)} 件")
    gcal_events = get_gcal_events(
        GCAL_CLIENT_ID, GCAL_CLIENT_SECRET, GCAL_REFRESH_TOKEN, target_date, stats=stats)
    if gcal_events:
        print(f"   カレンダー: {len(gcal_events)} 件")

    # カレンダーの「映画 〇〇」予定は鑑賞した映画として扱う
    # （予定一覧からは除外し、TMDB 情報付きで【鑑賞した映画】に載せる）
    movie_event_pattern = re.compile(r"^(?:\d{1,2}:\d{2}|終日)\s+" + _MOVIE_TITLE_RE)
    remaining_events: list[str] = []
    for ev in gcal_events:
        m = movie_event_pattern.match(ev)
        title = m.group(1).strip() if m else ""
        if title and all(title != mi.get("title") for mi in movie_infos):
            movie_infos.append(fetch_movie_info(title))
            print("   カレンダーから映画を検出"
                  + (f": {title}" if privacy.show_private() else ""))
        else:
            remaining_events.append(ev)
    gcal_events = remaining_events

    news_headlines: list[dict] = []
    if backfilling:
        ensure_material(stats, messages, gcal_events, github_activity, location_names, movie_infos)

    if not messages and not backfilling:
        print("📰 Yahoo!ニュース取得中...")
        news_headlines = get_news_headlines(5, target_date)
        print(f"   ニュース: {len(news_headlines)} 件取得")

    # 健康データ（Google Fit / Fitbit Air）
    health_data: dict = {}
    if GHEALTH_REFRESH_TOKEN:
        print("💪 Google Fit から健康データを取得中...")
        health_data = get_health_data(
            GHEALTH_CLIENT_ID, GHEALTH_CLIENT_SECRET,
            GHEALTH_REFRESH_TOKEN, target_date, stats=stats,
        )
        if health_data:
            steps = health_data.get("steps")
            sleep_min = health_data.get("sleep_minutes")
            show = privacy.show_private()
            parts = []
            if not show:
                parts = [f"{len(health_data)} 項目を取得"]
            if show and steps is not None:
                parts.append(f"歩数 {steps:,}歩")
            if show and sleep_min is not None:
                h, m = divmod(sleep_min, 60)
                parts.append(f"睡眠 {h}時間{m}分" if m else f"睡眠 {h}時間")
            print(f"   健康データ: {', '.join(parts)}")
        else:
            print("   健康データ: 取得できませんでした（データなしまたはエラー）")

    # 日曜は週間ダイジェスト用に今週の記事一覧を収集
    week_posts: list[dict] = []
    if target_date.weekday() == 6:
        print("📚 日曜のため週間ダイジェスト用の記事を収集中...")
        week_posts = get_week_posts(target_date - timedelta(days=6), target_date)
        print(f"   今週の記事: {len(week_posts)} 件")

    # 3. Gemini で記事生成
    print("\n🤖 Gemini で記事を生成中...")
    article = format_with_gemini(
        messages, weather, github_activity, gcal_events,
        url_summaries, location_names, movie_infos, news_headlines,
        health_data=health_data,
        week_posts=week_posts,
        target_date=target_date,
        backfilling=backfilling,
    )
    title = article["title"]
    body  = article["body"]
    print(f"✅  タイトル: {title}")

    # 3.5 反映漏れチェック: 各データ項目に対応する本文の抜粋を Gemini に返させ、
    #     その抜粋が本文に実在するかを機械的に照合する。漏れがあれば再生成（最大2回）。
    #     それでも漏れたら記事末尾に追記する。
    data_items = coverage.build_labeled_items(
        messages, gcal_events, github_activity,
        url_summaries, location_names, movie_infos, health_data,
    )
    missing = coverage.find_missing(data_items, body, article.get("coverage"))
    max_retries = 1 if backfilling else 2
    for retry in range(1, max_retries + 1):
        if not missing:
            break
        print(f"⚠️  {len(missing)} 件が記事に未反映。再生成します ({retry}/{max_retries})...")
        for x in missing:
            # ログは公開されるので、本文ではなく種別だけを出す
            print(f"   - {x.split(':')[0]}")
        article = format_with_gemini(
            messages, weather, github_activity, gcal_events,
            url_summaries, location_names, movie_infos, news_headlines,
            health_data=health_data,
            week_posts=week_posts,
            target_date=target_date,
            backfilling=backfilling,
            missing_feedback=missing,
        )
        title = article["title"]
        body  = article["body"]
        missing = coverage.find_missing(data_items, body, article.get("coverage"))
    if missing:
        print(f"⚠️  再生成後も {len(missing)} 件が未反映のため、記事末尾に追記します")
        # 予定には会社名・個人名が含まれ得るため、原文のままでは公開しない
        events = [x for x in missing if x.startswith("予定: ")]
        lines = [x for x in missing if x not in events]
        if events:
            lines.append(f"そのほかの予定が{len(events)}件")
        lis = "".join(f"<li>{html.escape(x)}</li>" for x in lines)
        body += f"<p><b>そのほかの記録</b></p><ul>{lis}</ul>"

    if backfilling:
        body = f"<p>{BACKFILL_NOTE}</p>" + body

    # 4. JUGEM に投稿
    print("\n📝 JUGEM に投稿中...")
    post_id = post_to_jugem(
        title, body, post_at=blog_post_datetime(target_date),
        **({"before_submit": before_submit} if backfilling else {}))
    blog_url = f"{BLOG_BASE_URL}/?eid={post_id}"
    print(f"✅  投稿完了！ post_id = {post_id}")
    print(f"   URL: {blog_url}")
    save_daily_record(target_date, post_id, article, stats,
                      location_names, movie_infos, health_data)
    check_posted_date(post_id, title, target_date)

    # 5. Telegram に通知
    print("\n📨 Telegram に通知中...")
    notify_telegram(f"【補完】{target_date} {title}" if backfilling else title, body, blog_url,
                    note=unset_note())
    print("✅  Telegram 通知完了")
    notify_gcal_failure(target_date, stats)
    return post_id


# 補完はジョブの制限時間（200分）に収まるよう、起動からこの時間を過ぎていたら行わない
BACKFILL_START_LIMIT = timedelta(minutes=120)
BACKFILL_TIME_LIMIT = timedelta(minutes=30)


def run_backfill(run_target_date, started) -> None:
    """記事のない日があれば1日だけ補完する。通常の投稿が成功した後に呼ぶ。"""
    if not (GIST_ID and GIST_TOKEN):
        return
    now = datetime.now(JST)
    if now - started >= BACKFILL_START_LIMIT:
        print("  [補完] 残り時間が足りないため、今回は確認しません")
        return
    today = now.date()
    state = backfill.load_state(GIST_ID, GIST_TOKEN)

    def save():
        backfill.save_state(GIST_ID, GIST_TOKEN, state, today)

    if state is None:
        state = backfill.new_state(run_target_date)
        save()
        print(f"  [補完] {run_target_date} 以降の記事のない日を補完の対象にします")
        return
    if state["last_date"] == today.isoformat():
        print("  [補完] 今日は補完済みのため確認しません")
        return

    candidates = backfill.candidate_days(state["since"], run_target_date, today)
    before = json.dumps(state)
    try:
        missing = backfill.find_days_without_post(
            candidates, run_target_date, state, GIST_ID, GIST_TOKEN, BLOG_BASE_URL, time.sleep)
    except Exception as e:
        reason = _format_http_error(e)
        print(f"  [補完] 記事の有無を確認できないため補完しません: {reason}")
        state["failures"] += 1
        save()
        if state["failures"] == backfill.NOTIFY_FAILURES:
            notify_telegram_error(
                f"記事のない日の確認に{backfill.NOTIFY_FAILURES}回続けて失敗しました（投稿には影響ありません）: {reason}")
        return
    state["failures"] = 0

    notices: list[str] = []

    def unknown_notice(day):
        return (f"{day} の補完記事を投稿できたか確認できません。二重投稿を避けるため自動では再投稿しません。"
                "ブログを確認してください")

    def give_up(day, entry, reason):
        entry["status"] = backfill.GAVE_UP
        notices.append(f"{day} は記事がありませんが、補完を打ち切りました: {reason}")

    chosen = None
    for day in missing:
        entry = state["days"].get(day.isoformat())
        if entry and entry["status"] == backfill.POSTING:
            entry["notified"] = True
            notices.append(unknown_notice(day))
        elif entry and entry["attempts"] >= backfill.MAX_ATTEMPTS:
            give_up(day, entry, f"{entry['attempts']}回試行しましたが完了しませんでした")
        elif chosen is None:
            chosen = day

    if chosen is None:
        if json.dumps(state) != before:
            save()
    else:
        entry = state["days"].setdefault(
            chosen.isoformat(), {"status": backfill.PENDING, "attempts": 0})
        entry["attempts"] += 1
        state["last_date"] = today.isoformat()
        save()  # 記録できなければここで例外になり、補完しない
    # 保存できてから送る（保存できないまま毎日送り続けないため）
    for text in notices:
        notify_telegram_error(text)
    if chosen is None:
        return

    print(f"\n🩹 {chosen} の記事がないため補完します（{entry['attempts']} 回目）", flush=True)
    sent = False

    def before_submit():
        nonlocal sent
        entry["status"] = backfill.POSTING
        save()
        sent = True

    global _gemini_deadline, _gemini_stop_on_429
    previous = (_gemini_deadline, _gemini_stop_on_429)
    _gemini_deadline = datetime.now(JST) + BACKFILL_TIME_LIMIT
    _gemini_stop_on_429 = True
    notice = ""
    try:
        publish_day(chosen, before_submit)
        entry["status"] = backfill.POSTED
    except Exception as e:
        reason = _format_http_error(e)
        print(f"  [補完] 失敗: {reason}", flush=True)
        if sent:
            # 送信後の失敗は投稿の成否が分からない。posting のまま残して再投稿しない
            entry["notified"] = True
            notice = unknown_notice(chosen)
        else:
            entry["status"] = backfill.PENDING  # 送信していないことは確実
            if isinstance(e, backfill.ThinMaterial) or entry["attempts"] >= backfill.MAX_ATTEMPTS:
                entry["status"] = backfill.GAVE_UP
                notice = f"{chosen} は記事がありませんが、補完を打ち切りました: {reason}"
    finally:
        _gemini_deadline, _gemini_stop_on_429 = previous

    # 保存できないと次回も同じ通知になり得るので、保存できてから送る
    try:
        save()
    except Exception as e:
        print(f"  [補完] 状態を保存できませんでした: {_format_http_error(e)}")
        if not sent:
            return
    if notice:
        notify_telegram_error(notice)


def main():
    print(f"=== 実行開始: {datetime.now(JST).strftime('%Y-%m-%d %H:%M JST')} ===", flush=True)

    test_mode = os.environ.get("TEST_MODE", "").lower() in ("1", "true", "yes")

    # ── TEST_MODE: 1回だけ固定文字列で投稿して終了 ──
    if test_mode:
        print("🔧 TEST_MODE: Telegram/Gemini をスキップして固定文字列で投稿します。")
        title = "テスト投稿"
        body  = "<p>これは接続確認用のテスト投稿です。自動投稿スクリプトから送信されました。</p>"
        post_id = post_to_jugem(title, body)
        blog_url = f"{BLOG_BASE_URL}/?eid={post_id}"
        print(f"✅  投稿完了！ post_id = {post_id}")
        print(f"   URL: {blog_url}")
        notify_telegram(title, body, blog_url)
        print("✅  Telegram 通知完了")
        return

    # ── 通常モード: 起動から RETRY_WINDOW の間リトライ ──
    now = started = datetime.now(JST)
    # ワークフローの timeout-minutes（200分）より短くし、強制終了される前に
    # 自分で失敗を確定させて Telegram へエラー通知を送れるようにする
    deadline = now + RETRY_WINDOW
    # 締切直前に始まった試行も timeout-minutes の前に終わるようにする
    global _gemini_deadline
    _gemini_deadline = deadline + timedelta(minutes=15)
    print(f"  投稿締切: {deadline.strftime('%Y-%m-%d %H:%M JST')}", flush=True)
    # リトライ中に 18:00 をまたいでも対象日が変わらないよう、起動時に一度だけ決める
    override = os.environ.get("TARGET_DATE", "").strip()
    run_target_date = resolve_target_date(now, override)
    print(f"  記事の対象日: {run_target_date}", flush=True)

    last_error: str = ""
    attempt = 0
    while True:
        now = datetime.now(JST)
        if now >= deadline:
            raise RuntimeError(
                f"{deadline.strftime('%H:%M JST')} までに投稿できませんでした（{attempt} 回試行）。"
                + (f" 最後のエラー: {last_error}" if last_error else "")
            )

        attempt += 1
        print(f"\n--- 試行 {attempt} 回目: {now.strftime('%H:%M JST')} ---", flush=True)

        try:
            publish_day(run_target_date)
            break  # 成功: ループ終了

        except FatalError as e:
            print(f"\n❌ 試行 {attempt} 失敗（再試行しません）: {e}", flush=True)
            raise
        except Exception as e:
            last_error = _format_http_error(e)
            print(f"\n❌ 試行 {attempt} 失敗: {last_error}", flush=True)

            next_time = datetime.now(JST) + timedelta(minutes=30)
            if next_time >= deadline:
                raise RuntimeError(
                    f"試行 {attempt} 回失敗し、次の試行時刻 ({next_time.strftime('%H:%M JST')}) "
                    f"が締切を超えるため終了します。最後のエラー: {last_error}"
                )

            print(f"  30分後に再試行します（次回: {next_time.strftime('%H:%M JST')}）...", flush=True)
            time.sleep(30 * 60)


    # ── 記事のない日の補完（手動で対象日を指定したときは行わない）──
    if override:
        return
    try:
        run_backfill(run_target_date, started)
    except Exception as e:
        # 通常の投稿は済んでいるので、ここで失敗扱いにしない
        print(f"  [補完] 中止しました: {_format_http_error(e)}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        msg = str(e)
        print(f"\n❌ 致命的エラー: {msg}")
        notify_telegram_error(msg[:300])
        raise
