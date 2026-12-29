# 親子Bot構成（複数VC同時読み上げ）

状態：実装済み。実Discord・実トークンでの確認は未検証。

## 背景

Discordの仕様上、1つのBotアカウントは1ギルドにつき1つのVCにしか接続できない。
同一ギルド内の複数VCを同時に読み上げるには、複数のBotアカウント（子Bot）が必要になる。

## 構成

- **同一プロセス・複数クライアント**：親Botと子Botを1プロセス内で
  asyncioタスクとして並行ログインさせる。Dockerや専用PCは使わない
  （子は自作の信頼できるコードで、隔離対象がいないため）。
- **共有するもの**：AudioEngine（合成キュー＋COEIROINKセマフォ）、
  音声キャッシュ、辞書（3レイヤー）、設定ストア。
- **親Botの役割**：スラッシュコマンド、テキスト監視、辞書・設定管理、
  子Botへのリース割当。
- **子Botの役割**：VC接続と再生のみ。Intentsは voice_states + guilds のみ。
  コマンドは登録しない。
- **セッションキー**：`(guild_id, voice_channel_id)`。
  再生キュー・テキストチャンネル対応付け・最終発言者はすべてセッション単位。
- **リース割当**：空いている子Botをセッションへ割り当てる。
  子が0体、または全て使用中でも親が空いていれば親自身が担当する
  フォールバック付き（従来の単一VC動作を維持）。
  空きが無ければ `/join` はエラーを返す。

## 子Botの増減（親を止めない）

所有者（`ROOT_USER_IDS` / `OWNER_ID`）だけが実行できる。

- `/child add`：モーダルでトークンを入力（スラッシュ引数には書かない）。
  ログイン成功でプールへ追加し、招待URL（最小権限：チャンネル閲覧・
  VC接続・発言・音声検出）を ephemeral 応答で返す。
  トークンは応答・ログに出さない。
- `/child list`：子の一覧と状態（待機中／使用中／削除待ち）。
  表示は名前とIDだけ。
- `/child remove child_id force`：子を停止して削除。
  使用中で `force=False` なら新規リースを止めて再生終了を待ち、
  `force=True` なら即切断する。

子Botはトークンだけではサーバーに入れない。`/child add` の応答にある
招待URLから、対象サーバーへ招待しておくこと。

## トークンの保存

- `CHILD_TOKEN_ENCRYPTION_KEY`（.env）が設定されている場合のみ、
  `data/child_tokens.json`（権限600）へ暗号化して保存し、
  親の再起動時に自動復元する。
  暗号化は標準ライブラリ構成（scrypt鍵導出＋HMAC-SHA256
  カウンタモード暗号化＋encrypt-then-MAC）。
- 未設定の場合は保存せずメモリのみ。親を再起動したら再登録が必要。

## NENELoBo連携（temp-voice 自動読み上げ）

コード統合はせず、親Botの内部APIで連携する。NENELoBo の temp-voice で
管理しているVC（入口VC・個人部屋・増設VC）に最初の人間が入ると、
NENELoBo が対応する聞き専テキストチャンネルIDと一緒に開始を通知し、
全員抜ける／部屋が消えると停止を通知する。テキスト監視・セッション・
子Botのリースは親Bot側に寄せたまま。手動 `/join` のセッションは
内部APIの開始・停止では上書き・切断しない（conflict を返す）。

- 有効化: `.env` に `TTS_INTERNAL_API_SECRET` を設定する（未設定なら無効）。
  NENELoBo 側にも同じ値を `TTS_INTERNAL_API_SECRET` で設定する。
- 待ち受け: `TTS_INTERNAL_API_HOST`（既定 127.0.0.1）/
  `TTS_INTERNAL_API_PORT`（既定 50036）。
  NENELoBo が rootless Docker のコンテナで動く環境では
  `host.docker.internal` がホストに届かないため、HOST にホストの
  LAN IP を指定し、NENELoBo 側の URL も `http://<LAN IP>:50036` にする。
  ufw で LAN 内のみ許可し、Cloudflare Tunnel 等では公開しない。
- 認証: ヘッダー `X-TTS-Internal-Secret` を定数時間比較で照合。
- エンドポイント（どちらも冪等）:
  - `POST /internal/tts/start` `{guild_id, voice_channel_id, text_channel_id}`
    → `started` / `already_active` / `conflict`（手動セッションあり）/
    `no_free_child`（子不足、503）
  - `POST /internal/tts/stop` `{guild_id, voice_channel_id}`
    → `stopped` / `not_active` / `conflict`（手動セッションは切らない）
  - `GET /internal/tts/bots` → `{status, bot_user_ids}`（親＋現在
    ログイン中の子BotのID一覧、文字列。`/child add`・`remove` の
    結果が即反映される）
  - `POST /internal/tts/announce`
    `{guild_id, voice_channel_id, sound, repeat, volume}`
    → `queued` / `no_session`（409、対象VCにセッションなし。
    自動入室はしない）/ `unsupported_sound`（400）。
    NENELoBo ポモドーロのフェーズ切替通知用。`sound` は
    ホワイトリスト（現状 `cuckoo`＝鳩時計のみ。音源はコード合成で
    `voice_cache/announce/` へ生成キャッシュ）、`repeat` は 1..4、
    `volume` は 0.05..0.30 へ TTS 側でもクランプする。
  - `GET /internal/healthz`（要認証）
- 前提: 親Botは聞き専テキストを見て読めること、担当する子Bot（親
  フォールバック含む）は一時VCへ接続・発言できること。親＋子の
  ユーザーIDは NENELoBo が `GET /internal/tts/bots` から自動取得して
  一時VCと聞き専テキストの権限上書きに含めるので、手書きは不要。
  子を増やすときは `/child add` と招待だけで、NENELoBo 側の設定
  変更・再起動はいらない。

## 未決事項

- 合成の公平性：COEIROINKは単一インスタンスでセマフォ直列化しているため、
  セッションが増えると合成待ちがボトルネックになる。
- 同一VCに複数テキストチャンネルを紐付ける場合の扱い
  （現行は最後に `/join` したテキストチャンネルが対象）。
