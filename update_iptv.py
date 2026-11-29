#!/usr/bin/env python3
"""
Собирает один плейлист для OTTPlayer из открытых источников (iptv-org)
и оставляет только каналы, которые реально отдают видео.

Отличия от черновика:
  * рабочие ссылки на источники (в черновике были обрезаны до "https://github.io");
  * для HLS (.m3u8) проверяется не только HTTP 200, а весь путь:
    master-плейлист -> вариант качества -> медиа-плейлист -> первые байты сегмента;
  * учитываются #EXTVLCOPT (User-Agent / Referer), без них часть каналов отвечает 403;
  * повторная попытка для каналов, не ответивших с первого раза;
  * защита от "пустого" плейлиста: если рабочих каналов подозрительно мало
    (упал источник, сбой сети), старый файл не перезаписывается;
  * отчёт report.md: сколько найдено, сколько живых, что отвалилось.

Запуск:  pip install aiohttp && python update_iptv.py
Настройки — в config.json рядом со скриптом (необязательно).
"""
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import aiohttp

BASE = Path(__file__).resolve().parent

DEFAULT_CONFIG = {
    # Только открытые легальные источники. Можно добавить свои ссылки на .m3u.
    # Все источники бесплатные и открытые.
    # lang "ru" — канал попадает в папку «На русском», иначе в «Остальные».
    # lang_by_group — язык по группе источника (у Free-TV группы — это страны).
    "sources": [
        {"url": "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8",
         "lang": "other", "lang_by_group": {"Russia": "ru", "Belarus": "ru"},
         "only_groups": ["Russia", "Belarus", "UK", "USA", "News", "Canada", "Australia", "Ireland"]},
        {"url": "https://iptv-org.github.io/iptv/languages/rus.m3u", "lang": "ru"},
        {"url": "https://iptv-org.github.io/iptv/countries/ru.m3u", "lang": "ru"},
        {"url": "https://iptv-org.github.io/iptv/languages/eng.m3u", "lang": "other"},
    ],
    "output": "playlist.m3u",
    # Закреплённые каналы: всегда первыми в «На русском», в этом порядке.
    # ids — tvg-id без части после "@". Если ни одна ссылка не прошла проверку,
    # канал всё равно добавляется (до 2 ссылок), когда отказ похож на гео-блок
    # или перегрузку сервера: из России или с другого провайдера он может открыться.
    "pinned": [
        {"name": "Первый канал", "ids": ["channelone.ru"]},
        {"name": "Первый канал Евразия", "ids": ["channeloneeurasia.kz"]},
        {"name": "Первый канал СНГ", "ids": ["channelonecis.ru"]},
        {"name": "ТНТ", "ids": ["tnt.ru"]},
        {"name": "СТС", "ids": ["sts.ru"]},
        {"name": "Пятница!", "ids": ["friday.ru", "pyatnitsa.ru"]},
        {"name": "Суббота!", "ids": ["subbota.ru"]},
        {"name": "Евроспорт 1", "ids": ["eurosport1.fr"], "variant": "russia"},
        {"name": "Евроспорт 2", "ids": ["eurosport2.fr"], "variant": "russia"},
        {"name": "Fox", "ids": ["fox.ru"]},
        {"name": "Fox Life", "ids": ["foxlife.ru"]},
        {"name": "Da Vinci", "ids": ["davinci.ru"]},
    ],
    "pinned_soft_fail": ["HTTP 403", "таймаут", "ошибка соединения", "медленно", "долго", "HTTP 5"],
    "main_langs": ["ru"],
    "group_main": "На русском",
    "group_other": "Остальные",
    "dedupe": True,                    # один канал = одна строка (лучшее качество)
    "max_startup_seconds": 8,          # дольше — канал «долго грузится»
    "min_speed_ratio": 1.5,            # сегмент должен качаться в 1.5 раза быстрее, чем длится
    "max_segment_bytes": 3_000_000,    # сколько байт сегмента качать для замера
    "report": "report.md",
    "timeout": 12,           # секунд на один запрос
    "concurrency": 40,       # одновременных проверок
    "retries": 1,            # повторных попыток для упавших
    "min_channels": 30,      # меньше — значит что-то сломалось, файл не трогаем
    "min_ratio_vs_previous": 0.5,  # и не меньше половины от прошлого запуска
    "include_groups": [],    # например ["News", "Movies"]; пусто = все
    "exclude_groups": ["XXX", "Adult"],
    "drop_geo_blocked": True,  # каналы с пометкой [Geo-blocked] обычно не открываются на ТВ
    "exclude_name_regex": "",  # например "(?i)radio"
    "epg_url": "",           # ссылка на телепрограмму XMLTV, если есть
}

