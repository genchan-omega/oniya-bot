#!/usr/bin/env bash
# ラズパイに oniya-bot を systemd のサービスとして入れる。
# git clone したリポジトリのフォルダで、ふだん使うユーザーから sudo で実行する:
#   cd ~/oniya-bot && sudo ./deploy/install_pi.sh
# 何度実行してもよい（ユニットを書き直して再読み込みするだけ）。
set -euo pipefail

if [[ "$(id -u)" -ne 0 || -z "${SUDO_USER:-}" ]]; then
  echo "ふだん使うユーザーから sudo で実行してください: sudo ./deploy/install_pi.sh" >&2
  exit 1
fi
APP_USER="$SUDO_USER"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
as_user() { sudo -u "$APP_USER" env HOME="$APP_HOME" PATH="$APP_HOME/.local/bin:$PATH" "$@"; }

echo "== ユーザー: $APP_USER / フォルダ: $APP_DIR =="
if [[ "$(stat -c %U "$APP_DIR")" != "$APP_USER" ]]; then
  echo "$APP_DIR の持ち主が $APP_USER ではありません（/update で更新できなくなるため）" >&2
  exit 1
fi

echo "== uv =="
if ! as_user bash -c 'command -v uv' >/dev/null; then
  as_user bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi
UV="$(as_user bash -c 'command -v uv')"
echo "uv: $UV"

echo "== 依存関係（初回は Python のダウンロードを含めて数分かかる） =="
as_user bash -c "cd '$APP_DIR' && '$UV' sync --frozen --no-dev"

echo "== .env =="
if [[ ! -f "$APP_DIR/.env" ]]; then
  install -m 600 -o "$APP_USER" -g "$(id -gn "$APP_USER")" "$APP_DIR/.env.example" "$APP_DIR/.env"
  echo "$APP_DIR/.env を作りました。DISCORD_TOKEN などを入れてください"
fi
chmod 600 "$APP_DIR/.env"

echo "== systemd =="
sed -e "s|@USER@|$APP_USER|g" -e "s|@HOME@|$APP_HOME|g" -e "s|@DIR@|$APP_DIR|g" -e "s|@UV@|$UV|g" \
  "$APP_DIR/deploy/oniya-bot.service" > /etc/systemd/system/oniya-bot.service
systemctl daemon-reload
systemctl enable oniya-bot.service

if grep -qE '^DISCORD_TOKEN=.+' "$APP_DIR/.env" && grep -qE '^DEEPSEEK_API_KEY=.+' "$APP_DIR/.env"; then
  systemctl restart oniya-bot.service
  echo "起動しました。ログ: journalctl -u oniya-bot -f"
else
  echo ".env に DISCORD_TOKEN と DEEPSEEK_API_KEY を入れてから: sudo systemctl start oniya-bot"
fi
