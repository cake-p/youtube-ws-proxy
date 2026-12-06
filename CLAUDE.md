# CLAUDE.md

@AGENTS.md

Общие правила проекта подключены из `AGENTS.md` строкой выше. Ниже то, что
нужно Claude Code для работы с кодом: карта проекта, команды и подводные камни.
При конфликте приоритет у `AGENTS.md`.

## Состав проекта

Три компонента с общим токеном и общим интерфейсом Worker'а:

| Файл | Роль |
|---|---|
| `yt-ws-client.py` | Локальный SOCKS5/PAC-клиент, консольная таблица узлов. Python 3.8+, только stdlib, целевая ОС — Windows |
| `yt-proxy-worker.js` | Cloudflare Worker: `/ws` (TCP-реле), `/gv/` (HTTP-прокси), `/diag` (диагностика) |
| `gv-cf.user.js` | Userscript-порт для браузера: работает через `/gv/` и `/diag` |
| `README.md`, `AGENTS.md` | Документация и правила |
| `SESSION_CHANGES.md` | Запись прошлой сессии (клавиши таблицы, ping). Справка, не спецификация |
| `HANDOFF.md` | Состояние работы на конец сессии: что сделано, что проверено, открытые пункты |
| `yt-ws-client-code-audit-remediation-instructions.md` | План аудита и актуальный статус исправлений |

Изменение маршрутов Worker'а, параметров запроса (`dst`, `k`, `__k`) или формата
ответа `/diag` в одном компоненте требует проверки двух остальных.

## Команды

```
python -m py_compile yt-ws-client.py
python yt-ws-client.py --help
python yt-ws-client.py --worker https://NAME.SUBDOMAIN.workers.dev --token TEST_TOKEN --check --host redirector.googlevideo.com
python -m unittest discover -s tests -p "test_*.py"
```

`--check` ходит в сеть. Без доступа к `workers.dev` он честно упадёт с ошибкой
в `/diag` — это не баг кода. Реальный токен в команды и логи не подставлять.

Быстрая проверка чистых функций без запуска сервера (имя файла с дефисом, поэтому
через `importlib`):

```
python -c "import importlib.util as u; s=u.spec_from_file_location('c','yt-ws-client.py'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.make_pac(['googlevideo.com'],'127.0.0.1',1080))"
```

Локальные Python-тесты используют стандартный `unittest`. Для JS-файлов проверка — `node --check yt-proxy-worker.js`
(если Node есть; в файле `import`, поэтому при ошибке модуля использовать
`--input-type=module`) и ручная проверка в браузере.

## Карта `yt-ws-client.py`

- `WebSocket` — минимальный клиент RFC 6455 (маскирование, ping→pong, close).
- `Decisions` — решения по узлам. Приоритет в `get`: `manual` (без TTL) →
  `forced` (из `gv-bad.txt`, перечитывается по mtime) → кэш `d` с TTL.
- `handle_socks` разбирает SOCKS5. В `handle_gv` попадает только порт 443 +
  доменное имя (`atyp == 3`) + `matches(cfg, host)`. IP-адреса и прочие порты
  идут напрямую через `pump_tcp_to_tcp`.
- `handle_gv` → `race_direct` (прямое соединение, буфер `first` до 64 КБ,
  watchdog по `--direct-timeout`) → `via_worker` (отправляет `first`, затем
  `run_pair(pump_tcp_to_ws, pump_ws_to_tcp)`).
- `STATS`, `NODES`, `node()` — статистика; `cx` — состояние одного соединения.
- `log()` пишет в stdout, а при включённой таблице (`DASH`) — в `EVENTS`.
  `ELOG`/`emit()` — файловый журнал переключений (`yt-ws-client.log`).
- Таблица: `render_dashboard`, `handle_dashboard_key`, `start_key_reader`
  (поток на `msvcrt.getch` → `KEY_QUEUE`), `ping_node`/`direct_ping`.
- `run_check`, `http_get`, `tls_probe` — режим `--check`.

## Инварианты, которые легко сломать

- Байты `first` из `race_direct` обязаны дойти до Worker'а в `via_worker`.
  Если буфер повтора переполнен, на Worker не переключаемся (неполный повтор
  портит TLS).
- Ошибка чтения у браузера (сброс соединения) не сбой узла: на Worker из-за неё
  не переключаемся и узел не помечаем как `direct`, пока он ничего не ответил.
- Всё, что открыто до `SOCKS_OK` (`ws`, `rw`), закрывается через `reply_ok`,
  если клиент уже пропал.
- Пары `STATS["active"]` / `nd["active"]` инкрементируются и декрементируются
  в `try/finally`; `cx` удаляется из `nd["cx"]` тоже в `finally`.
