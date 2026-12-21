"""Публичные треки и плейлисты ВКонтакте через гостевой веб-плеер."""
import asyncio
import html
import json
import re
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

import aiohttp
from music_cookies import fill_vk_jar

VK_HOSTS = ("vk.com", "vk.ru")
WEB_ROOT = "https://vk.ru"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
MAX_TRACKS = 5000
CACHE_TTL = 30 * 60  # сек
# для проигрывания в Discord: сначала обычный mp3/aac-файл, HLS — запасной вариант
STREAM_ORDER = ("mp3", "aac", "aac_low", "hls_ts", "hls_range", "mp3_unmasked")
UNAVAILABLE = "ВК не отдал ссылку на этот трек (удалён, изъят правообладателем или закрыт)."


class VKError(Exception):
    pass


@dataclass
class VKTrack:
    title: str
    source: str  # "vk:owner_id_audio_id[_hash1_hash2]" — ссылка на поток протухает, берём её перед игрой
    duration: Optional[int] = None


# --- Ссылки ----------------------------------------------------------------

_KEY = r"([0-9a-zA-Z]+)"
_TRACK_PATH = re.compile(r"/audio(-?\d+)_(\d+)(?:_" + _KEY + r")?/?")
_PLAYLIST_PATH = re.compile(r"/(?:music/(?:playlist|album)/|audio_playlist)(-?\d+)_(\d+)(?:_" + _KEY + r")?/?")
_PLAYLIST_PARAM = re.compile(r"audio_playlist(-?\d+)_(\d+)(?:[_/]" + _KEY + r")?")
_TRACK_PARAM = re.compile(r"audio(-?\d+)_(\d+)(?:_" + _KEY + r")?")


