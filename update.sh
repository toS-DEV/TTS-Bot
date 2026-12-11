#!/bin/bash
# TTS-Bot 本番ディレクトリで実行すると、最新 main を取得して反映・再起動する。
# 本番ディレクトリは git クローンではない前提（一時 clone して rsync でコードだけ同期）。
# 保持対象（同期で消さない・上書きしない）:
#   .env / data/ / prefs.json / voice_cache/ / models/ / Extra/ / src/ / .venv/
set -uo pipefail

# rsync で自分自身が置き換わっても壊れないよう、一時コピーから再実行する
if [ "${UPDATE_SH_REEXEC:-}" != "1" ]; then
  APP_DIR="$(cd "$(dirname "$0")" && pwd)"
  TMP_SELF="$(mktemp /tmp/tts-update-XXXXXX.sh)"
  cp "$0" "$TMP_SELF"
  UPDATE_SH_REEXEC=1 UPDATE_APP_DIR="$APP_DIR" exec bash "$TMP_SELF" "$@"
fi
APP_DIR="${UPDATE_APP_DIR:?}"
cd "$APP_DIR" || { echo "ERROR: $APP_DIR に移動できない"; exit 1; }

LOG_DIR="$HOME/logs/$(date +%Y-%m)"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/tts-bot-update-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1
echo "=== TTS-Bot update $(date '+%Y-%m-%d %H:%M:%S') dir=$APP_DIR ==="

CLONE_DIR="$(mktemp -d /tmp/tts-bot-clone-XXXXXX)"
trap 'rm -rf "$CLONE_DIR"' EXIT

echo "--- 最新 main を取得 ---"
git clone --depth 1 https://github.com/toS-DEV/TTS-Bot.git "$CLONE_DIR/repo" \
  || { echo "ERROR: clone 失敗"; exit 1; }

echo "--- コード同期（保持対象は除外） ---"
rsync -a --delete \
  --exclude '/.git/' \
  --exclude '/.env' \
  --exclude '/data/' \
  --exclude '/prefs.json' \
  --exclude '/voice_cache/' \
  --exclude '/models/' \
  --exclude '/Extra/' \
  --exclude '/src/' \
  --exclude '/.venv/' \
  --exclude '__pycache__/' \
  "$CLONE_DIR/repo/" "$APP_DIR/" \
  || { echo "ERROR: rsync 失敗"; exit 1; }

echo "--- 依存関係を更新 (uv) ---"
command -v uv >/dev/null || { echo "ERROR: uv が見つからない"; exit 1; }
uv lock || { echo "ERROR: uv lock 失敗"; exit 1; }
uv sync || { echo "ERROR: uv sync 失敗"; exit 1; }

# BumpServer はデフォルト無効。.env に有効化設定が無ければその旨を警告する
if [ -f .env ] && grep -qiE '^BUMP_SERVER_ENABLED=(true|1|yes)' .env; then
  echo "BumpServer: .env で有効化されています（BUMP_SERVER_SECRET 未設定だと起動しないので注意）"
else
  echo "WARNING: BumpServer は無効のまま起動します（使う場合は .env に有効化フラグ・ポート・シークレットを設定）"
fi
if [ -f .env ] && ! grep -qE '^ROOT_USER_IDS=' .env; then
  echo "WARNING: ROOT_USER_IDS 未設定（root辞書は OWNER_ID にフォールバックします）"
fi

echo "--- 再起動 ---"
if sudo -n systemctl restart simpleTTSbot 2>/dev/null; then
  sleep 5
  systemctl is-active simpleTTSbot || true
  echo "=== 完了（再起動済み） ==="
  exit 0
fi
echo "WARNING: sudo での再起動ができませんでした。手動で再起動してください:"
echo "  sudo systemctl restart simpleTTSbot"
echo "=== コード反映は完了、再起動は未実施 ==="
exit 2
