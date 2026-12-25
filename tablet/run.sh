#!/data/data/com.termux/files/usr/bin/bash
# Android タブレット（Termux）から投稿スクリプトを実行する。
#
#   run.sh post     日次記事（前日分）と記事のない日の補完
#   run.sh monthly  月間まとめ（毎月1〜4日）
#   run.sh yearly   年間まとめ（1月8〜11日）
#   run.sh check    設定と接続の確認だけ行う（投稿しない）
#
# JUGEM が GitHub Actions からのアクセスを拒否するようになったため、
# 投稿だけをタブレットから行う。メモ集め（collect.yml）は Actions のまま。
set -u

job="${1:-}"
case "$job" in
  post)    script=post.py ;;
  monthly) script=monthly.py ;;
  yearly)  script=yearly.py ;;
  check)   script= ;;
  *) echo "使い方: $0 post|monthly|yearly|check" >&2; exit 2 ;;
esac

repo="$(cd "$(dirname "$0")/.." && pwd)"
env_file="$HOME/.memoryex.env"
log_dir="$HOME/memoryex-logs"
mkdir -p "$log_dir"

if [ ! -r "$env_file" ]; then
  echo "設定ファイル $env_file がありません（tablet/env.example をコピーして作成）" >&2
  exit 1
fi
set -a
# shellcheck disable=SC1090
. "$env_file"
set +a
# monthly.py が実行中のワークフローを確かめるのに使う。公開リポジトリなので Gist 用トークンで読める
: "${GITHUB_REPOSITORY:=Ryun7979/memoryex}"
: "${GH_API_TOKEN:=${GIST_TOKEN:-}}"
export GITHUB_REPOSITORY GH_API_TOKEN PYTHONUNBUFFERED=1 PYTHONUTF8=1

if [ "$job" = check ]; then
  ok=1
  for v in TELEGRAM_TOKEN TELEGRAM_CHAT_ID GEMINI_API_KEY JUGEM_USER JUGEM_PASS GIST_ID GIST_TOKEN; do
    if [ -z "${!v:-}" ]; then echo "NG  $v が未設定"; ok=0; else echo "OK  $v"; fi
  done
  # 空でも投稿はできるが、その項目が記事から黙って抜けるので知らせる
  unset_optional=0
  for v in WEATHER_LOCATION GITHUB_USERNAME GCAL_CLIENT_ID GCAL_CLIENT_SECRET GCAL_REFRESH_TOKEN GHEALTH_REFRESH_TOKEN TMDB_API_KEY; do
    if [ -z "${!v:-}" ]; then echo "--  $v が空（この項目に関わる内容は記事に載りません）"; unset_optional=1; else echo "OK  $v"; fi
  done
  for c in python git flock crond curl; do
    if command -v "$c" >/dev/null; then echo "OK  $c"; else echo "NG  $c が未インストール（pkg install -y python git cronie util-linux curl）"; ok=0; fi
  done
  code=$(curl -s -o /dev/null -w '%{http_code}' -A 'Mozilla/5.0' https://jugem.jp/login)
  echo "JUGEM ログインページ: HTTP $code（200 なら接続できています）"
  [ "$code" = 200 ] || ok=0
  if [ -n "${GEMINI_API_KEY:-}" ] && command -v python >/dev/null; then
    models=$(cd "$repo" && python check_model.py 2>&1)
    echo "$models"
    # 1つも使えなければ API キーの誤り（400 は無効なキー）
    echo "$models" | grep -q '^OK' || { echo "NG  Gemini を使えません（GEMINI_API_KEY を確認）"; ok=0; }
  fi
  crontab -l >/dev/null 2>&1 && echo "OK  定期実行（crontab）設定済み" || echo "--  定期実行（crontab）は未設定"
  [ "$unset_optional" = 0 ] || echo "注意: 空の任意項目があります（上の -- の行）。記事に載せたい場合は $env_file に値を入れてください"
  [ "$ok" = 1 ] && echo "確認完了" || { echo "要確認の項目があります"; exit 1; }
  exit 0
fi

log="$log_dir/$job-$(date +%Y%m%d-%H%M).log"
# 日次と月間が同時に動いて Gist や JUGEM の操作がぶつからないよう、1つずつ実行する
exec 9>"$log_dir/.lock"
if ! flock -w 10800 9; then
  echo "前の実行が3時間以上終わらないため中止しました" >>"$log"
  exit 1
fi

(
  echo "=== $job 開始: $(date '+%Y-%m-%d %H:%M:%S')"
  cd "$repo" || exit 1
  # inbox の追加やコードの修正を取り込む。失敗しても手元の版で続ける
  git pull --ff-only -q || echo "[WARN] git pull に失敗。手元の版で実行します"
  python "$script"
  status=$?
  echo "=== $job 終了: $(date '+%Y-%m-%d %H:%M:%S') (終了コード $status)"
  exit "$status"
) >>"$log" 2>&1
status=$?

# 古いログを消す
find "$log_dir" -name '*.log' -mtime +30 -delete 2>/dev/null
exit "$status"
