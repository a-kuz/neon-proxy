#!/bin/sh
# Ставит neon-proxy: файлы в ~/.config/neon-proxy, launchd-агент, настройки Claude Code.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
CONF="$HOME/.config/neon-proxy"
mkdir -p "$CONF"
cp "$HERE/server.py" "$CONF/server.py"

if ! command -v agy >/dev/null; then
  echo "нужен antigravity cli (agy): установи и залогинься, в keychain появится запись gemini/antigravity" >&2
  exit 1
fi
if ! security find-generic-password -s gemini -a antigravity -g >/dev/null 2>&1; then
  echo "в keychain нет записи gemini/antigravity — сначала залогинься в agy" >&2
  exit 1
fi

PLIST="$HOME/Library/LaunchAgents/local.neon-proxy.plist"
cat > "$PLIST" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.neon-proxy</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>-c</string>
    <string>exec /usr/bin/python3 "$CONF/server.py"</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>NEON_PORT</key><string>18081</string>
    <key>NEON_EFFORT</key><string>medium</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/neon-proxy.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/neon-proxy.log</string>
</dict>
</plist>
EOF

UID_NUM=$(id -u)
launchctl bootout "gui/$UID_NUM/local.neon-proxy" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST"

# подождать поднятия порта (старт ~1 с, не больше 20)
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -sf --max-time 1 http://127.0.0.1:18081/health >/dev/null 2>&1 && break
  sleep 2
done
if ! curl -sf --max-time 1 http://127.0.0.1:18081/health >/dev/null 2>&1; then
  echo "прокси не поднялся, смотри ~/Library/Logs/neon-proxy.log" >&2
  exit 1
fi

SETTINGS="$HOME/.claude/settings-neon-gemini.json"
[ -f "$SETTINGS" ] || cp "$HERE/settings-neon-gemini.example.json" "$SETTINGS"

echo "готово: прокси на 18081, настройки в $SETTINGS, запуск — функцией neon-gemini (см. neon-gemini.zsh)"
