"""Telegram のメモを収集して Secret Gist に保存するスクリプト。
外部ライブラリ不要（標準ライブラリのみ）。
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import gist_store
import notify
import privacy

JST = timezone(timedelta(hours=9))

# 収集対象の更新種別。編集されたメモも拾えるよう edited_* を含める
ALLOWED_UPDATES = ["message", "edited_message", "channel_post", "edited_channel_post"]

# getUpdates の long polling 待ち時間（秒）。更新が既にあれば待たずに返る
LONG_POLL_SECONDS = 10


def _pick_message(update: dict) -> dict:
    """更新から本体のメッセージを取り出す。"""
    for key in ALLOWED_UPDATES:
        msg = update.get(key)
        if msg:
            return msg
    return {}


def _pick_photo(msg: dict) -> dict:
    """写真メッセージから最大サイズの情報を取り出す。写真でなければ空。"""
    sizes = [p for p in msg.get("photo") or [] if p.get("file_id")]
    if not sizes:
        return {}
    best = max(sizes, key=lambda p: p.get("width", 0) * p.get("height", 0))
    photo = {k: best[k] for k in ("file_id", "file_unique_id", "width", "height") if k in best}
    if msg.get("media_group_id"):
        photo["media_group_id"] = msg["media_group_id"]
    return photo


def is_memo(item: dict) -> bool:
    """記事の材料になるメモか。写真だけのメッセージは False。"""
    return bool(item.get("text") or item.get("location"))


def extract_messages(updates: list, chat_id: str) -> list:
    """対象チャットの更新をメモ用の辞書に正規化する。

    本文（text / caption）も位置情報も写真も無いメッセージは保存しない。
    """
    out = []
    for update in updates:
        msg = _pick_message(update)
        if not msg:
            continue
        if str(msg.get("chat", {}).get("id", "")) != str(chat_id):
            continue
        ts = int(msg.get("date", 0))
        item = {
            "update_id": int(update.get("update_id", 0)),
            "message_id": int(msg.get("message_id", 0)),
            "ts": ts,
            "date": datetime.fromtimestamp(ts, tz=JST).date().isoformat(),
            "text": (msg.get("text") or msg.get("caption") or "").strip(),
        }
        loc = msg.get("location")
        if loc:
            item["location"] = {"lat": loc["latitude"], "lon": loc["longitude"]}
        photo = _pick_photo(msg)
        if photo:
            item["photo"] = photo
        if not is_memo(item) and not photo:
            continue
        out.append(item)
    return out


def next_offset(updates: list, current: int) -> int:
    """次回 getUpdates に渡す offset を求める。

    対象外チャットの更新も確定させないとキューに残り続けるため、
    抽出結果ではなく取得した全更新から算出する。
    """
    ids = [int(u["update_id"]) for u in updates if "update_id" in u]
    return max(ids) + 1 if ids else current


# Gist にメモを残す日数。投稿が数日続けて失敗しても target_date 指定で書き直せるよう長めに取る
KEEP_DAYS = 14


def merge_messages(existing: list, new: list, today, keep_days: int = KEEP_DAYS) -> list:
    """既存と新規をマージする。

    同じ message_id は update_id が大きい方（編集後）を残し、
    保持日数より古い日付のメモは捨てる。
    """
    merged = {}
    for item in list(existing) + list(new):
        key = item.get("message_id") or item.get("update_id")
        prev = merged.get(key)
        if prev is None or item.get("update_id", 0) >= prev.get("update_id", 0):
            merged[key] = item
    cutoff = (today - timedelta(days=keep_days - 1)).isoformat()
    kept = [m for m in merged.values() if m.get("date", "") >= cutoff]
    return sorted(kept, key=lambda m: (m.get("ts", 0), m.get("update_id", 0)))


def fetch_updates(token: str, offset: int, limit: int = 100) -> list:
    """Telegram から未確定の更新を取得する。

    offset を渡した時点でそれより前の更新は確定（confirm）され、
    サーバー側のキューから外れる。保存済みの範囲のみを確定させること。

    timeout=0（即時リターン）だと、長時間ポーリングされていなかった bot への
    最初の呼び出しで、サーバーがキューを用意しきる前に空で返ることがある。
    投稿直前の収集で空振りすると、その日の記事に直接響くため
    long polling で待つ。更新が既にあれば待たずに即座に返る。
    """
    params = {
        "limit": str(limit),
        "timeout": str(LONG_POLL_SECONDS),
        "allowed_updates": json.dumps(ALLOWED_UPDATES),
    }
    if offset > 0:
        params["offset"] = str(offset)
    url = (f"https://api.telegram.org/bot{token}/getUpdates?"
           + urllib.parse.urlencode(params))
    # HTTP 側のタイムアウトは long polling の待ち時間より必ず長くする
    with urllib.request.urlopen(url, timeout=LONG_POLL_SECONDS + 20) as res:
        data = json.loads(res.read())
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API エラー: {data}")
    return data.get("result", [])


def collect_once(telegram_token: str, chat_id: str, gist_id: str, gist_token: str,
                 today=None, dry_run: bool = False) -> dict:
    """1 回分の収集を行い、保存後の state を返す。

    Gist への保存が成功した場合にのみ offset が永続化されるため、
    途中で失敗しても次回実行で同じ範囲を取り直せる。

    ただし save_state が失敗した場合、例外には取得済みの state を
    partial_state 属性として付与する。Telegram の getUpdates は
    offset=0 の再呼び出しでも同じ結果を返すとは限らず、呼び出し側が
    保存失敗を理由に取得済みメモを捨てて再取得すると一部のメモを
    取りこぼすことがあるため、失敗時でも取得済みデータを使えるようにする。
    """
    if today is None:
        today = datetime.now(JST).date()

    state = gist_store.load_state(gist_id, gist_token)
    updates = fetch_updates(telegram_token, state["offset"])
    new_items = extract_messages(updates, chat_id)
    next_state = {
        "offset": next_offset(updates, state["offset"]),
        "messages": merge_messages(state["messages"], new_items, today),
    }

    print(f"  取得した更新: {len(updates)} 件 / 新規メモ: {sum(map(is_memo, new_items))} 件")
    print(f"  保存後のメモ総数: {sum(map(is_memo, next_state['messages']))} 件")
    print(f"  次回 offset: {state['offset']} -> {next_state['offset']}")
    for item in new_items if privacy.show_private() else []:
        preview = item["text"][:40] or ("(位置情報)" if "location" in item else "(写真)")
        print(f"    + [{item['date']}] {preview}")

    if dry_run:
        print("  [dry-run] Gist へは書き込みません")
        return next_state

    try:
        gist_store.save_state(gist_id, gist_token, next_state)
    except Exception as e:
        e.partial_state = next_state
        raise
    return next_state


def _secrets_url() -> str:
    """このリポジトリの Actions Secrets 設定ページ URL（分かる場合のみ）。"""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    return f"https://github.com/{repo}/settings/secrets/actions" if repo else ""


def _build_auth_error_message(e: "urllib.error.HTTPError") -> str:
    """認証エラー（401/403）の原因・対処方法・関連URLをまとめたメッセージを作る。

    失敗したリクエスト先URL（GitHub Gist API か Telegram API か）で
    どちらのトークンが原因かを判定し、再発行手順のリンクまで含める。
    """
    url = e.url or getattr(e, "filename", "") or ""
    secrets_url = _secrets_url()

    if "api.github.com/gists" in url:
        lines = [
            f"Gist への認証に失敗しました（HTTP {e.code}）。",
            "原因: GIST_TOKEN（GitHub の classic PAT, gist スコープ）が失効・取り消しされた可能性があります。",
            "",
            "対処方法:",
            "1. 新しい classic PAT（gist スコープのみ）を発行する",
            "   https://github.com/settings/tokens/new?scopes=gist&description=memoryex",
            "2. 発行したトークンでリポジトリの Secrets の GIST_TOKEN を更新する",
        ]
    elif "api.telegram.org" in url:
        lines = [
            f"Telegram への認証に失敗しました（HTTP {e.code}）。",
            "原因: TELEGRAM_TOKEN（Bot トークン）が無効化された可能性があります。",
            "",
            "対処方法:",
            "1. @BotFather で /mybots → 対象の Bot → API Token からトークンを再確認・再発行する",
            "   https://t.me/BotFather",
            "2. 発行したトークンでリポジトリの Secrets の TELEGRAM_TOKEN を更新する",
        ]
    else:
        lines = [
            f"認証エラーが発生しました（HTTP {e.code}）: {url}",
            "GIST_TOKEN または TELEGRAM_TOKEN の有効期限・権限を確認してください。",
        ]
    if secrets_url:
        lines.append(f"   {secrets_url}")
    lines += ["", f"詳細: {e}"]
    return "\n".join(lines)


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    telegram_token = os.environ["TELEGRAM_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    gist_id = os.environ["GIST_ID"]
    gist_token = os.environ["GIST_TOKEN"]

    print(f"=== 収集開始: {datetime.now(JST).strftime('%Y-%m-%d %H:%M JST')} ===", flush=True)
    try:
        collect_once(telegram_token, chat_id, gist_id, gist_token, dry_run=dry_run)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            # 認証エラー（トークン失効・スコープ不足）は待っても自然回復しないため、
            # 2時間おきの監視でも例外的に通知し、ジョブも失敗させる。
            msg = _build_auth_error_message(e)
            print(f"❌ 収集失敗（認証エラー）:\n{msg}")
            notify.send_error(telegram_token, chat_id, msg)
            raise
        print(f"❌ 収集失敗（次回実行で再取得します）: {e}")
        return
    except Exception as e:
        # それ以外（タイムアウト・5xx・JSON不正など）は一時的な不調とみなし、
        # 2時間おきの監視のたびに通知・ジョブ失敗にはしない。
        # offset は保存成功時のみ進むため、次回実行で自動的に同じ範囲を取り直せる。
        print(f"❌ 収集失敗（次回実行で再取得します）: {e}")
        return
    print("✅ 収集完了")


if __name__ == "__main__":
    main()
