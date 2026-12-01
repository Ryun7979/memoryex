# Workspace API の MCP 移行: 調査結果（フェーズ1）

- 調査日: 2026-12-01
- 対象コード: 本番の `origin/main`（28dc970）。調査時の手元の main は 13 コミット古かったため使っていない。
- 根拠は Google の公式資料（末尾の [S1]〜[S9]）。確認できなかったことは「未確認」と書く。

## 結論

| 対象 | MCP 必須化の適用 | 公式のデータ取得用 MCP | 無料枠 |
|---|---|---|---|
| Calendar | **判定できない**（下記） | あり（リモート） | 収まる |
| Health | 対象とする記述は見つからない（Workspace サービスに当たるかは未確認） | **見つからない** | 収まる |

- Calendar が拒否されても日次投稿は続く。`get_gcal_events` は取得に失敗すると警告を出して続行する。記事からカレンダーの予定（映画の検出を含む）が消える。
- Standard ティアで課金は発生しない [S2]。**Scaled ティアにしてはいけない**。MCP の無料枠がなくなり、2027-04-01 から 1 回目から課金される [S2]。

## 1. 適用範囲

Workspace AI Tools Addendum [S1]（2026-11-24 付、2027-02-01 発効 [S2]）:

- MCP が必須になるのは、GWS Access Tool が AI Agent / AI Harness / AI モデル / AI モデルを使うサービス「である」か、それらに「動かされている（driven by）」場合。
- AI Agent の定義は「目標指向の AI システム**またはワークフロー**で、監督下または自律的に、利用者に代わって行動・作業するもの」。
- 分類や MCP 必須を回避・隠蔽することは禁止。
- 利用者データをモデルの学習に使うことは禁止（2-f）。

| 対象外と読める根拠 | 対象と読める根拠 |
|---|---|
| 取得する API・引数・順序はコードが決め、Gemini は関与しない | 定期実行で記事を作り投稿する、AI を含む「ワークフロー」である |
| Google は REST を「決定的なアプリ呼び出し向け」と説明している [S3] | 取得した予定を Gemini に渡している |
| 非エージェント機能は別の OAuth クライアントで REST を使い続ける、という案内がある [S3][S4] | |

- 固定手順のスクリプトが取得結果を後段で LLM に渡す形について、明示した公式の記述は**未確認**。
- 通知メール（2026-12-01 に本文を確認）:
  - 宛先は「Workspace デベロッパー ツールを使用しているアクティブなプロジェクト」の所有者。**AI エージェントと判定したという記述も、割り当て超過という記述もない**。プロジェクト名の記載は、適用対象の根拠にならない。
  - AI エージェントで Workspace データにアクセスしているかは、**利用者が確認する**よう求めている。
  - 使用量は、全プロジェクトが上限を下回っていれば対応不要としている。
  - 影響を受けるプロジェクトに「memoryex」が **3 件**並ぶ。同名の別プロジェクトか、重複表示かは**未確認**。
- 2027-02-01 以降の REST の扱いは、資料により強さが違う。[S3] は「技術的な強制を開始」、[S2] は「MCP を使わない AI エージェントの REST は Standard の割り当てに制限」。[S1]〜[S4] に「REST を遮断する」という記述は見つからなかった。強制の具体的な方法（拒否か、制限か）と AI エージェントの判別方法は**未確認**。

## 2. MCP サーバー

### Calendar: 公式あり
- 提供形態: リモート（Streamable HTTP）。`https://calendarmcp.googleapis.com/mcp/v1` [S5]
- 認証: OAuth 2.0。「Use this client for an AI-powered agent」を選んだクライアントが必須。非エージェント機能と共用せず、別に作る [S4][S5]。
- スコープ: `calendar.readonly` が `list_calendars` / `list_events` の両方で使える [S6]。
- `tools/list` は認証なしで応答することを確認した。実データの `tools/call` は未実行。
- 公式 CLI（gwscli）もあるが、GitHub Actions での無人実行の手順は**未確認**。

REST との差（移行時に対応が必要）[S6]:
- `list_calendars` に `accessRole` がない。`list_events` の応答にはあるので、全カレンダーを読んでから owner / writer に絞る。
- `list_events` の既定では BIRTHDAY と WORKING_LOCATION が返らない。REST と揃えるには `eventType` で明示する。
- 引数名が違う（`startTime` / `endTime` / `timeZone`）。時刻はオフセットなしで渡す。
- 1 ページの既定は 100 件、最大 250 件。

### Health: データ取得用は見つからない
- Google Health Developer MCP はあるが、**公開ドキュメントの検索専用**で、利用者のデータは取得できない [S7]。
- Health API の discovery に MCP の記述はなく、`health.googleapis.com/mcp/v1` は 404。リリースノート（2026-10-14 まで）にもない。
- Addendum の対象は「Core Service / Other Service」の一覧にあるサービス [S1]。一覧ページの本文を取得できず、Health API が含まれるかは**未確認**。
- [S2] の MCP・ティアの対象一覧に Health はない。「順次ほかにも広げる」とあるため、今後の追加はありうる。

