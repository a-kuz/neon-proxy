# Claude Code на Gemini 4 Neon через канал подписки agy (источник: ~/.config/neon-proxy/server.py)
# Подкоманды CLI (mcp, doctor, update…) должны идти без --settings: флаг уводит их в промпт
_claude_subcommand() {
  case "$1" in
    agents|attach|auth|auto-mode|doctor|gateway|import|install|logs|mcp|plugin|plugins|project|respawn|rm|setup-token|stop|kill|ultrareview|update|upgrade) return 0 ;;
    *) return 1 ;;
  esac
}

neon-gemini() {
  if _claude_subcommand "$1"; then
    command claude "$@"
    return
  fi
  if ! curl -sf --max-time 1 http://127.0.0.1:18081/health >/dev/null 2>&1; then
    launchctl kickstart -k "gui/$(id -u)/local.neon-proxy" >/dev/null 2>&1 || \
      launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.neon-proxy.plist" >/dev/null 2>&1
    echo "neon-gemini: proxy стартует…"
    local i
    for i in $(seq 1 40); do           # старт шара ~1 с, дедлайн 20 с
      curl -sf --max-time 1 http://127.0.0.1:18081/health >/dev/null 2>&1 && break
      [ $((i % 20)) -eq 0 ] && echo "neon-gemini: жду прокси ${i}x0.5…"
      sleep 0.5
    done
    curl -sf --max-time 1 http://127.0.0.1:18081/health >/dev/null 2>&1 || {
      echo "neon-gemini: прокси не поднялся, см. ~/Library/Logs/neon-proxy.log" >&2
      return 1
    }
  fi
  command claude --settings "$HOME/.claude/settings-neon-gemini.json" "$@"
}