DEFAULT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15")


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    path = BASE / "config.json"
    if path.exists():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    return cfg


# ---------- разбор M3U ----------

# Порядок и русские названия групп в OTTPlayer
GROUPS_RU = [
    ("General", "Общие"), ("News", "Новости"), ("Movies", "Кино"), ("Series", "Сериалы"),
    ("Kids", "Детские"), ("Animation", "Мультфильмы"), ("Family", "Семейные"),
    ("Sports", "Спорт"), ("Documentary", "Познавательные"), ("Science", "Познавательные"),
    ("Education", "Познавательные"), ("Travel", "Путешествия"), ("Outdoor", "Путешествия"),
    ("Entertainment", "Развлекательные"), ("Comedy", "Юмор"), ("Music", "Музыка"),
    ("Classic", "Ретро"), ("Culture", "Культура"), ("Lifestyle", "Стиль жизни"),
    ("Cooking", "Кулинария"), ("Auto", "Авто"), ("Business", "Бизнес"), ("Weather", "Погода"),
    ("Relax", "Релакс"), ("Legislative", "Власть"), ("Religious", "Религия"),
    ("Shop", "Магазины"), ("Undefined", "Разное"), ("", "Разное"),
]
GROUP_MAP = {en.lower(): ru for en, ru in GROUPS_RU}
GROUP_ORDER = {}
for _en, _ru in GROUPS_RU:
    GROUP_ORDER.setdefault(_ru, len(GROUP_ORDER))

QUALITY_RE = re.compile(r"\((\d{3,4})[pi]\)")
CYR_RE = re.compile("[\u0400-\u04ff]")
CIRCLED_RE = re.compile("[\u24b6-\u24e9]")
TAG_RE = re.compile(r"\s*(\(\d{3,4}[pi]\)|\[[^\]]*\])")

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


class Channel:
    __slots__ = ("extinf", "opts", "url", "name", "group", "headers", "reason",
                 "lang", "attrs", "quality", "geo", "group_ru", "key", "speed", "chno", "variant", "pinned")

    def __init__(self, extinf, opts, url, lang=""):
        self.extinf = extinf
        self.opts = opts
        self.url = url
        self.name = extinf.rsplit(",", 1)[-1].strip()
        attrs = dict(ATTR_RE.findall(extinf.rsplit(",", 1)[0]))
        self.attrs = attrs
        self.group = attrs.get("group-title", "")
        self.lang = lang
        m = QUALITY_RE.search(self.name)
        self.quality = int(m.group(1)) if m else 0
        self.geo = "[geo-blocked]" in self.name.lower()
        first = self.group.split(";")[0].strip().lower()
        self.group_ru = GROUP_MAP.get(first, "Разное")
        self.speed = 0.0
        self.pinned = -1
        try:
            self.chno = int(attrs.get("tvg-chno", "") or 9999)
        except ValueError:
            self.chno = 9999
        clean = CIRCLED_RE.sub("", TAG_RE.sub("", self.name)).strip() or self.name
        self.name = clean
        full_id = attrs.get("tvg-id", "").lower()
        self.variant = full_id.split("@")[1] if "@" in full_id else ""
        tid = full_id.split("@")[0]
        self.key = tid or re.sub(r"\W+", "", clean.lower())
        self.headers = {"User-Agent": DEFAULT_UA}
        for o in opts:
            low = o.lower()
            if low.startswith("#extvlcopt:http-user-agent="):
                self.headers["User-Agent"] = o.split("=", 1)[1].strip()
            elif low.startswith("#extvlcopt:http-referrer="):
                self.headers["Referer"] = o.split("=", 1)[1].strip()
        self.reason = ""

    def to_m3u(self):
        parts = ["#EXTINF:-1"]
        for k in ("tvg-id", "tvg-name", "tvg-logo"):
            if self.attrs.get(k):
                parts.append(f'{k}="{self.attrs[k]}"')
        parts.append(f'group-title="{self.group_ru}"')  # group_ru задаётся в main()
        extinf = " ".join(parts) + "," + self.name
        # #EXTGRP дублирует group-title: часть плееров читает только его
        return "\n".join([extinf, f"#EXTGRP:{self.group_ru}", *self.opts, self.url])


