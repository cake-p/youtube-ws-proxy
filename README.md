<div align="center">

# YouTube WebSocket Proxy

**Локальный SOCKS5-прокси для YouTube / Google Video.**
Сначала пробует прямое соединение, а если узел молчит — переключается на ваш собственный Cloudflare Worker.

![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-lightgrey)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

</div>

**Содержание:**
[Описание](#описание) ·
[Как запустить](#как-запустить) ·
[Развёртывание Cloudflare Worker](#cloudflare-worker-setup) ·
[Подробности](#подробности)

---

## Описание

`youtube-ws-proxy` работает на вашем компьютере и принимает соединения от браузера
или другого приложения. Видео с YouTube идёт напрямую, пока узел Google Video
отвечает; если нет — тот же поток автоматически уходит через Cloudflare Worker,
который вы разворачиваете сами (бесплатного аккаунта достаточно).

```mermaid
flowchart LR
    A["Браузер или приложение"] -->|"PAC или SOCKS5"| P["youtube-ws-proxy<br/>127.0.0.1:1080"]
    P -->|"googlevideo.com:443<br/>сначала напрямую"| G[("Узел Google Video")]
    P -->|"всё остальное<br/>и запасной путь"| W["Cloudflare Worker"]
    W --> N[("Интернет")]
```

- **Прямо, пока работает.** Для `googlevideo.com:443` клиент сначала подключается напрямую;
  если узел не ответил за 3 секунды или сбросил соединение, соединение переносится на Worker.
- **Остальное — через Worker.** Все прочие TCP-запросы сразу идут через Worker; прямого запасного пути у них нет.
- **Шифрование не трогаем.** TLS остаётся сквозным: клиент и Worker передают только зашифрованные байты.
- **Видно, что происходит.** В консоли живая таблица узлов: путь, скорость, ping, сбои, а клавишами можно
  принудительно выбрать маршрут для узла.

**Что понадобится:** Windows, [Python 3.12](https://www.python.org/downloads/) (сторонние пакеты не нужны)
и бесплатный аккаунт [Cloudflare](https://dash.cloudflare.com/).

---

## Как запустить

> **Нет Worker?** Сначала [поднимите его](#cloudflare-worker-setup) — это 5–10 минут.
> Если запустить клиент без настроек, он сам подскажет, что делать, и выдаст два готовых токена.

1. **Скачайте проект** и распакуйте в любую папку.
2. **Создайте файл настроек.** Скопируйте
   [`youtube-ws-proxy.toml.example`](./youtube-ws-proxy.toml.example) как `youtube-ws-proxy.toml`
   и впишите свои значения:

   ```toml
   worker = "https://NAME.SUBDOMAIN.workers.dev"
   token = "ВАШ_ТОКЕН"
   ```

3. **Запустите.** Двойной клик по [`start.bat`](./start.bat) или команда:

   ```bat
   python youtube-ws-proxy.py
   ```

4. **Подключите браузер.** В настройках прокси системы или браузера укажите адрес сценария
   автонастройки (PAC):

   ```text
   http://127.0.0.1:8089/proxy.pac
   ```

   В PAC через клиент идёт только `googlevideo.com`, всё остальное браузер открывает как обычно.
   Для Chromium отключите QUIC, если нужен чистый TCP-тест.
5. **Откройте видео на YouTube.** В консоли появятся узлы Google Video.
   Управление таблицей:

   | Клавиша | Действие |
   |---|---|
   | `↑` / `↓` | выбрать узел |
   | `D` (`В`) | всегда напрямую |
   | `W` (`Ц`) | всегда через Worker |
   | `A` (`Ф`) | автоматически |
   | `P` (`З`) | измерить прямой TCP ping |
   | `Ctrl+C` | выйти |

   Буквы в скобках — те же клавиши на русской раскладке.

**Проверить Worker и цепочку** без запуска прокси:

```bat
python youtube-ws-proxy.py --check
```

### Если что-то не работает

| Что видите | Причина и что делать |
|---|---|
| «ОШИБКА КОНФИГУРАЦИИ: не заданы …» | Не заполнен `worker` или `token`. Создайте `youtube-ws-proxy.toml` (шаг 2). |
| `403` при `--check` | Токен в клиенте не совпадает с секретом `TOKEN` в Worker. |
| `500` при `--check` | В Worker не задан секрет `TOKEN` — добавьте его ([шаг 4](#cloudflare-worker-setup)). |
| В строке `Worker:` написано «НЕДОСТУПЕН» | Проверьте адрес Worker и откройте его в браузере: `workers.dev` должен быть доступен из вашей сети. |
| Видео не идёт через клиент | Проверьте адрес PAC и убедитесь, что клиент запущен. |

---

<a id="cloudflare-worker-setup"></a>
## Развёртывание Cloudflare Worker

Клиенту нужен собственный Worker: он принимает WebSocket от клиента и передаёт
зашифрованные байты дальше. Достаточно бесплатного аккаунта Cloudflare. Названия
пунктов меню в панели Cloudflare со временем меняются; ниже — порядок действий,
а не точные подписи.

1. **Токен.** Придумайте длинную случайную строку (Worker требует не менее 8
   символов; рекомендуется 32 и больше, только буквы и цифры). Проще всего
   запустить клиент без настроек: он выведет два свежих примера токена и
   завершится. Подойдёт любой из них. Либо в PowerShell:

   ```powershell
   -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 40 | ForEach-Object { [char]$_ })
   ```

2. **Создайте Worker.** Войдите в [панель Cloudflare](https://dash.cloudflare.com/),
   откройте *Workers & Pages* → *Create* → шаблон *Hello World* (или *Create
   Worker*) → задайте имя → *Deploy*.
3. **Вставьте код.** Откройте созданный Worker → *Edit code*, удалите код по
   умолчанию, вставьте целиком содержимое [`yt-proxy-worker.js`](./yt-proxy-worker.js)
   → *Deploy*.
4. **Добавьте секрет `TOKEN`.** *Settings* → *Variables and Secrets* → *Add* →
   тип **Secret**, имя `TOKEN`, значение — токен из шага 1 → *Deploy*. Без
   секрета (или с `CHANGE_ME_LONG_RANDOM_STRING`) Worker отвечает `500` на все
   маршруты, кроме `/`.
5. **Скопируйте адрес Worker** вида `https://NAME.SUBDOMAIN.workers.dev`
   (на странице Worker, без пути в конце).
6. **Настройте клиент.** Скопируйте
   [`youtube-ws-proxy.toml.example`](./youtube-ws-proxy.toml.example) как
   `youtube-ws-proxy.toml` и впишите `worker` и `token`, либо передайте их
   параметрами `--worker` и `--token`.
7. **Проверьте цепочку:**

   ```bat
   python youtube-ws-proxy.py --check
   ```

   Ожидается успешная проверка `/diag`. `403` означает, что токен клиента не
   совпадает с секретом `TOKEN`; `500` — что секрет не задан.

Секрет можно задать и через Wrangler (в проекте Worker): `npx wrangler secret put TOKEN`.
Необязательные переменные Worker (`ALLOWED_ORIGINS`, `TCP_IP_CIDRS`) описаны ниже, в разделе
«Worker и ограничения доступа». Тот же токен нужен userscript `gv-cf.user.js`, если вы им
пользуетесь.

Если запустить клиент без файла настроек, без адреса Worker или без токена, он
ничего не запускает, а выводит ссылку на этот раздел и два сгенерированных
примера токена (код возврата `2`). Токены создаются при каждом запуске заново и
нигде не сохраняются: выберите один, задайте его в Worker и в клиенте.

---

## Подробности

Дальше — справочная информация: как устроена маршрутизация, все параметры, ограничения Worker,
журнал и проверки. Для обычного использования она не нужна.

**Оглавление раздела:**
[Маршрутизация](#маршрутизация) ·
[Параметры запуска](#параметры-запуска) ·
[HTTP CONNECT-мост](#http-connect-мост) ·
[Консольная таблица](#консольная-таблица) ·
[Worker и ограничения доступа](#worker-и-ограничения-доступа) ·
[Google Video решения и журнал](#google-video-решения-и-журнал) ·
[Проверки и структура](#проверки-и-структура)

### Маршрутизация

Локальный SOCKS5-клиент на Python 3.12 без сторонних runtime-зависимостей. Для
DNS-адресов `googlevideo.com` и поддоменов на порту 443 сначала используется
прямое TCP-подключение с существующим переключением на Cloudflare Worker. Все
остальные SOCKS5 TCP-запросы сразу идут через Worker к точному адресу и порту;
при отказе Worker direct fallback нет. TLS остаётся сквозным: клиент и Worker
передают только зашифрованные байты.

- SOCKS5 слушает `127.0.0.1:1080`. Приложения подключаются к нему напрямую;
  PAC для приложений не нужен.
- Для SOCKS5 DNS ATYP `googlevideo.com` / `*.googlevideo.com:443` применяется
  Google Video политика: manual D/W, force-file, TTL cache, затем Direct First.
  При переключении на Worker повторяются буферизованные данные до лимита
  `REPLAY_MAX` (64 KiB). Manual `D` запрещает Worker fallback, `W` исключает
  возврат на direct; `A` снимает manual choice.
- Все остальные TCP destinations (другие домены, IP, порты и также IP ATYP для
  googlevideo) используют Worker-only маршрут и не обращаются к Decisions,
  `gv-bad.txt` или direct connector.
- PAC-сервер по умолчанию слушает `127.0.0.1:8089`: он направляет только
  `googlevideo.com` и поддомены в SOCKS5, а остальное оставляет `DIRECT`.
  `--pac-port 0` отключает только PAC listener, не SOCKS и его маршрутизацию.
- При использовании браузера настройте PAC `http://127.0.0.1:8089/proxy.pac`.
  Если задать браузеру SOCKS напрямую, браузерный трафик также пойдёт по SOCKS
  policy. Для Chromium отключите QUIC, если нужен чистый TCP-тест.
- HTTP CONNECT-мост для приложений, которые умеют только HTTP-прокси, по
  умолчанию выключен (`--http-connect-port 0`). При включении он слушает только
  loopback на адресе `--listen`; каждый `CONNECT host:port` открывает TCP к
  локальному SOCKS5 и передаётся в существующую маршрутизацию. Direct fallback и
  собственных правил маршрутизации у моста нет.

### Параметры запуска

Подставьте URL своего Worker и токен (не помещайте реальные секреты в логи,
документацию или репозиторий):

```bat
python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token YOUR_TOKEN
```

Только SOCKS5, без PAC:

```bat
python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token YOUR_TOKEN --pac-port 0
```

Проверка Worker/TLS-туннеля и справка:

```bat
python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token YOUR_TOKEN --check
python youtube-ws-proxy.py --help
```

Для отдельной проверки `/diag` можно вызвать Worker без запуска прокси:

```bat
curl.exe "https://NAME.SUBDOMAIN.workers.dev/diag?__k=YOUR_TOKEN"
```

Ожидается HTTP `200` и JSON с состоянием Worker. HTTP `403` означает неверный
токен в клиенте или отсутствующее совпадение с secret `TOKEN` Worker; HTTP `500`
обычно означает, что secret `TOKEN` не задан в Worker. Не используйте реальный
токен в документации, командах и журналах.

Настройки удобно хранить в `youtube-ws-proxy.toml`:

```toml
worker = "https://NAME.SUBDOMAIN.workers.dev"
token = "YOUR_TOKEN"
http_connect_port = 18080
pac_port = 8089
listen = "127.0.0.1:1080"
```

Скопируйте [`youtube-ws-proxy.toml.example`](./youtube-ws-proxy.toml.example)
как `youtube-ws-proxy.toml` и заполните `worker` и `token`. Значения CLI имеют
приоритет над настройками из TOML-файла.

`http_connect_port` соответствует `--http-connect-port`; значение по умолчанию
`0` — мост выключен. `--check` не запускает ни один listener, включая мост.

`--events-filter` (`events_filter` в TOML, значения `all` или `gv`) управляет
только списком «Последние события» в консольной таблице: `gv` оставляет события
PAC, googlevideo и YouTube, `all` — все. Файл журнала фильтр не затрагивает.

Клиентский listener `--listen` принимает только loopback IPv4/IPv6. Worker URL
должен быть HTTPS; TLS-сертификаты проверяются стандартным SSL-контекстом.

### HTTP CONNECT-мост

HTTP CONNECT-мост на порту `18080` (приложения используют его как HTTP-прокси):

```bat
python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token YOUR_TOKEN --http-connect-port 18080
```

Мост принимает только `CONNECT host:port` (`HTTP/1.0`/`HTTP/1.1`), обычные HTTP
запросы получают `405 Method Not Allowed`, ошибки upstream — `502`/`403`/`504`.
Диапазон портов `1..65535`; `0` выключает listener. Мост не ограничивает
назначение портом 443: допустимость решает SOCKS5/Worker-политика.

### Консольная таблица

Строки таблицы подгоняются под ширину окна: длинные строки состояния переносятся по разделителю `|`,
строки узлов и событий обрезаются многоточием.
Таблица показывает состояние всех listener'ов в шапке (SOCKS5, PAC, HTTP CONNECT
мост, Worker), строку статистики HTTP-моста (соединения, активные, отклонённые,
последний туннель и его трафик) и трафик раздельно: `прямо` и `Worker`. Счётчики
SOCKS5 включают только байты, уже прошедшие через SOCKS5; HTTP-мост считается
отдельно (`bridge_up` / `bridge_down`), чтобы один поток не учитывался дважды.

### Worker и ограничения доступа

Порядок развёртывания `yt-proxy-worker.js` и настройки secret `TOKEN` — в разделе
[«Как поднять Worker»](#cloudflare-worker-setup). Worker сохраняет маршруты `/ws`, `/gv/` и `/diag`.

WebSocket TCP-маршрут:

```text
/ws?dst=<ASCII-DNS-host>&port=<port>&k=<token>
/ws?ip=<normalized-IP>&port=<port>&k=<token>
```

`port` для старых клиентов необязателен (по умолчанию 443); новые запросы
клиента указывают точный порт. Некорректное значение отклоняется, диапазон —
`1..65535`; Cloudflare может не поддерживать отдельные порты, в частности
исходящий TCP/25 заблокирован платформой.

По умолчанию Worker разрешает SOCKS5 `/ws` к любым корректным DNS-именам.
Это позволяет использовать локальный SOCKS5 как обычный прокси без PAC.
`/ws` становится общим TCP relay к доменным адресам; доступ по-прежнему
защищён `TOKEN`, который нужно хранить в секрете.
IP назначения запрещены по умолчанию: задайте непустую переменную
`TCP_IP_CIDRS` только с необходимыми IPv4/IPv6 CIDR. Private, loopback,
link-local, reserved и internal адреса запрещены независимо от CIDR; то же
относится к IPv4-mapped IPv6, NAT64 (`64:ff9b::/96`) и 6to4 (`2002::/16`).
Для DNS-имён Worker получает A и AAAA через Cloudflare DNS-over-HTTPS,
проверяет все полученные адреса и устанавливает TCP-соединение с выбранным
проверенным IP (DNS pinning). Даже при разрешении всех DNS-имён IP назначения
по-прежнему требуют явной настройки `TCP_IP_CIDRS` и проходят отдельные
проверки безопасности.

Worker проверяет токен, destination и порт, затем ждёт `socket.opened` с
таймаутом до успешного WebSocket `101`; при ошибке или таймауте закрывает TCP
socket и не делает upgrade. `remoteAddress` исходящего `connect()` не содержит
IP после DNS-разрешения: он возвращает исходный адрес `host:port`, поэтому для
проверки используется предварительное DNS-разрешение. Cloudflare также
блокирует исходящие соединения к собственным IP-диапазонам:
[TCP sockets](https://developers.cloudflare.com/workers/runtime-apis/tcp-sockets/).
`node --check` проверяет синтаксис, но не эмулирует Cloudflare runtime; live
smoke-test Worker не входит в локальные unit-тесты.

`/diag?__k=<token>` используется `--check`. `/gv/<host>/videoplayback` остаётся
отдельным HTTP-маршрутом userscript `gv-cf.user.js`; он не является маршрутом
локального SOCKS5 клиента. Для `/diag` и `/gv/` сохраняется параметр `__k`.

### Google Video решения и журнал

Файл `gv-bad.txt` (или `--force-file`) принудительно выбирает Worker только для
Google Video host без manual route. Приоритет: manual `D/W`, force-file, живой
TTL cache, автоматический Direct First. Dashboard позволяет выбрать `D`, `W`,
`A` и выполнить прямой TCP ping узла.

Журнал переключений по умолчанию — `youtube-ws-proxy.log`; доступны `--log-file`,
`--no-log`, `--log-json`, `--log-conns` и `--log-max-mb`. События маршрутизации
включают `SOCKS_ROUTE`, `PAC_POLICY`, `WORKER_REJECTED` и `SWITCH_TO_WORKER`.
Не добавляйте в репозиторий `youtube-ws-proxy.toml`, `gv-bad.txt` или `*.log`.

### Проверки и структура

```bat
python -m py_compile youtube-ws-proxy.py
python -m unittest discover -s tests -p "test_*.py"
node --check yt-proxy-worker.js
node --check gv-cf.user.js
```

`youtube-ws-proxy.py` — основной launcher. Код разделён в `ytws_client/` на CLI,
routing, SOCKS/tunnel, decisions, Worker WebSocket, runtime, diagnostics,
dashboard, подгонку строк под ширину консоли (`console_fit.py`) и подсказку первого запуска (`setup_help.py`).
`--help` проверяет только CLI и не заменяет импорты,
компиляцию модулей и тесты.

HTTP CONNECT-мост реализован в `ytws_client/http_connect.py` (разбор запроса и
SOCKS5-клиент) и `ytws_client/http_connect_bridge.py` (listener и relay).

Для сборки необязательного EXE установите PyInstaller и выполните
`pyinstaller --onefile youtube-ws-proxy.py`.

---

Проект распространяется по [лицензии MIT](./LICENSE).
