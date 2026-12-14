# tts-api

TTS-Bot の音声生成（COEIROINK 連携）とキャッシュ管理を切り出した、
公開 Web アプリのブラウザから直接叩ける TTS API コンテナ。

- 合成結果はキャッシュされ、同じテキスト・話者・style・速度の
  リクエストは 2 回目以降エンジンを叩かず即返る
- キャッシュキーは bot 本体と同じ方式（正規化テキスト +
  speaker_uuid + style_id）。`speed_scale=1.0` のときは bot 本体の
  キャッシュファイルと完全に互換
- COEIROINK エンジン自体はコンテナ化しない。ホスト側 systemd で
  動いているエンジン（`127.0.0.1:50032`）を叩く。接続先は
  `COEIROINK_BASE_URL` で上書きできる（後述のブリッジポート参照）
- 辞書（3レイヤー）は Discord 固有のため含まない。正規化
  （NFKC・カタカナ→ひらがな等）のみ bot 本体と共有する

## API

### `POST /v1/synthesize`

```json
{ "text": "こんにちは", "speaker_uuid": "...", "style_id": 129974237, "speed_scale": 1.0 }
```

- `text`（必須）: 読み上げるテキスト。既定で 200 文字まで
- `speaker_uuid` / `style_id`（任意）: 省略時はデフォルト話者。
  話者は許可リスト（`ALLOWED_SPEAKER_UUIDS`、未設定時は
  `models/voice_style.py` の話者＝現在1話者）で固定され、
  エンジンに別話者を追加しても設定を変えない限り使えない。
  一方、許可話者の表情（style）はエンジンから動的取得するので、
  表情の追加は設定変更なしで反映される。許可外は 400
- `TURNSTILE_SECRET` 設定時はセッション必須（下記 `/v1/session`）。
  `Authorization: Bearer <session_token>` で送る。ただし
  `TTS_API_KEYS` 設定時は、一致する APIキーを
  `Authorization: Bearer <キー>` または `X-API-Key: <キー>` で
  送ればセッションなしで合成できる（アプリ組み込み用。
  レート制限は従来通り適用され、管理者APIには使えない）
- `speed_scale`（任意）: 0.5〜2.0、既定 1.0。速度ごとに別キャッシュ

レスポンスは `audio/wav`。`X-Cache: HIT`（キャッシュ）/
`MISS`（新規合成）ヘッダー付き。エラーは
`{"error": "...", "message": "..."}` 形式の JSON。

### `GET /v1/speakers`

利用可能な話者・表情一覧とデフォルト。話者は許可リストで固定、
表情はエンジンの話者一覧から動的取得する（60秒キャッシュ。
エンジン不達時は `models/voice_style.py` の固定定義に
フォールバックする）。

### `POST /v1/session`

Turnstile トークンを検証して短命セッショントークン
（HMAC 署名、既定30分）を発行する。

```json
{ "turnstile_token": "..." }
```

`TURNSTILE_SECRET` 未設定時はセッション不要で
`{"turnstile_required": false, ...}` を返す（開発用）。
設定時は `/v1/synthesize`（キャッシュヒット含む）で
セッションが必須になる。

### `GET /v1/config`

公開設定。`turnstile_site_key`、`sample_text`、
`turnstile_required`、`admin_enabled` を返す。
サイト側はここから Turnstile サイトキーとサンプル文を取得する。

### `PUT /v1/admin/config`

管理者設定（`turnstile_site_key` / `sample_text`）の更新。
Cloudflare Access の `Cf-Access-Jwt-Assertion` ヘッダーを
チームの JWKS で検証する（RS256、aud/iss/exp 確認）。
`CF_ACCESS_TEAM_DOMAIN` と `CF_ACCESS_AUD` の両方が
設定されている場合のみ有効で、未設定時は 503。
設定はボリューム上の JSON（`SITE_CONFIG_PATH`）に永続化される。
Access アプリ側で管理者だけに許可しておくこと。

### `GET /healthz`

API 自体の死活。エンジンはオンデマンド起動（接続で起動・無通信で
停止）のため、監視プローブで起こさないようエンジンへは接続しない。
常に 200 と `{"status": "ok", "engine": {"reachable": null,
"detail": "on-demand (not probed)"}}` を返す。エンジン障害は
合成リクエストの失敗（502）で検知する。

### ブラウザからの利用例