def parse_m3u(text, lang=""):
    channels, extinf, opts = [], None, []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            extinf, opts = line, []
        elif line.startswith("#EXTVLCOPT") or line.startswith("#KODIPROP"):
            if extinf:
                opts.append(line)
        elif line.startswith("#"):
            continue
        elif extinf and line.startswith("http"):
            channels.append(Channel(extinf, opts, line, lang))
            extinf, opts = None, []
    return channels


def keep(ch, cfg):
    groups = [g.strip().lower() for g in ch.group.split(";") if g.strip()]
    if cfg["include_groups"]:
        wanted = {g.lower() for g in cfg["include_groups"]}
        if not wanted.intersection(groups):
            return False
    banned = {g.lower() for g in cfg["exclude_groups"]}
    if banned.intersection(groups):
        return False
    if cfg["drop_geo_blocked"] and ch.geo:
        return False
    if cfg["exclude_name_regex"] and re.search(cfg["exclude_name_regex"], ch.name):
        return False
    return True


# ---------- проверка потоков ----------
#
# Канал считается рабочим, только если:
#   1) плейлист и видеосегмент реально скачиваются;
#   2) в потоке есть звуковая дорожка (по CODECS, EXT-X-MEDIA или по самому сегменту);
#   3) сегмент скачивается заметно быстрее, чем длится (иначе на ТВ будет буферизация);
#   4) от первого запроса до первого сегмента проходит не больше max_startup_seconds.

AUDIO_CODECS = ("mp4a", "ac-3", "ec-3", "opus", "mp3", "aac", "dts", "flac")
TS_AUDIO_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x8A}
TS_AUDIO_DESCR = {0x6A, 0x7A, 0x7B, 0x7C}  # AC-3, E-AC-3, DTS, AAC в private stream


class Check:
    """Состояние одной проверки канала."""

    def __init__(self, session, headers, cfg):
        self.session, self.headers, self.cfg = session, headers, cfg
        self.started = time.monotonic()
        self.codecs = None        # строка CODECS из master-плейлиста
        self.audio_group = False  # есть отдельная аудиодорожка EXT-X-MEDIA
        self.bandwidth = 0
        self.speed = 0.0          # во сколько раз быстрее реального времени

    async def get(self, url, limit=None):
        left = self.cfg["timeout"] - (time.monotonic() - self.started) + 2
        t = aiohttp.ClientTimeout(total=max(left, 2), sock_connect=6)
        async with self.session.get(url, headers=self.headers, timeout=t, allow_redirects=True) as r:
            data = await r.content.read(limit) if limit else await r.read()
            return r.status, r.headers.get("Content-Type", ""), data, str(r.url), r.headers.get("Content-Length")


async def get(session, url, headers, timeout, limit=None):
    t = aiohttp.ClientTimeout(total=timeout)
    async with session.get(url, headers=headers, timeout=t, allow_redirects=True) as r:
        data = await r.content.read(limit) if limit else await r.read()
        return r.status, r.headers.get("Content-Type", ""), data, str(r.url)


def parse_attr_list(line):
    return dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1])) if ":" in line else {}


