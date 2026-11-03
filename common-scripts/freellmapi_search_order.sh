#!/bin/bash
# =============================================================================
# search_order.sh — порядок поисковых движков FreeLLMAPI
# =============================================================================
#
# Меняешь список ORDER ниже (первый — тот, к кому пойдёт запрос первым),
# запускаешь этот файл — порядок применяется сразу, без перезапуска контейнера.
#
#   sudo -n /opt/docker-compose/common-scripts/search_order.sh
#
# Идентификаторы движков смотреть там же, где ключи:
#   curl -s http://127.0.0.1:9103/v1/search/engines -H "Authorization: Bearer <ключ>"
#
# FreeLLMAPI хранит порядок в настройке settings.search_engine_priority
# (JSON-карта "${platform}:${engineId}" → номер). Каталог её не перезаписывает,
# в отличие от media_models.priority — поэтому правка живёт.
# =============================================================================

set -u

# ── ЧТО МЕНЯЕМ ───────────────────────────────────────────────────────────────
ORDER=(
  "tavily:tavily-search"
  "firecrawl:firecrawl-search"
  "exa:exa-search"
  "linkup:linkup-search"
)
# ─────────────────────────────────────────────────────────────────────────────

CONTAINER="${CONTAINER:-freellmapi}"
DB="/app/server/data/freeapi.db"

JSON=""
i=0
for key in "${ORDER[@]}"; do
  [ -n "$JSON" ] && JSON="$JSON,"
  JSON="$JSON\"$key\":$i"
  i=$((i + 1))
done
JSON="{$JSON}"

echo "Порядок движков:"
for key in "${ORDER[@]}"; do
  printf '  %s\n' "$key"
done
echo
echo "Записываю в settings.search_engine_priority: $JSON"
echo

sudo -n docker exec "$CONTAINER" node -e "
const D = require('/app/node_modules/better-sqlite3');
const db = new D('$DB');
const value = '$JSON';
db.prepare(\"INSERT INTO settings (key, value) VALUES ('search_engine_priority', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value\").run(value);
console.log('готово:', db.prepare(\"select value from settings where key='search_engine_priority'\").get().value);
db.close();
"

echo
echo "Проверка (GET /v1/search/engines отдаёт порядок уже с учётом настройки):"
curl -s -m 10 http://127.0.0.1:9103/v1/search/engines \
  -H "Authorization: Bearer $(sudo -n docker exec "$CONTAINER" node -e "
const D=require('/app/node_modules/better-sqlite3');
const db=new D('$DB',{readonly:true});
process.stdout.write(db.prepare(\"select value from settings where key='unified_api_key'\").get().value);
" 2>/dev/null)" \
  | head -c 400
echo
