# Инструкция: SOCKS5 с единой политикой маршрутизации и PAC для браузера

## Цель

Реализовать одновременное использование одного локального SOCKS5-порта
127.0.0.1:1080 для браузера и приложений при фиксированном разделении маршрутов
по адресу назначения SOCKS5-запроса.

Требуемая схема:

```text
Браузер YouTube -> 127.0.0.1:8089 PAC -> 127.0.0.1:1080 SOCKS5
  -> узлы *.googlevideo.com: сначала DIRECT, при сбое -> Worker

Приложение -> 127.0.0.1:1080 SOCKS5
  -> все остальные адреса и TCP-порты: сразу Worker
```

PAC остается необязательной надстройкой для браузера:

- домены `*.googlevideo.com` направлять в SOCKS5;
- все остальные домены браузера оставлять `DIRECT`.

PAC не запускает отдельную маршрутизацию, не выбирает Worker и не передает
временные решения по узлам приложению.

## Два обязательных правила

### Правило 1: домены Google Video

Для SOCKS5-запроса, который:

- имеет DNS-тип адреса;
- порт равен `443`;
- имя соответствует `*.googlevideo.com`;

сохраняется текущее behavior:

1. сначала пробовать прямое TCP-соединение;
2. при timeout, reset или отсутствии ответа до первого ответа переключаться
   на Worker;
3. помечать узел как `worker`/`direct` только по существующей логике;
4. ручной маршрут из таблицы и принудительный файл не должны автоматически
   переключаться на другой путь.

Маршрут не определяется присутствием PAC. Если приложение напрямую обращается
через SOCKS5 к тому же googlevideo-host:443, применяется тот же fallback.

### Правило 2: все остальные TCP-соединения

Все остальные SOCKS5-запросы должны сразу открываться через Worker:

- произвольный доменный адрес;
- все поддерживаемые и разрешённые для Cloudflare TCP-порты;
- IPv4-адрес;
- IPv6-адрес;

без предварительного прямого TCP-подключения и без fallback с Worker на direct.

При недоступности Worker отправлять обычный SOCKS5 reply `4`.

Это правило не связано с PAC: приложение должно иметь одинаковый результат,
подключаясь напрямую к 127.0.0.1:1080.

## Изменение маршрута Worker

Текущий `/ws` должен передавать порт назначения как отдельный query-параметр.

Сохранять совместимый параметр по умолчанию:

```text
/ws?dst=<host>&port=<port>&k=<token>
```

- `port` необязателен в старом клиенте;
- при отсутствующем `port` использовать `443`;
- допустимый диапазон `port`: `1..65535`;
- неформатированный или выходящий за диапазон порт отклонять как ошибочный;
- считать поддерживаемые порты ограничением платформы и конфигурации:
  Cloudflare может отклонить отдельные порты, в частности порт 25;
- формулировать реализацию как «все поддерживаемые и разрешённые TCP-порты»,
  а не как «буквально все порты от 1 до 65535»;
- параметр `__k` сохранять совместимым, если он уже используется Worker.

Изменить Cloudflare Worker и Python-клиент согласованно.

Для доменных адресов Worker должен принимать произвольный разрешенный DNS-host,
но не допускать localhost/private/internal адреса без явной настройки.

Минимальная схема проверки для DNS/host:

- символы домена ограничены ASCII DNS-наименованием;
- длина не более 253 символов;
- запрещены localhost и литералы IP;
- реальные IP адреса принимаются только через явный SOCKS5 ATYP.

Расширение сети не должно стать открытым relay:

- токен остается обязательным;
- запросы вне доменной allowlist отклоняются при наличии allowlist;
- для режима всех TCP-соединений явный allowlist для доменных целей должен
  задаваться переменной Worker `TCP_DOMAINS`;
- если allowlist не задан, использовать существующий безопасный ограниченный
  дефолтный список, а не неограниченный relay.
- IP-адреса разрешать отдельно переменной Worker `TCP_IP_CIDRS`;
- значение `TCP_IP_CIDRS` по умолчанию считать пустым, то есть все IP-запросы
  запрещены до явного добавления CIDR в конфигурацию Worker;
- разрешать только целые/корректные IPv4 и IPv6 CIDR из конфигурации;
- не считать пустой allowlist эквивалентом `0.0.0.0/0` или `::/0`;
- дополнительно запрещать loopback, private/link-local/reserved/internal ranges
  независимо от совпадения с допустимым CIDR;
- при повторном совпадении более конкретного deny-rule и CIDR deny-rule должен
  иметь приоритет.

Не менять текущий маршрут `/gv/`; workers route `/diag` и формат ответа
отдельно проверять только если меняются общие helper-функции.

