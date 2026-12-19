# tts-api コンテナ。ビルドコンテキストはリポジトリルート:
#   docker build -f tts-api/Dockerfile -t tts-api .
# （compose.yml 経由の起動を想定。詳細は README.md）
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 依存は aiohttp のみ（discord.py 等の重い依存は入れない）
COPY tts-api/requirements.txt /app/tts-api/requirements.txt
RUN pip install --no-cache-dir -r /app/tts-api/requirements.txt

# 非rootユーザー。キャッシュ用ディレクトリはこのユーザーの所有にしておく
# （名前付きボリュームの初回初期化で所有権が引き継がれる）。
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ttsapi \
    && mkdir -p /data/cache /data/config \
    && chown -R 10001:10001 /data

# bot 本体と共有するモジュールだけをコピーする（コード重複を避ける）
COPY services/cache_manager.py services/json_store.py /app/services/
COPY utils/normalize.py /app/utils/
COPY models/voice_style.py /app/models/
COPY tts-api/app.py /app/tts-api/app.py

USER 10001:10001
EXPOSE 50033

# liveness は /healthz で見る。healthz はエンジンをプローブしない
# 仕様（オンデマンド起動・待機停止のため）なので、healthcheck で
# エンジンが起こされることはない。/v1/speakers はエンジンへ
# 接続するため healthcheck には使わないこと
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:50033/healthz', timeout=3)"

CMD ["python", "/app/tts-api/app.py"]
