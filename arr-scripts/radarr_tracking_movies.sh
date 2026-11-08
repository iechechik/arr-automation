#!/bin/bash
# =============================================================================
# radarr_tracking_movies.sh — допоиск пропущенных фильмов Radarr + апгрейд
# =============================================================================
#
# Зачем: у Radarr НЕТ плановой задачи «искать пропущенные фильмы» (в списке
# DefaultTasks нет MissingMoviesSearch — проверено по исходникам). Единственный
# автоматический путь — RssSync раз в час, а он видит только свежие позиции
# ленты. Всё, что ушло из ленты (или вышло раньше, чем фильм стал доступен),
# не ищется никогда. В Sonarr эту дыру закрывает sonarr_tracking_series.sh,
# здесь — её аналог для фильмов.
#
# Два прохода:
#   1. /wanted/missing — мониторимые фильмы без файла. Берём ВСЕ, независимо
#      от «даты выхода» (isAvailable), потому что раздача может существовать
#      раньше цифрового релиза. Ищем по одному, останавливаемся после первого
#      захвата (MAX_GRABS), чтобы не сыпать пачку в qBittorrent.
#   2. /wanted/cutoff — файл есть, но качество ниже cutoff профиля.
#      Один фильм за прогон, повтор не раньше CUTOFF_REPEAT_HOURS.
#
# Запуск: внутри контейнера Radarr —
#   docker exec radarr /config/scripts/radarr_tracking_movies.sh
#
# Переменные окружения:
#   DRY=1                 — только показать, что искали бы, ничего не запускать
#   MAX_GRABS=N           — сколько захватов допустимо за прогон (по умолчанию 1)
#   SEARCH_TIMEOUT=N      — сколько секунд ждать завершения одной команды (300)
#   REPEAT_HOURS=N        — не искать тот же фильм раньше N часов, если поиск был пустым (6)
#   WITH_CUTOFF=0|1       — второй проход по качеству (по умолчанию 1)
#   CUTOFF_REPEAT_HOURS=N — то же для апгрейдов (24)
#   PAGE_SIZE=N           — сколько записей брать из wanted (100)
#   LOG_FILE=... / STATE_FILE=... / API_URL=... / API_KEY=...
# =============================================================================

LOG_FILE=${LOG_FILE:-/config/scripts/logs/radarr_tracking_movies.log}
LOG_MAX_BYTES=1048576
API_URL=${API_URL:-http://localhost:7878/api/v3}
API_KEY=${API_KEY:-}
DRY=${DRY:-0}
MAX_GRABS=${MAX_GRABS:-1}
STATE_FILE=${STATE_FILE:-/config/scripts/state/radarr_movies.tsv}
REPEAT_HOURS=${REPEAT_HOURS:-6}
SEARCH_TIMEOUT=${SEARCH_TIMEOUT:-300}
WITH_CUTOFF=${WITH_CUTOFF:-1}
CUTOFF_REPEAT_HOURS=${CUTOFF_REPEAT_HOURS:-24}
PAGE_SIZE=${PAGE_SIZE:-100}
SEARCH_ONLY_ID=${SEARCH_ONLY_ID:-}   # только этот movieId (для ручной проверки)

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [$$] [tracking] $*" | tee -a "$LOG_FILE"
}

# --- каталог логов и ротация ------------------------------------------------
mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null
if [ -f "$LOG_FILE" ]; then
    SIZE=$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)
    if [ "$SIZE" -gt "$LOG_MAX_BYTES" ]; then
        mv -f "$LOG_FILE" "$LOG_FILE.1"
    fi
fi

# --- ключ -------------------------------------------------------------------
if [ -z "$API_KEY" ] && [ -f /config/config.xml ]; then
    API_KEY=$(sed -n 's:.*<ApiKey>\(.*\)</ApiKey>.*:\1:p' /config/config.xml | head -1)
fi
if [ -z "$API_KEY" ]; then
    log "ОШИБКА: не удалось получить API-ключ Radarr"
    exit 1
fi

