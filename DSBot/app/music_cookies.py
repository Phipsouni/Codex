"""Explicit, domain-scoped Netscape imports for local playback only."""
from http.cookies import SimpleCookie, CookieError
from pathlib import Path
from urllib.parse import urlsplit
import io
import os
import re
import tempfile
import time

from aiohttp import web
from yarl import URL

SERVICES = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "vk": ("vk.ru", "vk.com", "vkvideo.ru"),
    "soundcloud": ("soundcloud.com", "snd.sc"),
}
LIMIT = 128 * 1024


def service_for(query):
    try:
        url = urlsplit(query)
        host = (url.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not url.scheme and not host:
        return "youtube"  # ytsearch
    if url.scheme not in ("https", "http"):
        return None
    return next((key for key, domains in SERVICES.items()
                 if any(host == base or host.endswith("." + base) for base in domains)), None)


def normalize(service, text):
    if service not in SERVICES or not isinstance(text, str) or len(text.encode("utf8")) > LIMIT:
        raise ValueError("Выберите файл cookies до 128 КиБ.")
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() not in ("# Netscape HTTP Cookie File", "# HTTP Cookie File"):
        raise ValueError("Нужен текстовый файл cookies формата Netscape.")
    rows = []
    for line in lines[1:]:
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        parts = line.removeprefix("#HttpOnly_").split("\t")
        if len(parts) != 7:
            raise ValueError("Ожидается семь столбцов Netscape с разделителями табуляции.")
        domain, sub, path, secure, expires, name, value = parts
        host = domain.removeprefix(".").lower()
        if (not re.fullmatch(r"[a-z0-9-]+(?:[.][a-z0-9-]+)*", host) or not any(
                host == base or host.endswith("." + base) for base in SERVICES[service])):
            raise ValueError("Есть cookies другого сайта. Выберите файл только для этой площадки.")
        if (sub not in ("TRUE", "FALSE") or (sub == "TRUE") != domain.startswith(".")
                or secure not in ("TRUE", "FALSE") or not path.startswith("/")
                or not re.fullmatch(r"[0-9]{0,12}", expires)
                or not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+.^_`|~\-]+", name)
                or not re.fullmatch(r"[\x21-\x7e]*", value) or ";" in value):
            raise ValueError("Некорректная запись cookies. Проверьте формат файла.")
        if not value or (int(expires or 0) and int(expires) <= time.time()):
            continue
        rows.append("\t".join([domain.lower(), sub, path, secure, expires or "0", name, value]))
    if not rows:
        raise ValueError("Нет действующих записей. Обновите cookies или используйте гостевой режим.")
    result = "# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n"
    if len(result.encode("utf8")) > LIMIT:
        raise ValueError("Размер записей превышает 128 КиБ.")
    return result


class MusicCookies:
    def __init__(self, data, nonce):
        # Legacy files and arbitrary .txt files are deliberately never selected.
        self.folder = Path(data) / "cookies" / "imported"
        self.nonce = nonce

    def path(self, service):
        if service not in SERVICES:
            raise ValueError("Неизвестная площадка.")
        return self.folder / (service + ".txt")

    def read(self, service):
        try:
            return normalize(service, self.path(service).read_text(encoding="utf8"))
        except (OSError, ValueError):
            return None

    def snapshot(self, query):
        key = service_for(query)
        data = self.read(key) if key else None
        return io.StringIO(data) if data else None

    def status(self):
        return {key: ("saved" if self.read(key) else "expired" if self.path(key).exists() else "guest")
                for key in SERVICES}

    def store(self, service, text):
        target = self.path(service)
        if text is None:
            target.unlink(missing_ok=True)
            return
        clean = normalize(service, text)
        self.folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.folder) as tmp:
            staging = Path(tmp) / "cookies.txt"
            staging.write_text(clean, encoding="utf8")
            staging.chmod(0o600)
            os.replace(staging, target)

    async def endpoint(self, request):
        if request.method == "POST":
            if (request.headers.get("Origin") != f"http://{request.host}"
                    or request.headers.get("X-DSBot") != self.nonce):
                raise web.HTTPForbidden()
            try:
                payload = await request.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("service"), str):
                    raise web.HTTPBadRequest()
                if payload.get("action") == "remove":
                    self.store(payload["service"], None)
                elif payload.get("action") == "import" and isinstance(payload.get("text"), str):
                    self.store(payload["service"], payload["text"])
                else:
                    raise web.HTTPBadRequest()
            except (OSError, UnicodeError):
                return web.json_response({"ok": False, "error": "Не удалось прочитать или сохранить cookies."})
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)})
        return web.json_response({"ok": True, "services": self.status()})


def fill_vk_jar(jar, snapshot):
    """Preserve cookie host, path and secure attributes on VK requests."""
    if not snapshot:
        return "https://vk.ru"
    roots = set()
    for line in snapshot.splitlines()[1:]:
        domain, sub, path, secure, expiry, name, value = line.split("\t")
        host = domain.lstrip(".")
        if host not in ("vk.ru", "vk.com"):
            continue
        try:
            entry = SimpleCookie()
            entry[name] = value
            if sub == "TRUE":
                entry[name]["domain"] = host
            entry[name]["path"] = path
            entry[name]["secure"] = secure == "TRUE"
            if int(expiry):
                entry[name]["max-age"] = str(int(expiry) - int(time.time()))
            jar.update_cookies(entry, response_url=URL("https://" + host))
            roots.add(host)
        except CookieError:
            continue
    return "https://vk.com" if roots == {"vk.com"} else "https://vk.ru"

