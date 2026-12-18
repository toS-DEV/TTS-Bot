# TTS-Bot 本体の Docker 化と NENELoBo compose への同居

TTS 本体をコンテナ化し、NENELoBo の `docker-compose.prod.yml` に
`tts-bot` サービスとして入れる。目的は起動順を考えなくて済むこと
（NENELoBo の `bot` が `depends_on: condition: service_healthy` で
TTS の内部API healthz を待つ）と、内部APIを compose ネットワーク内
（`http://tts-bot:50036`）で完結させて LAN IP・ufw 手順を無くすこと。

イメージはサーバーでビルドしない。main への push で CI
（`.github/workflows/docker-image.yml`）が
`ghcr.io/tos-dev/tts-bot:latest` と `:<sha>` を GHCR へ公開する。

## データの置き場（ボリュームマウント）

既存のホスト実パスをそのままマウントするので、移行でデータは動かさない。

| コンテナ内 | ホスト（既定） | 中身 |
| --- | --- | --- |
| `/app/data` | `~/SimpleTTSBot/data` | `prefs.json`、`auto_join_config.json`、`custom_dict.json`、`username_dict.json`、`child_tokens.json`（暗号化済み子トークン） |
| `/app/voice_cache` | `~/SimpleTTSBot/voice_cache` | 音声キャッシュ。tts-api と共有するので同じ実パスを指すこと。削除担当は tts-api 側（`CACHE_CLEANUP_ENABLED=false`） |
| `/app/Extra`（読み取り専用） | `~/SimpleTTSBot/Extra` | `EX_Voice/`、`SuccessBump/`、`PleaseBump/` |

パスは NENELoBo 側 `.env` の `TTS_BOT_DATA_DIR` / `TTS_BOT_CACHE_DIR` /
`TTS_BOT_EXTRA_DIR` で上書きできる。`Extra` が無い環境では空ディレクトリを
作っておくこと（無いと Docker が root 所有で作り、rootless では
所有者がずれる）。

rootless Docker 前提で compose は `user: "0:0"` を指定する。コンテナ内
root がホストの所有者（wamom）にマップされ、既存ファイルへそのまま
読み書きできる（tts-api の `TTS_API_USER=0:0` と同じ方式）。イメージ
自体の既定ユーザーは非root（uid 10001）。

## 環境変数（NENELoBo の .env 一本）

シークレットは NENELoBo の `.env` に置き、compose が両サービスへ渡す。
TTS 固有の値は名前衝突を避けるため `TTS_` プレフィックス付きで書き、
compose 側で本来の名前へ写す。

- `TTS_DISCORD_TOKEN`（必須）→ `DISCORD_TOKEN`
- `TTS_INTERNAL_API_SECRET`（必須。NENELoBo の `bot` と同じ値を共有し、
  healthcheck にも使う。未設定だと内部APIが起動せず unhealthy のまま
  `bot` も起動しない）
- `TTS_COEIROINK_BASE_URL`（必須）→ `COEIROINK_BASE_URL`。
  COEIROINK エンジンはホストの `127.0.0.1:50032` のみ待ち受けで、
  rootless コンテナからは届かないため、既存ブリッジポート経由で
  `http://<ホストの LAN IP>:50035` を指定する
- `TTS_ROOT_USER_IDS` / `TTS_OWNER_ID` → `ROOT_USER_IDS` / `OWNER_ID`
  （`/child add` の所有者判定に必要）
- `TTS_CHILD_TOKEN_ENCRYPTION_KEY` → `CHILD_TOKEN_ENCRYPTION_KEY`
  （既存の値をそのまま移す。変えると保存済み子トークンが復号できない）
- BumpServer を使う場合: `TTS_BUMP_SERVER_ENABLED` /
  `TTS_BUMP_SERVER_SECRET` / `TTS_BUMP_SERVER_PORT` / `TTS_BUMP_BIND`

内部APIの待ち受けは compose 側で `0.0.0.0:50036` に固定し、ポートは
ホストへ公開しない（compose ネットワーク内だけ）。Cloudflare Tunnel にも
載せない。

## GHCR パッケージの公開範囲（初回だけ本人作業）

初回 push で作られる GHCR パッケージは既定で private になる場合がある。
サーバーから pull できるよう、どちらかを行う。

- パッケージ設定で visibility を public にする、または
- サーバーで `docker login ghcr.io`（`read:packages` 権限の PAT）しておく

## systemd 版からの移行手順

> この節は移行が完了するまでだけ必要な手順。移行後は旧ユニットを
> muse-work の後片付けタスクで削除し、この節は不要になる。

二重起動すると同じ Bot トークンで2プロセスがログインし、読み上げが
二重になる。必ず旧を止めてから compose 側を起動する。

1. NENELoBo の `.env` に上記の `TTS_*` を書き足す（旧
   `~/SimpleTTSBot/.env` の値を移す。特に
   `CHILD_TOKEN_ENCRYPTION_KEY` は同じ値にすること）。
2. 旧サービスを止める: `sudo systemctl stop simpleTTSbot`
   （システムユニット `/etc/systemd/system/simpleTTSbot.service`）。
   止まったことを `systemctl status simpleTTSbot` と Discord 上で
   Bot がオフラインになったことで確認する。
3. compose 側を起動する:
   `docker compose -f docker-compose.prod.yml up -d tts-bot`
   healthcheck が healthy になるまで待つ（`docker compose ps`）。
4. NENELoBo の `bot` を再作成して連携先を切り替える:
   `bash ./update.sh bot`（`depends_on` で tts-bot の healthy を待つ）。
5. 実機確認: 一時VCに入って聞き専テキストが読み上げられること、
   `/child list` で子Botが復元されていること。
6. 問題なければ muse-work の後片付けタスクで旧ユニットを
   stop＋disable し、ユニットファイルをバックアップして削除する。
   データ（`~/SimpleTTSBot/data`・`voice_cache`・`Extra`）は
   Docker 版がマウントしているので消さない。

戻す場合は逆順（compose の `tts-bot` を止めてから systemd 版を起動）。
ただし手順6でユニットを削除した後は戻せない（バックアップから復元）。

## 更新手順

- TTS だけ更新: イメージ pull ＋ `tts-bot` サービス再作成のみ。
  `docker compose -f docker-compose.prod.yml pull tts-bot && docker compose -f docker-compose.prod.yml up -d tts-bot`
  この間読み上げは切れる（進行中のセッションは再起動後に
  NENELoBo の再起動整合か次の参加で追随する）。
- NENELoBo の `bash ./update.sh bot` では TTS は再起動しない
  （`depends_on` は起動順の保証だけで、再作成は連動しない）。
- 全体 `up -d`（引数なし）は差分のあるサービスを全部再作成するため、
  TTS も再起動して読み上げが切れる。普段はサービス名を指定すること。
