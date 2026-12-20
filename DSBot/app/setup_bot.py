"""Проверка токена бота и локальное сохранение настроек."""
import asyncio
import os
from pathlib import Path
import re
import tempfile

import aiohttp
import discord
from dotenv import set_key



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


def credentials(data):
    token = data.get("token") if isinstance(data, dict) else None
    prefix = data.get("prefix") if isinstance(data, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{20,256}", token.strip()):
        raise ValueError("Вставьте Bot Token целиком, без слова Bot.")
    if (not isinstance(prefix, str) or not 1 <= len(prefix) <= 5
            or any(c.isspace() or not c.isprintable() or c in ("'", '"', chr(92)) for c in prefix)):
        raise ValueError("Для префикса выберите 1–5 знаков без пробелов, кавычек и обратного слеша.")
    return token.strip(), prefix