def pick_variant(text, base_url):
    """Первый вариант качества (с него начинает плеер) и его атрибуты."""
    lines = [l.strip() for l in text.splitlines()]
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-STREAM-INF"):
            attrs = {k: v.strip('"') for k, v in parse_attr_list(l).items()}
            for nxt in lines[i + 1:]:
                if nxt and not nxt.startswith("#"):
                    return urljoin(base_url, nxt), attrs
    return None, {}


def last_segment(text, base_url):
    """Последний (самый свежий) сегмент, его длительность и init-сегмент fMP4."""
    lines = [l.strip() for l in text.splitlines()]
    seg, dur, init = None, 0.0, None
    cur = 0.0
    for l in lines:
        if l.startswith("#EXTINF:"):
            try:
                cur = float(l[8:].split(",")[0])
            except ValueError:
                cur = 0.0
        elif l.startswith("#EXT-X-MAP"):
            uri = parse_attr_list(l).get("URI", "").strip('"')
            if uri:
                init = urljoin(base_url, uri)
        elif l and not l.startswith("#"):
            seg, dur = urljoin(base_url, l), cur
    return seg, dur, init


def ts_has_audio(data):
    """True/False — есть ли звук по таблицам MPEG-TS; None — не удалось понять."""
    start = data.find(b"\x47")
    pmt_pids, found_pmt = set(), False
    i = start
    while 0 <= i and i + 188 <= len(data):
        if data[i] != 0x47:
            j = data.find(b"\x47", i + 1)
            if j < 0:
                break
            i = j
            continue
        pkt = data[i:i + 188]
        i += 188
        pusi = pkt[1] & 0x40
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        afc = (pkt[3] >> 4) & 3
        off = 4
        if afc in (2, 3):
            off += 1 + pkt[4]
        if afc == 2 or off >= 188 or not pusi:
            continue
        off += 1 + pkt[off]  # pointer field
        if off + 3 > 188:
            continue
        table = pkt[off]
        sec_len = ((pkt[off + 1] & 0x0F) << 8) | pkt[off + 2]
        sec = pkt[off:off + 3 + sec_len]
        if pid == 0 and table == 0x00:
            for k in range(8, len(sec) - 4, 4):
                if (sec[k] << 8 | sec[k + 1]) != 0:
                    pmt_pids.add(((sec[k + 2] & 0x1F) << 8) | sec[k + 3])
        elif pid in pmt_pids and table == 0x02 and len(sec) > 12:
            found_pmt = True
            pil = ((sec[10] & 0x0F) << 8) | sec[11]
            k = 12 + pil
            while k + 5 <= len(sec) - 4:
                stype = sec[k]
                es_len = ((sec[k + 3] & 0x0F) << 8) | sec[k + 4]
                if stype in TS_AUDIO_TYPES:
                    return True
                if stype == 0x06:
                    d = k + 5
                    while d + 2 <= k + 5 + es_len:
                        tag, ln = sec[d], sec[d + 1]
                        body = sec[d + 2:d + 2 + ln]
                        if tag in TS_AUDIO_DESCR or tag == 0x0A:  # 0x0A — язык звуковой дорожки
                            return True
                        if tag == 0x05 and body[:4] in (b"AC-3", b"EAC3", b"DTS1", b"DTS2", b"Opus"):
                            return True
                        d += 2 + ln
                k += 5 + es_len
    return False if found_pmt else None


def mp4_has_audio(data):
    if b"moov" not in data and b"moof" not in data:
        return None
    return any(tag in data for tag in (b"mp4a", b"ac-3", b"ec-3", b"Opus", b"fLaC", b"soun"))


