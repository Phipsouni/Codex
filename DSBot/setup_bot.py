"""Одноразовая настройка DSBot на этом компьютере."""
import asyncio
import html
import os
from pathlib import Path
import re
import secrets
import tempfile
import webbrowser

import aiohttp
from aiohttp import web
import discord
from dotenv import set_key

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"


async def check_token(token):
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.get(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": f"Bot {token}"},
                allow_redirects=False,
            ) as response:
                if response.status in (401, 403):
                    raise ValueError("Discord отклонил токен. Скопируйте Bot Token из раздела Bot.")
                if response.status != 200:
                    raise ConnectionError
                user = await response.json()
    except (aiohttp.ClientError, OSError, TimeoutError, UnicodeError) as exc:
        raise ValueError("Discord недоступен. Проверьте подключение и повторите попытку.") from exc
    if not user.get("bot") or not str(user.get("id", "")).isdigit():
        raise ValueError("Нужен токен бота Discord.")
    return invitation(int(user["id"]))


def invitation(bot_id):
    permissions = discord.Permissions(view_channel=True, send_messages=True, embed_links=True,
                                      read_message_history=True, connect=True, speak=True)
    return discord.utils.oauth_url(bot_id, permissions=permissions,
                                   scopes=("bot", "applications.commands"))


def save_settings(path, token, prefix):
    """Записать обе настройки вместе, сохранив прочие параметры пользователя."""
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / ".env"
        temp.write_bytes(path.read_bytes() if path.exists() else b"")
        temp.chmod(0o600)
        set_key(temp, "DISCORD_TOKEN", token)
        set_key(temp, "COMMAND_PREFIX", prefix)
        temp.chmod(0o600)
        os.replace(temp, path)


async def configure(prefix="!"):
    nonce = secrets.token_urlsafe(24)
    page = (ROOT / "setup.html").read_text(encoding="utf-8")
    page = page.replace("__NONCE__", nonce).replace("__PREFIX__", html.escape(prefix))
    done = asyncio.Event()
    lock = asyncio.Lock()
    result = None

    @web.middleware
    async def local_only(request, handler):
        if request.host != address:
            raise web.HTTPForbidden()
        if request.method == "POST" and (
            request.headers.get("Origin") != origin or request.content_type != "application/json"
            or request.headers.get("X-Setup") != nonce
        ):
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            ),
        })
        return response

    async def index(request):
        return web.Response(text=page, content_type="text/html")

    async def save(request):
        nonlocal result
        if lock.locked() or done.is_set():
            return web.json_response({"error": "Настройка уже выполняется."}, status=409)
        async with lock:
            try:
                data = await request.json()
            except ValueError:
                raise web.HTTPBadRequest()
            if not isinstance(data, dict):
                raise web.HTTPBadRequest()
            token, command = data.get("token"), data.get("prefix")
            if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{20,256}", token.strip()):
                return web.json_response({"error": "Проверьте токен бота. Вставьте его целиком без слова Bot."}, status=400)
            if not isinstance(command, str) or not re.fullmatch(r"""[^\s'"\\\x00-\x1f\x7f]{1,5}""", command):
                return web.json_response({"error": "Для префикса выберите 1–5 знаков без пробелов, кавычек и обратного слеша."}, status=400)
            token = token.strip()
            try:
                invite = await check_token(token)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            try:
                save_settings(ROOT / ".env", token, command)
            except (OSError, UnicodeError):
                return web.json_response({"error": "Не удалось записать .env. Проверьте доступ к папке DSBot."}, status=500)
            result = (token, command)
            done.set()
            return web.json_response({"invite": invite})

    app = web.Application(middlewares=[local_only], client_max_size=4096)
    app.router.add_get("/", index)
    app.router.add_post("/setup", save)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, HOST, 0).start()
        address = f"{HOST}:{runner.addresses[0][1]}"
        origin = "http://" + address
        print(f"DSBot · Настройка в браузере — {origin}", flush=True)
        await asyncio.to_thread(webbrowser.open, origin)
        await done.wait()
    finally:
        await runner.cleanup()
    return result
