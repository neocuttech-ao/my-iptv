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
    "sources": [
        "https://iptv-org.github.io/iptv/languages/rus.m3u",
        "https://iptv-org.github.io/iptv/countries/ru.m3u",
        "https://iptv-org.github.io/iptv/languages/eng.m3u",
    ],
    "output": "playlist.m3u",
    "report": "report.md",
    "timeout": 10,           # секунд на один запрос
    "concurrency": 40,       # одновременных проверок
    "retries": 1,            # повторных попыток для упавших
    "min_channels": 30,      # меньше — значит что-то сломалось, файл не трогаем
    "min_ratio_vs_previous": 0.5,  # и не меньше половины от прошлого запуска
    "include_groups": [],    # например ["News", "Movies"]; пусто = все
    "exclude_groups": ["XXX", "Adult"],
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

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


class Channel:
    __slots__ = ("extinf", "opts", "url", "name", "group", "headers", "reason")

    def __init__(self, extinf, opts, url):
        self.extinf = extinf
        self.opts = opts
        self.url = url
        self.name = extinf.rsplit(",", 1)[-1].strip()
        attrs = dict(ATTR_RE.findall(extinf))
        self.group = attrs.get("group-title", "")
        self.headers = {"User-Agent": DEFAULT_UA}
        for o in opts:
            low = o.lower()
            if low.startswith("#extvlcopt:http-user-agent="):
                self.headers["User-Agent"] = o.split("=", 1)[1].strip()
            elif low.startswith("#extvlcopt:http-referrer="):
                self.headers["Referer"] = o.split("=", 1)[1].strip()
        self.reason = ""

    def to_m3u(self):
        return "\n".join([self.extinf, *self.opts, self.url])


def parse_m3u(text):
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
            channels.append(Channel(extinf, opts, line))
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
    if cfg["exclude_name_regex"] and re.search(cfg["exclude_name_regex"], ch.name):
        return False
    return True


# ---------- проверка потоков ----------

async def get(session, url, headers, timeout, limit=None):
    """Возвращает (status, content_type, первые байты)."""
    t = aiohttp.ClientTimeout(total=timeout)
    async with session.get(url, headers=headers, timeout=t, allow_redirects=True) as r:
        data = await r.content.read(limit) if limit else await r.read()
        return r.status, r.headers.get("Content-Type", ""), data, str(r.url)


def first_uri(playlist_text, base_url, master):
    """Для master-плейлиста — первый вариант качества, для медиа — последний сегмент."""
    lines = [l.strip() for l in playlist_text.splitlines()]
    if master:
        for i, l in enumerate(lines):
            if l.startswith("#EXT-X-STREAM-INF"):
                for nxt in lines[i + 1:]:
                    if nxt and not nxt.startswith("#"):
                        return urljoin(base_url, nxt)
        return None
    segs = [l for l in lines if l and not l.startswith("#")]
    return urljoin(base_url, segs[-1]) if segs else None


async def check_hls(session, text, base_url, headers, timeout, depth=0):
    if depth > 3:
        return False, "слишком много вложенных плейлистов"
    if "#EXT-X-STREAM-INF" in text:
        variant = first_uri(text, base_url, master=True)
        if not variant:
            return False, "пустой master-плейлист"
        st, _, data, final = await get(session, variant, headers, timeout, 200_000)
        if st != 200:
            return False, f"вариант качества: HTTP {st}"
        return await check_hls(session, data.decode("utf-8", "ignore"), final, headers, timeout, depth + 1)
    seg = first_uri(text, base_url, master=False)
    if not seg:
        return False, "в плейлисте нет сегментов"
    if seg.split("?")[0].endswith((".m3u8", ".m3u")):
        st, _, data, final = await get(session, seg, headers, timeout, 200_000)
        if st != 200:
            return False, f"вложенный плейлист: HTTP {st}"
        return await check_hls(session, data.decode("utf-8", "ignore"), final, headers, timeout, depth + 1)
    st, _, data, _ = await get(session, seg, headers, timeout, 4096)
    if st not in (200, 206) or len(data) < 188:
        return False, f"сегмент: HTTP {st}, {len(data)} байт"
    return True, ""