async def check_hls(c, text, base_url, depth=0):
    if depth > 3:
        return False, "слишком много вложенных плейлистов"
    if "#EXT-X-STREAM-INF" in text:
        variant, attrs = pick_variant(text, base_url)
        if not variant:
            return False, "пустой master-плейлист"
        c.codecs = attrs.get("CODECS") or c.codecs
        c.bandwidth = int(attrs.get("BANDWIDTH", "0") or 0) or c.bandwidth
        if attrs.get("AUDIO") and f'GROUP-ID="{attrs["AUDIO"]}"' in text and "TYPE=AUDIO" in text:
            c.audio_group = True
        st, _, data, final, _ = await c.get(variant, 300_000)
        if st != 200:
            return False, f"вариант качества: HTTP {st}"
        return await check_hls(c, data.decode("utf-8", "ignore"), final, depth + 1)

    seg, dur, init = last_segment(text, base_url)
    if not seg:
        return False, "в плейлисте нет сегментов"
    if seg.split("?")[0].endswith((".m3u8", ".m3u")):
        st, _, data, final, _ = await c.get(seg, 300_000)
        if st != 200:
            return False, f"вложенный плейлист: HTTP {st}"
        return await check_hls(c, data.decode("utf-8", "ignore"), final, depth + 1)

    # звук по описанию потока
    audio = None
    if c.audio_group:
        audio = True
    elif c.codecs:
        audio = any(a in c.codecs.lower() for a in AUDIO_CODECS)

    # скачиваем сегмент и меряем скорость
    limit = c.cfg["max_segment_bytes"]
    t0 = time.monotonic()
    st, _, data, _, clen = await c.get(seg, limit)
    elapsed = max(time.monotonic() - t0, 0.01)
    if st not in (200, 206) or len(data) < 188:
        return False, f"сегмент: HTTP {st}" if st not in (200, 206) else "сегмент пустой"
    if time.monotonic() - c.started > c.cfg["max_startup_seconds"]:
        return False, "долго запускается"

    rate = len(data) * 8 / elapsed  # бит/с
    need = 0
    if dur > 0 and clen and clen.isdigit():
        need = int(clen) * 8 / dur
    elif c.bandwidth:
        need = c.bandwidth
    if need and len(data) > 100_000:
        c.speed = rate / need
        if c.speed < c.cfg["min_speed_ratio"]:
            return False, "медленно грузится (будет буферизация)"

    if audio is None:
        audio = ts_has_audio(data) if data[:1] == b"\x47" or b"\x47" in data[:400] else None
        if audio is None and init:
            try:
                ist, _, idata, _, _ = await c.get(init, 200_000)
                if ist == 200:
                    audio = mp4_has_audio(idata)
            except Exception:  # noqa: BLE001
                pass
        if audio is None:
            audio = mp4_has_audio(data)
    if audio is False:
        return False, "нет звука"
    return True, ""


async def check_channel(session, ch, cfg):
    c = Check(session, ch.headers, cfg)
    try:
        path = ch.url.split("?")[0].lower()
        if path.endswith(".mpd"):
            return False, "формат DASH (.mpd) не поддерживается на Apple TV"
        if any(h in ch.url for h in ("youtube.com", "youtu.be", "twitch.tv")):
            return False, "ссылка на YouTube/Twitch, не прямой поток"
        st, ctype, data, final, _ = await c.get(ch.url, 300_000)
        if st != 200:
            return False, f"HTTP {st}"
        head = data[:7].decode("latin-1", "ignore")
        if head.startswith("#EXTM3U") or "mpegurl" in ctype.lower():
            ok, reason = await check_hls(c, data.decode("utf-8", "ignore"), final)
            ch.speed = c.speed
            return ok, reason
        if "text/html" in ctype.lower():
            return False, "вместо видео отдаётся веб-страница"
        if len(data) < 188:
            return False, "поток пустой"
        if ts_has_audio(data) is False:
            return False, "нет звука"
        return True, ""
    except asyncio.TimeoutError:
        return False, "таймаут"
    except aiohttp.ClientError as e:
        return False, f"ошибка соединения ({type(e).__name__})"
    except Exception as e:  # noqa: BLE001
        return False, f"ошибка: {type(e).__name__}"


