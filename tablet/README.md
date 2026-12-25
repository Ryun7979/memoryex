# タブレットからの投稿（Termux）

JUGEM が GitHub Actions からのアクセスを 403 で拒否するようになった（2026-12-19 ごろから）ため、
ブログへの投稿だけを Android タブレットから行う。

| 処理 | 実行する場所 |
|---|---|
| Telegram のメモ集め（collect.yml） | GitHub Actions（変更なし） |
| 日次記事・記事のない日の補完（post.py） | タブレット：毎日 1:30 |
| 月間まとめ（monthly.py） | タブレット：毎月1〜4日 12:23 / 15:23 / 18:23 |
| 年間まとめ（yearly.py） | タブレット：1月8〜11日 12:23 / 15:23 / 18:23 |

タブレットが止まっていた日も、次に動いたときに直近13日分の記事のない日が補われる。

## 初回の設定

### 1. アプリを入れる

F-Droid（https://f-droid.org/）から次の2つを入れる。Google Play 版の Termux は古く動かないことがあるので使わない。

- **Termux**
- **Termux:Boot**（入れたら一度だけ開く。これで起動時の自動実行が有効になる）

### 2. Android の設定

- 設定 → アプリ → Termux → バッテリー → **制限なし**（最適化しない）
- Termux:Boot も同じく **制限なし**
- タブレットは充電したまま置いておく

### 3. Termux で準備する

Termux を開き、1行ずつ貼り付けて実行する。

```sh
pkg update -y && pkg upgrade -y
pkg install -y python git cronie util-linux curl nano
git clone https://github.com/Ryun7979/memoryex.git ~/memoryex
cp ~/memoryex/tablet/env.example ~/.memoryex.env && chmod 600 ~/.memoryex.env
nano ~/.memoryex.env
```

nano が開いたら、GitHub の Secrets に登録しているのと同じ値を各行の `''` の中に入れる
（保存は Ctrl+O → Enter、終了は Ctrl+X。Termux 画面上部の CTRL キーを使う）。
Secrets は GitHub 上で中身を見られないので、手元に控えが無いものは発行し直す。

### 4. 確認する（投稿はしない）

```sh
bash ~/memoryex/tablet/run.sh check
```

最後に「確認完了」と出ればよい。`NG` の項目は env の値を見直す。
`--  … が空` と出た項目は、投稿はできるが記事に載らない（予定は `GCAL_*` の3つ、健康データはそれに加えて `GHEALTH_REFRESH_TOKEN` が必要）。
「JUGEM ログインページ: HTTP 200」が出ていれば、タブレットからは JUGEM に接続できている。

### 5. 1回だけ手で投稿してみる

```sh
bash ~/memoryex/tablet/run.sh post
ls ~/memoryex-logs
tail -n 40 ~/memoryex-logs/post-*.log
```

前日分の記事と、まだ記事のない日（直近13日）の補完が投稿される。Telegram にも通知が届く。

### 6. 定期実行を有効にする

```sh
chmod +x ~/memoryex/tablet/run.sh ~/memoryex/tablet/boot.sh
crontab ~/memoryex/tablet/crontab
mkdir -p ~/.termux/boot && cp ~/memoryex/tablet/boot.sh ~/.termux/boot/
sh ~/.termux/boot/boot.sh
```

通知欄に Termux の「wake lock held」が出ていれば動いている。再起動後は Termux:Boot が自動で起動する。

## ふだんの確認

- 失敗したときは、これまでどおり Telegram にエラーが届く
- ログ: `ls ~/memoryex-logs`（30日で自動削除）
- 定期実行の登録内容: `crontab -l`
- コードと inbox は実行のたびに `git pull` で最新になる。crontab を変えたときだけ手順6の `crontab ...` をもう一度実行する

## 過去の日を手動で取り直す

```sh
cd ~/memoryex && TARGET_DATE=2026-12-19 bash tablet/run.sh post
```

## Actions に戻すとき

JUGEM の拒否が解除されたら、`.github/workflows/` の daily_post / monthly_post / yearly_post に
コメントで残した `schedule` を戻し、タブレットでは `crontab -r` で定期実行を止める。
