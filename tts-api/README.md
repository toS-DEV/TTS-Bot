# tts-api

TTS-Bot の音声生成（COEIROINK 連携）とキャッシュ管理を切り出した、
公開 Web アプリのブラウザから直接叩ける TTS API コンテナ。

- 合成結果はキャッシュされ、同じテキスト・話者・style・速度の
  リクエストは 2 回目以降エンジンを叩かず即返る
- キャッシュキーは bot 本体と同じ方式（正規化テキスト +
  speaker_uuid + style_id）。`speed_scale=1.0` のときは bot 本体の
  キャッシュファイルと完全に互換
- COEIROINK エンジン自体はコンテナ化しない。ホスト側 systemd で
  動いているエンジン（`127.0.0.1:50032`）を
  `host.docker.internal:50032` 経由で叩く
- 辞書（3レイヤー）は Discord 固有のため含まない。正規化
  （NFKC・カタカナ→ひらがな等）のみ bot 本体と共有する

## API

### `POST /v1/synthesize`

```json
{ "text": "こんにちは", "speaker_uuid": "...", "style_id": 129974237, "speed_scale": 1.0 }
```

- `text`（必須）: 読み上げるテキスト。既定で 200 文字まで
- `speaker_uuid` / `style_id`（任意）: 省略時はデフォルト話者。
  `models/voice_style.py` の許可リスト外は 400
- `speed_scale`（任意）: 0.5〜2.0、既定 1.0。速度ごとに別キャッシュ

レスポンスは `audio/wav`。`X-Cache: HIT`（キャッシュ）/
`MISS`（新規合成）ヘッダー付き。エラーは
`{"error": "...", "message": "..."}` 形式の JSON。

### `GET /v1/speakers`

利用可能な話者・スタイル一覧とデフォルト。この一覧がそのまま
許可リストになる。

### `GET /healthz`

API と COEIROINK エンジンの到達性。エンジンに届かない場合は
503 と `{"status": "degraded", ...}`。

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

```sh
cd tts-api
cp .env.example .env   # CORS_ORIGINS 等を編集
docker compose up -d --build
curl http://127.0.0.1:50033/healthz
```

ホスト側バインドは `127.0.0.1:50033` のみ。直接インターネットへ
は公開しない。

### rootless Docker とボリューム権限

コンテナは非 root（UID 10001）で動く。キャッシュは名前付き
ボリューム `tts-cache` に入り、イメージ内の `/data/cache`
（10001 所有）の所有権が初回初期化時に引き継がれるため、
rootless Docker でもそのまま書ける想定。

もし権限エラーでキャッシュに書けない場合は、一度だけ root で
所有権を直す（キャッシュは消えない）:

```sh
docker compose run --rm --user 0 tts-api chown -R 10001:10001 /data/cache
```

バインドマウントに変える場合は、ホスト側ディレクトリが
コンテナ内 UID 10001（rootless では subuid にマップされる）から
書けるよう権限調整が要るため、名前付きボリュームを推奨。

## 公開（Cloudflare Tunnel）

概要のみ。実際の公開設定は運用側で行う。

1. Tunnel の Public Hostname（例: `tts.example.com`）を
   `http://127.0.0.1:50033` へ向ける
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
| `CACHE_MAX_MB` | `500` | キャッシュ容量上限。超過分は古い順に削除 |
| `MAX_TEXT_LENGTH` | `200` | テキスト長上限（文字数） |
| `MAX_BODY_BYTES` | `16384` | リクエストボディ上限 |
| `CORS_ORIGINS` | （空） | CORS 許可オリジン（カンマ区切り）。空なら CORS 無効。`*` は全許可（非推奨） |
| `TRUST_PROXY` | `false` | `CF-Connecting-IP` / `X-Forwarded-For` を信用する |
| `RATE_LIMIT_MISS_PER_MINUTE` | `10` | IP単位・新規合成の上限/分（0で無効） |
| `RATE_LIMIT_HIT_PER_MINUTE` | `120` | IP単位・キャッシュヒットの上限/分（0で無効） |
| `GLOBAL_RATE_LIMIT_MISS_PER_MINUTE` | `60` | 全体での新規合成の上限/分（0で無効） |
| `SYNTHESIS_CONCURRENCY` | `1` | 合成の同時実行数 |
| `SYNTHESIS_QUEUE_MAX` | `8` | 合成待ちキューの上限。超過は 503 |
| `ENGINE_TIMEOUT_SECONDS` | `30` | エンジンへのタイムアウト |
| `ALLOWED_CHARACTERS` | （空） | 設定時、正規化後テキストの全文字がこの集合内の場合のみ合成 |

## 濫用対策と限界

ブラウザから直接叩く公開 API なので、API キーは埋め込んでも
見えてしまい認証にならない。そのため守りは以下で構成する。

- IP 単位レート制限（新規合成は厳しく、キャッシュヒットは緩く）
  ＋全体の新規合成上限。超過は 429 + `Retry-After`
- テキスト長上限、制御文字拒否、ボディサイズ上限
- 話者・style は `models/voice_style.py` の許可リストのみ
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
レート制限、文字数上限、話者拒否、CORS、同時リクエスト集約、
`TRUST_PROXY` 時の IP 判定を検証する。

## 将来フェーズ

bot 本体がこの API 経由で合成するよう移行すれば、bot と
Web アプリでキャッシュを共有できる。今回は API の新設のみで、
bot 本体は変更していない。