def _is_vk_host(host: Optional[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in VK_HOSTS)


def is_vk_url(query: str) -> bool:
    try:
        parsed = urlsplit(query.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and _is_vk_host(parsed.hostname)


def vk_reference(url: str) -> Optional[Tuple[str, str, str, Optional[str]]]:
    """('track'|'playlist', owner_id, item_id, access_key) или None."""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not _is_vk_host(parsed.hostname):
        return None
    path = unquote(parsed.path)
    for pattern, kind in ((_PLAYLIST_PATH, "playlist"), (_TRACK_PATH, "track")):
        m = pattern.fullmatch(path)
        if m:
            return (kind, *m.groups())
    # vk.com/audios123?z=audio_playlist123_45/hash, vk.com/music?z=..., ?w=...
    query = parse_qs(parsed.query)
    for key in ("z", "w", "act"):
        for value in query.get(key, []):
            value = unquote(value)
            for pattern, kind in ((_PLAYLIST_PARAM, "playlist"), (_TRACK_PARAM, "track")):
                m = pattern.fullmatch(value)
                if m:
                    return (kind, *m.groups())
    return None


# --- Разбор ответов веб-плеера -----------------------------------------------

def _text(value) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()


def _streams(raw) -> Dict[str, str]:
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
    except ValueError:
        return {}
    result = {}
    for s in data.get("audio_streams") or []:
        if isinstance(s, dict) and s.get("type") and s.get("url"):
            result[str(s["type"])] = str(s["url"])
    return result


# --- Расшифровка ссылок "audio_api_unavailable.mp3?extra=..." -------------------
# Для многих треков ВК не кладёт обычные потоки (audio_streams), а отдаёт ссылку в поле [2]
# в зашифрованном виде — браузер расшифровывает её у себя (функция audioUnmaskSource
# в st.vk.ru/dist/web/chunks/common.*.js). Повторяем то же самое.

_UNMASK_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN0PQRSTUVWXYZO123456789+/="  # O и 0 переставлены


def _unmask_b64(s: str) -> Optional[str]:
    if not s or len(s) % 4 == 1:
        return None
    out, acc, n = [], 0, 0
    for ch in s:
        k = _UNMASK_ALPHABET.find(ch)
        if k == -1:
            continue
        acc = acc * 64 + k if n % 4 else k
        n += 1
        if (n - 1) % 4:
            out.append(chr(0xFF & (acc >> (-2 * n & 6))))
    return "".join(out)


def _unmask_s(s: str, e: int) -> str:
    n = len(s)
    if not n:
        return s
    e = abs(e)
    order = [0] * n
    for a in range(n - 1, -1, -1):
        e = (n * (a + 1) ^ e + a) % n
        order[a] = e
    t = list(s)
    for a in range(1, n):
        j = order[n - 1 - a]
        t[a], t[j] = t[j], t[a]
    return "".join(t)


def _unmask_r(s: str, shift: str) -> str:
    alpha2 = _UNMASK_ALPHABET * 2
    shift_n = int(shift)
    res = []
    for ch in s:
        k = alpha2.find(ch)
        res.append(alpha2[k - shift_n] if k != -1 else ch)
    return "".join(res)


def unmask_url(url: str, vk_id: int = 0) -> Optional[str]:
    """Зашифрованная ссылка веб-плеера -> настоящая ссылка на mp3 (или None)."""
    if not url or "audio_api_unavailable" not in url or "?extra=" not in url:
        return None
    try:
        parts = url.split("?extra=", 1)[1].split("#")
        ops_raw = parts[1] if len(parts) > 1 else ""
        ops = "" if ops_raw == "" else _unmask_b64(ops_raw)
        data = _unmask_b64(parts[0])
        if not isinstance(ops, str) or not data:
            return None
        for op in reversed(ops.split("\t") if ops else []):
            cmd, *args = op.split("\v")
            if cmd == "v":
                data = data[::-1]
            elif cmd == "r":
                data = _unmask_r(data, args[0])
            elif cmd == "s":
                data = _unmask_s(data, int(args[0]))
            elif cmd == "i":
                data = _unmask_s(data, (int(args[0] or 0)) ^ int(vk_id or 0))
            elif cmd == "x":
                x = ord(args[0][0])
                data = "".join(chr(ord(c) ^ x) for c in data)
            else:
                return None
        return data if data.startswith("http") else None
    except Exception:
        return None


def _parse_item(item) -> Optional[dict]:
    """Элемент списка веб-плеера — массив фиксированного формата."""
    if not isinstance(item, list) or len(item) < 6:
        return None
    hashes = (item[13] if len(item) > 13 and isinstance(item[13], str) else "").split("/")
    action_hash = hashes[2] if len(hashes) > 2 else ""
    url_hash = hashes[5] if len(hashes) > 5 else ""
    ident = "_".join(str(p) for p in (item[1], item[0], action_hash, url_hash) if p not in (None, ""))
    title = _text(item[3]) or "Без названия"
    artist = _text(item[4])
    try:
        duration = int(item[5])
    except (TypeError, ValueError, OverflowError):
        duration = 0
    streams = _streams(item[12] if len(item) > 12 else None)
    if not streams and isinstance(item[2], str) and item[2]:
        meta = item[15] if len(item) > 15 and isinstance(item[15], dict) else {}
        real = unmask_url(item[2], meta.get("vk_id", 0))
        if real:
            streams["mp3_unmasked"] = real
    return {
        "key": f"{item[1]}_{item[0]}",
        "ident": ident,
        "title": f"{artist} — {title}" if artist else title,
        "duration": duration if duration > 0 else None,
        "streams": streams,
    }


def _expired(url: str, margin: int = 300) -> bool:
    m = re.search(r"expires[=/](\d{10,13})", url or "")
    if not m:
        return False
    value = int(m.group(1))
    value = value / 1000 if value > 10 ** 11 else value
    return value < time.time() + margin


def _pick_stream(streams: Dict[str, str]) -> Optional[str]:
    for kind in STREAM_ORDER:
        url = streams.get(kind)
        if url and not _expired(url):
            return url
    return None


# --- Клиент ------------------------------------------------------------------

class VKMusic:
    """Изолированная сессия веб-плеера VK."""

    def __init__(self, snapshot=None):
        self.snapshot = snapshot
        self.root = WEB_ROOT
        self._session: Optional[aiohttp.ClientSession] = None
        self._started = False
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._stream_cache: Dict[str, Tuple[str, float]] = {}  # ident -> (url потока, когда получен)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
            self._started = False
            self.root = fill_vk_jar(self._session.cookie_jar, self.snapshot)
        if not self._started:
            # первая страница выдаёт сессионные cookies гостя, как в браузере
            try:
                async with self._session.get(self.root + "/", headers={"User-Agent": USER_AGENT}) as r:
                    await r.read()
            except Exception:
                pass
            self._started = True
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._started = False

    async def _call(self, act: str, data: dict):
        last_error = None
        for attempt in range(3):
            async with self._lock:  # не чаще раза в 0.4 с
                delay = 0.4 - (time.monotonic() - self._last_request)
                if delay > 0:
                    await asyncio.sleep(delay)
                self._last_request = time.monotonic()
            try:
                session = await self._get_session()
                headers = {"User-Agent": USER_AGENT, "Origin": self.root, "Referer": self.root + "/",
                           "X-Requested-With": "XMLHttpRequest"}
                async with session.post(f"{self.root}/al_audio.php?act={act}",
                                        data={"act": act, "al": 1, **data}, headers=headers) as r:
                    r.raise_for_status()
                    payload = json.loads(await r.text()).get("payload")
                code, body = payload[0], payload[1]
            except Exception as e:
                last_error = e
                await self.close()
                await asyncio.sleep(1 + attempt * 2)
                continue
            if str(code) in ("0", ""):
                return body
            last_error = None
            await asyncio.sleep(2 + attempt * 2)
        if last_error is not None:
            if getattr(last_error, "status", None) in (401, 403):
                raise VKError("ВК требует авторизацию") from last_error
            raise VKError("ВК не ответил на запрос музыки.") from last_error
        raise VKError("ВК отклонил запрос музыки (ограничение или проверка). Попробуй через пару минут.")

    def _remember(self, info: dict):
        url = _pick_stream(info["streams"])
        if url:
            self._stream_cache[info["ident"]] = (url, time.monotonic())

    async def fetch_tracks(self, url: str) -> List[VKTrack]:
        ref = vk_reference(url)
        if not ref:
            raise VKError("Не понял ссылку ВК. Нужна ссылка на трек, плейлист или альбом ВК Музыки.")
        kind, owner_id, item_id, access_key = ref

        if kind == "track":
            ident = "_".join(p for p in (owner_id, item_id, access_key) if p)
            body = await self._call("reload_audios", {"audio_ids": ident})
            items = body[0] if body and isinstance(body[0], list) else []
            infos = [i for i in (_parse_item(it) for it in items) if i]
            if not infos:
                raise VKError("ВК не нашёл этот трек. Возможно, он удалён или закрыт.")
            for i in infos:
                self._remember(i)
            return [VKTrack(title=i["title"], source="vk:" + i["ident"], duration=i["duration"]) for i in infos]

        items, offset, total = [], 0, None
        while True:
            body = await self._call("load_section", {
                "type": "playlist", "owner_id": owner_id, "playlist_id": item_id,
                "access_hash": access_key or "", "offset": offset, "is_loading_all": 1})
            page = next((p for p in body or [] if isinstance(p, dict)), None)
            if page is None:
                raise VKError("Плейлист ВК не найден или закрыт настройками приватности.")
            if total is None:
                total = int(page.get("totalCount") or 0)
            batch = page.get("list") or []
            items.extend(batch)
            next_offset = int(page.get("nextOffset") or 0)
            if len(items) >= MAX_TRACKS or not batch or not page.get("hasMore") or next_offset <= offset:
                break
            offset = next_offset
        infos = [i for i in (_parse_item(it) for it in items[:MAX_TRACKS]) if i]
        if not infos:
            raise VKError("Плейлист ВК пуст.")
        for i in infos:
            self._remember(i)
        return [VKTrack(title=i["title"], source="vk:" + i["ident"], duration=i["duration"]) for i in infos]

    async def resolve_stream_url(self, source: str) -> str:
        """vk:ident -> прямая ссылка на поток (свежая; протухшие обновляем через веб-плеер)."""
        ident = source[3:] if source.startswith("vk:") else source
        cached = self._stream_cache.get(ident)
        # у расшифрованных ссылок срока в адресе нет — дольше 30 минут не доверяем
        if cached and not _expired(cached[0]) and time.monotonic() - cached[1] < CACHE_TTL:
            return cached[0]
        body = await self._call("reload_audios", {"audio_ids": ident})
        items = body[0] if body and isinstance(body[0], list) else []
        for it in items:
            info = _parse_item(it)
            if info:
                url = _pick_stream(info["streams"])
                if url:
                    self._stream_cache[ident] = (url, time.monotonic())
                    return url
        raise VKError(UNAVAILABLE)
