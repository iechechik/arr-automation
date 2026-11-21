"""Автозапуск на телевизорах по появлению в сети.

Следит за адресами из конфига (/app/tvs.conf) и, когда телевизор появляется
в сети, выполняет для него свою команду:

    jellyfin   запустить приложение Jellyfin (поиск по названию)
    hdmi3      переключить на вход HDMI 3 (hdmi1 ... hdmi4)
    livetv     открыть эфир телевизора
    app:<id>   запустить приложение по id webOS (например app:com.webos.app.browser)
    none       ничего не делать

Адрес в конфиге — IP или имя в DNS. Имя резолвится во ВСЕ его адреса;
телевизор считается включённым, если отвечает любой из них.

Ошибки конфига не ломают работу остальных строк: строка пропускается с
предупреждением. Если команда валидна, но недоступна на этом телевизоре
(нет такого входа, нет приложения) — пишем ошибку и НИЧЕГО не делаем:
телевизор остаётся на том, что сам показал.
"""

import ipaddress
import json
import logging
import os
import socket
import subprocess
import threading
import time

from pywebostv.connection import WebOSClient
from pywebostv.controls import ApplicationControl

# --- Logging ---
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# --- Configuration ---
CONF_FILE = os.environ.get("TVS_CONF", "/app/tvs.conf")
TVS_RAW = os.environ.get("TVS", "").strip()
PING_INTERVAL = int(os.environ.get("PING_INTERVAL", "5"))
KEY_DIR = "/app/tv_key"
DEBUG_PING = os.environ.get("DEBUG_PING", "false").lower() == "true"
JELLYFIN_MATCH = os.environ.get("JELLYFIN_MATCH", "jellyfin").lower()

# Известные входы: команда hdmiN превращается в приложение webOS.
HDMI_MAX = 4
LIVE_TV_ID = "com.webos.app.livetv"

if not DEBUG_PING:
    logger.setLevel(logging.INFO)
    logging.getLogger().setLevel(logging.INFO)

_launching = set()
_launch_lock = threading.Lock()


# --------------------------------------------------------------- команды
def parse_command(raw: str):
    """Строка команды → (вид, значение). Непонятное → (None, подсказка).

    Разбор нежен: 'HDMI 3', 'hdmi-3', 'Hdmi3' — одно и то же.
    """
    text = (raw or "").strip()
    flat = text.lower().replace(" ", "").replace("-", "").replace("_", "")

    if not flat:
        return None, "пустая команда"
    if flat in ("none", "off", "nothing", "ничего"):
        return ("none", None), None
    if flat in ("jellyfin", "jelly"):
        return ("jellyfin", None), None
    if flat in ("livetv", "live", "tv", "эфир"):
        return ("app", LIVE_TV_ID), None

    if flat.startswith("hdmi"):
        num = flat[4:]
        if num.isdigit() and 1 <= int(num) <= HDMI_MAX:
            return ("input", f"HDMI_{int(num)}"), None
        return None, f"нет такого входа '{text}' (есть hdmi1 ... hdmi{HDMI_MAX})"

    if text.lower().startswith("app:"):
        app_id = text.split(":", 1)[1].strip()
        if app_id:
            return ("app", app_id), None
        return None, "после app: нужен id приложения"

    return None, f"непонятная команда '{text}'"


def split_entry(line: str):
    """'адрес = команда' или 'адрес -> команда' → (адрес, команда)."""
    for sep in ("->", "="):
        if sep in line:
            left, right = line.split(sep, 1)
            return left.strip(), right.strip()
    return None, None


def resolve_host(host: str):
    """IP → он сам; имя → все его IPv4-адреса. Пусто — имя не резолвится."""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    try:
        info = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError as exc:
        logger.warning("не смог разобрать имя %s: %s", host, exc)
        return []
    return sorted({item[4][0] for item in info})


def load_config(path: str):
    """Читает конфиг. Возвращает список телевизоров и число плохих строк."""
    tvs = []
    bad = 0
    with open(path, "r", encoding="utf-8") as f:
        for num, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            host, cmd_raw = split_entry(line)
            if not host:
                logger.warning("строка %d: нет разделителя '=' или '->': %r — пропускаю",
                               num, line)
                bad += 1
                continue
            cmd, problem = parse_command(cmd_raw)
            if cmd is None:
                logger.warning("строка %d (%s): %s — пропускаю", num, host, problem)
                bad += 1
                continue
            ips = resolve_host(host)
            if not ips:
                logger.warning("строка %d: адрес %s не резолвится — пропускаю", num, host)
                bad += 1
                continue
            tvs.append({
                "name": host,
                "host": host,
                "ips": ips,
                "cmd": cmd[0],
                "arg": cmd[1],
            })
            logger.info("конфиг: %s (%s) → %s", host, ", ".join(ips), cmd_raw)
    return tvs, bad