async def check_all(session, channels, cfg):
    sem = asyncio.Semaphore(cfg["concurrency"])

    async def one(ch):
        async with sem:
            ok, reason = await check_channel(session, ch, cfg)
            ch.reason = reason
            return ok

    def network_fail(c):
        return c.reason == "таймаут" or c.reason.startswith(("ошибка соединения", "HTTP 5"))

    results = await asyncio.gather(*(one(c) for c in channels))
    alive = [c for c, ok in zip(channels, results) if ok]
    dead = [c for c, ok in zip(channels, results) if not ok]
    # повторяем только сетевые сбои: "нет звука" или 404 от повтора не исправятся
    for _ in range(cfg["retries"]):
        retry = [c for c in dead if network_fail(c)]
        if not retry:
            break
        rest = [c for c in dead if not network_fail(c)]
        await asyncio.sleep(5)
        res = await asyncio.gather(*(one(c) for c in retry))
        alive += [c for c, ok in zip(retry, res) if ok]
        dead = rest + [c for c, ok in zip(retry, res) if not ok]
    return alive, dead


# ---------- главный сценарий ----------

STATE = BASE / "state.json"


def previous_count(path):
    # сколько каналов было в основном плейлисте в прошлый раз
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8")).get("main_count", 0)
    return 0