# --- замок: ручной запуск не должен пересечься с таймером -------------------
exec 9>"/tmp/radarr_tracking_movies.lock" || exit 0
if ! flock -n 9; then
    log "Уже выполняется другой запуск — выходим."
    exit 0
fi

api() {
    curl -s -m 60 -H "X-Api-Key: $API_KEY" "$@"
}

# --- состояние: key<TAB>ts<TAB>empty|grab -----------------------------------
state_result() {                       # $1=key $2=окно в часах
    local key=$1 hours=$2
    [ -f "$STATE_FILE" ] || return 0
    awk -F'\t' -v k="$key" -v h="$hours" -v now="$(date +%s)" \
        '$1==k && (now-$2) < h*3600 { print $3; exit }' "$STATE_FILE"
}

state_set() {                          # $1=key $2=результат
    local key=$1 res=$2 tmp="${STATE_FILE}.tmp.$$"
    mkdir -p "$(dirname "$STATE_FILE")" 2>/dev/null
    {
        [ -f "$STATE_FILE" ] && awk -F'\t' -v k="$key" '$1!=k' "$STATE_FILE"
        printf '%s\t%s\t%s\n' "$key" "$(date +%s)" "$res"
    } > "$tmp" && mv -f "$tmp" "$STATE_FILE"
}

# --- очередь: фильмы, которые уже качаются/импортируются --------------------
queue_ids() {
    api "$API_URL/queue?page=1&pageSize=200" \
        | jq -r '[.records[]
                  | select((.trackedDownloadState // "unknown")
                        | IN("downloading","importing","importPending",
                             "importBlocked","failedPending"))
                  | .movieId] | @tsv' 2>/dev/null
}

history_max_id() {                      # $1=movieId
    api "$API_URL/history?movieId=$1&pageSize=1&sortKey=date&sortDirection=descending" \
        | jq -r '.records[0].id // 0' 2>/dev/null
}

# --- один поиск фильма. 0=захват 1=пусто 2=ошибка ---------------------------
search_movie() {
    local id=$1 before after cid status deadline resp
    before=$(history_max_id "$id")
    resp=$(curl -s -m 30 -H "X-Api-Key: $API_KEY" \
                -H "Content-Type: application/json" -X POST \
                -d "{\"name\":\"MoviesSearch\",\"movieIds\":[$id]}" \
                "$API_URL/command")
    cid=$(echo "$resp" | jq -r '.id // empty' 2>/dev/null)
    if [ -z "$cid" ]; then
        log "  [ERR] команда поиска не принята: $(echo "$resp" | head -c 120)"
        return 2
    fi

    deadline=$(( $(date +%s) + SEARCH_TIMEOUT ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        status=$(api "$API_URL/command/$cid" | jq -r '.status // empty' 2>/dev/null)
        case "$status" in
            completed) break ;;
            failed|aborted)
                log "  [ERR] поиск завершился статусом $status"
                return 2 ;;
        esac
        sleep 3
    done

    after=$(history_max_id "$id")
    if [ "${after:-0}" -gt "${before:-0}" ]; then
        return 0
    fi
    # история иногда пишется с задержкой — смотрим очередь
    if api "$API_URL/queue?page=1&pageSize=200" \
         | jq -e --argjson m "$id" '.records[] | select(.movieId==$m)' >/dev/null 2>&1; then
        return 0
    fi
    return 1
}

# ===========================================================================
# Проход 1 — пропущенные
# ===========================================================================
log "Старт (DRY=$DRY, MAX_GRABS=$MAX_GRABS, cutoff=$WITH_CUTOFF)"

IN_QUEUE=$(queue_ids)
MISSING_JSON=$(api "$API_URL/wanted/missing?page=1&pageSize=$PAGE_SIZE")
TOTAL_MISSING=$(echo "$MISSING_JSON" | jq -r '.totalRecords // 0' 2>/dev/null)
log "Пропущенных фильмов (всего в Radarr): ${TOTAL_MISSING:-?}"