## Изменения Python-клиента

### Разбор SOCKS5

Не добавлять route-policy или отдельный порт для приложений.

Сохранять один listener:

```text
127.0.0.1:1080
```

В `handle_socks()` после полного чтения:

- `host`;
- `atyp`;
- `port`;

выполнить выбор маршрута.

Правило должно быть чистой функцией, например:

```python
def select_socks_route(host, port, atyp):
    if atyp == 3 and port == 443 and matches_googlevideo(host):
        return "googlevideo-auto"
    return "worker"
```

`matches_googlevideo(host)` должен использовать тот же доменный matcher,
что и PAC: точное совпадение `googlevideo.com` и суффикс
`.googlevideo.com`.

Функция не должна зависеть от наличия PAC-сервера.

### Google Video

Для ветки `"googlevideo-auto"` вызов должен вести к существующей
`handle_gv(cfg, reader, writer, host)`.

Сохранить текущие:

- `direct_connect`;
- `race_direct`;
- `via_worker`;
- `reply_ok`;
- `Decisions`;
- ручные режимы D/W/A;
- `gv-bad.txt`;
- replay-ограничение `REPLAY_MAX`;
- закрытие pre-SOCKS соединений.

Не применять direct-first к адресам вне googlevideo.

### Приоритет ручных и автоматических правил для Google Video

Для ветки `googlevideo-auto` действуют следующие правила строго по приоритету:

1. **Ручной `D` или `W` из dashboard** хранится в `Decisions.manual` и
   имеет максимальный приоритет.
   - `D` означает permanent direct для текущего host и запрещает все
     fallback-переходы на Worker;
   - `W` означает permanent Worker для текущего host и запрещает переход
     обратно на direct в существующей ветке;
   - ручной режим снимается только существующей клавишей `A`.
2. **`--force-file` / `gv-bad.txt`** действует только для host, которого нет
   в `Decisions.manual`.
   - такой host принудительно начинается через Worker;
   - после установки ручного `D` ручной режим перекрывает force-file;
   - после установки ручного `W` ручной режим подтверждает force-file;
   - снятие ручного режима должно снова активировать force-file.
3. **TTL-кеш `Decisions.d`** применяется для host без manual и без forced
   решения.
   - `direct` сохраняет прямую ветку с существующим `race_direct`;
   - `worker` сохраняет стартовую ветку через Worker;
   - TTL не отменяет manual или force-file с более высоким приоритетом.
4. **Автоматический `Direct First`** применяется, когда нет manual, forced и
   непросроченного кешевого решения.
   - сначала пробовать direct;
   - кешировать `direct` только после реального ответа сервера;
   - таймаут/сброс до ответа или другой допустимый fallback переводит host на
     Worker;
   - сброс чтения браузером не считается сбросом узла.

Manual D/W и force-file должны применяться только в googlevideo-ветке.
Worker-only ветка для остальных TCP-address не читает их и не может быть
переключена на direct из dashboard или файла принуждения.

### Остальные адреса

Для ветки `"worker"` добавить отдельный обработчик или явный параметр в
существующую route-функцию:

1. вызвать `try_open_ws(cfg, host, port=port)`;
2. открыть Worker-туннель к точному адресу и порту;
3. отправить `SOCKS_OK` через `reply_ok()` после успешного открытия;
4. вызвать `via_worker()` для передачи replay/байтов;
5. при неудаче не пробовать direct;
6. отправить SOCKS reply `4`.

Не читать `Decisions`, `gv-bad.txt`, manual-маршрут и таблицу для этой ветки.

Для обычных TCP-соединений исходные TCP байты должны быть переданы в
Worker-туннель так же, как данные `first` для Google Video.

Перед отправкой SOCKS_OK нельзя оставлять незакрытые `ws` или `rw`.

### Конфигурация

Новые обязательные параметры можно не добавлять. Пользовательский адрес
двух веток определяется destination, а не CLI-политикой.

Сохранить существующие параметры:

- `--listen`;
- `--pac-port`;
- `--domains`;
- `--force-file`;
- `--ttl`;
- `--direct-timeout`.

При необходимости параметр `--domains` не расширять автоматически на все
TCP-destination: это было бы смешением googlevideo-auto правила и
worker-only правила.

Валидировать `--listen` только на loopback или явный opt-in по существующим
правилам безопасности.

## Изменения Cloudflare Worker

### `/ws`

Разобрать параметры:

```text
dst
port
k / __k
```

Текущий default `443` сохраняется для совместимости.

Запрещать:

- отсутствующий/пустой `dst`;
- `port` вне `1..65535`;
- IP в `dst` как доменное имя;
- Unicode/escape-форму имени вместо нормализованного ASCII DNS;
- запрос к localhost/private/internal адресам без отдельного явного разрешения.

