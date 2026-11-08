# arr-scripts

Скрипты автоматизации Sonarr / Radarr. Каталог целиком монтируется в оба
контейнера как `/config/scripts`.

## Состав

| Файл | Что делает |
|---|---|
| `arr_events.sh` | Реакция на события Sonarr/Radarr. **Grab**: закрывает залипшие записи очереди, переименовывает торрент под фактически запрошенные серии (`S6E5`, `S6E5E6`), ставит `filePrio=0` лишним файлам, запускает торрент; если запустить не удалось — снимает захват из очереди. **Manual Interaction Required**: импортирует файлы вручную, а при «already imported» сносит фантомные записи этого хэша. |
| `sonarr_tracking_series.sh` | Автодокачка сериалов: `wanted/missing` → пары «сериал + сезон» → `SeasonSearch` по каждой, последовательно, не больше `MAX_GRABS` захватов за прогон. Второй проход: `wanted/cutoff` → `EpisodeSearch` по одному эпизоду (апгрейд качества, Sonarr сам этого не делает). |
| `sonarr_tracking_series.service` / `.timer` | systemd: oneshot-запуск скрипта в контейнере Sonarr, следующий прогон через 10 минут **после завершения** предыдущего (`OnUnitInactiveSec`). |
| `radarr_tracking_movies.sh` | Автодокачка фильмов: `wanted/missing` → `MoviesSearch` по одному, без фильтра по «дате выхода» (`isAvailable`), не больше `MAX_GRABS` захватов за прогон. Второй проход: `wanted/cutoff` → апгрейд качества. Существует потому, что у Radarr **нет** плановой задачи поиска пропущенных (см. ниже). |
| `radarr_tracking_movies.service` / `.timer` | systemd: то же для Radarr, интервал 20 минут после завершения предыдущего прогона. |
| `arr_scripts_install.sh` | Идемпотентная установка: раскладывает файлы, переключает монтирование, правит уведомления и Initial State, включает таймер. Радарровские файлы пока ставит не он (см. «Установка»). |
| `logs/` | Логи и журнал захватов (создаётся автоматически). |
| `state/` | Память скриптов: `tracking_state.tsv` (сериалы), `radarr_movies.tsv` (фильмы). |

## Логи

```
logs/arr_events.log                    события Grab / Manual
logs/grabs.tsv                         журнал захватов: дата, хэш, сезон/серии
logs/sonarr_tracking_series.log        работа автодокачки сериалов
logs/radarr_tracking_movies.log        работа автодокачки фильмов
```

Ротация у всех скриптов своя: при размере больше 1 МиБ файл уезжает в `*.1`
(одна архивная копия). Замки живут в `/tmp` контейнеров.

## Переменные

`arr_events.sh`: `LOG_FILE`, `GRAB_HISTORY`, `FILES_WAIT` (по умолчанию 30 с),
`QBIT_URL` / `QBIT_API_KEY` (или `QBIT_USER` + `QBIT_PASS`).

`sonarr_tracking_series.sh`: `DRY=1` — только показать цели; `MAX_GRABS` (1),
`REPEAT_HOURS` (6 — не искать ту же пару, если поиск был пустым),
`WITH_CUTOFF` (1), `CUTOFF_REPEAT_HOURS` (24), `SEARCH_TIMEOUT` (300 с),
`LOG_FILE`, `STATE_FILE`, `API_URL`, `API_KEY`.

`radarr_tracking_movies.sh`: те же имена переменных (`DRY`, `MAX_GRABS`,
`REPEAT_HOURS`, `WITH_CUTOFF`, `CUTOFF_REPEAT_HOURS`, `SEARCH_TIMEOUT`,
`LOG_FILE`, `STATE_FILE`, `API_URL`, `API_KEY`), плюс `SEARCH_ONLY_ID=<movieId>`
— прогнать поиск только по одному фильму (для ручной проверки).

## Почему для фильмов отдельный скрипт

Radarr **не ищет пропущенные фильмы по расписанию**: в списке задач по умолчанию
(`NzbDrone.Core/Jobs/TaskManager.cs`) есть `RssSync`, `RefreshMovie`,
`Housekeeping` и прочие, но `MissingMoviesSearch` там отсутствует. Единственный
автоматический путь — RSS раз в час, а он видит только свежие позиции ленты.
Всё, что ушло из ленты (или вышло раньше, чем фильм стал «доступным»), не ищется
никогда. Скрипт закрывает эту дыру: свой таймер + поиск по `wanted/missing`.

## Установка / проверка

```bash
# сериалы: установщик раскладывает всё сам
sudo bash /opt/docker-compose/arr-scripts/arr_scripts_install.sh
systemctl list-timers sonarr_tracking_series.timer --no-pager

# фильмы: файлы кладутся вручную, установщик их пока не ставит
sudo install -m 755 /opt/docker-compose/common-scripts/radarr_tracking_movies.sh /opt/docker-compose/arr-scripts/
sudo install -m 644 /opt/docker-compose/common-scripts/radarr_tracking_movies.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now radarr_tracking_movies.timer
systemctl list-timers radarr_tracking_movies.timer --no-pager

# прогон сейчас и сухой прогон
sudo systemctl start sonarr_tracking_series.service
sudo docker exec sonarr env DRY=1 /config/scripts/sonarr_tracking_series.sh
sudo docker exec radarr env DRY=1 /config/scripts/radarr_tracking_movies.sh

tail -f /opt/docker-compose/arr-scripts/logs/sonarr_tracking_series.log
tail -f /opt/docker-compose/arr-scripts/logs/radarr_tracking_movies.log
```

## Как это связано с prowlarr-proxy

Сезонный поиск Sonarr отдаёт пак целиком (`S6E1-6`), а в библиотеке часть серий
уже есть. `prowlarr-proxy` переписывает заголовок пака под недостающие серии
(`S6E5E6`) и пересчитывает размер, поэтому Sonarr берёт пак и ждёт импорт только
нужных серий. `arr_events.sh` доводит это до клиента: переименовывает торрент
(по имени Sonarr решает, сколько серий ждать) и выключает лишние файлы.

Переписывание заголовков делается **только для `t=tvsearch`**: у фильмов в тех же
строках после названий идут год и качество, и обрезка до «RU / ORIG» делала
релиз неразбираемым для Radarr («Unable to parse release»).

## Удаление

```bash
sudo systemctl disable --now sonarr_tracking_series.timer radarr_tracking_movies.timer
sudo rm /etc/systemd/system/{sonarr_tracking_series,radarr_tracking_movies}.{service,timer}
sudo systemctl daemon-reload
```