代替候補:
1. REST を継続する。
2. 非公式の MCP サーバー（複数ある）。健康データを第三者のコードに渡すことになり、中では同じ REST を呼ぶため利点がない。
3. 取得をやめる（記事から健康データが消える）。

## 3. 呼び出し回数と無料枠

前提: 1 回の起動で `publish_day` は最大 6 回（170 分の間、30 分おき）。成功後の補完を 1 回足し、上限を **7 回/日**とする（手動実行は別）。`monthly.py` / `yearly.py` / `collect.py` は Calendar・Health を呼ばない。N = owner/writer のカレンダー数、M = 一覧の全カレンダー数（実数は未確認）。

| | 1 回あたり | 1 日の上限 | Standard の上限 | 判定 |
|---|---|---|---|---|
| Calendar REST（現行） | 1 + N | 7(1+N)。N=20 で 147 | 10,000/分・プロジェクト、600/分・ユーザー [S8] | 収まる |
| Calendar MCP | 1 + M | 7(1+M)。M=50 で 357 | **5,000/日**、同じ分間上限 [S8] | 収まる（M が約 700 まで） |
| Health REST | 6（運動のページ送りで最大 10） | 70 | 300/分・ユーザー、8,640 万/日 [S9] | 収まる |

- Health の内訳: dailyRollUp 4（歩数・距離・カロリー・アクティブ時間）、exercise 1〜5、sleep 1。Health の上限は Workspace のティアとは別。
- MCP の接続処理（initialize など）が日次上限に数えられるかは未確認。1 回につき数件増えても判定は変わらない。
- ほかに OAuth トークンの取得が 1 回につき 2 件ある。
- 同じ Cloud プロジェクトを使う別のツールがあれば合算になる。有無は未確認。

## 4. Cloud Console の確認手順（ユーザー作業）

**「Turn on the Scaled Tier」は押さない。請求先アカウントもリンクしない。**

1. Cloud Console を開き、プロジェクト選択画面で「memoryex」を探し、**プロジェクト ID** の違うものが何件あるかを見る。見つかったすべてで 2〜5 を行う。
2. メニュー → View all products → Google Workspace → Dashboard。期間を 1 日・7 日・30 日で切り替える。
   - Current tier が **Standard** か
   - Calendar API の使用量と、Standard を超える見込み（throttling impact）が Low か
   - Calendar 以外（Gmail、Drive）の使用がないか。あれば memoryex 以外が使っている
3. 同じ画面の Project billing usage で、30 日間の成功リクエスト数を API 別に見る。**MCP の呼び出しが記録されていれば、別のエージェントが同じプロジェクトを使っている**。
4. APIs & Services → Enabled APIs → Google Calendar API → Quotas & System Limits で、分間の割り当てを見る。Calendar MCP の日次上限は Dashboard に出ないため、有効化後に Calendar MCP API の同じタブで見る [S8]。
5. Google Auth Platform → Clients で、今のクライアントに「Use this client for an AI-powered agent」が付いているかを見る（**変更しない**）。
6. GitHub Secrets の `GCAL_CLIENT_ID` の元になったクライアントが、どのプロジェクト ID にあるかを控える（値は記録しない）。

判断の目安: 手順 2 で Standard かつ Low なら、使用量の面での対応は不要。

## 5. 別途確認が必要なこと

- **Gemini 無料枠と Addendum 2-f**: Gemini API の無料枠（Unpaid Services）に送った内容は、Google の製品の改善・開発に使われる [規約](https://ai.google.dev/gemini-api/terms)。現行コードはカレンダーの予定を Gemini に渡している。2-f（学習への利用禁止）に触れるかは**未確認**。MCP に移行しても解消しない。
- **実行時刻**: `origin/main` の cron は 23:00 ではなく 00:17 JST。直近の定期実行は 05:20〜10:30 JST ごろに始まっている（GitHub 側の遅延と思われるが、原因は未確認）。

## 出典

- [S1] https://workspace.google.com/terms/ai-tools/
- [S2] https://developers.google.com/workspace/guides/quota-usage-tiers
- [S3] https://workspaceupdates.googleblog.com/2026/11/mcp-servers-cli-standardized-usage-tiers-now-available.html
- [S4] https://support.google.com/cloud/answer/15549257
- [S5] https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server
- [S6] https://developers.google.com/workspace/calendar/api/v3/reference/mcp （list_calendars / list_events）
- [S7] https://developers.google.com/health/mcp
- [S8] https://developers.google.com/workspace/calendar/api/guides/quota
- [S9] https://developers.google.com/health/rate-limits