Создать Cloudflare outbound TCP-соединение с точным port:

```javascript
connect({ hostname: dst, port: port })
```

После `connect()` обязательно дождаться реального открытия удаленного TCP-
соединения до отправки успешного WebSocket upgrade:

```javascript
await socket.opened;
```

- установка таймаута обязательна для `socket.opened`;
- таймаут должен закрыть TCP socket и исключительные WebSocket resources;
- при rejection/timeout отправлять HTTP error до `101 Switching Protocols`;
- только после успешного `await socket.opened` создавать или возвращать
  successful WebSocket upgrade;
- не считать входящий WebSocket сам по себе подтверждением доступности dst.

Тестировать отдельные исходы: successful open, TCP rejection, timeout и cleanup.

Для IP-адреса, пришедшего через SOCKS ATYP, добавить отдельный безопасный
путь передачи destination. Не подставлять IP в поле `dst` как доменное имя.

Вариант с query-параметрами:

```text
/ws?dst=<host>&port=<port>&k=<token>
```

для домена.

Для IP-соединений через тот же `/ws` передавать уже нормализованное IP в:

```text
ip=<ipv4|ipv6>&port=<port>
```

либо безопасный JSON-frame на открытой WebSocket-сессии после upgrade.
Первый вариант предпочтительнее для минимального изменения протокола.

До выбора конкретного формата IP-связи реализация не должна раскрывать
произвольный endpoint через hostname-поле.

Перед созданием IP-соединения обязательно выполнить:

- нормализацию IPv4/IPv6;
- проверку точного попадания в непустой allowlist `TCP_IP_CIDRS`;
- явный deny для loopback/private/link-local/reserved/internal ranges;
- проверку порта по тому же набору Cloudflare-поддерживаемых портов;
- повторную проверку после DNS resolution для DNS-имени: resolved IP не должен
  попадать в запрещенные ranges.

### Разрешение destination

Для mode `"googlevideo-auto"` в Worker не нужна отдельная логика:

- Python уже пробовал direct;
- Worker просто получает TCP destination на порту `443`.

Для `"worker"` всех остальных destinations:

- использовать существующую gate-проверку токена;
- проверять allowlist `TCP_DOMAINS`;
- проверить domain/IP policy;
- не создавать relay к arbitrary loopback/internal target.

Не расширять доменный allowlist в клиенте до `google.com` только ради
удобства приложений.

## PAC-файл

Сохранить или обновить `make_pac(domains, host, port)` так, чтобы PAC
возвращал SOCKS5 только для домена `googlevideo.com`:

```javascript
host == "googlevideo.com"
|| dnsDomainIs(host, ".googlevideo.com")
```

Все остальные браузерные destinations должны быть `DIRECT`.

PAC не должен учитывать `--domains` как произвольный proxy-match.
PAC не должен писать в SOCKS5 флаг режима приложения.

PAC-сервер:

- по умолчанию остается на `127.0.0.1:8089`;
- `--pac-port 0` выключает только HTTP-сервис PAC;
- выключение PAC не отключает Google Video fallback или worker-only rule.

## Dashboard и журнал

В заголовке dashboard можно показать:

```text
Google Video: DIRECT -> Worker | Другие TCP: Worker
```

Не печатать route-сообщения поверх таблицы без `log()`.

В лог добавлять события:

- `SOCKS_ROUTE` с host/port/result/reason;
- `SWITCH_TO_WORKER` существующего googlevideo fallback;
- `WORKER_REJECTED` при отказе Worker;
- `PAC_POLICY` при старте со списком двух правил.

Не писать Worker-токен.

Не считать reset от browser reader доказательством сбоя узла:

- сброс читающей стороны не переводит googlevideo node на Worker;
- worker/direct decision обновляется только по реальному результату;
- существующие invariants из `AGENTS.md` сохраняются.

## Подзадачи

### Задача 1. Чистый выбор route

Добавить `matches_googlevideo()` и `select_socks_route()`:

- googlevideo.com и *.googlevideo.com: port 443 -> `googlevideo-auto`;
- все остальные: -> `worker`;
- чистые unit-тесты без сетевых вызовов.

Критерий готовности:

- точное domain/suffix проверено;
- IP и non-443 адреса идут Worker;
- PAC не участвует в выборе route.

### Задача 2. Google Video branch

Проверить и сохранить существующий `handle_gv()`:

- direct-first;
- timeout/reset/fallback;
- replay buffer;
- manual/forced/TTL;
- reply_ok cleanup.

Критерий готовности:

