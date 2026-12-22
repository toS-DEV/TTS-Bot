# TTS-Bot

Discordのテキストチャンネルの投稿を COEIROINK で読み上げるBot。

## 必要なもの

- Python 3.11 以上
- [uv](https://docs.astral.sh/uv/)
- COEIROINK エンジン（デフォルトでは `http://127.0.0.1:50032` で待ち受けている前提）
- ffmpeg（音声再生用）

## セットアップ

本番は Docker 運用。イメージは main への push で CI が
`ghcr.io/tos-dev/tts-bot:latest` へ公開し、NENELoBo の compose に
`tts-bot` サービスとして同居させる。手順は
[docs/docker.md](docs/docker.md) を参照。旧 systemd 版
（`simpleTTSbot.service` と rsync 更新の `update.sh`）は廃止した。

ローカル開発で直接動かす場合:

```bash
uv sync
cp .env.example .env
# .env に DISCORD_TOKEN 等を設定する
uv run python bot.py
```

依存関係は `pyproject.toml` / `uv.lock` に一本化している（`requirements.txt` は廃止）。
依存を変更したら `uv lock` でロックファイルを更新すること。

## 環境変数

`.env.example` を参照。主なもの：

| 変数 | 説明 |
| --- | --- |
| `DISCORD_TOKEN` | Botトークン（必須） |
| `ROOT_USER_IDS` | root辞書レイヤーを編集できるユーザーID（カンマ区切り） |
| `OWNER_ID` | オーナーID（root権限を兼ねる） |
| `COEIROINK_BASE_URL` | COEIROINK エンジンのURL |
| `COEIROINK_KEEPALIVE_INTERVAL_SEC` | 読み上げセッション中にエンジンへ触る間隔（秒、既定60、0以下で無効） |
| `COEIROINK_WAKE_TIMEOUT_SEC` / `COEIROINK_WAKE_POLL_INTERVAL_SEC` | VC接続前のエンジン起床確認の待ち上限・間隔（秒、既定60/1。タイムアウトしても接続は続行、0以下で無効） |
| `BUMP_SERVER_ENABLED` | BumpServer（独自機能）の有効化。デフォルト無効 |
| `BUMP_SERVER_HOST` / `BUMP_SERVER_PORT` | BumpServer の待機アドレス・ポート |
| `BUMP_SERVER_SECRET` | BumpServer の共有シークレット（有効化時は必須） |
| `TTS_INTERNAL_API_SECRET` | 内部API（NENELoBo temp-voice 連携）の共有シークレット。未設定なら無効 |
| `TTS_INTERNAL_API_HOST` / `TTS_INTERNAL_API_PORT` | 内部APIの待機アドレス・ポート（既定 127.0.0.1:50036） |

## 辞書の3レイヤー

読み上げ辞書は3つのレイヤーを持ち、`user > server > root` の優先順位で上書きされる。

- **root**：`ROOT_USER_IDS` / `OWNER_ID` のユーザーのみ編集可能。全サーバーに反映
- **server**：サーバー管理権限（manage_guild）保持者のみ編集可能。そのサーバーに反映
- **user**：誰でも自分の分だけ編集可能。自分の投稿の読み上げに反映

`/add_word`・`/del_word`・`/export_dict` の `scope` 引数でレイヤーを選ぶ。
旧形式の `data/custom_dict.json`（フラットな辞書）は root レイヤーとして自動移行される。

## スタイル選択

- `/style`：自分の読み上げスタイルを選択・確認
- `/server_style`：サーバーのデフォルトスタイルを設定（管理者のみ）

ユーザー設定が無い場合はサーバーデフォルト、それも無ければ組み込みデフォルトが使われる。

## BumpServer（独自機能）

外部からHTTPで読み上げを投入する独自機能。公開時はデフォルト無効。
有効化する場合は `.env` で `BUMP_SERVER_ENABLED=true` と `BUMP_SERVER_SECRET` を設定し、
リクエストヘッダー `X-Bump-Secret` に同じシークレットを付けて `POST /bump` する。
LAN外に公開する場合はリバースプロキシ等で追加の制限をかけること。

## 設計メモ

- 親子Bot構成（複数VC同時読み上げ）と NENELoBo temp-voice 連携の内部APIは [docs/parent-child-bot.md](docs/parent-child-bot.md) を参照
- テキストは合成前にひらがな統一等の正規化を行い、音声キャッシュの再利用率を上げている。
  漢字の読み変換（mecab系）は、辞書データの重さと固有名詞の誤読リスクに対して
  COEIROINK 側の漢字処理で足りるため現時点では入れていない