- Ручной режим (`D`/`W` в таблице) не должен автоматически переключаться на
  другой путь: `handle_gv` проверяет `cfg.dec.is_manual(host)` на каждом
  fallback-пути. Новые fallback-ветки обязаны делать то же.
- `writer.transport.abort()` и `close()` оборачиваются в `try/except`;
  при двойном закрытии не должно быть необработанных исключений.
- При `DASH` не печатать в stdout напрямую — только через `log()`.
- Сбой файлового журнала не должен ломать проксирование (`EventLog.event`
  глушит исключения намеренно; в сетевых путях исключения глушить нельзя).
- Новые аргументы CLI должны работать и из `yt-ws-client.json`: ключи
  JSON подставляются как `set_defaults` с заменой `-` на `_`.
- Worker URL принимает только HTTPS и не отключает проверку TLS-сертификатов.
- `run_pair` поддерживает независимый EOF и ограниченное дренирование
  обратного направления; прежний immediate-cancel не возвращать.

## Совместимость с Python 3.8

Нельзя: `X | Y` в аннотациях, `list[str]`/`dict[str, int]` как runtime-типы,
`match`, `str.removeprefix`/`removesuffix`, `asyncio.to_thread`,
`asyncio.timeout`, `asyncio.TaskGroup`, объединение словарей через `|`.
Допустимо: `asyncio.run`, `asyncio.get_running_loop`, f-строки, walrus.

## Worker (`yt-proxy-worker.js`)

- Синтаксис Cloudflare Workers (ES-модули, `cloudflare:sockets`), без
  Node-API.
- Любой маршрут, кроме `/`, проходит через `gate()`: 500 — токен не задан,
  403 — неверный. Токен принимается как `__k` или `k`.
- Куки клиента на `googlevideo.com` не пересылаются; `set-cookie` и часть
  заголовков вырезаются из ответа. Не ослаблять.
- Query в `/gv/` не перекодировать: подпись googlevideo чувствительна к
  кодированию. Убираются только `__k=` и `k=`.
- Список доменов для `/ws` — `DEFAULT_TCP_DOMAINS` / переменная `TCP_DOMAINS`.
  Не расширять без явного запроса.

## Userscript (`gv-cf.user.js`)

- Запускается на `document-start`, `@grant none`, `@noframes`.
- Без `innerHTML`: у YouTube включены Trusted Types. UI строится через
  `createElement` и `textContent`.
- Ключи `localStorage`: `gvcf.v1`, `gvcf.mode`; импорт принудительных узлов
  из `gvwatch.v1`. Не переименовывать без миграции.
- `WORKER` и `TOKEN` в начале файла — заглушки. Реальные значения не коммитить.

## Секреты и git

- Токен только в `yt-ws-client.json`, аргументах запуска или секрете
  Worker'а. Заглушки `CHANGE_ME_LONG_RANDOM_STRING`, `YOUR_TOKEN`,
  `NAME.SUBDOMAIN` в репозитории не заменять реальными значениями.
- `yt-ws-client.json`, `gv-bad.txt` и `yt-ws-client.log` — локальные файлы,
  в репозиторий не попадают: все три закрыты в `.gitignore` (журнал — через
  `*.log`). Не удаляйте эти строки.

## Известные расхождения (не «чинить» без запроса)

- Режим `stall` в `race_direct` возвращается только при переполнении буфера
  повтора (`REPLAY_MAX`, `cx["replay_overflow"]`): соединение рвётся, браузер
  повторяет запрос уже через Worker. `note_cut` в этом случае пишет «получено
  0 КБ». Других путей в `stall` нет.
- Список доменов Worker'а по умолчанию шире клиентского `DOMAINS`
  (`googlevideo.com`): клиент ограничивает себя сам.
- Глобальные `SELECTED_HOST`, `DASH_HOSTS`, `KEY_QUEUE` объявлены между
  импортами; строка `ELOG.simple("WORKER_STATE", ...)` в `worker_health`
  закомментирована. Не менять попутно.

## Как работать

- Отвечать и писать пользовательские сообщения и комментарии по-русски,
  имена символов — по-английски, отступ — 4 пробела (Python), 2 пробела (JS).
- Делать минимальный диф, не переформатировать файлы целиком.
- После правок `yt-ws-client.py` обязательно `py_compile` и `--help`.
  Для сетевых изменений отдельно сказать, что проверка в браузере (PAC или
  SOCKS5, QUIC отключён) не выполнялась, если её нельзя было сделать.
- Значимые изменения поведения (клавиши, параметры CLI, маршруты Worker'а)
  отражать в `README.md`.
