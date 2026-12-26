# 英語版音声（Your Episodes → 英語の podcast フィード）

Spotify の「Your Episodes」に保存した**日本語**のエピソードを、文脈を踏まえた自然な英語に訳し、話者ごとに別の声で読み上げ、iPhone の podcast アプリで聞ける**非公開フィード**に届ける。費用は0円（Gemini 無料枠・ローカルの Kokoro・Cloudflare R2 無料枠）。

## 流れ
1. **Your Episodes を読む**（3時間ごと, launchd）: Web API はこのアプリでは 403（「アプリの所有者に Premium が必要」）なので、Playwright の専用ブラウザプロフィールでウェブプレイヤーの一覧を読む。並びは「Recently added」なので、**まだ見たことのない ID = 新しい保存**。
2. **選ぶ**: タイトル・番組名・説明に仮名/漢字があるものだけ。初回は今ある保存を全て「既読」にし、日本語の新しい順に3本だけ処理する。150分を超える回は飛ばして通知する。
3. **元の音声と文字起こし**: iTunes/RSS（番組ノートも取れる）→ Listen Notes の順で音声を探し、Whisper（`language=ja` 強制）で文字起こし。
4. **翻訳（Gemini）**: まず1回で「文脈の要約」を作る（テーマ・話者・用語集・誤認識の訂正・口調）。次に約4000字ずつ、それと直前の英語3行を渡して訳す。話者の交代を `S1:`/`S2:` で付ける。名前は番組ノートか本人の発言にあるものだけ使う。
5. **音声（Kokoro, ローカル）**: ナレーター `bf_emma`、S1 `am_michael`、S2 `af_heart`、S3 `bm_george`。冒頭に「AI 翻訳の英語版です」という短い案内。MP3（64kbps モノラル）でカバー画像つき。
6. **配信（Cloudflare R2）**: `<ランダムな32桁>/feed.xml` と `audio/<id>.mp3`。`itunes:block` で検索に載らない。新しい40本だけ残し、古いものは消す（約1GB、無料枠10GB内）。

途中で止まっても（Gemini の1日の上限など）、文字起こし・訳の各区切りが保存されているので、次の回で続きから再開する。1回の実行で最大3本。

## 初回のセットアップ（河野さんの操作）
1. **Spotify にログイン**（一度だけ。見える窓が開く）
   `! venv/bin/python english_audio.py login`
2. **Cloudflare R2**（無料。有効化にカードの登録が要るが、無料枠内なら請求0円）
   1. Cloudflare のアカウントを作る → R2 を有効にする
   2. バケットを作る（例: `podcast-en`）→ Settings → Public access → **r2.dev subdomain を Allow**
   3. R2 → Manage API tokens → **Object Read & Write**（このバケットだけ）のトークンを作る
   4. `config/config.yaml` に書く:
      ```yaml
      english_audio:
        r2:
          account_id: "<Account ID>"
          access_key_id: "<Access Key ID>"
          secret_access_key: "<Secret Access Key>"
          bucket: "podcast-en"
          public_base_url: "https://pub-xxxxxxxx.r2.dev"
      ```
3. **試す**: `venv/bin/python english_audio.py sync --dry-run` → 処理予定の3本が出る → `venv/bin/python english_audio.py sync --limit 1`
4. **iPhone**: Podcast アプリ → ライブラリ → 右上「…」→ **URL で番組をフォロー** → `english_audio.py status` に出る Feed URL
5. **自動実行をオン**:
   ```
   cp server/com.iorikawano.english-audio.plist ~/Library/LaunchAgents/
   launchctl load ~/Library/LaunchAgents/com.iorikawano.english-audio.plist
   ```

R2 の設定より前に処理した回は `data/english_audio/public/` にあり、`english_audio.py republish` でまとめて上げられる。

## シリーズをまとめて処理する（Spotify ログイン不要）
1. `venv/bin/python english_audio.py queue --series "シリーズ名" <Spotify URL> <URL> ...` — 渡した順に順番待ちへ入る。`--series` を付けると、コピー先（`copy_dir`）の中に「シリーズ名」のフォルダができ、ファイル名の頭に 01, 02… と回の順番が付く（1シリーズ1フォルダ）。単発の回は `copy_dir` の直下
2. `server/com.iorikawano.english-audio-drain.plist` を `~/Library/LaunchAgents/` に入れて load — 毎日 17:30（Gemini 無料枠が戻った直後）に `drain` が動く
3. 1回に最大 `max_per_run` 本。枠が尽きたらそこで止まり、翌日に続きから再開する（翻訳はチャンクごとに保存済み）

手で1本だけ進めるとき: `venv/bin/python english_audio.py drain --limit 1`

## 日々の確認
- `venv/bin/python english_audio.py status` — 各回の状態と Feed URL
- 通知: 新しい回の公開、音声が見つからない、ログインが切れた、のとき Mac に通知が出る
- ログ: `logs/english_audio.log`

## 設定（`config/config.yaml` の `english_audio:`、全て任意）
| キー | 既定 | 意味 |
|---|---|---|
| `max_per_run` | 3 | 1回の実行で処理する上限 |
| `initial_backfill` | 3 | 初回に処理する、既にある保存の数 |
| `max_duration_min` | 150 | これより長い回は飛ばす |
| `keep_items` | 40 | フィードに残す数 |
| `whisper_model` | medium | Whisper のモデル |
| `chunk_chars` | 4000 | 翻訳1回あたりの日本語の字数 |
| `voices` | 上記 | `narrator`/`S1`..`S4` の Kokoro の声 |
| `llm_backend` | config の `llm.backend` | `gemini` / `lmstudio` |
| `feed_token` | 自動生成 | フィードの URL のランダム部分 |

## 注意
- 個人で聞く用途だけ。他人の番組の翻訳なので、フィードの URL は共有しない。
- 話者の交代は推測なので、声の切り替わりがずれることがある。
- 自動の巡回は、このフィードに限った例外（Notion の要約は今まで通り、URL を渡された回だけ）。

## Gemini に翻訳を断られた回（failed:blocked）
教養番組なのに安全フィルタで止まった回は、その回だけフィルタを外して処理し直す:
`GEMINI_SAFETY_THRESHOLD=OFF venv/bin/python english_audio.py process <Spotify URL>`（2026-12-26、COTEN 性の歴史編【26-10】で使用）