```js
async function speak(text) {
  const res = await fetch("https://tts.example.com/v1/synthesize", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  if (!res.ok) throw new Error(`TTS failed: ${res.status}`);
  const blob = await res.blob();
  const audio = new Audio(URL.createObjectURL(blob));
  await audio.play();
}
```

## 起動

前提: ホスト側で COEIROINK エンジンが `127.0.0.1:50032` で
稼働していること。

### エンジンへの接続（ブリッジポート）

rootless Docker が `--disable-host-loopback` 付きの場合、
コンテナ内の `host.docker.internal` はブリッジ側アドレス
（例: 172.17.0.1）に解決され、ホストの `127.0.0.1` には
届かない。この状態で既定の `http://host.docker.internal:50032`
を使うと、エンジンが `127.0.0.1:50032` のみで待ち受けている限り
接続できず合成が失敗する（2026-12-13 実機で確認）。

対策として、ホスト側にブリッジポートを立てて中継する。
systemd ユーザーユニットで `systemd-socket-proxyd` を使う例:

```ini
# ~/.config/systemd/user/coeiroink-bridge.socket
[Unit]
Description=COEIROINK bridge port for rootless Docker containers

[Socket]
ListenStream=50035

[Install]
WantedBy=sockets.target
```

```ini
# ~/.config/systemd/user/coeiroink-bridge.service
[Unit]
Description=COEIROINK bridge proxy (50035 -> 127.0.0.1:50032)
Requires=coeiroink-bridge.socket
After=coeiroink-bridge.socket

[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd 127.0.0.1:50032
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now coeiroink-bridge.socket
```

そのうえで `tts-api/.env` に次を設定して再作成する:

```sh
COEIROINK_BASE_URL=http://host.docker.internal:50035
```

注意: ブリッジポートは全インターフェースで待ち受けるため、
そのままだと LAN からもエンジンに届いてしまう。ufw 等で
50035 への LAN からの接続を遮断しておくこと
（コンテナからの接続はブリッジ経由で届く）。

```sh
cd tts-api
cp .env.example .env   # CORS_ORIGINS 等を編集
docker compose up -d --build
curl http://127.0.0.1:50033/healthz
```

ホスト側バインドは `127.0.0.1:50033` のみ。直接インターネットへ
は公開しない。

### bot とのキャッシュ共有

compose は bot 本体の `voice_cache` を `/data/cache` に
バインドマウントし、bot と Web で同一キャッシュを共有する。
既定パスはリポジトリルート直下の `voice_cache`
（bot をリポジトリルートで動かす想定）。bot の配置が違う場合は
`.env` の `VOICE_CACHE_HOST_DIR` に実パスを設定する
（例: `/home/wamom/SimpleTTSBot/voice_cache`）。

- 容量上限は既定 1GB（`CACHE_MAX_MB`）。古い順削除は
  **API 側だけ**が担当する。共有開始時は bot 側の `.env` に
  `CACHE_CLEANUP_ENABLED=false` を設定して bot 側の削除を
  無効化すること（二重削除の競合回避）。bot 側の既定は
  従来通り有効（tts-api 未導入の環境でキャッシュが無制限に
  増えないようにするため）なので、設定し忘れると両方が削除する。
- 書き込みは bot・API とも tmp ファイル→rename の原子書き込み
  なので、同時書き込みで壊れた WAV は残らない。
- bot は合成前に辞書を適用するため、辞書に当たる文は
  Web 側（辞書なし）とキャッシュキーが一致せず別エントリになる。

### rootless Docker とボリューム権限

コンテナは非 root（UID 10001）で動く。管理者設定用の
名前付きボリューム `tts-config` はイメージ内の `/data/config`
（10001 所有）の所有権が初回初期化時に引き継がれる。

一方、キャッシュのバインドマウント先（bot の `voice_cache`）は
ホスト側の所有者・権限がそのまま見える。rootless Docker では
コンテナ内 UID 10001 はホスト側の subuid 範囲にマップされるため、
ホスト所有（bot 実行ユーザー）の `voice_cache` にはそのままでは
書けない。読み取り（キャッシュヒット判定・既存ファイル配信）は
できても、新規保存と API 側キャッシュ削除が
`PermissionError` で失敗し、合成は HTTP 500 になる。対処の例:

- `.env` に `TTS_API_USER=0:0` を設定する（推奨。rootless Docker
  ではコンテナ root がホストの実行ユーザーにマップされるため、
  bot 所有の `voice_cache` に書けるようになる。cap は全て落として
  あり read_only なので、実質の権限はマウント先への書き込みに
  限られる）。**rootful Docker では 0:0 が実 root になるため
  設定しないこと。**
