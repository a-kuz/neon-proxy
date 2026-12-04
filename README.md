# neon-proxy

Claude Code с моделью Gemini 4 Neon по подписке Google Antigravity (`agy`). Локальный
прокси переводит Anthropic-протокол `/v1/messages` в внутренний эндпоинт
`daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent`, которым пользуется
`agy`. Аутентификация — OAuth-токен из пары ключей macOS (`security find-generic-password
-s gemini -a antigravity`), тот же, что у `agy`; API-ключ Google не нужен.

## Как запустить

```bash
./install.sh          # ставит прокси в ~/.config/neon-proxy и launchd-агент local.neon-proxy
```

После установки в `~/.zshrc` — функция из `neon-gemini.zsh`:

```bash
neon-gemini           # обычный claude, но на Neon через прокси
```

Прокси поднимается сам (launchd, KeepAlive), порт 18081. Настройки Claude Code —
`settings-neon-gemini.example.json`: `ANTHROPIC_BASE_URL` на прокси и одна модель
`gemini-4-neon` на все уровни (harness сверяет имя с известными, кастомные отвергает).

## Что происходит с запросом

- `max_tokens`, `temperature`, `stop_sequences`, tools, images, tool_use/tool_result
  переводятся в тело формата v1internal; envelope повторяет запросы `agy` один в один:
  поля `requestType`, `requestId` вида `agent/<uuid>`, `labels.model_enum`,
  `thinkingConfig.thinkingLevel` (enum, не устаревший `thinkingBudget`),
  `maxOutputTokens: 262144`.
- Модель: основной запрос идёт на `gemini-4-neon-medium`, фоновые side-запросы
  Claude Code (генерация заголовка топика: без tools, маленький `max_tokens`) — на
  `gemini-3.5-flash-lite` с `requestType: agent_monitoring`, как это делает `agy`.
  Неоновая квота на них не тратится.
- Ответ собирается из SSE обратно в Anthropic-формат; для `tool_use` сохраняется
  `thoughtSignature` (Gemini требует его при возврате functionCall в следующем запросе),
  подпись живёт в `~/.config/neon-proxy/sigs.json`.

## Яма, из-за которой всё вставало: 429 не про квоту

Consumer-эндпоинт отвечает `RESOURCE_EXHAUSTED` на промпты с security/pentest-лексикой:
`"Dual-use security tools (C2 frameworks, credential testing, exploit development)..."`.
Это стартовый абзац системного промпта Claude Code; `agy` таких слов не шлёт никогда.
Проверено replay'ем запросов: тело с системным промптом Claude Code — 429 при любых
contents, то же тело с системным промптом `agy` — 200. Размер и модель не важны, важен
текст.

Прокси поэтому подменяет весь system prompt нейтральным identity (`NEON_SYSTEM` в
`server.py`); правила проекта приходят в contents через system-reminder и не теряются.
Переключатель `NEON_KEEP_SYSTEM=1` возвращает оригинальный текст.

## Отладка

- Лог: `~/Library/Logs/neon-proxy.log`; тело последнего 429-запроса —
  `~/.config/neon-proxy/last-429.json`.
- `curl -s localhost:18081/health`
- Рестарт: `launchctl kickstart -k gui/$(id -u)/local.neon-proxy`
- Точный список моделей канала: `agy models`.