def tvs_from_env(raw: str):
    """Старый способ: TVS=имя=адрес,... — всем jellyfin."""
    tvs = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" in entry:
            name, host = entry.split("=", 1)
            name, host = name.strip(), host.strip()
        else:
            name = host = entry
        ips = resolve_host(host)
        if not ips:
            logger.warning("TVS: адрес %s не резолвится — пропускаю", host)
            continue
        tvs.append({"name": name, "host": host, "ips": ips,
                    "cmd": "jellyfin", "arg": None})
        logger.info("окружение: %s (%s) → jellyfin", name, ", ".join(ips))
    return tvs


# --- Ping ---
def ping(ip: str) -> bool:
    result = subprocess.run(
        ["ping", "-c", "1", "-W", "1", ip],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ok = result.returncode == 0
    if DEBUG_PING:
        logger.debug("Ping %s -> %s", ip, "OK" if ok else "FAIL")
    return ok


# --- Key storage (per-TV) ---
def _safe(tv: dict) -> str:
    return tv["name"].replace("/", "_").replace(" ", "_").replace(":", "_")


def key_file_for(tv: dict) -> str:
    return os.path.join(KEY_DIR, f"{_safe(tv)}_client_key.json")


def id_cache_for(tv: dict, suffix: str = "jellyfin_id") -> str:
    return os.path.join(KEY_DIR, f"{_safe(tv)}_{suffix}.txt")


def load_store(tv: dict) -> dict:
    path = key_file_for(tv)
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            logger.warning("[%s] Could not read key file, will re-pair", tv["name"])
    return {}


def save_store(tv: dict, store: dict) -> None:
    os.makedirs(KEY_DIR, exist_ok=True)
    path = key_file_for(tv)
    with open(path, "w") as f:
        json.dump(store, f)
    logger.info("[%s] Client key saved to %s", tv["name"], path)


# --- Подключение ---
def connect_tv(tv: dict):
    """Подключается и регистрируется. Возвращает (client, app) или (None, None)."""
    store = load_store(tv)
    client = WebOSClient(tv["host"])
    logger.info("[%s] Connecting to TV at %s ...", tv["name"], tv["host"])
    try:
        client.connect()
    except Exception as e:  # noqa: BLE001
        logger.error("[%s] Failed to connect: %s", tv["name"], e)
        return None, None
    try:
        for status in client.register(store):
            if status == WebOSClient.PROMPTED:
                logger.warning("[%s] *** ACCEPT THE CONNECTION PROMPT ON YOUR TV ***", tv["name"])
            elif status == WebOSClient.REGISTERED:
                logger.info("[%s] Registration OK", tv["name"])
                break
    except Exception as e:  # noqa: BLE001
        logger.error("[%s] Registration failed: %s", tv["name"], e)
        return None, None
    save_store(tv, store)
    return client, ApplicationControl(client)


# --- Действия ---
def find_jellyfin(app, tv: dict):
    """Приложение Jellyfin: кэш → список приложений. None, если не найдено."""
    cache_path = id_cache_for(tv)
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r") as f:
                cached = f.read().strip()
            if cached:
                logger.info("[%s] Using cached Jellyfin id: %s", tv["name"], cached)
                return cached
        except OSError:
            pass
    try:
        apps = app.list_apps()
    except Exception as e:  # noqa: BLE001
        logger.error("[%s] Failed to list apps: %s", tv["name"], e)
        return None
    for a in apps:
        title = (a.get("title") or "").lower()
        app_id = (a.get("id") or "").lower()
        if JELLYFIN_MATCH in title or JELLYFIN_MATCH in app_id:
            try:
                os.makedirs(KEY_DIR, exist_ok=True)
                with open(cache_path, "w") as f:
                    f.write(a["id"])
                logger.info("[%s] Cached Jellyfin id: %s", tv["name"], a["id"])
            except OSError as e:  # noqa: BLE001
                logger.warning("[%s] Could not save id cache: %s", tv["name"], e)
            return a["id"]
    return None


def list_inputs(app, tv: dict):
    """Список входов телевизора: {'HDMI_1', 'com.webos.app.hdmi1', ...} или None."""
    try:
        res = app.request("ssap://tv/getExternalInputList", {}, block=True, timeout=20)
    except Exception as e:  # noqa: BLE001
        logger.warning("[%s] Could not ask for input list: %s", tv["name"], e)
        return None
    devices = (res or {}).get("devices") or []
    ids = set()
    for d in devices:
        if d.get("id"):
            ids.add(d["id"])
        if d.get("appId"):
            ids.add(d["appId"])
    return ids or None


def apply_command(tv: dict) -> bool:
    """Выполняет команду телевизора. True — сделано или сознательно пропущено."""
    cmd, arg = tv["cmd"], tv["arg"]
    if cmd == "none":
        logger.info("[%s] Команда none — ничего не делаю", tv["name"])
        return True

    client, app = connect_tv(tv)
    if app is None:
        return False

    if cmd == "input":
        known = list_inputs(app, tv)
        app_id = "com.webos.app." + arg.lower().replace("_", "")   # HDMI_3 → hdmi3
        if known is not None and arg not in known and app_id not in known:
            logger.error("[%s] Входа %s у этого телевизора нет. Доступны: %s — ничего не делаю",
                         tv["name"], arg,
                         ", ".join(sorted(x for x in known if x.startswith("HDMI"))) or "нет входов")
            return False
        logger.info("[%s] Переключаю на вход %s", tv["name"], arg)
        try:
            app.launch({"id": app_id})
            logger.info("[%s] Вход %s установлен", tv["name"], arg)
            return True
        except Exception as e:  # noqa: BLE001
            logger.error("[%s] Не смог переключить на %s: %s", tv["name"], arg, e)
            return False

    if cmd == "app":
        logger.info("[%s] Запускаю приложение %s", tv["name"], arg)
        try:
            app.launch({"id": arg})
            logger.info("[%s] Приложение запущено: %s", tv["name"], arg)
            return True
        except Exception as e:  # noqa: BLE001
            logger.error("[%s] Не смог запустить %s: %s", tv["name"], arg, e)
            return False

    # jellyfin
    jellyfin_id = find_jellyfin(app, tv)
    if not jellyfin_id:
        logger.error("[%s] Jellyfin не найден среди приложений — ничего не делаю", tv["name"])
        return False
    try:
        app.launch({"id": jellyfin_id})
        logger.info("[%s] Jellyfin launched (%s)", tv["name"], jellyfin_id)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[%s] Кэш не сработал (%s) — полный поиск", tv["name"], e)
        try:
            os.remove(id_cache_for(tv))
        except OSError:
            pass
        jellyfin_id = find_jellyfin(app, tv)
        if not jellyfin_id:
            logger.error("[%s] Jellyfin не найден — ничего не делаю", tv["name"])
            return False
        app.launch({"id": jellyfin_id})
        logger.info("[%s] Jellyfin launched after rescan (%s)", tv["name"], jellyfin_id)
        return True


def launch_async(tv: dict) -> None:
    """Запускает apply_command в потоке, по одному запуску на телевизор."""
    name = tv["name"]
    with _launch_lock:
        if name in _launching:
            logger.info("[%s] Launch already in progress — skip", name)
            return
        _launching.add(name)

    def worker() -> None:
        try:
            time.sleep(1)          # даём webOS подняться после включения
            apply_command(tv)
        except Exception as e:     # поток не должен умирать молча
            logger.exception("[%s] Unexpected launch error: %s", name, e)
        finally:
            with _launch_lock:
                _launching.discard(name)

    threading.Thread(target=worker, name=f"launch-{name}", daemon=True).start()


# --- Main ---
def main() -> None:
    logger.info("=== TV launcher started ===")

    tvs = []
    if os.path.exists(CONF_FILE):
        try:
            tvs, bad = load_config(CONF_FILE)
            logger.info("Конфиг %s: телевизоров %d, пропущено строк %d",
                        CONF_FILE, len(tvs), bad)
        except OSError as e:  # noqa: BLE001
            logger.error("Не смог прочитать %s: %s", CONF_FILE, e)
    else:
        logger.info("Конфига %s нет — беру список из переменной TVS", CONF_FILE)

    if not tvs and TVS_RAW:
        tvs = tvs_from_env(TVS_RAW)

    if not tvs:
        raise ValueError("Нет ни одного телевизора: проверьте %s или TVS" % CONF_FILE)

    logger.info("PING_INTERVAL=%ds  DEBUG_PING=%s  JELLYFIN_MATCH=%r",
                PING_INTERVAL, DEBUG_PING, JELLYFIN_MATCH)
    for t in tvs:
        logger.info("  %-24s %-18s → %s%s", t["name"], ",".join(t["ips"]),
                    t["cmd"], "" if t["arg"] is None else ":" + t["arg"])

    online_state = {t["name"]: False for t in tvs}

    while True:
        try:
            for tv in tvs:
                name = tv["name"]
                was_online = online_state[name]
                is_online = any(ping(ip) for ip in tv["ips"])

                if is_online and not was_online:
                    logger.info("[%s] TV came online", name)
                    launch_async(tv)
                elif not is_online and was_online:
                    logger.info("[%s] TV went offline", name)

                online_state[name] = is_online

            time.sleep(PING_INTERVAL)

        except KeyboardInterrupt:
            logger.info("Shutting down ...")
            break
        except Exception as e:  # noqa: BLE001
            logger.exception("Unexpected error in main loop: %s", e)
            time.sleep(PING_INTERVAL)


if __name__ == "__main__":
    main()
