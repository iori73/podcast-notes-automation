# 運用状況（最終更新: 2026-10-15）

他セッション・他の人が最新状況から話を始めるための記録。コードの構造ではなく「今どうなっているか」だけを書く。

## Notion データベース
- **Podcast Notes Database は 2026-10-10 に workspace の root（Private）へ手動で移動済み**。以前は「副業 / STUDIO作成？ / STUDIOの実績作り『Podcast Notes』」配下だった。
- 移動で親ページ経由の共有が切れたため、DB に接続 `Podcast Notes Database ⁕ 20251218` を手動で追加した。追加後、パイプラインの API 経由で DB 取得・クエリが通ることを確認済み（DB IDは移動前後で変わらず、`config/config.yaml` の `notion.database_id` のまま）。
- 注意: Notion の公開 APIには「workspace rootへ移動」も「接続の追加」もない。どちらもUI操作が必要。DBを動かし直した時は、移動後に接続が外れていないか必ず確認する（外れると `Could not find database ... shared with your integration` で404になる）。
- Claude Code の Notion MCP（plugin:Notion）は、パイプラインのインテグレーションとは別接続。同じDBは見えない。DBの存在確認はパイプラインの `api_key` で行う。

## 処理済みエピソード（直近）
| 日付 | エピソード | Notion |
|---|---|---|
| 2026-10-10 | 佐渡島庸平の好きのおすそ分け #67「アドバイスの罠」 | https://app.notion.com/p/67-3f5264826e0c8102a02cca225a43adae |
| 2026-10-10 | 佐渡島庸平の好きのおすそ分け #90 山内朋樹さん「放っておく」 | https://app.notion.com/p/90-3f5264826e0c81e0a977fe8501ab1573 |
| 2026-10-12 | 佐渡島庸平の好きのおすそ分け #28「身体からの微かな言葉を聞き取り、繊細なものを編集する」尹雄大さん その1 | https://app.notion.com/p/28-1-3f7264826e0c815a8956d396bcb5a205 |

3本とも Listen Notes / iTunes に見つからず、Spotify の Transcript タブをブラウザで取得して `--html-file` で処理した（ソース: `spotify_html`）。

**未削除の失敗ページ（河野さんがNotionで手動削除する）**: #28の1回目の抽出失敗で、10文字の空ページ https://app.notion.com/p/28-1-3f7264826e0c81fb883ec6a0df90e2b1 が作られた。APIでの削除は権限で拒否されたため残っている。

## Spotify Transcript をブラウザで取得する手順（自動取得が両方失敗した時）
1. chrome-devtools MCP で Spotify のエピソードURLを開く（自動化用Chromeにログイン済みセッションが残っている）。
2. `[role="tab"]` の "Transcript" をクリック。
3. 本文は `#transcript-panel` 内の子要素が多いdiv（タイムスタンプの `button` 行 → 本文の `div` 行）。リストは仮想化されているので、スクロールと収集を**1回の `evaluate_script` 内**で行う。
4. 収集結果は `evaluate_script` の `filePath` でプロジェクト配下にJSON保存（プロジェクト外は不可）。
   - 2026-10-12時点の構造: `div`グループ内で「タイムスタンプ`button`＋話者ラベル`span`」の行と、「本文 `span[dir="auto"]`」の行が別々の兄弟要素になっている。タイムスタンプ行の直後に続く本文行を連結する。
   - **パイプラインに渡す前に、セグメント数と総文字数を必ず確認する**（#28で1件・18文字のまま実行し、空のNotionページが作られた）。
5. `<button><span>ts</span></button><p>text</p>` のHTMLに組み直し、`python process_unified.py "<URL>" --html-file <file>` に渡す。日本語の字間スペースはパイプライン側で整形される。

## コードの状態
`process_unified.py`・`src/philosophy.py`・`src/verification.py`・`bin/podcast-notes`・`requirements.txt` などの作業は PR #3 で origin/main にマージ済み。`config/config.yaml`（APIキー・DB ID）は .gitignore で管理外。

## PRの状況（2026-10-10 更新）
- 未マージPR: なし（#5 STATUS.md・#4 ローカル音声の誤マッチ修正は squash マージ済み）。
- #2（iOSリモートの自動起動修正）はクローズ。iOSリモートアプリ開発は 2026-09-05 から停止中で、再開時は worktree-ios-remote-app を現 main にリベースして作り直す。
- `_find_local_audio`（ローカル音声の検索）は #4 に続き #7 でさらに厳格化済み: 英単語は4文字以上でストップワード除外、2つ以上の別々のキーワード一致（または番組名/タイトル一致）かつスコア8以上でないと採用しない。`tests/` はほぼ空なので、回帰テストはまだ無い。
- GitHubのブランチは main と iOS 関連2本（worktree-ios-app-freeze-fix / worktree-ios-remote-app、再開用に保存）のみ。マージ後のブランチ自動削除は ON。

## 英語音声フィード（2026-12-08 追加, PR #14）
- `english_audio.py`: Your Episodes の日本語回 → 英訳 → Kokoro → R2 の非公開フィード。手順は docs/ENGLISH_AUDIO.md。
- Spotify Web API はこのアプリでは 403（アプリ所有者の Premium が必要）。一覧は Playwright の専用プロフィールで読む。
- fukabori.fm #143 で通し確認済み（ローカルのフィードまで）。未確認: ログイン後の一覧の読み取り、R2 へのアップロード、iPhone での購読。
- Whisper が行頭に付ける偽の話者名（例: 大平）は、番組ノートや発言に根拠がなければ捨てる。

### ⏸️ 停止中（2026-12-26、河野の判断: 個人タスクの中で最優先ではないため）
**できたこと**: 英語音声 43 本を Google Drive「マイドライブ › Podcasts EN」に保存（1シリーズ1フォルダ、ファイル名に 01, 02… の順番）。
- たべものラジオ 豆腐（s15, #107〜#125）19/19、たべものラジオ お茶（s3, #13〜#22）10/10、COTEN RADIO 性の歴史（26-1〜26-13）13/13、単発 fukabori.fm #143。
- 置き場は Google Drive（`config.yaml` の `english_audio.copy_dir`）。iCloud は容量いっぱい、Cloudflare R2 は未設定のまま。

**止めたもの**: 毎日 17:30 の自動処理 `com.iorikawano.english-audio-drain` を `launchctl unload` 済み（plist は ~/Library/LaunchAgents に残してあり、worktree のパスを指している）。順番待ちは空。3時間ごとの Spotify 保存回の取得（`com.iorikawano.english-audio`）は最初から未ロード。

**コード**: PR #14 は squash マージ済みだが、12/11 以降の変更（queue/drain・`--series`・Gemini に断られた回の扱い・`GEMINI_SAFETY_THRESHOLD`）は PR #16（ブランチ `english-audio-series`）に未マージで残っている。作業用 worktree は `.claude/worktrees/english-audio`。

**再開するときの手順**
1. PR #16 をマージする
2. `server/com.iorikawano.english-audio-drain.plist` を（main のパスのまま）~/Library/LaunchAgents にコピーし、`launchctl load` する
3. シリーズを頼まれたら `english_audio.py queue --series "<名前>" <URL…>`（URL は聞く順。zsh では変数展開で分割されないので注意）→ `status --all` で確認
4. 任意: Spotify ログイン（`english_audio.py login`、メール＋コード）で保存回の自動取得、R2 で Podcast アプリ購読

**未解決の小さな問題**: たべものラジオのホスト名が台本の中で「Mutaro」になる箇所がある（Whisper の聞き違い）。ログイン後の Your Episodes 一覧の読み取りは未検証。