- またはホスト側ディレクトリに、コンテナ内 UID 10001 に対応する
  ホスト UID への書き込み権限を ACL で付ける
  （`setfacl`。対応 UID は `/etc/subuid` から計算する）

なお `TTS_API_USER=0:0` に切り替えた場合、名前付きボリューム
`tts-config`（`/data/config`）内の既存ファイルは旧 UID 所有の
ままだが、コンテナ root からは読み書きできる。

権限が合っていないと合成結果の保存に失敗するので、
初回起動時にキャッシュミスの合成が通ることを必ず確認すること。

## 公開（Cloudflare Tunnel）

概要のみ。実際の公開設定は運用側で行う。

1. Tunnel の Public Hostname（例: `tts.example.com`）を
   `http://127.0.0.1:50033` へ向ける。
   ただし cloudflared 自体がコンテナで動く環境では、その
   `127.0.0.1` は cloudflared コンテナ自身を指して届かず 502 になる。
   その場合は `.env` に `TTS_API_BIND=<ホストの LAN IP>` を設定して
   tts-api を LAN IP にバインドし、Tunnel 宛先も
   `http://<ホストの LAN IP>:50033` にすること（静的配信など
   Tunnel 宛先の他サービスも同様）。この形では LAN 内の端末から
   API に直接届くため、Turnstile セッション必須（`TURNSTILE_SECRET`
   設定）と管理者 API の Cloudflare Access JWT 検証
   （`CF_ACCESS_TEAM_DOMAIN` / `CF_ACCESS_AUD` 設定）が前提になる。
   あわせて ufw 等で LAN からの到達範囲を確認すること
2. `.env` で `CORS_ORIGINS` に Web アプリのオリジンを設定し、
   `TRUST_PROXY=true` にする（レート制限のキーに
   `CF-Connecting-IP` を使うため）
3. 必要に応じて Cloudflare 側でもレート制限・Bot Fight Mode 等を
   重ねる

注意: `TRUST_PROXY=true` は Tunnel 経由でのみ安全。ポートを
直接公開した状態で true にすると、ヘッダー詐称でレート制限を
回避される。

## 環境変数

| 変数 | 既定値 | 説明 |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `50033` | 待受アドレス・ポート |
| `COEIROINK_BASE_URL` | `http://127.0.0.1:50032` | エンジンのベースURL（compose では `host.docker.internal`） |
| `CACHE_DIR` | `voice_cache` | キャッシュ保存先（compose では `/data/cache`） |
| `CACHE_MAX_MB` | `1024` | キャッシュ容量上限（MB）。超過分は古い順に削除（API 側担当） |
| `MAX_TEXT_LENGTH` | `200` | テキスト長上限（文字数） |
| `MAX_BODY_BYTES` | `16384` | リクエストボディ上限 |
| `CORS_ORIGINS` | （空） | CORS 許可オリジン（カンマ区切り）。空なら CORS 無効。`*` は全許可（非推奨） |
| `TRUST_PROXY` | `false` | `CF-Connecting-IP` / `X-Forwarded-For` を信用する |
| `RATE_LIMIT_MISS_PER_MINUTE` | `10` | IP単位・新規合成の上限/分（0で無効） |
| `RATE_LIMIT_HIT_PER_MINUTE` | `120` | IP単位・キャッシュヒットの上限/分（0で無効） |
| `GLOBAL_RATE_LIMIT_MISS_PER_MINUTE` | `60` | 全体での新規合成の上限/分（0で無効） |
| `SYNTHESIS_CONCURRENCY` | `1` | 合成の同時実行数 |
| `SYNTHESIS_QUEUE_MAX` | `8` | 合成待ちキューの上限。超過は 503 |
| `ENGINE_TIMEOUT_SECONDS` | `90` | エンジンへのタイムアウト（オンデマンド起動のコールドスタート込み） |
| `ALLOWED_CHARACTERS` | （空） | 設定時、正規化後テキストの全文字がこの集合内の場合のみ合成 |
| `ALLOWED_SPEAKER_UUIDS` | （空） | 公開を許可する話者 UUID（カンマ区切り）。空なら現在の1話者のみ |
| `TURNSTILE_SECRET` | （空） | 設定時、合成にセッション必須になる |
| `TURNSTILE_SITE_KEY` | （空） | `/v1/config` で公開されるサイトキー（管理者設定で上書き可） |
| `SESSION_SECRET` | （空） | セッション署名鍵。空なら `TURNSTILE_SECRET` から導出 |
| `SESSION_TTL_SECONDS` | `1800` | セッション有効期間（秒） |
| `TTS_API_KEYS` | （空） | APIキー（カンマ区切り、複数可）。設定時、一致するキーでセッションなしに合成できる。管理者APIには使えない |
| `CF_ACCESS_TEAM_DOMAIN` | （空） | Cloudflare Access のチーム名かドメイン。管理者設定に必須 |
| `CF_ACCESS_AUD` | （空） | Access アプリの Audience タグ。管理者設定に必須 |
| `SITE_CONFIG_PATH` | `site-config.json` | 管理者設定の永続化先（compose では `/data/config/site-config.json`） |
| `SAMPLE_TEXT` | `吾輩は猫である、名前はまだない` | サンプル試聴文（管理者設定で上書き可） |
| `VOICE_CACHE_HOST_DIR` | `../voice_cache` | compose 用。bot の `voice_cache` のホスト側パス |
| `TTS_API_USER` | `10001:10001` | compose 用。コンテナ実行ユーザー。rootless Docker で `voice_cache` を共有する場合は `0:0`（rootful では設定しない） |

