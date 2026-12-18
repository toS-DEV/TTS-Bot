# TTS-Bot 本体コンテナ。ビルドコンテキストはリポジトリルート。
# 本番ではサーバーでビルドせず、CI が GHCR へ公開したイメージを使う
# （.github/workflows/docker-image.yml、docs/docker.md）。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

# 音声再生に ffmpeg と libopus が必要（discord.py の FFmpegPCMAudio /
# Opus エンコード）。ca-certificates は Discord / COEIROINK へのTLS用。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        libopus0 \
    && rm -rf /var/lib/apt/lists/*

# uv は公式イメージからバイナリだけコピーする
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

# 依存だけ先に入れてレイヤーキャッシュを効かせる
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# bot 本体（tts-api は別イメージなので含めない）
COPY bot.py ./
COPY cogs ./cogs
COPY models ./models
COPY services ./services
COPY utils ./utils
COPY src ./src

# 非rootユーザー。データ置き場はボリュームマウント前提だが、
# 名前付きボリューム初回初期化でも書けるよう所有権を持たせる。
# rootless Docker でホストの既存ディレクトリをマウントする場合は
# compose 側で user: "0:0"（ホストの所有者にマップされる）を使う。
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ttsbot \
    && mkdir -p /app/data /app/voice_cache /app/Extra \
    && chown -R 10001:10001 /app/data /app/voice_cache /app/Extra
USER 10001:10001

# 内部API（NENELoBo連携）。公開ポートではなく compose ネットワーク内のみ。
EXPOSE 50036

# liveness は内部API healthz（要シークレット。未設定だと内部API自体が
# 起動しないため unhealthy になる = 連携前提のデプロイでは設定必須）
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD python -c "import os,urllib.request; req=urllib.request.Request('http://127.0.0.1:50036/internal/healthz', headers={'X-TTS-Internal-Secret': os.environ.get('TTS_INTERNAL_API_SECRET','')}); urllib.request.urlopen(req, timeout=3)"

CMD ["python", "bot.py"]
