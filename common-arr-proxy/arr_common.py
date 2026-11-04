# /opt/docker-compose/configs/common-arr-proxy/arr_common.py
#
# Общий код для sonarr-proxy и radarr-proxy.
# Здесь живёт ТОЛЬКО то, что обязано совпадать у обоих сервисов:
#   - выбор постера TMDb (ru -> без языка -> en) и подстановка его в картинки;
#   - прокси картинок TMDb с локальным кэшем;
#   - JSON-кэши (атомарная запись);
#   - вызов LLM и разбор её ответа;
#   - поиск через Tavily (через FreeLLMAPI /v1/search).
# Специфика сервиса (адреса, откуда берём id, формат ответа) остаётся
# в sonarr_proxy.py / radarr_proxy.py.
#
# Подключается монтированием (см. docker-compose.yaml):
#   volumes: - /opt/docker-compose/configs/common-arr-proxy:/common:ro
#   import sys; sys.path.insert(0, "/common"); import arr_common

import asyncio
import json
import os
import re
import time
from datetime import datetime

from aiohttp import web

# ---------------------------------------------------------------------------
# Логирование: сервис отдаёт свои log/log_err (у них свой DEBUG_LEVEL)
# ---------------------------------------------------------------------------

_log_fn = None
_log_err_fn = None


def configure(log_fn, log_err_fn):
    """Подключает логирование сервиса. До вызова сообщения идут в stdout."""
    global _log_fn, _log_err_fn
    _log_fn, _log_err_fn = log_fn, log_err_fn


def log(msg, level=1):
    if _log_fn is not None:
        _log_fn(msg, level)
    else:
        print(f"[{datetime.now().strftime('%y.%m.%d %H:%M:%S')}] {msg}", flush=True)