async def main():
    cfg = load_config()
    started = time.time()
    out_path = BASE / cfg["output"]

    connector = aiohttp.TCPConnector(limit=cfg["concurrency"] * 2, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. Источники
        channels, seen, src_stats = [], set(), []
        for item in cfg["sources"]:
            src = item["url"] if isinstance(item, dict) else item
            lang = item.get("lang", "") if isinstance(item, dict) else ""
            try:
                st, _, data, _ = await get(session, src, {"User-Agent": DEFAULT_UA}, 30)
                items = parse_m3u(data.decode("utf-8", "ignore"), lang) if st == 200 else []
                if isinstance(item, dict):
                    by_group = item.get("lang_by_group", {})
                    only = set(item.get("only_groups", []))
                    if only:
                        items = [c for c in items if c.group in only]
                    for c in items:
                        c.lang = by_group.get(c.group, c.lang)
            except Exception as e:  # noqa: BLE001
                st, items = type(e).__name__, []
            src_stats.append((src, st, len(items)))
            for ch in items:
                if ch.url not in seen and keep(ch, cfg):
                    seen.add(ch.url)
                    channels.append(ch)
        print(f"Источники: {[(s, n) for s, _, n in src_stats]}")
        print(f"Уникальных каналов после фильтров: {len(channels)}. Проверяю...")

        # 2. Проверка
        alive, dead = await check_all(session, channels, cfg)

    print(f"Рабочих: {len(alive)}, нерабочих: {len(dead)}")

    # Закреплённые каналы
    pinned_out, pin_status = [], []
    for idx, pin in enumerate(cfg.get("pinned", [])):
        ids = set(pin["ids"])
        match = lambda c: c.key in ids and (not pin.get("variant") or c.variant == pin["variant"])
        ok = sorted([c for c in alive if match(c)], key=lambda c: (-c.quality, -c.speed))
        bad = [c for c in dead if match(c)
               and any(c.reason.startswith(x) for x in cfg["pinned_soft_fail"])]
        if ok:
            chosen, status = ok[:1], "работает"
        elif bad:
            chosen, status = bad[:2], "не проверен (с GitHub не открылся: " + bad[0].reason + ")"
        elif any(match(c) for c in dead):
            chosen, status = [], "в источниках только нерабочие ссылки"
        else:
            chosen, status = [], "нет в открытых источниках"
        for n, c in enumerate(chosen):
            c.name = pin["name"] + (" (запасной)" if n else "")
            c.lang, c.pinned = cfg["main_langs"][0], idx
        pinned_out += chosen
        pin_status.append((pin["name"], status))
        alive = [c for c in alive if not match(c)]

    # Один канал — одна строка: оставляем самое высокое качество
    if cfg["dedupe"]:
        main_keys = {c.key for c in alive if c.lang in cfg["main_langs"]}
        chno, cyr_name = {}, {}
        for c in alive:
            chno[c.key] = min(chno.get(c.key, 9999), c.chno)
            if CYR_RE.search(c.name) and c.key not in cyr_name:
                cyr_name[c.key] = c.name
        best = {}
        for c in alive:
            if c.key in main_keys:
                c.lang = cfg["main_langs"][0]
            c.chno = chno[c.key]
            b = best.get(c.key)
            if b is None or (c.quality, c.speed) > (b.quality, b.speed):
                best[c.key] = c
        alive = list(best.values())
        for c in alive:
            c.name = cyr_name.get(c.key, c.name)  # «Россия 1» лучше, чем «Russia-1»
        print(f"После удаления дублей: {len(alive)}")

    main_langs = set(cfg["main_langs"])
    # сначала «На русском», внутри: федеральные по номеру кнопки, затем по жанрам и имени
    alive.sort(key=lambda c: (c.lang not in main_langs, not c.key.endswith(".ru"), c.chno,
                              GROUP_ORDER.get(c.group_ru, 99), c.name.lower()))
    alive = pinned_out + alive  # закреплённые — в самом начале
    main = [c for c in alive if c.lang in main_langs]
    for c in alive:
        c.group_ru = cfg["group_main"] if c.lang in main_langs else cfg["group_other"]
    print(f"На русском: {len(main)}, остальные: {len(alive) - len(main)}")

    # 3. Защита от пустого/обрушенного плейлиста
    prev = previous_count(out_path)
    too_few = len(main) < cfg["min_channels"] or (prev and len(main) < prev * cfg["min_ratio_vs_previous"])

    # 4. Отчёт
    reasons = {}
    for c in dead:
        reasons[c.reason] = reasons.get(c.reason, 0) + 1
    lines = [
        "# Отчёт о последнем обновлении",
        "",
        f"Время (UTC): {time.strftime('%Y-%m-%d %H:%M', time.gmtime())}, "
        f"длительность {int(time.time() - started)} с",
        "",
        "| Источник | Ответ | Каналов |", "|---|---|---|",
        *[f"| {s} | {st} | {n} |" for s, st, n in src_stats],
        "",
        f"Проверено: **{len(channels)}**, рабочих без дублей: **{len(alive)}**.",
        f"Русских каналов в прошлый раз: {prev}.",
        "",
        f"Папка «{cfg['group_main']}»: **{len(main)}**, папка «{cfg['group_other']}»: **{len(alive) - len(main)}**.",
        "",
        "## Закреплённые каналы", "", "| Канал | Состояние |", "|---|---|",
        *[f"| {n} | {st} |" for n, st in pin_status],
        "",
        f"## {cfg['group_main']}",
        "",
        ", ".join(c.name for c in main),
        "",
    ]
    if too_few:
        lines += ["**Плейлист НЕ обновлён**: рабочих каналов подозрительно мало, "
                  "оставлена предыдущая версия.", ""]
    lines += ["## Почему отсеяны", "", "| Причина | Каналов |", "|---|---|",
              *[f"| {r} | {n} |" for r, n in sorted(reasons.items(), key=lambda x: -x[1])]]
    ru_dead = sorted((c for c in dead if c.lang in main_langs), key=lambda c: (c.chno, c.name.lower()))
    lines += ["", "## Русские каналы, которые не прошли проверку", "",
              "| Канал | Причина | Ссылка |", "|---|---|---|",
              *[f"| {c.name} | {c.reason} | `{c.url[:100]}` |" for c in ru_dead]]
    (BASE / cfg["report"]).write_text("\n".join(lines) + "\n", encoding="utf-8")

    if too_few:
        print("Слишком мало рабочих каналов, плейлист не перезаписан.", file=sys.stderr)
        return 1

    header = "#EXTM3U"
    if cfg["epg_url"]:
        header += f' url-tvg="{cfg["epg_url"]}" x-tvg-url="{cfg["epg_url"]}"'
    out_path.write_text(header + "\n" + "\n".join(c.to_m3u() for c in alive) + "\n", encoding="utf-8")
    print(f"Сохранено: {out_path}")
    STATE.write_text(json.dumps({"main_count": len(main)}), encoding="utf-8")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