- googlevideo-ветка работает так же, как сейчас;
- вне этой ветки direct-first отсутствует.

### Задача 3. Worker-only branch

Реализовать `handle_socks` branch для всех остальных destination:

- добавить передачу port;
- не использовать direct_connect;
- не использовать Decisions;
- не fallback на direct;
- закрыть все pre-SOCKS resources;
- отправить reply 4 при неудаче.

Критерий готовности:

- домены, IP, порты передаются точно;
- отказ Worker не вызывает direct.

### Задача 4. Расширение Worker `/ws`

Изменить `yt-proxy-worker.js`:

- разобрать `port`;
- сохранить default 443;
- создать outbound socket с точным port;
- добавить IP-формат;
- сохранить gate/tокен;
- сохранить reject invalid port/dst.

Критерий готовности:

- существующий `/ws?dst=<host>&k=<token>` продолжает работать;
- новый `port` работает для arbitrary TCP port;
- invalid port возвращает корректный HTTP error.

### Задача 5. Автономная политика PAC

Обновить `make_pac()`:

- только googlevideo через SOCKS5;
- остальное DIRECT;
- PAC остается опциональным.

Критерий готовности:

- при выключенном PAC SOCKS все равно применяет оба rule;
- при включенном PAC браузер не отправляет остальной traffic в SOCKS.

### Задача 6. Тесты

Расширить `tests/` unit-тестами:

- googlevideo exact/suffix;
- googlevideo port != 443 -> worker-only;
- arbitrary domain/port -> worker-only;
- IPv4 -> worker-only;
- IPv6 -> Worker-only;
- TCP_IP_CIDRS пуст по умолчанию: все IP-запросы отклоняются;
- явный IPv4/IPv6 CIDR разрешает только соответствующий IP;
- loopback/private/link-local IP отклоняются даже при совпадении CIDR;
- malformed/unsupported CIDR отклоняются на конфигурации или startup;
- Worker URL with port;
- invalid port;
- invalid IP-host format;
- Worker-connect call receives exact port;
- Worker wait for socket.opened before successful 101 upgrade;
- Worker TCP rejection/timeout closes TCP and WebSocket resources;
- отсутствие direct_connect в worker-only branch;
- отсутствие Worker fallback в googlevideo manual mode;
- `pac_port == 0` не отключает SOCKS;
- PAC содержит только googlevideo match;
- replay and close invariants.

Тесты не должны использовать реальный Worker или production-токен.

### Задача 7. Документация

Обновить `README.md`:

- схема браузера через PAC;
- схема приложения прямо через SOCKS;
- оба правила маршрутизации;
- точный `/ws` format;
- ограничение port/IP и allowlist;
- переменную `TCP_IP_CIDRS` и правило denial by default;
- приоритет manual D/W, force-file и Direct First;
- ожидание `socket.opened` перед 101 upgrade;
- примеры запуска без PAC и с PAC.

Обновить `--help` и старые разделы, которые описывают только
googlevideo ограничение.

## Обязательная проверка

```bat
python -m py_compile yt-ws-client.py
python yt-ws-client.py --help
python -m unittest discover -s tests -p "test_*.py"
node --check yt-proxy-worker.js
```

Дополнительно проверить чистые функции через существующий importlib-подход.

Сетевой smoke-тест:

1. Запустить клиент с PAC:

```bat
python yt-ws-client.py --worker https://NAME.SUBDOMAIN.workers.dev --token TEST_TOKEN --pac-port 8089
```

2. Через браузер проверить googlevideo:
   - direct работает;
   - timeout/sброс переключает на Worker;
   - остальные браузерные домены остаются DIRECT.

3. Через приложение проверить произвольный домен/порт через SOCKS5:
   - direct не вызывается;
   - Worker использует точный dst/port;
   - отказ не вызывает direct fallback.

4. Повторить приложение через SOCKS5 при `--pac-port 0`.

## Критерий приемки

Реализация считается завершенной, если:

- браузер получает через PAC только googlevideo route;
- browser googlevideo:443 использует direct-first и fallback Worker;
- все остальные TCP destination из SOCKS5 идут сразу через Worker;
- один SOCKS5-порт 1080 обслуживает оба варианта использования;
- выключение PAC не отключает routing logic;
- `/ws` поддерживает точный destination port;
- IP-destination разрешаются только непустым явным `TCP_IP_CIDRS` allowlist;
- Worker не отправляет 101 upgrade до успешного `socket.opened`;
- invalid IP/port/internal destination отклоняются безопасно;
- существующие replay/half-close/reply_ok invariants сохранены;
- проект ориентируется на Python 3.12;
- тесты проходят;
- production-токен не попадет в source, logs или test fixtures.