GRABS=0
PLANNED=0
while IFS=$'\t' read -r MID MTITLE MYEAR; do
    [ -z "${MID:-}" ] && continue
    if [ -n "$SEARCH_ONLY_ID" ] && [ "$MID" != "$SEARCH_ONLY_ID" ]; then
        continue
    fi

    if echo " $IN_QUEUE " | grep -qw "$MID"; then
        log "  [SKIP] «$MTITLE» — уже в очереди"
        continue
    fi

    PREV=$(state_result "m:$MID" "$REPEAT_HOURS")
    if [ "$PREV" = "empty" ]; then
        log "  [SKIP] «$MTITLE» ($MYEAR) — искали меньше $REPEAT_HOURS ч назад, было пусто"
        continue
    fi

    PLANNED=$((PLANNED + 1))
    if [ "$DRY" = "1" ]; then
        log "  [PLAN] «$MTITLE» ($MYEAR, id=$MID) — искал бы MoviesSearch"
        continue
    fi

    log "  [SEARCH] «$MTITLE» ($MYEAR, id=$MID)"
    search_movie "$MID"
    case $? in
        0)
            GRABS=$((GRABS + 1))
            state_set "m:$MID" grab
            log "  [GRAB] «$MTITLE» — захват есть ($GRABS/$MAX_GRABS)"
            if [ "$GRABS" -ge "$MAX_GRABS" ]; then
                log "Достигнут лимит захватов за прогон — выходим"
                exit 0
            fi ;;
        1)
            state_set "m:$MID" empty
            log "  [0] «$MTITLE» — ничего не нашлось" ;;
        *)
            log "  [ERR] «$MTITLE» — поиск не удался, паузу не ставим" ;;
    esac
done < <(echo "$MISSING_JSON" | jq -r '.records[] | select(.monitored == true) | [.id, .title, (.year // "?")] | @tsv' 2>/dev/null)

log "Проход 1: проверено ${PLANNED}, захвачено ${GRABS}"

# ===========================================================================
# Проход 2 — качество (файл есть, но ниже cutoff профиля)
# ===========================================================================
if [ "$WITH_CUTOFF" = "1" ] && [ "$GRABS" -lt "$MAX_GRABS" ]; then
    CUT_JSON=$(api "$API_URL/wanted/cutoff?page=1&pageSize=$PAGE_SIZE")
    CUT_TOTAL=$(echo "$CUT_JSON" | jq -r '.totalRecords // 0' 2>/dev/null)
    log "Ниже порога качества: ${CUT_TOTAL:-0}"

    while IFS=$'\t' read -r MID MTITLE MYEAR; do
        [ -z "${MID:-}" ] && continue
        if echo " $IN_QUEUE " | grep -qw "$MID"; then
            log "  [SKIP] «$MTITLE» — уже в очереди"
            continue
        fi
        PREV=$(state_result "c:$MID" "$CUTOFF_REPEAT_HOURS")
        if [ -n "$PREV" ]; then
            log "  [SKIP] «$MTITLE» — апгрейд искали меньше $CUTOFF_REPEAT_HOURS ч назад"
            continue
        fi
        if [ "$DRY" = "1" ]; then
            log "  [PLAN] «$MTITLE» ($MYEAR, id=$MID) — искал бы апгрейд"
            continue
        fi
        log "  [SEARCH-UP] «$MTITLE» ($MYEAR, id=$MID)"
        search_movie "$MID"
        case $? in
            0)
                GRABS=$((GRABS + 1))
                state_set "c:$MID" grab
                log "  [GRAB] «$MTITLE» — апгрейд найден ($GRABS/$MAX_GRABS)"
                [ "$GRABS" -ge "$MAX_GRABS" ] && break ;;
            1)
                state_set "c:$MID" empty
                log "  [0] «$MTITLE» — апгрейда нет" ;;
            *)
                log "  [ERR] «$MTITLE» — поиск не удался" ;;
        esac
    done < <(echo "$CUT_JSON" | jq -r '.records[] | [.id, .title, (.year // "?")] | @tsv' 2>/dev/null)
fi

log "Готово: захватов за прогон $GRABS"