def log_err(msg):
    if _log_err_fn is not None:
        _log_err_fn(msg)
    else:
        print(f"[{datetime.now().strftime('%y.%m.%d %H:%M:%S')}] [ERR] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Секреты в логах
# ---------------------------------------------------------------------------

_SECRET_IN_URL = re.compile(r"((?:api_key|apikey|api-key|x-api-key)=)[^&\s]+", re.I)


def mask_secret(text):
    """Вырезает ключи из URL/строки перед записью в лог."""
    return _SECRET_IN_URL.sub(r"\1***", str(text or ""))


# ---------------------------------------------------------------------------
# JSON-кэш в файле
# ---------------------------------------------------------------------------

class JsonCache(dict):
    """Словарь, который сам читается из файла и сохраняется атомарно.

    Атомарность (tmp + os.replace) нужна, чтобы падение или рестарт посреди
    записи не оставил обрезанный файл — раньше кэш перезаписывался на месте,
    и при сбое терялся весь русский кэш.

    ttl — если задан, при загрузке выбрасываются записи, у которых поле "ts"
    старше ttl секунд (для LLM-кэша). Записи без "ts" при заданном ttl тоже
    выбрасываются.
    """

    def __init__(self, path, kind="кэш", ttl=None):
        super().__init__()
        self.path = path
        self.kind = kind
        self.ttl = ttl
        self.load()

    def load(self):
        self.clear()
        if not os.path.exists(self.path):
            print(f"[{datetime.now().strftime('%y.%m.%d %H:%M:%S')}] "
                  f"[INIT] {self.kind}: создан новый пустой ({self.path})", flush=True)
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            log_err(f"[INIT] {self.kind} не прочитан ({self.path}): "
                    f"{type(e).__name__}: {e}")
            return

        dropped = 0
        now_ts = int(datetime.now().timestamp())
        for key, entry in (raw.items() if isinstance(raw, dict) else []):
            if self.ttl is not None:
                try:
                    ts = int((entry or {}).get("ts", 0))
                except Exception:
                    dropped += 1
                    continue
                if now_ts - ts > self.ttl:
                    dropped += 1
                    continue
            self[key] = entry

        log(f"[INIT] {self.kind}: загружено {len(self)} записей"
            f"{f', выброшено устаревших {dropped}' if dropped else ''}"
            f" ({self.path})", level=0)

    def save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self), f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as e:
            log_err(f"{self.kind} не сохранён ({self.path}): "
                    f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# «TMDb не знает» — сколько это помнить
# ---------------------------------------------------------------------------

NEG_TTL = 90 * 24 * 3600   # «честное нет» держим 90 дней, потом переспрашиваем


def _now_ts():
    return int(datetime.now().timestamp())


def should_ask(cache, key):
    """Надо ли спрашивать TMDb: записи нет, запись испорчена или «не знает» просрочено."""
    entry = cache.get(key)
    if entry is None:                      # нет записи (в т.ч. старый формат null)
        return True
    if isinstance(entry, dict) and "_no" in entry:
        try:
            ts = int(entry.get("_no") or 0)
        except Exception:
            return True
        return (_now_ts() - ts) > NEG_TTL
    return False


def mark_no(cache, key):
    """Запоминает «TMDb не знает» со временем, чтобы потом можно было переспросить."""
    cache[key] = {"_no": _now_ts()}
    cache.save()


def is_no(entry):
    """Запись означает «данных нет»: нет записи, старый null или наше «не знает»."""
    return entry is None or (isinstance(entry, dict) and "_no" in entry)


# ---------------------------------------------------------------------------
# Постер TMDb: выбор
# ---------------------------------------------------------------------------

def _num(value):
    """Число из ответа TMDb. Он отдаёт vote_* числами, но полагаться на это
    нельзя: строка или None сломают форматирование vote в логе и в _vote."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def pick_poster(payload):
    """Выбирает постер из ответа TMDb: сначала ru, потом без языка, потом en.

    Внутри группы побеждает максимальный vote_average (как было в обоих прокси).
    Возвращает словарь {path, why, vote, vote_count} или None.
    """
    posters = ((payload or {}).get("images") or {}).get("posters") or []

    ru = [p for p in posters if p.get("iso_639_1") == "ru"]
    no_lang = [p for p in posters if p.get("iso_639_1") in (None, "xx", "")]
    en = [p for p in posters if p.get("iso_639_1") == "en"]

    log(f"  ├─ [TMDB] постеров: ru={len(ru)} null={len(no_lang)} en={len(en)}", level=2)

    for candidates, why in ((ru, "ru"), (no_lang, "null/xx"), (en, "en")):
        if not candidates:
            continue
        best = max(candidates, key=lambda p: p.get("vote_average", 0) or 0)
        path = (best.get("file_path") or "").lstrip("/")
        if not path:
            continue
        info = {
            "path": path,
            "why": why,
            "vote": _num(best.get("vote_average")),
            "vote_count": int(_num(best.get("vote_count"))),
        }
        log(f"  ├─ [TMDB] Выбран постер [{why}] "
            f"vote={info['vote']:.2f}({info['vote_count']}) path=/{path}", level=2)
        return info

    return None


# ---------------------------------------------------------------------------
# Постер: подстановка в картинки ответа
# ---------------------------------------------------------------------------

def set_poster(item, new_url, fill_all_keys, create_if_missing):
    """Подставляет URL постера в массив картинок элемента ответа.

    Два правила, из-за которых этот код вынесен в общий модуль:

    1. Тип картинки сравнивается БЕЗ учёта регистра: апстримы отдают
       "Poster"/"CoverType" с большой буквы, а регистрозависимое сравнение
       с 'poster' не срабатывало — постер не заменялся на месте и добавлялся
       вторым, и Sonarr показывал оригинал.

    2. Если постера в ответе нет, свой добавляется В КОНЕЦ массива. Sonarr и
       Radarr качают все картинки с типом poster в один и тот же файл
       (MediaCover/<id>/poster.jpg) в порядке массива — побеждает ПОСЛЕДНЯЯ,
       поэтому постер в начале массива затирается оригиналом.

    fill_all_keys     — True: писать и url, и remoteUrl (так делал sonarr);
                        False: писать только уже существующие ключи (radarr).
    create_if_missing — создавать ли массив картинок, если его нет вовсе.

    Возвращает (сколько заменено, старый_url_или_None).
    """
    key = None
    for k in ("images", "Images"):
        if isinstance(item.get(k), list):
            key = k
            break

    if key is None:
        if not create_if_missing:
            return 0, None
        key = "images"
        item[key] = []

    imgs = item[key]
    pascal = (key == "Images")
    replaced = 0
    old_url = None

    for img in imgs:
        if not isinstance(img, dict):
            continue
        ctype = str(img.get("coverType") or img.get("CoverType") or "").lower()
        if ctype != "poster":
            continue

        if old_url is None:
            old_url = (img.get("remoteUrl") or img.get("RemoteUrl")
                       or img.get("url") or img.get("Url"))

        if fill_all_keys:
            img["url"] = new_url
            img["remoteUrl"] = new_url
        else:
            for k in ("url", "remoteUrl", "Url", "RemoteUrl"):
                if k in img:
                    img[k] = new_url
        replaced += 1

    if replaced == 0:
        if pascal:
            imgs.append({"CoverType": "poster", "Url": new_url, "RemoteUrl": new_url})
        else:
            imgs.append({"coverType": "poster", "url": new_url, "remoteUrl": new_url})

    return replaced, old_url


# ---------------------------------------------------------------------------
# Прокси картинок TMDb
# ---------------------------------------------------------------------------

async def serve_tmdb_image(request, session, cache_dir, fake_headers, img_path):
    """Отдаёт картинку TMDb: из локального кэша, иначе скачивает и кэширует.

    img_path — путь после "tmdb_proxy/" (например "t/p/original/abc.jpg").
    """
    target_url = f"https://image.tmdb.org/{img_path}"
    local_file_path = os.path.join(cache_dir, img_path.replace("/", "_"))
    os.makedirs(os.path.dirname(local_file_path), exist_ok=True)

    if request.method == "HEAD":
        if os.path.exists(local_file_path):
            log(f"[IMG-HEAD-LOCAL] {img_path} (Найдено на диске)", level=2)
            return web.Response(status=200)
        log(f"[IMG-HEAD] {target_url}", level=2)
        try:
            async with session.head(target_url, headers=fake_headers,
                                    timeout=10, ssl=True) as r:
                return web.Response(status=r.status)
        except Exception as e:
            log_err(f"[IMG-HEAD] {img_path}: {type(e).__name__}: {e or '(no message)'}")
            return web.Response(status=502)

    if os.path.exists(local_file_path):
        log(f"[IMG-GET-LOCAL] {img_path} (Отдано из локального кэша)", level=2)
        with open(local_file_path, "rb") as f:
            content = f.read()
        return web.Response(body=content, status=200, content_type="image/jpeg")

    log(f"[IMG] {target_url} (Загрузка с TMDB...)", level=2)
    try:
        async with session.get(target_url, headers=fake_headers,
                               timeout=20, ssl=True) as r:
            if r.status != 200:
                log_err(f"[IMG] HTTP {r.status} for {img_path}")
                return web.Response(status=r.status)
            content = await r.read()
            # Пишем через .part: обрыв или перезапуск в этот момент иначе оставит
            # в кэше обрезанный jpeg, который потом отдаётся как есть (файл есть —
            # перекачивать не будем), и постер в Sonarr/Radarr остаётся битым.
            tmp_path = local_file_path + ".part"
            with open(tmp_path, "wb") as f:
                f.write(content)
            os.replace(tmp_path, local_file_path)
            return web.Response(body=content, status=200,
                                content_type=r.content_type)
    except Exception as e:
        log_err(f"[IMG] {img_path}: {type(e).__name__}: {e or '(no message)'}")
        return web.Response(status=502)


# ---------------------------------------------------------------------------
# Tavily: поиск через FreeLLMAPI /v1/search
# ---------------------------------------------------------------------------

# Единственное место, где читаются настройки FreeLLMAPI. Адреса чата и поиска
# выводятся из одной базы — разъехаться не могут.
FREELMAPI_URL            = os.environ.get("FREELMAPI_URL", "http://freellmapi:3001").rstrip("/")
FREELMAPI_KEY            = os.environ.get("FREELMAPI_KEY", "").strip()
FREELMAPI_MODEL          = os.environ.get("FREELMAPI_MODEL", "auto").strip() or "auto"
FREELMAPI_TIMEOUT        = float(os.environ.get("FREELMAPI_TIMEOUT", "15.0"))
FREELMAPI_MAX_VARIANTS   = int(os.environ.get("FREELMAPI_MAX_VARIANTS", "3"))

FREELMAPI_CHAT_URL       = FREELMAPI_URL + "/v1/chat/completions"
FREELMAPI_SEARCH_URL     = (os.environ.get("FREELMAPI_SEARCH_URL", "").strip()
                            or FREELMAPI_URL + "/v1/search")

# Сколько результатов поиска тащим в промпт
SEARCH_MAX_RESULTS       = int(os.environ.get("SEARCH_MAX_RESULTS", "5"))

# Кэш результатов поиска: успешные держим долго, промахи — коротко, чтобы не
# жечь бесплатные кредиты на повторных запросах одной и той же строки.
SEARCH_POS_TTL = int(os.environ.get("SEARCH_CACHE_TTL", 7 * 24 * 3600))
SEARCH_NEG_TTL = int(os.environ.get("SEARCH_CACHE_NEG_TTL", 15 * 60))

SEARCH_CACHE = None          # arr_common.JsonCache, ставится из прокси


def set_search_cache(cache):
    """Подключить кэш поиска. Без него поиск работает как раньше."""
    global SEARCH_CACHE
    SEARCH_CACHE = cache


def _search_cache_key(query):
    return " ".join((query or "").lower().replace("ё", "е").split())


def _search_cache_get(query):
    if SEARCH_CACHE is None:
        return None
    entry = SEARCH_CACHE.get(_search_cache_key(query))
    if not isinstance(entry, dict):
        return None
    results = entry.get("r")
    if not isinstance(results, list):
        return None
    try:
        age = _now_ts() - int(entry.get("ts", 0))
    except Exception:
        return None
    ttl = SEARCH_POS_TTL if results else SEARCH_NEG_TTL
    if age > ttl:
        return None
    log(f"[SEARCH-CACHE] «{query}» → {len(results)} результатов "
        f"(возраст {age // 60} мин)", level=1)
    return results


def _search_cache_put(query, results):
    if SEARCH_CACHE is None:
        return
    SEARCH_CACHE[_search_cache_key(query)] = {"r": results, "ts": _now_ts()}
    SEARCH_CACHE.save()


async def search_via_freellmapi(session, query, max_results=None):
    """Веб-поиск через FreeLLMAPI /v1/search.

    Ключи поисковых движков (Tavily, Firecrawl, …) лежат в дашборде FreeLLMAPI,
    прокси их не знает и не должен. Если движков нет, сервис честно ответит
    ошибкой — вернём пусто и продолжим без поиска.
    """
    if not query:
        return []

    if max_results is None:
        max_results = SEARCH_MAX_RESULTS

    cached = _search_cache_get(query)
    if cached is not None:
        return cached

    payload = {
        "query": query,
        "max_results": max_results,
    }
    headers = {
        "Content-Type": "application/json",
    }
    if FREELMAPI_KEY:
        headers["Authorization"] = f"Bearer {FREELMAPI_KEY}"

    try:
        async with session.post(
            FREELMAPI_SEARCH_URL,
            json=payload,
            headers=headers,
            timeout=10,
        ) as r:
            if r.status != 200:
                body = await r.read()
                log_err(f"[SEARCH] HTTP {r.status} | "
                        f"{body[:200].decode('utf-8', errors='replace')}")
                return []
            data = await r.json()
    except Exception as e:
        log_err(f"[SEARCH] {type(e).__name__}: {e or '(no message)'}")
        return []

    results = data.get("results") or data.get("organic") or []
    if not results:
        log(f"[SEARCH] «{query}» → 0 результатов", level=2)
        _search_cache_put(query, [])
        return []

    cleaned = []
    for item in results[:max_results]:
        if isinstance(item, dict):
            # Провайдеры поиска называют поля по-разному:
            # Tavily — url/content, SERP — link/snippet, Exa — text.
            cleaned.append({
                "title": (item.get("title") or item.get("name") or "").strip(),
                "url": (item.get("url") or item.get("link") or "").strip(),
                "content": (item.get("content") or item.get("snippet")
                            or item.get("description") or item.get("text") or "").strip(),
            })

    log(f"[SEARCH] «{query}» → {len(cleaned)} результатов", level=1)
    _search_cache_put(query, cleaned)
    return cleaned


# ---------------------------------------------------------------------------
# ЛЕСТНИЦА УТОЧНЕНИЯ ПОИСКА (общая для sonarr-proxy и radarr-proxy)
# ---------------------------------------------------------------------------
# Порядок: совпало сразу -> поиск в интернете -> кандидаты по правилам ->
# проверка в базе своего arr -> LLM только если правила не совпали.

_QUERY_STOPWORDS = {
    "сериал", "сериала", "сериале", "сериалом", "фильм", "кино", "про",
    "где", "который", "которая", "которые", "которого", "котором", "что",
    "смотреть", "онлайн", "вышел", "вышла", "вышло", "новый", "новая",
    "это", "его", "она", "они", "мне", "надо", "хочу", "найти", "по",
}

_YEAR_IN_TEXT = re.compile(r"\b(19|20)\d{2}\b")
_ORIG_TITLE_RE = re.compile(
    r"\((?:англ|ориг|оригинальное\s+название|original)[.:]?\s*([^)]{2,90})\)", re.I)
_JUNK_IN_TITLE = re.compile(
    r"\b(смотреть|онлайн|все\s+серии|сериал|фильм|hd|1080p|720p|трейлер)\b", re.I)
_ARTICLE_LIKE = re.compile(
    r"(список|подборк|топ[\s-]?\d|рейтинг|отзыв|реценз|обзор|лучшие|лучших|"
    r"каталог|гид|новинк|что\s+посмотреть|как\s+смотреть|гид\s+по|"
    r"^\s*(сериал|фильм)s?\b|\b(сериал|фильм)(ы|ов)?\s+про\b|"
    r"\b\d+\s+(сериал|фильм)\w*\b)", re.I)
_JUNK_SOURCES = {"instagram", "twitter", "facebook", "youtube", "reddit", "tiktok",
                 "telegram", "vk", "pinterest", "dzen", "rutube", "kinopoisk",
                 "wikipedia", "википедия"}


def norm_title(s):
    """Нормализация названия: без года в скобках, пунктуации и регистра."""
    s = (s or "").lower()
    s = re.sub(r"\(\s*(19|20)\d{2}\s*\)", " ", s)
    s = re.sub(r"[^\w\s]|_", " ", s, flags=re.UNICODE)
    return " ".join(s.split())


def _cmp_tokens(text):
    """Значимые слова названия: без стоп-слов и цифр."""
    return [t for t in norm_title(text).split()
            if len(t) > 1 and t not in _QUERY_STOPWORDS and not t.isdigit()]


def title_matches(query, item_title):
    """Совпадает ли элемент выдачи с тем, что искали.

    «Своё» — все значимые слова запроса есть в названии, либо наоборот, либо
    пересечение хотя бы половина (минимум два слова). Одного случайного слова
    мало: иначе на «Instagram» находится «Homeless on Instagram».
    """
    q = set(_cmp_tokens(query))
    it_list = _cmp_tokens(item_title)
    it = set(it_list)
    if not q or not it:
        return False
    if len(q) == 1:
        tok = next(iter(q))
        return tok == it_list[0] or (tok in it and len(it_list) <= 2)
    if q == it or q <= it or it <= q:
        return True
    return len(q & it) / float(len(q)) >= 0.5 and len(q & it) >= 2


# Метаданные Radarr (api.radarr.video) отдают поля в PascalCase, SkyHook — в camelCase.
_ITEM_TITLE_KEYS = ("title", "Title", "originalTitle", "OriginalTitle",
                    "cleanTitle", "CleanTitle",
                    "cleanOriginalTitle", "CleanOriginalTitle")
_ITEM_ALT_KEYS = ("alternateTitles", "AlternativeTitles",
                  "translations", "Translations")


def _item_texts(it):
    """Все названия элемента (camelCase и PascalCase, с учётом alternateTitles)."""
    parts = [str(it.get(k) or "") for k in _ITEM_TITLE_KEYS]
    for key in _ITEM_ALT_KEYS:
        for alt in (it.get(key) or []):
            if isinstance(alt, dict):
                parts.append(str(alt.get("title") or alt.get("Title") or ""))
            elif isinstance(alt, str):
                parts.append(alt)
    return " ".join(parts)


def matches_any(query, items, limit=8):
    """Есть ли среди первых элементов выдачи хоть один «свой»."""
    for it in (items or [])[:limit]:
        if isinstance(it, dict) and title_matches(query, _item_texts(it)):
            return True
    return False


def filter_matching(query, items, limit=8):
    """Только те элементы, чьё НАЗВАНИЕ совпало с запросом.

    Нужен, чтобы после удачного probe в топ уходил совпавший сериал, а не вся
    выдача запроса. Иначе запрос «Фостеры , 2013-2018 2013» поднимал наверх
    двадцать случайных сериалов 2013 года.
    """
    out = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        if title_matches(query, _item_texts(it)):
            out.append(it)
            if len(out) >= limit:
                break
    return out


def looks_descriptive(term):
    """Похоже ли на описание сюжета, а не на название."""
    raw_tokens = [t for t in norm_title(term).split() if len(t) > 1]
    toks = [t for t in raw_tokens if t not in _QUERY_STOPWORDS and not t.isdigit()]
    if len(toks) >= 3:                      # «гном спас мир» — уже фраза
        return True
    if len(raw_tokens) - len(toks) >= 2:    # «сериал по стивенсону год»
        return True
    return False


_YEAR_RANGE_RE = re.compile(r"\b(?:19|20)\d{2}\s*[-–—]\s*(?:19|20)\d{2}\b")
_YEAR_TAIL_RE = re.compile(r"[\s,;]*\b(?:19|20)\d{2}\s*$")
_ENCYCLOPEDIA_RE = re.compile(r"\b(?:байду\s+)?энциклопед\w*\b.*$|\bвикипеди\w*\b.*$", re.I)


def clean_candidate_title(text):
    """Из заголовка страницы делает название: без «— Википедия», скобок и мусора."""
    t = str(text or "")
    t = re.split(r"\s[—–|]\s|\s-\s", t, maxsplit=1)[0]
    t = re.sub(r"\([^)]*\)", " ", t)
    # Годы и суффиксы источника — не часть названия: «Фостеры , 2013-2018 2013»
    # в SkyHook превращалось в запрос по токену «2013» и давало случайные сериалы.
    t = t.replace("_", " ")          # «телесериал_Байду» -> отдельные слова
    t = _ENCYCLOPEDIA_RE.sub(" ", t)
    t = _YEAR_RANGE_RE.sub(" ", t)
    # «Кремниевая долина 2014 🎭Жанр …» — после года в заголовке сайта идёт мусор
    t = re.sub(r"\s+\b(?:19|20)\d{2}\s*[^\w\s].*$", " ", t)
    t = re.sub(r"\s*[,;]\s*", " ", t)
    t = _YEAR_TAIL_RE.sub(" ", t)
    t = _JUNK_IN_TITLE.sub(" ", t)
    t = re.sub(r"[«»\"']", "", t)
    return " ".join(t.split()).strip(" -–—|,.")


def build_candidates(term, results, limit=4):
    """Кандидаты для поиска в базе arr, собранные из выдачи БЕЗ модели."""
    year = None
    m = _YEAR_IN_TEXT.search(term or "")
    if m:
        year = m.group(0)

    out, seen = [], set()

    def push(value):
        v = (value or "").strip()
        if len(v) < 2:
            return
        key = v.lower()
        if key in seen:
            return
        seen.add(key)
        out.append(v)

    for r in (results or []):
        title = r.get("title") or ""
        content = (r.get("content") or "")[:800]

        ru = clean_candidate_title(title)
        om = _ORIG_TITLE_RE.search(title) or _ORIG_TITLE_RE.search(content)
        orig = clean_candidate_title(om.group(1)) if om else None

        for base in (ru, orig):
            if not base or _ARTICLE_LIKE.search(base):
                continue
            if norm_title(base) in _JUNK_SOURCES:
                continue
            if len(_cmp_tokens(base)) > 5:      # длинная фраза — не название
                continue
            # Сначала название БЕЗ года: в SkyHook отдельный год — это выборка
            # «вышедшие в 2019», а не уточнение. Год добавляем вторым вариантом
            # и только если его ввёл сам пользователь (из сниппета он врёт).
            push(base)
            if year and year not in base:
                push(f"{base} {year}")
        if len(out) >= limit:
            break

    return out[:limit]


_CYRILLIC = re.compile(r"[а-яё]", re.I)


def needs_refinement(term, items):
    """Нужно ли уточнять исходную выдачу. Возвращает (bool, причина для лога)."""
    if not items:
        return True, "исходный запрос ничего не дал"
    if matches_any(term, items):
        return False, "совпало сразу, поиск и LLM не нужны"
    if not looks_descriptive(term):
        # Кириллический запрос — это русское название, а не описание: SkyHook
        # по нему отдаёт случайную выдачу, и «доверять» ей нельзя.
        if _CYRILLIC.search(term or ""):
            return True, "кириллический запрос без совпадений — уточняем"
        return False, "сверить нечем, но запрос похож на название — доверяем исходной выдаче"
    return True, "описательный запрос, ищем в интернете"


async def _probe_terms(terms, probe, label):
    """Первый термин, который дал ХОТЬ ОДИН совпадающий элемент."""
    for i, t in enumerate(terms or [], start=1):
        if not _cmp_tokens(t):
            log(f"  {label} {i}] «{t}» — нет значимых слов, пропуск", level=2)
            continue
        try:
            items = await probe(t)
        except Exception as e:
            log_err(f"{label} {i}] «{t}» — проверка упала: "
                    f"{type(e).__name__}: {e or '(no message)'}")
            continue
        items = items or []
        if not items:
            log(f"  {label} {i}] «{t}» → 0 результатов", level=2)
            continue
        if matches_any(t, items):
            matched = filter_matching(t, items)
            log(f"  {label} {i}] «{t}» → совпало ({len(matched)} из {len(items)})", level=1)
            return t, (matched or items[:1])
        log(f"  {label} {i}] «{t}» → {len(items)} результат(ов), но ни один "
            f"не совпал по названию", level=1)
    return None, []


async def refine_term(term, *, search, probe, llm, label="[RULES]"):
    """Уточняет запрос: правила по выдаче поиска, LLM — только как фолбэк.

    search(term)          -> [{"title","url","content"}]
    probe(term)           -> [item, ...]     # поиск в базе своего arr
    llm(term, prefetched) -> ["Название 2026", ...]
    Возвращает (term, items, source) либо (None, [], "").
    """
    results = await search(term)
    if results:
        candidates = build_candidates(term, results)
        log(f"{label} «{term}» — кандидатов из поиска: {len(candidates)}: "
            f"{candidates}", level=1)
        used, items = await _probe_terms(candidates, probe, label)
        if used:
            return used, items, "RULES"
    else:
        log(f"[SEARCH] «{term}» — поиск пуст", level=2)

    variants = await llm(term, results or None)
    if variants:
        log(f"[LLM] «{term}» → {variants} (фолбэк после правил)", level=1)
        used, items = await _probe_terms(variants, probe, "[LLM")
        if used:
            return used, items, "LLM"
    else:
        log(f"[LLM] «{term}» — вариантов не предложила", level=2)

    return None, [], ""


# ---------------------------------------------------------------------------
# LLM: нормализация поискового запроса
# ---------------------------------------------------------------------------

# Фразы-маркеры рассуждений: строка, начинающаяся с них, — не название.
REASONING_PREFIXES = (
    "we need to", "we have", "we should", "we can",
    "the user", "the query", "user query", "user wants",
    "it's russian", "it is russian", "it's a ", "it is a ",
    "let me", "let's ", "i need to", "i think", "i'm not",
    "i am not", "i don't", "i do not",
    "could be", "maybe ", "possibly", "perhaps",
    "not sure", "unsure", "apparently",
    "answer:", "result:", "output:",
)

# Заглушки «ничего не найдено» — это не названия, их нельзя отправлять в апстрим.
PLACEHOLDERS = {
    "nothing", "none", "n/a", "na", "null", "nil", "unknown",
    "no result", "no results", "no match", "no matches",
    "not found", "not applicable", "undefined", "empty",
    "ничего", "нет", "не найдено", "не найдена", "неизвестно",
    "-", "—", "–", "?", "??", "...",
}

# Утечка промпта в ответ
PROMPT_LEAK_MARKERS = ("query:", "rules:", "titles:", "prompt:", "strict rules:")

# Признаки рефлексии внутри строки
REFLECTION_MARKERS = ("not sure", "i'm not aware", "i don't know",
                      "could be a ", "maybe they meant", "possibly they mean")


def _looks_like_garbage(s):
    if len(s) > 120:
        return True
    low = s.lower().strip()
    if low in PLACEHOLDERS:
        return True
    low = s.lower()
    if any(k in low for k in PROMPT_LEAK_MARKERS):
        return True
    if any(low.startswith(pref) for pref in REASONING_PREFIXES):
        return True
    if any(k in low for k in REFLECTION_MARKERS):
        return True
    if len(s.split()) > 12:
        return True
    return False


def extract_llm_text(data):
    """Достаёт текст ответа из разных форматов провайдеров.

    FreeLLMAPI проксирует десятки моделей, и не все кладут ответ в
    choices[0].message.content: часть отдаёт tool_calls, часть — legacy
    choices[0].text, часть — свой объект. Возвращает "" если текста нет.
    """
    if not isinstance(data, dict):
        return ""

    choices = data.get("choices") or []
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        msg = first.get("message") or {}
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
            for tc in (msg.get("tool_calls") or []):
                fn = (tc or {}).get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str) and args.strip():
                    return args.strip()
                if isinstance(args, (dict, list)) and args:
                    return json.dumps(args, ensure_ascii=False)
        text = first.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()

    for key in ("output", "response", "text", "content"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    return ""


def parse_llm_variants(raw, original_term, max_variants):
    """Разбирает ответ LLM в список вариантов названий.

    Сначала пробуем JSON (массив/объект/строка), если не вышло — построчно.
    Отбрасываем рассуждения, заглушки и обрубки исходного запроса.
    """
    if not raw:
        return []

    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()

    candidates = []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            candidates = [str(x) for x in parsed]
        elif isinstance(parsed, dict):
            for key in ("titles", "title", "variants", "results"):
                if key in parsed:
                    v = parsed[key]
                    candidates = [str(x) for x in v] if isinstance(v, list) else [str(v)]
                    break
        elif isinstance(parsed, str):
            candidates = [parsed]
    except Exception:
        candidates = text.splitlines()

    cleaned = []
    for c in candidates:
        s = c.strip()
        s = re.sub(r"^\s*(?:\d+[\.\)]|[-*•])\s*", "", s)
        s = s.strip().strip('"').strip("'").strip("«»").strip()
        if not s:
            continue
        if _looks_like_garbage(s):
            continue
        cleaned.append(s)

    # Отсев обрубков исходного запроса
    orig_nospace = re.sub(r"\s+", "", original_term.strip().lower())
    seen = set()
    filtered = []
    for s in cleaned:
        low = s.lower()
        if low == original_term.strip().lower():
            continue
        if low in seen:
            continue
        s_nospace = re.sub(r"\s+", "", low)
        if s_nospace and orig_nospace:
            if s_nospace == orig_nospace:
                continue
            if len(s_nospace) >= 4 and (orig_nospace.startswith(s_nospace)
                                        or orig_nospace.endswith(s_nospace)):
                continue
        seen.add(low)
        filtered.append(s)

    # Сначала латиница (апстримы её знают), потом остальное
    latin = [s for s in filtered if any("a" <= ch.lower() <= "z" for ch in s)]
    nonlatin = [s for s in filtered if not any("a" <= ch.lower() <= "z" for ch in s)]
    result = (latin + nonlatin)[:max_variants]

    if len(filtered) > 1:
        log(f"[LLM-SORT] было={filtered} стало={result}", level=2)

    return result


def is_meaningful_term(term):
    """Мусорные короткие запросы (1 символ, только пунктуация) в LLM не отправляем."""
    if not term:
        return False
    s = term.strip()
    if len(s) < 2:
        return False
    if not any(ch.isalpha() or ch.isdigit() for ch in s):
        return False
    return True


# Лимит шлюза (429) не лечится повтором: повтор — это второй сожжённый запрос
# в пул, из-за которого серия запросов из UI добивает все маршруты до нуля.
LLM_COOLDOWN = int(os.environ.get("LLM_COOLDOWN", "90"))
_llm_cooldown = {}                    # нормализованный термин -> время отказа

# Шлюз иногда оставляет один маршрут, который отвергает ЛЮБОЙ промпт по размеру
# («all 1 attempt(s) rejected as over the model's context/size limit») — даже
# 1 КБ. Тогда сокращать нечего: это поломка маршрута, а не наш длинный запрос.
LLM_BROKEN_COOLDOWN = int(os.environ.get("LLM_BROKEN_COOLDOWN", "60"))
_gateway_until = 0.0                  # до этого времени LLM не дёргаем вовсе
SMALL_PROMPT = 2500                   # символов: меньше — сокращать нечего


def _llm_cache_key(term):
    """Ключ кэша и cooldown: «сериал про  лесбиянок» == «сериал про лесбиянок»."""
    return " ".join((term or "").lower().split())


async def llm_resolve_term(session, term, cache, prompt_template, prefetched=None):
    """Спрашивает LLM оригинальные названия по поисковому запросу.

    prompt_template — строка с {term} и {max} (у сериалов и фильмов разные).
    Если поиск дал результаты — они добавляются в промпт как контекст.
    При любой ошибке/таймауте/мусоре возвращает [].
    """
    global _gateway_until

    if not term:
        return []

    if not is_meaningful_term(term):
        log(f"[LLM] «{term}» — мусорный/короткий запрос, пропуск", level=2)
        return []

    if time.time() < _gateway_until:
        log(f"[LLM] «{term}» — шлюз отвергает любой промпт, пробуем позже", level=2)
        return []

    key = _llm_cache_key(term)
    cool_ts = _llm_cooldown.get(key)
    if cool_ts and time.time() - cool_ts < LLM_COOLDOWN:
        left = int(LLM_COOLDOWN - (time.time() - cool_ts))
        log(f"[LLM] «{term}» — шлюз в лимите, пропуск ещё {left} с", level=2)
        return []

    cached = cache.get(key) or cache.get(term)
    if cached is not None:
        variants = cached.get("v", [])
        log(f"[LLM-CACHE] «{term}» → {variants} (из локального кэша)", level=1)
        return variants

    # 1) Поиск: либо уже полученный снаружи, либо свой
    search_results = list(prefetched or [])
    if search_results:
        log(f"[SEARCH] «{term}» — используем уже полученные результаты "
            f"({len(search_results)}), повторно не ищем", level=2)
    else:
        try:
            search_results = await search_via_freellmapi(session, term)
        except Exception as e:
            log_err(f"[SEARCH] ошибка при поиске: {type(e).__name__}: {e or '(no message)'}")

    # 2) Формируем промпт: если есть результаты поиска — добавляем их как контекст
    prompt = prompt_template.format(term=term, max=FREELMAPI_MAX_VARIANTS)
    if search_results:
        context_lines = ["\n\nРезультаты поиска в интернете:"]
        for i, r in enumerate(search_results, 1):
            context_lines.append(f"{i}. {r['title']}")
            if r['content']:
                # Обрезаем слишком длинные фрагменты, чтобы не раздувать промпт
                snippet = r['content'][:300].replace('\n', ' ')
                context_lines.append(f"   {snippet}")
        prompt += "\n".join(context_lines)
        prompt += "\n\nИспользуй эти результаты, чтобы определить оригинальное название сериала."
        log(f"[LLM] «{term}» — поиск дал {len(search_results)} результатов, "
            f"добавлены в промпт", level=1)

    payload = {
        "model": FREELMAPI_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "stop": ["\n\n"],
        # google_search оставлен на случай, если FreeLLMAPI выберет Gemini.
        # Для Tavily он не нужен, но не мешает.
        "tools": [
            {
                "type": "function",
                "function": {"name": "google_search"}
            }
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {FREELMAPI_KEY}",
    }

    routed_via = ""

    last_body = {"text": ""}

    async def _post(p, what):
        """POST в шлюз. Возвращает (status, data); при ошибке data=None."""
        nonlocal routed_via
        try:
            async with session.post(
                FREELMAPI_CHAT_URL, json=p, headers=headers,
                timeout=FREELMAPI_TIMEOUT,
            ) as r:
                routed_via = r.headers.get("X-Routed-Via", "") or routed_via
                if r.status != 200:
                    body = await r.read()
                    last_body["text"] = body[:400].decode("utf-8", errors="replace")
                    log_err(f"[LLM] {what}: HTTP {r.status} | {last_body['text'][:200]}")
                    return r.status, None
                return 200, await r.json()
        except Exception as e:
            log_err(f"[LLM] {what}: {type(e).__name__}: {e or '(no message)'}")
            return 0, None

    def _is_too_large(status):
        """Ответ, где шлюз сам говорит про размер контекста.

        413 — очевидный случай; но шлюз умеет вернуть и 429/502, внутри которого
        один из маршрутов отвалился именно по размеру («prompt too large for the
        model»), а остальные — по лимиту. Тогда сокращение промпта открывает
        как раз тот маршрут, что был жив.
        """
        if status == 413:
            return True
        txt = last_body["text"].lower()
        if status not in (429, 502):
            return False
        return ("too_large" in txt or "too large" in txt
                or ("context" in txt and "limit" in txt))

    retry_payload = dict(payload)
    retry_payload.pop("tools", None)
    retry_payload["temperature"] = 0.0

    status, data = await _post(payload, "запрос с tools")
    if data is None and _is_too_large(status) and len(prompt) < SMALL_PROMPT:
        _gateway_until = time.time() + LLM_BROKEN_COOLDOWN
        log_err(f"[LLM] «{term}» — маршрут шлюза отверг даже короткий промпт "
                f"({len(prompt)} симв.): сокращать нечего, LLM на паузе "
                f"{LLM_BROKEN_COOLDOWN} с")
        return []
    if data is None and _is_too_large(status):
        # 413/context_too_large: провайдер прямо просит уменьшить промпт.
        # Повторяем без сниппетов поиска и без tools — так запрос влезает.
        short_prompt = prompt_template.format(term=term, max=FREELMAPI_MAX_VARIANTS)
        short_payload = dict(retry_payload)
        short_payload["messages"] = [{"role": "user", "content": short_prompt}]
        log(f"[LLM] «{term}» — HTTP {status}: повтор с сокращённым промптом "
            f"(без сниппетов, {len(short_prompt)} симв.)", level=1)
        status, data = await _post(short_payload, "сокращённый промпт")
    if data is None and status in (400, 422):
        # Часть бесплатных роутеров отвечает 400 на само поле tools — вот тут
        # повтор без tools действительно помогает. На 429 он только жжёт пул.
        log(f"[LLM] «{term}» — HTTP {status} на tools, повтор без tools", level=1)
        status, data = await _post(retry_payload, "повтор без tools")
    if data is None:
        if status == 429:
            _llm_cooldown[key] = time.time()
            log_err(f"[LLM] «{term}» — шлюз в лимите (429), "
                    f"следующая попытка не раньше {LLM_COOLDOWN} с")
        else:
            log_err(f"[LLM] «{term}» — шлюз не ответил (статус {status}), пропуск")
        return []

    # Наблюдаемость: куда реально ушёл запрос
    if "google" in routed_via.lower():
        log(f"[LLM-SEARCH] «{term}» ушёл в {routed_via} — grounding активен", level=1)
    else:
        log(f"[LLM-SEARCH] «{term}» ушёл в {routed_via or 'unknown'} — "
            f"поиск не активен", level=2)

    raw = extract_llm_text(data)
    if raw.strip() in ("{}", "[]", "null", '""', "{ }"):
        raw = ""
    # Пустой ответ бесплатной модели — обычное дело (лимит, пустой content).
    # Один повтор без tools и с temperature=0 часто проходит.
    if not raw:
        model = data.get("model") if isinstance(data, dict) else "?"
        routed = data.get("_routed_via") if isinstance(data, dict) else "?"
        log(f"[LLM] Пустой ответ модели {model} (routed={routed}) — повтор без tools",
            level=1)
        st2, data2 = await _post(retry_payload, "повтор без tools (пустой ответ)")
        if data2 is None and st2 == 429:
            _llm_cooldown[key] = time.time()
        if data2 is not None:
            raw = extract_llm_text(data2)
            if raw.strip() in ("{}", "[]", "null", '""', "{ }"):
                raw = ""
            if raw:
                log(f"[LLM] повтор дал ответ: {raw!r}", level=1)

    if not raw:
        log_err(f"[LLM] «{term}» — модель не дала текста ни с первого раза, ни с повтора")
        return []

    log(f"[LLM-RAW] «{term}» -> {raw!r}", level=1)

    variants = parse_llm_variants(raw, term, FREELMAPI_MAX_VARIANTS)
    if variants:
        log(f"[LLM] «{term}» → {variants}", level=1)
    else:
        log(f"[LLM] «{term}» → (нет вариантов)", level=2)

    # Пустой ответ не кэшируем: бесплатная модель могла просто упереться в лимит.
    # Иначе один неудачный вызов «залипает» на TTL кэша (30 дней).
    if variants:
        cache[key] = {"v": variants, "ts": int(datetime.now().timestamp())}
        cache.save()

    return variants


# ---------------------------------------------------------------------------
# Ограничитель обращений к TMDb
# ---------------------------------------------------------------------------

class Throttle:
    """Не больше N одновременных обращений к TMDb плюс пауза перед каждым.

    Раньше ограничитель был только у sonarr, а radarr бил по TMDb всеми
    результатами поиска сразу — одним и тем же ключом на оба сервиса, из-за
    чего ловил 429 (а ошибку TMDb sonarr раньше запоминал навсегда).
    """

    def __init__(self, limit, delay=0.3):
        self.limit = limit
        self.delay = delay
        self._sem = None

    @property
    def sem(self):
        # семафор создаём при первом обращении: модуль импортируется до старта loop
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.limit)
        return self._sem

    async def __aenter__(self):
        await self.sem.acquire()
        if self.delay:
            await asyncio.sleep(self.delay)
        return self

    async def __aexit__(self, *exc_info):
        self.sem.release()
        return False