async def check_channel(session, ch, timeout):
    try:
        st, ctype, data, final = await get(session, ch.url, ch.headers, timeout, 200_000)
        if st != 200:
            return False, f"HTTP {st}"
        head = data[:7].decode("latin-1", "ignore")
        if head.startswith("#EXTM3U") or "mpegurl" in ctype.lower():
            return await check_hls(session, data.decode("utf-8", "ignore"), final, ch.headers, timeout)
        if "text/html" in ctype.lower():
            return False, "вместо видео отдаётся веб-страница"
        if len(data) < 188:
            return False, "поток пустой"
        return True, ""
    except asyncio.TimeoutError:
        return False, "таймаут"
    except aiohttp.ClientError as e:
        return False, type(e).__name__
    except Exception as e:  # noqa: BLE001
        return False, f"ошибка: {type(e).__name__}"


async def check_all(session, channels, cfg):
    sem = asyncio.Semaphore(cfg["concurrency"])

    async def one(ch):
        async with sem:
            ok, reason = await check_channel(session, ch, cfg["timeout"])
            ch.reason = reason
            return ok

    alive, pending = [], channels
    for attempt in range(cfg["retries"] + 1):
        results = await asyncio.gather(*(one(c) for c in pending))
        alive += [c for c, ok in zip(pending, results) if ok]
        pending = [c for c, ok in zip(pending, results) if not ok]
        if not pending:
            break
        if attempt < cfg["retries"]:
            await asyncio.sleep(5)
    return alive, pending


# ---------- главный сценарий ----------

def previous_count(path):
    if not path.exists():
        return 0
    return sum(1 for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("#EXTINF"))


async def main():
    cfg = load_config()
    started = time.time()
    out_path = BASE / cfg["output"]

    connector = aiohttp.TCPConnector(limit=cfg["concurrency"] * 2, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. Источники
        channels, seen, src_stats = [], set(), []
        for src in cfg["sources"]:
            try:
                st, _, data, _ = await get(session, src, {"User-Agent": DEFAULT_UA}, 30)
                items = parse_m3u(data.decode("utf-8", "ignore")) if st == 200 else []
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

    alive.sort(key=lambda c: (c.group.lower(), c.name.lower()))
    print(f"Рабочих: {len(alive)}, нерабочих: {len(dead)}")

    # 3. Защита от пустого/обрушенного плейлиста
    prev = previous_count(out_path)
    too_few = len(alive) < cfg["min_channels"] or (prev and len(alive) < prev * cfg["min_ratio_vs_previous"])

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
        f"Проверено: **{len(channels)}**, рабочих: **{len(alive)}**, в прошлый раз: {prev}.",
        "",
    ]
    if too_few:
        lines += ["**Плейлист НЕ обновлён**: рабочих каналов подозрительно мало, "
                  "оставлена предыдущая версия.", ""]
    lines += ["## Почему отсеяны", "", "| Причина | Каналов |", "|---|---|",
              *[f"| {r} | {n} |" for r, n in sorted(reasons.items(), key=lambda x: -x[1])]]
    (BASE / cfg["report"]).write_text("\n".join(lines) + "\n", encoding="utf-8")

    if too_few:
        print("Слишком мало рабочих каналов, плейлист не перезаписан.", file=sys.stderr)
        return 1

    header = "#EXTM3U"
    if cfg["epg_url"]:
        header += f' url-tvg="{cfg["epg_url"]}" x-tvg-url="{cfg["epg_url"]}"'
    out_path.write_text(header + "\n" + "\n".join(c.to_m3u() for c in alive) + "\n", encoding="utf-8")
    print(f"Сохранено: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