bot 本体側の環境変数:

| 変数 | 既定値 | 説明 |
| --- | --- | --- |
| `CACHE_CLEANUP_ENABLED` | `true` | bot 側のキャッシュ削除。tts-api と共有する場合は `false` にして削除担当を API 側に一本化する。既定が有効なのは、tts-api 未導入の環境でキャッシュが無制限に増えるのを防ぐため |

## 濫用対策と限界

ブラウザから直接叩く公開 API なので、Web 経路の守りは
Turnstile セッションで構成する。APIキー（`TTS_API_KEYS`）は
アプリ組み込み用の任意機能で、ブラウザに埋め込むと見えて
しまうため Web 経路の認証にはならない。守りは以下で構成する。

- IP 単位レート制限（新規合成は厳しく、キャッシュヒットは緩く）
  ＋全体の新規合成上限。超過は 429 + `Retry-After`
- テキスト長上限、制御文字拒否、ボディサイズ上限
- 話者は許可リスト固定（表情のみ動的取得）
- `TURNSTILE_SECRET` 設定時は Turnstile 検証済みセッション必須
  （`TTS_API_KEYS` 設定時は一致する APIキーでも可。管理者APIは
  Access JWT のままで APIキーでは開けない）
- 合成の同時実行数制限と待ちキュー上限。同一テキストの同時
  リクエストは 1 回の合成に集約（キャッシュスタンピード防止）
- キャッシュ容量上限（古い順削除）でディスクを圧迫させない
- CORS は許可オリジンのみ（ただし CORS は認証ではない。
  ブラウザ以外からは普通に叩ける）

限界も正直に書いておく。

- これは「誰でも使える公開 TTS」になる。任意テキストの合成を
  許す以上、レート制限の範囲内での利用は止められないし、
  合成リクエストのテキストはサーバー側ログ・キャッシュ
  メタデータに残る
- IP 単位制限は分散した送信元には弱い。全体上限と Cloudflare
  側の対策を重ねること
- 用途が限定できるなら `ALLOWED_CHARACTERS` で許可文字セットを
  絞るのが一番効く（例: 記号の読み上げ専用にする）。
  正規化後（カタカナ→ひらがな等）の文字で判定する点に注意
- 本格的に閉じたい場合は Cloudflare Access 等の前段認証を検討
  すること（その場合ブラウザアプリ側の作りも変わる）

## テスト

エンジンをモックした単体テスト（リポジトリルートから）:

```sh
python -m unittest tts-api/test_tts_api.py
```

キャッシュヒット/ミス、bot 本体とのキャッシュキー互換、
レート制限、文字数上限、話者拒否、表情の動的取得、CORS、
同時リクエスト集約、`TRUST_PROXY` 時の IP 判定、Turnstile
セッション、公開設定・管理者設定（Access JWT 検証含む。
`cryptography` がある環境のみ）、キャッシュ削除の無効化を
検証する。

## 将来フェーズ

bot 本体がこの API 経由で合成するよう移行すれば、合成経路も
一本化できる。現時点ではキャッシュ共有のみで、合成は
bot・API がそれぞれエンジンを叩く。
