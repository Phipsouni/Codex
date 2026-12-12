import os
import re
import sys
import glob
import math
import time
import random
import asyncio
import webbrowser
import itertools
import json
import logging
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from collections import deque
from start import AUDIO, ENV, main as launch

_HERE = os.path.dirname(os.path.abspath(__file__))
if __name__ == "__main__":
    os.chdir(_HERE)
    if not ENV.exists() or not os.path.samefile(sys.prefix, ENV):
        sys.exit(launch())

import discord
from discord.ext import commands
from dotenv import dotenv_values
import yt_dlp
from aiohttp import ClientConnectionError, ClientError, ClientResponseError, web
from yt_dlp.networking.exceptions import HTTPError as StreamHTTPError, TransportError
import vk_music

_config = dotenv_values(os.path.join(_HERE, ".env"), interpolate=False)
DISCORD_TOKEN = (os.environ.pop("DISCORD_TOKEN", "") or _config.get("DISCORD_TOKEN") or "").strip()
PREFIX = (os.getenv("COMMAND_PREFIX") or _config.get("COMMAND_PREFIX") or "!").strip() or "!"
first_setup = __name__ == "__main__" and (not DISCORD_TOKEN or "--setup" in sys.argv)
if first_setup:
    from setup_bot import configure
    DISCORD_TOKEN, PREFIX = asyncio.run(configure(PREFIX))
WEB_HOST = "127.0.0.1"
WEB_PORT = 8765
QUEUE_STATE_PATH = os.path.join(_HERE, "queue_state.json")
log = logging.getLogger("dsbot")

AUDIO_EXTS = (".mp3", ".flac", ".wav", ".ogg", ".m4a", ".opus", ".aac")


_track_ids = itertools.count(1)


@dataclass
class Track:
    title: str
    source: str
    is_local: bool
    requester: str = "Admin PC"
    is_request: bool = False   # заказан из чата Discord
    start_at: float = 0.0      # с какой секунды играть
    layer: str = "base"        # в какой очереди стоит: priority | singles | playlists | base
    uid: int = field(default_factory=lambda: next(_track_ids))  # для кнопки ▶ в истории
    stream_retries: int = 0
    duration: Optional[float] = None


def parse_duration(value) -> Optional[float]:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def media_duration(info: dict, fallback: Optional[float] = None) -> Optional[float]:
    if info.get("is_live") or info.get("live_status") == "is_live":
        return None
    return parse_duration(info.get("duration")) or fallback


def get_cookie_file() -> Optional[str]:
    if not os.path.isdir("cookies"):
        return None
    txt_files = glob.glob(os.path.join("cookies", "*.txt"))
    return txt_files[0] if txt_files else None


def build_ytdl_options(flat: bool = False) -> dict:
    opts = {
        "format": "bestaudio/best",
        "noplaylist": False,
        "extract_flat": "in_playlist" if flat else False,
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "default_search": "ytsearch",
        "source_address": "0.0.0.0",
        "socket_timeout": 10,
    }
    cookie_file = get_cookie_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    return opts


vk = vk_music.VKMusic()  # музыка ВК через гостевой веб-плеер, токен не нужен

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean_error(e: Exception) -> str:
    """Текст ошибки без цветовых кодов терминала и префикса 'ERROR:'."""
    text = _ANSI_RE.sub("", str(e)).strip()
    return re.sub(r"^ERROR:\s*", "", text)


FFMPEG_BIN = str(AUDIO / "ffmpeg.exe") if os.name == "nt" else "ffmpeg"
FFPROBE_BIN = str(AUDIO / "ffprobe.exe") if os.name == "nt" else "ffprobe"
FFMPEG_LOCAL_OPTS = {"executable": FFMPEG_BIN, "before_options": "-loglevel error", "options": "-vn"}
FFMPEG_STREAM_OPTS = {
    "executable": FFMPEG_BIN,
    "before_options": (
        "-loglevel error -rw_timeout 10000000 -reconnect 1 -reconnect_streamed 1 "
        "-reconnect_on_network_error 1 -reconnect_on_http_error 429,5xx "
        "-reconnect_delay_max 5 -reconnect_delay_total_max 12"
    ),
    "options": "-vn",
}


# ======================== ПЛАВНОСТЬ ЗВУКА ========================

_ABOVE_NORMAL_PRIORITY = 0x00008000


def raise_priority(pid: Optional[int] = None):
    """Повышаем приоритет (Windows): звук отправляется кадрами по 20 мс, и если процесс
    вытесняют игры/браузер, пакеты уходят с опозданием — в Discord это слышно как заикание."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        if pid is None:
            k32.SetPriorityClass(k32.GetCurrentProcess(), _ABOVE_NORMAL_PRIORITY)
            return
        handle = k32.OpenProcess(0x0200, False, pid)  # PROCESS_SET_INFORMATION
        if handle:
            k32.SetPriorityClass(handle, _ABOVE_NORMAL_PRIORITY)
            k32.CloseHandle(handle)
    except Exception:
        pass


def channel_bitrate_kbps(vc: discord.VoiceClient) -> int:
    """Шлём столько, сколько позволяет канал (обычно 64 кбит/с): больше Discord всё равно
    пережмёт, а лишний трафик на плохой сети/Wi-Fi только добавляет потерь."""
    try:
        return max(32, min(384, vc.channel.bitrate // 1000))
    except Exception:
        return 96


class MonitoredSource(discord.AudioSource):
    """Обёртка-датчик: замечает, если сам бот отправляет кадры с опозданием, и пишет об этом в консоль.
    Если датчик молчит, а звук всё равно заикается — проблема в сети (Wi-Fi, провайдер, VPN), а не в боте."""

    STALL_MS = 60       # кадр должен уходить каждые 20 мс; 60+ мс — уже слышимый провал
    REPORT_EVERY = 30   # сек

    def __init__(self, inner: discord.AudioSource, title: str):
        self.inner = inner
        self.title = title
        self._last: Optional[float] = None
        self._window = time.perf_counter()
        self._stalls = 0
        self._slow_reads = 0
        self._worst = 0.0
        self.frames = 0  # отправлено кадров по 20 мс — по ним считаем, на какой секунде трек
        self._read_error: Optional[Exception] = None

    @property
    def played_seconds(self) -> float:
        return self.frames * 0.02

    @property
    def _current_error(self) -> Optional[Exception]:
        # discord.py checks this when read() returns EOF.
        return getattr(self.inner, "_current_error", None) or self._read_error

    def read(self) -> bytes:
        now = time.perf_counter()
        if self._last is not None:
            gap = (now - self._last) * 1000
            if self.STALL_MS < gap < 2000:  # >2 c — это пауза, а не лаг
                self._stalls += 1
                self._worst = max(self._worst, gap)
        data = self.inner.read()
        if data:
            self.frames += 1
        elif proc := getattr(self.inner, "_process", None):
            # Windows can deliver EOF on the pipe before the exit code is available.
            try:
                code = proc.wait(timeout=1)
                if code:
                    self._read_error = RuntimeError(f"FFmpeg exited with code {code}")
            except subprocess.TimeoutExpired:
                self._read_error = TimeoutError("FFmpeg closed the audio pipe without exiting")
        read_ms = (time.perf_counter() - now) * 1000
        if read_ms > 40:
            self._slow_reads += 1
        self._last = time.perf_counter()

        if now - self._window > self.REPORT_EVERY:
            if self._stalls or self._slow_reads:
                print(
                    f"[LAG] {self.title[:50]}: за {self.REPORT_EVERY} с — {self._stalls} задержек отправки "
                    f"(худшая {self._worst:.0f} мс), {self._slow_reads} медленных чтений ffmpeg"
                )
            self._window = now
            self._stalls = self._slow_reads = 0
            self._worst = 0.0
        return data

    def is_opus(self) -> bool:
        return self.inner.is_opus()

    def cleanup(self) -> None:
        self.inner.cleanup()


def make_audio_source(url_or_path: str, opts: dict, vc: discord.VoiceClient, title: str,
                      start_at: float = 0.0) -> "MonitoredSource":
    # Opus кодирует сам ffmpeg — поток отправки в Python почти ничего не делает и не тормозит
    opts = dict(opts)
    if start_at > 0:
        opts["before_options"] = f"-ss {start_at:.2f} " + opts.get("before_options", "")
    src = discord.FFmpegOpusAudio(url_or_path, bitrate=channel_bitrate_kbps(vc), **opts)
    proc = getattr(src, "_process", None)
    if proc is not None:
        raise_priority(proc.pid)
    return MonitoredSource(src, title)


class PlayerManager:
    def __init__(self):
        # Очередь из 4 уровней — играет первый непустой (текущий трек никогда не обрывается):
        self.priority: deque[Track] = deque()   # «следующим»: назад/заново/▶ из истории/админ «следующим»
        self.singles: deque[Track] = deque()    # одиночные треки из чата (+ админ «после заказов»)
        self.playlists: deque[Track] = deque()  # плейлисты из чата (+ админ «в конец плейлиста»)
        self.queue: deque[Track] = deque()      # основной эфир: папка ПК или ссылка из веб-панели
        self.history: deque[Track] = deque(maxlen=100)  # что уже играло (последнее — справа)
        self.skip_history_once: bool = False    # «назад»/«заново»: текущий трек не пишем в историю
        self.nav_pending: bool = False          # нажали назад/заново, новый трек ещё не стартовал
        self.active_source_type: str = "none"   # "none" | "local" | "remote"
        self.local_dirs: List[str] = []
        self.local_shuffle: bool = False
        self.folder_revision = 0

        self.current_track: Optional[Track] = None
        self.current_source: Optional[MonitoredSource] = None
        self.voice_client: Optional[discord.VoiceClient] = None
        self.voice_channel: Optional[discord.VoiceChannel | discord.StageChannel] = None
        self.voice_lock = asyncio.Lock()
        self.voice_retry_at = 0.0
        self.voice_retry_delay = 2.0
        self.loading_track: Optional[Track] = None
        self.retry_track: Optional[Track] = None
        self.track_retry_at = 0.0
        self.last_text_channel: Optional[discord.TextChannel] = None
        self.status_text: str = "Ожидание команды (тишина)"
        self.is_paused: bool = False
        self.is_stopped: bool = False
        self.is_switching: bool = False

    @property
    def local_dir(self) -> str:
        # Older panels and single-folder snapshots use the first directory.
        return self.local_dirs[0] if self.local_dirs else ""


player = PlayerManager()

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)
gateway_available = False


# ======================== ЛОГИКА ТРЕКОВ ========================

_QUOTE_CHARS = "\"'«»“”„`"


def normalize_folder_path(raw: str) -> str:
    """Принимает путь как с кавычками, так и без."""
    path = (raw or "").strip()
    # снимаем кавычки/пробелы по краям, даже если их несколько слоёв
    prev = None
    while prev != path:
        prev = path
        path = path.strip().strip(_QUOTE_CHARS)
    path = os.path.expandvars(os.path.expanduser(path))
    return os.path.normpath(path) if path else ""


def scan_local_folders(paths: List[str], shuffle: bool) -> List[Track]:
    """Keep the selected directory order and visit each physical folder once."""
    files = []
    visited = set()
    for path in paths:
        folder_tracks = []
        for root, dirs, filenames in os.walk(path):
            key = os.path.normcase(os.path.realpath(root))
            if key in visited:
                dirs.clear()
                continue
            visited.add(key)
            for fn in filenames:
                if fn.lower().endswith(AUDIO_EXTS):
                    folder_tracks.append(Track(os.path.splitext(fn)[0], os.path.join(root, fn),
                                               is_local=True, requester="Локальный ПК"))
        if not shuffle:
            folder_tracks.sort(key=lambda t: t.source.casefold())
        files.extend(folder_tracks)
    if shuffle:
        random.shuffle(files)
    return files


def prepare_folders(raw_paths, shuffle: bool) -> Tuple[List[str], List[Track]]:
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError("Выбери хотя бы одну папку.")
    paths = []
    seen = set()
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Укажи путь к папке.")
        path = normalize_folder_path(raw)
        if not os.path.isdir(path):
            raise ValueError(f"Папка недоступна: {raw}")
        key = os.path.normcase(os.path.realpath(path))
        if key not in seen:
            paths.append(path)
            seen.add(key)
    tracks = scan_local_folders(paths, shuffle)
    if not tracks:
        raise ValueError("В выбранных папках нет аудиофайлов.")
    return paths, tracks


async def extract_tracks_from_url(query: str, requester: str, shuffle: bool = False) -> List[Track]:
    # Аудио ВК идёт через VK API (видео ВК — vk.com/video..., vkvideo.ru — по-прежнему через yt-dlp)
    if vk_music.is_vk_url(query) and "/video" not in query and "video-" not in query:
        vk_tracks = await vk.fetch_tracks(query)
        tracks = [Track(title=t.title, source=t.source, is_local=False, requester=requester,
                        duration=t.duration) for t in vk_tracks]
        if shuffle and len(tracks) > 1:
            random.shuffle(tracks)
        return tracks

    loop = asyncio.get_running_loop()

    def _extract():
        ytdl = yt_dlp.YoutubeDL(build_ytdl_options(flat=True))
        info = ytdl.extract_info(query, download=False)
        tracks = []
        if not info:
            return tracks

        if "entries" in info:
            entries = [e for e in info["entries"] if e]
            for entry in entries:
                url = entry.get("url") or entry.get("webpage_url")
                if url and not url.startswith("http") and info.get("extractor_key") == "YoutubeTab":
                    url = f"https://www.youtube.com/watch?v={url}"
                title = entry.get("title") or "Без названия"
                if url:
                    tracks.append(Track(title=title, source=url, is_local=False, requester=requester,
                                        duration=media_duration(entry)))
        else:
            url = info.get("webpage_url") or query
            title = info.get("title") or "Трек"
            tracks.append(Track(title=title, source=url, is_local=False, requester=requester,
                                duration=media_duration(info)))

        if shuffle and len(tracks) > 1:
            random.shuffle(tracks)
        return tracks

    return await loop.run_in_executor(None, _extract)


async def resolve_track_stream(track: Track) -> str:
    if track.source.startswith("vk:"):
        return await vk.resolve_stream_url(track.source)

    loop = asyncio.get_running_loop()

    def _resolve():
        ytdl = yt_dlp.YoutubeDL(build_ytdl_options(flat=False))
        info = ytdl.extract_info(track.source, download=False)
        if "entries" in info:
            info = info["entries"][0]
        return info["url"], media_duration(info, track.duration)

    url, track.duration = await loop.run_in_executor(None, _resolve)
    return url


def probe_local_duration(path: str) -> Optional[float]:
    try:
        result = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", "-i", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=True,
            timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_duration(result.stdout)


async def update_bot_presence(track_title: Optional[str]):
    try:
        if track_title:
            clean_title = track_title[:120]
            activity = discord.Activity(type=discord.ActivityType.listening, name=clean_title)
            await asyncio.wait_for(bot.change_presence(status=discord.Status.online, activity=activity), timeout=5)
        else:
            await asyncio.wait_for(bot.change_presence(status=discord.Status.idle, activity=None), timeout=5)
    except Exception:
        pass


# ======================== ОЧЕРЕДЬ ========================
# Порядок проигрывания (текущий трек всегда доигрывает до конца):
#   1. priority  — «следующим»: назад / заново / ▶ из истории / админский трек «следующим»
#   2. singles   — одиночные треки из чата по очереди (+ админский трек «после заказов»)
#   3. playlists — плейлисты из чата (+ админский трек «в конец плейлиста», если играет плейлист из чата)
#   4. base      — основной эфир: папка ПК или ссылка из веб-панели (по кругу для папки)

LAYERS = ("priority", "singles", "playlists", "base")
LAYER_NAMES = {"priority": "следующим", "singles": "заказ", "playlists": "плейлист", "base": "эфир"}


def layer_deque(name: str) -> "deque[Track]":
    return {"priority": player.priority, "singles": player.singles,
            "playlists": player.playlists, "base": player.queue}[name]


def save_queue(*, cleared: bool = False) -> bool:
    queues = {name: [] if cleared else list(layer_deque(name)) for name in LAYERS}
    pending = player.loading_track or player.retry_track
    if not cleared and pending is not None and pending is not player.current_track:
        queues[pending.layer].insert(0, pending)
    keys = ("title", "source", "is_local", "requester", "is_request", "start_at", "duration")
    state = {
        "version": 1,
        "queues": {name: [{key: getattr(track, key) for key in keys} for track in tracks]
                   for name, tracks in queues.items()},
        "source_type": "none" if cleared else player.active_source_type,
        "local_dir": player.local_dir,
        "local_dirs": player.local_dirs,
        "local_shuffle": player.local_shuffle,
        "stopped": player.is_stopped,
    }

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".queue-", suffix=".tmp",
                                         dir=os.path.dirname(QUEUE_STATE_PATH), delete=False) as handle:
            temp_path = handle.name
            json.dump(state, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, QUEUE_STATE_PATH)
        return True
    except (OSError, ValueError):
        log.exception("Could not save playback queue")
        return False
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                log.warning("Could not remove temporary queue snapshot")


def load_queue():
    try:
        with open(QUEUE_STATE_PATH, encoding="utf-8") as handle:
            state = json.load(handle)
        if state["version"] != 1 or state["source_type"] not in ("none", "local", "remote"):
            raise ValueError("Unsupported queue state")
        restored = {name: [Track(**item, layer=name) for item in state["queues"][name]] for name in LAYERS}
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError):
        log.exception("Could not load playback queue")
        return

    for name in LAYERS:
        layer_deque(name).extend(restored[name])
    player.active_source_type = state["source_type"]
    paths = state.get("local_dirs")
    if not isinstance(paths, list):
        paths = [state.get("local_dir")]
    player.local_dirs = [path for path in paths if isinstance(path, str) and path]
    player.local_shuffle = bool(state.get("local_shuffle", False))
    player.is_stopped = bool(state.get("stopped", False))
    if player.is_stopped:
        player.status_text = "Остановлено"
    if upcoming_count():
        log.info("Restored %d queued tracks", upcoming_count())


def copy_track(t: Track, layer: str) -> Track:
    """Новая копия трека (с начала, новый uid) для постановки в другую очередь."""
    return Track(t.title, t.source, t.is_local, t.requester, is_request=t.is_request,
                 layer=layer, duration=t.duration)


def put_tracks(tracks: List[Track], layer: str, front: bool = False):
    d = layer_deque(layer)
    for t in tracks:
        t.layer = layer
    if front:
        d.extendleft(reversed(tracks))
    else:
        d.extend(tracks)


def upcoming_tracks() -> List[Track]:
    return [t for name in LAYERS for t in layer_deque(name)]


def upcoming_count() -> int:
    return sum(len(layer_deque(name)) for name in LAYERS)


def current_layer() -> Optional[str]:
    return player.current_track.layer if player.current_track else None


def is_busy() -> bool:
    vc = player.voice_client
    return player.current_track is not None and vc is not None and (vc.is_playing() or vc.is_paused())


def stop_current_playback(*, base_only: bool = False):
    if player.loading_track and (not base_only or player.loading_track.layer == "base"):
        player.loading_track = None
    if player.retry_track and (not base_only or player.retry_track.layer == "base"):
        player.retry_track = None
    if base_only and current_layer() not in (None, "base"):
        return
    player.current_source = None
    vc = player.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()


def stop_and_keep_queue():
    player.folder_revision += 1
    interrupted = player.loading_track or player.retry_track
    if interrupted is None and player.current_source is not None:
        interrupted = player.current_track
    stop_current_playback()
    if interrupted is not None:
        layer_deque(interrupted.layer).appendleft(interrupted)
    player.current_track = None
    player.nav_pending = player.skip_history_once = player.is_paused = False


def stop_player() -> bool:
    stop_and_keep_queue()
    player.is_stopped = True
    saved = save_queue()
    player.status_text = "Остановлено · очередь сохранена" if saved else "Остановлено · ошибка сохранения очереди"
    return saved


def start_local_mix(paths: List[str], tracks: List[Track], shuffle: bool):
    """Replace the base rotation, leaving requests and priority tracks in place."""
    player.folder_revision += 1
    player.is_switching = True
    player.local_dirs = paths
    player.local_shuffle = shuffle
    player.active_source_type = "local"

    player.queue.clear()
    put_tracks(tracks, "base")

    stop_current_playback(base_only=True)
    player.is_switching = False
    player.is_stopped = False
    return save_queue()


def switch_or_enqueue_remote(tracks: List[Track]):
    """Веб-панель: ссылка (YouTube / ВК) становится основным эфиром; заказы из чата не трогаем."""
    player.folder_revision += 1
    player.is_switching = True
    if player.active_source_type != "remote":
        player.queue.clear()
        player.active_source_type = "remote"
        put_tracks(tracks, "base")
        stop_current_playback(base_only=True)
    else:
        put_tracks(tracks, "base")
    player.is_switching = False
    player.is_stopped = False
    save_queue()


def enqueue_chat(tracks: List[Track]) -> Tuple[str, int]:
    """Чат: один трек — в очередь заказов (играет после текущего и прошлых заказов);
    плейлист — после всех заказов, перед основным эфиром. Возвращает (уровень, сколько треков впереди)."""
    for t in tracks:
        t.is_request = True
    if len(tracks) == 1:
        layer = "singles"
        ahead = len(player.priority) + len(player.singles)
    else:
        layer = "playlists"
        ahead = len(player.priority) + len(player.singles) + len(player.playlists)
    put_tracks(tracks, layer)
    save_queue()
    return layer, ahead


ADMIN_POSITIONS = {
    "next": "следующим, сразу после текущего трека",
    "after_requests": "после заказанных из чата треков",
    "end_playlist": "в конец текущего плейлиста",
}


def enqueue_admin(tracks: List[Track], position: str) -> str:
    """Админ (веб-панель): трек/папка/ссылка в выбранное место очереди. Ничего не сбрасывает."""
    if position == "next":
        put_tracks(tracks, "priority")
    elif position == "after_requests":
        put_tracks(tracks, "singles")
    else:
        # «текущий плейлист» — плейлист из чата, если он играет или ждёт; иначе основной эфир (папка)
        if player.playlists or current_layer() == "playlists":
            put_tracks(tracks, "playlists")
        else:
            put_tracks(tracks, "base")
    save_queue()
    return ADMIN_POSITIONS.get(position, ADMIN_POSITIONS["end_playlist"])


def clear_all_queues() -> bool:
    if not save_queue(cleared=True):
        return False
    player.folder_revision += 1
    for name in LAYERS:
        layer_deque(name).clear()
    if player.loading_track is not player.current_track:
        player.loading_track = None
    if player.retry_track is not player.current_track:
        player.retry_track = None
    player.nav_pending = False
    player.active_source_type = "none"
    return True


# ---- история, «назад», «заново» ----

def remember_in_history(track: Optional[Track]):
    if track is not None:
        player.history.append(copy_track(track, "history"))


def _effective_current() -> Optional[Track]:
    """Трек, который считаем текущим. Если «назад»/«заново» уже нажали, а новый трек ещё
    не успел стартовать — текущим считаем его (он первый в priority), чтобы двойное нажатие работало."""
    if player.nav_pending and player.priority:
        return player.priority.popleft()
    return player.current_track


def restart_current() -> bool:
    """Сыграть текущий трек заново с начала."""
    if player.nav_pending:
        return True
    cur = player.current_track
    if cur is None:
        return False
    player.priority.appendleft(copy_track(cur, "priority"))
    player.skip_history_once = True
    player.nav_pending = True
    stop_current_playback()
    player.is_stopped = False
    save_queue()
    return True


def go_back() -> Optional[str]:
    """Кнопка «назад»: играет предыдущий трек, ещё раз — тот, что был до него, и т.д.
    Текущий трек при этом не теряется — он встаёт сразу за предыдущим."""
    if not player.history:
        return "restart" if restart_current() else None
    prev = player.history.pop()
    cur = _effective_current()
    if cur is not None:
        player.priority.appendleft(copy_track(cur, "priority"))
    player.priority.appendleft(copy_track(prev, "priority"))
    player.skip_history_once = player.current_track is not None
    player.nav_pending = True
    stop_current_playback()
    player.is_stopped = False
    save_queue()
    return prev.title


def play_from_history(uid: int) -> Optional[Track]:
    """▶ в истории: трек встаёт следующим (после других «следующих»), дальше очередь как была."""
    for t in reversed(player.history):
        if t.uid == uid:
            copy = copy_track(t, "priority")
            player.priority.append(copy)
            save_queue()
            return copy
    return None


# ---- плеер ----

async def pop_next_track() -> Optional[Track]:
    if not upcoming_count() and player.active_source_type == "local" and player.local_dirs:
        revision = player.folder_revision
        reloaded = await asyncio.to_thread(scan_local_folders, player.local_dirs, player.local_shuffle)
        if revision != player.folder_revision:
            return None
        if reloaded:
            put_tracks(reloaded, "base")
            save_queue()
    for name in LAYERS:
        d = layer_deque(name)
        if d:
            return d.popleft()
    return None


def best_waiting_rank() -> int:
    for i, name in enumerate(LAYERS):
        if layer_deque(name):
            return i
    return len(LAYERS)


def commit_current(track: Track):
    """Новый трек стартовал: предыдущий уходит в историю (если это не «назад»/«заново»)."""
    if player.current_track is not None and not player.skip_history_once:
        remember_in_history(player.current_track)
    player.skip_history_once = False
    player.nav_pending = False
    player.current_track = track


async def connect_voice(channel) -> discord.VoiceClient:
    """Called under voice_lock by both chat commands and the recovery loop."""
    previous = player.voice_client
    if previous and previous.guild != channel.guild:
        await previous.disconnect(force=True)
        player.voice_client = None
    cached = channel.guild.voice_client
    if cached and cached.is_connected():
        if cached.channel != channel:
            await cached.move_to(channel, timeout=18)
        vc = cached
    else:
        if cached:
            await cached.disconnect(force=True)
        vc = await channel.connect(timeout=18, reconnect=True)
        if not vc.is_connected():
            await vc.disconnect(force=True)
            raise discord.ClientException("Voice handshake did not complete")
    player.voice_client = vc
    player.voice_channel = channel
    player.voice_retry_at = 0.0
    player.voice_retry_delay = 2.0
    return vc


async def recover_voice() -> Optional[discord.VoiceClient]:
    channel = player.voice_channel
    if not gateway_available or player.voice_lock.locked() or channel is None:
        return None
    vc = player.voice_client
    if vc and vc.is_connected():
        player.voice_channel = vc.channel
        player.voice_retry_at = 0.0
        player.voice_retry_delay = 2.0
        return vc

    now = time.monotonic()
    if not player.voice_retry_at:
        # Leave the existing client time to resume before replacing it.
        player.voice_retry_at = now + (18 if channel.guild.voice_client else 0)
    if now < player.voice_retry_at:
        return None

    async with player.voice_lock:
        try:
            vc = await connect_voice(bot.get_channel(channel.id) or channel)
            log.info("Voice connection restored")
            return vc
        except (discord.Forbidden, discord.NotFound):
            player.voice_channel = None
            log.warning("The previous voice channel is unavailable")
        except Exception as error:
            delay = player.voice_retry_delay
            player.voice_retry_at = time.monotonic() + delay
            player.voice_retry_delay = min(delay * 2, 30)
            log.warning("Voice reconnect failed (%s); retrying in %gs", type(error).__name__, delay)
    return None


async def announce(message: str):
    channel = player.last_text_channel
    if not gateway_available or channel is None:
        return
    try:
        await asyncio.wait_for(channel.send(message), timeout=5)
    except (discord.DiscordException, ClientError, OSError, TimeoutError) as error:
        log.warning("Could not send playback notice (%s)", type(error).__name__)


def transient_stream_error(error: Exception) -> bool:
    if isinstance(error, yt_dlp.utils.DownloadError) and error.exc_info:
        error = error.exc_info[1] or error
    if isinstance(error, yt_dlp.utils.ExtractorError) and error.cause:
        error = error.cause
    if isinstance(error, vk_music.VKError) and error.__cause__:
        error = error.__cause__
    if isinstance(error, (StreamHTTPError, ClientResponseError)):
        return error.status == 429 or error.status >= 500
    return isinstance(error, (TransportError, ClientConnectionError, TimeoutError, OSError))


def schedule_stream_retry(track: Track) -> bool:
    if track.stream_retries >= 3:
        return False
    track.stream_retries += 1
    player.retry_track = track
    player.track_retry_at = time.monotonic() + 2 ** track.stream_retries
    player.status_text = f"Восстанавливаю поток: {track.title[:60]}"
    return True


def playback_finished(track: Track, vc: discord.VoiceClient, source: MonitoredSource, error):
    # The callback is delivered on the event loop, after the next or stop command may have run.
    if player.current_source is not source:
        return
    player.current_source = None
    if player.voice_channel is not None and not vc.is_connected():
        track.start_at += source.played_seconds
        player.retry_track = track
        player.track_retry_at = 0.0
    elif error and not track.is_local:
        track.start_at += source.played_seconds
        if source.played_seconds >= 30:
            track.stream_retries = 0
        if not schedule_stream_retry(track):
            player.status_text = f"Не удалось восстановить поток: {track.title[:60]}"
    elif error:
        player.status_text = f"Ошибка FFmpeg: {clean_error(error)[:80]}"


async def player_step():
    vc = await recover_voice()
    if not vc:
        if player.voice_channel is not None:
            player.status_text = "Восстанавливаю подключение к Discord"
        elif gateway_available:
            if player.current_track is not None:
                remember_in_history(player.current_track)
                player.current_track = None
                await update_bot_presence(None)
            player.nav_pending = player.skip_history_once = False
            if not player.is_stopped:
                player.status_text = "Не подключен к голосовому каналу"
        return
    if player.is_stopped:
        player.status_text = "Остановлено"
        return
    if player.is_switching or player.current_source or vc.is_playing() or vc.is_paused():
        return
    if player.retry_track and time.monotonic() < player.track_retry_at:
        return

    revision = player.folder_revision
    next_track = player.retry_track or await pop_next_track()
    if revision != player.folder_revision:
        return
    player.retry_track = None
    if not next_track:
        if player.current_track is not None:
            if not player.skip_history_once:
                remember_in_history(player.current_track)
            player.skip_history_once = player.nav_pending = False
            player.current_track = None
            player.active_source_type = "none"
            player.status_text = "Очередь завершена (тишина)"
            await update_bot_presence(None)
        return

    resuming = next_track is player.current_track
    player.loading_track = next_track
    player.status_text = f"Загрузка: {next_track.title[:60]}..."
    try:
        if next_track.is_local:
            stream_url, opts = next_track.source, FFMPEG_LOCAL_OPTS
            if next_track.duration is None:
                next_track.duration = await asyncio.to_thread(probe_local_duration, stream_url)
        else:
            stream_url, opts = await resolve_track_stream(next_track), FFMPEG_STREAM_OPTS
        if player.loading_track is not next_track:
            return
        if not gateway_available or vc is not player.voice_client or not vc.is_connected():
            player.retry_track, player.track_retry_at = next_track, 0.0
            return
        # Keep the existing queue priorities when a new request arrives during extraction.
        if not resuming and best_waiting_rank() < LAYERS.index(next_track.layer):
            layer_deque(next_track.layer).appendleft(next_track)
            return

        source = make_audio_source(stream_url, opts, vc, next_track.title, next_track.start_at)
        loop = asyncio.get_running_loop()

        def after_playing(error):
            if not loop.is_closed():
                loop.call_soon_threadsafe(playback_finished, next_track, vc, source, error)

        try:
            vc.play(source, after=after_playing)
        except Exception:
            source.cleanup()
            raise
        player.current_source = source
        if not resuming:
            player.is_paused = False
            commit_current(next_track)
        elif player.is_paused:
            vc.pause()
    except asyncio.CancelledError:
        if player.loading_track is next_track:
            player.retry_track, player.track_retry_at = next_track, 0.0
        raise
    except Exception as error:
        if player.loading_track is not next_track:
            return
        if not gateway_available or not vc.is_connected():
            player.retry_track, player.track_retry_at = next_track, 0.0
        elif not next_track.is_local and transient_stream_error(error) and schedule_stream_retry(next_track):
            pass
        else:
            player.nav_pending = False
            player.status_text = f"Ошибка трека: {clean_error(error)[:80]}"
            player.loading_track = None
            save_queue()
            await announce(f"⚠️ Пропуск **{next_track.title}**. Не удалось воспроизвести трек.")
        return
    finally:
        if player.loading_track is next_track:
            player.loading_track = None
            save_queue()

    if next_track.is_request:
        src_label = f"Заказ из чата ({next_track.requester})"
    elif next_track.layer != "base":
        src_label = f"{LAYER_NAMES[next_track.layer].capitalize()} ({next_track.requester})"
    elif next_track.is_local:
        src_label = "Локальная папка"
    else:
        src_label = f"Сеть ({next_track.requester})"
    player.status_text = "На паузе" if player.is_paused else f"Играет [{src_label}]"
    await update_bot_presence(next_track.title)
    if next_track.is_request and not resuming:
        await announce(f"▶️ Сейчас играет: **{next_track.title}** *(от {next_track.requester})*")


async def player_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            await player_step()
        except Exception:
            log.exception("Playback iteration failed")
        await asyncio.sleep(0.4)


# ======================== КОМАНДЫ DISCORD ========================

async def ensure_voice(ctx: commands.Context) -> bool:
    player.last_text_channel = ctx.channel
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("❌ Сначала зайди в голосовой канал!")
        return False
    channel = ctx.author.voice.channel
    async with player.voice_lock:
        await connect_voice(channel)
    return True


@bot.command(name="j", aliases=["join"])
async def cmd_join(ctx: commands.Context):
    if await ensure_voice(ctx):
        await ctx.send(f"✅ Зашел в **{ctx.author.voice.channel.name}**")


def describe_request(tracks: List[Track], layer: str, ahead: int, busy: bool, shuffled: bool) -> str:
    if layer == "singles":
        head = f"🎵 Добавлен трек: **{tracks[0].title}**"
        if not busy and ahead == 0:
            when = "сейчас заиграет"
        elif ahead == 0:
            when = "сыграет следующим, после текущего трека"
        else:
            when = f"встал в очередь заказов (перед ним ещё {ahead})"
    else:
        order = "вперемешку" if shuffled else "по порядку"
        head = f"📑 Добавлен плейлист: **{len(tracks)}** треков ({order})"
        if not busy and ahead == 0:
            when = "сейчас начнётся"
        elif ahead == 0:
            when = "начнётся после текущего трека"
        else:
            when = f"начнётся после текущего трека и ещё {ahead} в очереди"

    tail = ""
    if player.queue or player.active_source_type != "none":
        tail = "\n↩️ Потом продолжится основной эфир."
    return f"{head} — {when}.{tail}"


async def _play_request(ctx: commands.Context, query: str, shuffle: bool):
    if not await ensure_voice(ctx):
        return
    msg = await ctx.send("🔀 Загружаю и перемешиваю..." if shuffle else "🔎 Загружаю...")
    try:
        tracks = await extract_tracks_from_url(query, ctx.author.display_name, shuffle=shuffle)
        if not tracks:
            await msg.edit(content="❌ Ничего не найдено.")
            return
        busy = is_busy()
        layer, ahead = enqueue_chat(tracks)
        await msg.edit(content=describe_request(tracks, layer, ahead, busy, shuffle))
    except Exception as error:
        log.warning("Не удалось загрузить запрос (%s)", type(error).__name__)
        await msg.edit(content="❌ Не удалось загрузить трек. Проверьте ссылку и доступность источника.")


@bot.command(name="p", aliases=["play"])
async def cmd_play(ctx: commands.Context, *, query: str):
    await _play_request(ctx, query, shuffle=False)


@bot.command(name="ps", aliases=["playshuffle"])
async def cmd_play_shuffle(ctx: commands.Context, *, query: str):
    await _play_request(ctx, query, shuffle=True)


def toggle_pause() -> Optional[str]:
    vc = player.voice_client
    if not vc:
        return None
    if player.is_stopped:
        player.is_stopped = False
        player.status_text = "Продолжаю очередь"
        save_queue()
        return "▶️ Продолжаем"
    if vc.is_playing():
        vc.pause()
        player.is_paused = True
        player.status_text = "На паузе"
        return "⏸ Пауза"
    if vc.is_paused():
        vc.resume()
        player.is_paused = False
        player.status_text = "Играет"
        return "▶️ Продолжаем"
    return None


@bot.command(name="pa", aliases=["pause"])
async def cmd_pause(ctx: commands.Context):
    message = toggle_pause()
    if message:
        await ctx.send(message)


@bot.command(name="s", aliases=["skip", "next"])
async def cmd_skip(ctx: commands.Context):
    if is_busy() or player.retry_track or player.loading_track:
        stop_current_playback()
        save_queue()
        await ctx.send("⏭ Следующий трек")


@bot.command(name="b", aliases=["back", "prev"])
async def cmd_back(ctx: commands.Context):
    res = go_back()
    if res is None:
        await ctx.send("⏮ Ранее ничего не играло.")
    elif res == "restart":
        await ctx.send("🔁 Раньше ничего не играло — перезапускаю текущий трек.")
    else:
        await ctx.send(f"⏮ Назад: **{res}**")


@bot.command(name="r", aliases=["replay", "restart"])
async def cmd_restart(ctx: commands.Context):
    if restart_current():
        await ctx.send("🔁 Играю текущий трек заново.")
    else:
        await ctx.send("Сейчас ничего не играет.")


QUEUE_SECTIONS = (
    ("priority", "⏭ Следующим"),
    ("singles", "💬 Заказы из чата"),
    ("playlists", "📑 Плейлисты из чата"),
    ("base", "📂 Основной эфир"),
)


@bot.command(name="q", aliases=["queue"])
async def cmd_queue(ctx: commands.Context):
    cur = player.current_track.title if player.current_track else "Ничего не играет"
    lines = [f"🎧 **Сейчас играет:** {cur}"]
    n = 0
    for layer, caption in QUEUE_SECTIONS:
        items = list(layer_deque(layer))
        if not items:
            continue
        lines.append(f"\n**{caption} ({len(items)}):**")
        show = max(3, 12 - n)  # всего ~12 строк, но от каждого раздела хотя бы 3
        for t in items[:show]:
            n += 1
            who = f" *(от {t.requester})*" if t.is_request else ""
            lines.append(f"`{n}.` {t.title}{who}")
        if len(items) > show:
            lines.append(f"...и еще **{len(items) - show}**")
    await ctx.send("\n".join(lines)[:1990])


@bot.command(name="st", aliases=["stop"])
async def cmd_stop(ctx: commands.Context):
    if stop_player():
        await ctx.send("⏹ Воспроизведение остановлено. Очередь сохранена.")
    else:
        await ctx.send("⚠️ Воспроизведение остановлено. Не удалось сохранить очередь на диск.")


@bot.command(name="clearqueue", aliases=["cq"])
async def cmd_clear_queue(ctx: commands.Context):
    if clear_all_queues():
        await ctx.send("🗑 Очередь очищена.")
    else:
        await ctx.send("⚠️ Не удалось сохранить пустую очередь на диск.")


@bot.command(name="l", aliases=["leave"])
async def cmd_leave(ctx: commands.Context):
    async with player.voice_lock:
        vc = player.voice_client
        if vc is None and player.voice_channel is None:
            return
        stop_and_keep_queue()
        player.voice_channel = None
        player.voice_client = None
        save_queue()
        if vc:
            await vc.disconnect(force=True)
    await update_bot_presence(None)
    await ctx.send("👋 Вышел из канала.")


def build_help_embed() -> discord.Embed:
    p = PREFIX
    embed = discord.Embed(
        title="🎧 Что я умею",
        description=(
            "Играю музыку в голосовом канале: с YouTube, ВК (ссылка, плейлист или просто название) "
            "или из папки на ПК хозяина через веб-панель."
        ),
        color=0x5865F2,
    )
    embed.add_field(
        name="▶️ Воспроизведение",
        value=(
            f"`{p}j` / `{p}join` — зайти в твой голосовой канал\n"
            f"`{p}p <ссылка или название>` / `{p}play` — заказать трек или плейлист (по порядку)\n"
            f"`{p}ps <ссылка>` / `{p}playshuffle` — заказать плейлист вперемешку\n"
            "Текущий трек всегда доигрывает. Заказанный трек играет сразу после него "
            "(несколько заказов — по очереди), потом плейлисты из чата, потом основной эфир.\n"
        ),
        inline=False,
    )
    embed.add_field(
        name="🎛 Управление",
        value=(
            f"`{p}pa` / `{p}pause` — пауза / продолжить\n"
            f"`{p}s` / `{p}skip` / `{p}next` — следующий трек\n"
            f"`{p}b` / `{p}back` — предыдущий трек (ещё раз — ещё раньше)\n"
            f"`{p}r` / `{p}replay` — сыграть текущий трек заново\n"
            f"`{p}q` / `{p}queue` — показать очередь\n"
            f"`{p}st` / `{p}stop` — остановить с сохранением очереди\n"
            f"`{p}clearqueue` / `{p}cq` — очистить очередь\n"
            f"`{p}l` / `{p}leave` — выйти из канала с сохранением очереди\n"
        ),
        inline=False,
    )
    embed.add_field(
        name="ℹ️ Прочее",
        value=(
            f"`/h` или `{p}h` / `{p}help` — это сообщение\n"
            f"Музыку с ПК запускает хозяин бота через веб-панель (http://{WEB_HOST}:{WEB_PORT})."
        ),
        inline=False,
    )
    return embed


@bot.hybrid_command(name="h", aliases=["help", "помощь"], description="Показать, что умеет бот")
async def cmd_help(ctx: commands.Context):
    await ctx.send(embed=build_help_embed())


async def sync_slash_commands(guild: discord.Guild):
    """Регистрирует слэш-команды (/h) на конкретном сервере — появляются сразу, без часа ожидания."""
    try:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
    except Exception as e:
        print(f"[WARN] Не удалось зарегистрировать слэш-команды на сервере {guild.name}: {e}")


@bot.event
async def on_guild_join(guild: discord.Guild):
    global pending_panel
    if pending_panel:
        webbrowser.open(pending_panel)
        pending_panel = None
    await sync_slash_commands(guild)


# ======================== ВЕБ-ПАНЕЛЬ УПРАВЛЕНИЯ ========================

with open(os.path.join(_HERE, "panel.html"), encoding="utf-8") as panel:
    HTML_PAGE = panel.read()


async def handle_index(request):
    return web.Response(text=HTML_PAGE, content_type="text/html")


async def handle_status(request):
    bot_name = str(bot.user) if bot.user else "Подключение..."
    vc_name = (
        player.voice_client.channel.name
        if (player.voice_client and player.voice_client.is_connected())
        else f"Не в канале (напиши {PREFIX}j в Discord)"
    )
    if player.active_source_type == "local":
        src = f"С компьютера · {'вперемешку' if player.local_shuffle else 'по порядку'}"
    elif player.active_source_type == "remote":
        src = "YouTube / ВК"
    else:
        src = "Ожидание"
    extra = [f"{cap.split(' ', 1)[1].lower()}: {len(layer_deque(l))}"
             for l, cap in QUEUE_SECTIONS if l != "base" and layer_deque(l)]
    if extra:
        src += " + " + ", ".join(extra)

    def describe(track: Track) -> dict:
        origin = os.path.basename(os.path.dirname(track.source)) if track.is_local else track.requester
        if track.layer in ("priority", "singles", "playlists"):
            origin = f"{LAYER_NAMES[track.layer].capitalize()} · {track.requester}"
        return {"uid": track.uid, "title": track.title, "requester": origin or track.requester,
                "duration": track.duration, "is_local": track.is_local}

    waiting = itertools.chain.from_iterable(layer_deque(name) for name in LAYERS)
    preview = [describe(track) for track in itertools.islice(waiting, 30)]
    history = [describe(track) for track in itertools.islice(reversed(player.history), 30)]
    current = player.current_track
    position = current.start_at if current else 0
    if current and player.current_source:
        position += player.current_source.played_seconds

    return web.json_response({
        "bot_name": bot_name,
        "current_track": player.current_track.title if player.current_track else "—",
        "current_duration": player.current_track.duration if player.current_track else None,
        "current_position": round(position, 2),
        "current_origin": describe(current)["requester"] if current else "",
        "online": gateway_available,
        "playing": bool(player.voice_client and player.voice_client.is_playing()),
        "paused": player.is_paused,
        "stopped": player.is_stopped,
        "status_text": player.status_text,
        "voice_channel": vc_name,
        "source_type": src,
        "local_active": player.active_source_type == "local",
        "local_dir": player.local_dir,
        "local_dirs": player.local_dirs,
        "local_shuffle": player.local_shuffle,
        "queue_count": upcoming_count(),
        "queue_preview": preview,
        "history": history,
    })


def browse_folders(path: str) -> dict:
    if not path:
        if hasattr(os, "listdrives"):
            drives = os.listdrives()
        else:
            drives = [f"{letter}:\\" for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                      if os.path.isdir(f"{letter}:\\")]
        return {"path": "", "parent": "", "folders": drives}

    path = os.path.normpath(path.strip().strip(_QUOTE_CHARS))
    if not os.path.isabs(path) or not re.match(r"^[A-Za-z]:[\\/]", path):
        raise ValueError("Укажи полный путь с буквой диска.")
    folders = []
    with os.scandir(path) as entries:
        for entry in entries:
            try:
                if entry.is_dir():
                    folders.append(entry.path)
            except OSError:
                continue
    parent = os.path.dirname(path)
    return {"path": path, "parent": parent if parent != path else "", "folders": sorted(folders, key=str.casefold)}


async def handle_browse_folders(request):
    data = await request.json()
    path = data.get("path", "")
    if not isinstance(path, str):
        return web.json_response({"ok": False, "error": "Проверь путь к папке."})
    try:
        result = await asyncio.to_thread(browse_folders, path)
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)})
    except OSError:
        return web.json_response({"ok": False, "error": "Не удалось открыть папку. Проверь путь и доступ."})
    return web.json_response({"ok": True, **result})


async def apply_folders(raw_paths, shuffle: bool, append: bool = False):
    revision = player.folder_revision
    try:
        paths, tracks = await asyncio.to_thread(prepare_folders, raw_paths, shuffle)
    except (ValueError, OSError) as error:
        return web.json_response({"ok": False, "error": str(error)})
    if revision != player.folder_revision:
        return web.json_response({"ok": False, "error": "Эфир изменился во время загрузки. Повтори действие."})
    if append:
        put_tracks(tracks, "base")
        saved = save_queue()
        message = f"В конец очереди добавлено треков: {len(tracks)}"
    else:
        saved = start_local_mix(paths, tracks, shuffle)
        message = f"Основной эфир обновлён. Треков: {len(tracks)}"
    if not saved:
        message += ". Не удалось сохранить очередь на диск."
    return web.json_response({"ok": True, "message": message, "paths": paths, "count": len(tracks)})


async def handle_set_folder(request):
    data = await request.json()
    paths = data.get("paths", [data.get("path", "")])
    return await apply_folders(paths, bool(data.get("shuffle")), data.get("append") is True)


async def handle_play_remote(request):
    data = await request.json()
    query = data.get("query", "").strip()
    shuffle = bool(data.get("shuffle", False))
    if not query:
        return web.json_response({"ok": False, "error": "Пустой запрос"})
    try:
        tracks = await extract_tracks_from_url(query, "Web Admin", shuffle=shuffle)
        if not tracks:
            return web.json_response({"ok": False, "error": "Ничего не найдено"})
        switch_or_enqueue_remote(tracks)
        return web.json_response({"ok": True, "message": f"Запущено ({len(tracks)} треков)"})
    except Exception as e:
        return web.json_response({"ok": False, "error": clean_error(e)})


async def handle_pause(request):
    if not player.voice_client:
        return web.json_response({"ok": False, "error": "Бот не в голосовом канале"})
    message = toggle_pause()
    if message:
        return web.json_response({"ok": True, "message": message})
    return web.json_response({"ok": False, "error": "Сейчас ничего не играет"})


async def handle_skip(request):
    stop_current_playback()
    save_queue()
    return web.json_response({"ok": True, "message": "Трек пропущен"})


async def handle_toggle_shuffle(request):
    if not player.local_dirs:
        return web.json_response({"ok": False, "error": "Сначала укажи папку с музыкой"})
    return await apply_folders(player.local_dirs, not player.local_shuffle)


_WIN_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")


async def tracks_for_admin(query: str) -> List[Track]:
    """Путь к файлу / папке на ПК или ссылка (YouTube, ВК, поиск по названию)."""
    path = normalize_folder_path(query)
    if path and os.path.isfile(path):
        if not path.lower().endswith(AUDIO_EXTS):
            raise ValueError(f"Это не аудиофайл. Поддерживаются: {', '.join(AUDIO_EXTS)}")
        title = os.path.splitext(os.path.basename(path))[0]
        return [Track(title=title, source=path, is_local=True, requester="Админ")]
    if path and os.path.isdir(path):
        tracks = await asyncio.to_thread(scan_local_folders, [path], False)
        for t in tracks:
            t.requester = "Админ"
        if not tracks:
            raise ValueError("В папке нет аудиофайлов.")
        return tracks
    if _WIN_PATH_RE.match(path or ""):
        raise ValueError("Файл или папка не найдены — проверь путь.")
    return await extract_tracks_from_url(query.strip().strip(_QUOTE_CHARS), "Админ")


async def handle_admin_add(request):
    data = await request.json()
    query = (data.get("query") or "").strip()
    position = data.get("position") or "next"
    if position not in ADMIN_POSITIONS:
        return web.json_response({"ok": False, "error": "Неизвестная позиция"})
    if not query:
        return web.json_response({"ok": False, "error": "Пустой запрос"})
    try:
        tracks = await tracks_for_admin(query)
    except Exception as e:
        return web.json_response({"ok": False, "error": clean_error(e)})
    if not tracks:
        return web.json_response({"ok": False, "error": "Ничего не найдено"})
    where = enqueue_admin(tracks, position)
    what = f"«{tracks[0].title}»" if len(tracks) == 1 else f"{len(tracks)} треков"
    note = "" if (player.voice_client and player.voice_client.is_connected()) else " (бот пока не в голосовом канале)"
    return web.json_response({"ok": True, "message": f"Добавлено {what} — {where}{note}"})


async def handle_back(request):
    res = go_back()
    if res is None:
        return web.json_response({"ok": False, "error": "Ранее ничего не играло"})
    if res == "restart":
        return web.json_response({"ok": True, "message": "Раньше ничего не играло — текущий трек заново"})
    return web.json_response({"ok": True, "message": f"Назад: {res}"})


async def handle_restart(request):
    if restart_current():
        return web.json_response({"ok": True, "message": "Текущий трек заново"})
    return web.json_response({"ok": False, "error": "Сейчас ничего не играет"})


async def handle_history_play(request):
    data = await request.json()
    try:
        uid = int(data.get("uid"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Неверный трек"})
    track = play_from_history(uid)
    if not track:
        return web.json_response({"ok": False, "error": "Трек не найден в истории"})
    return web.json_response({"ok": True, "message": f"Следующим: {track.title}"})


async def handle_stop(request):
    if stop_player():
        return web.json_response({"ok": True, "message": "Остановлено, очередь сохранена"})
    return web.json_response({"ok": False, "error": "Остановлено. Не удалось сохранить очередь на диск"})


async def handle_clear_queue(request):
    if clear_all_queues():
        return web.json_response({"ok": True, "message": "Очередь очищена"})
    return web.json_response({"ok": False, "error": "Не удалось очистить сохранённую очередь"})


@web.middleware
async def same_origin_only(request, handler):
    """Ограничить доступ локальной панелью."""
    port = request.transport.get_extra_info("sockname")[1]
    allowed_hosts = {f"{WEB_HOST}:{port}", f"localhost:{port}"}
    if request.host not in allowed_hosts:
        raise web.HTTPForbidden()
    if request.method == "POST":
        origin = request.headers.get("Origin")
        allowed = {f"http://{host}" for host in allowed_hosts}
        if origin is not None and origin not in allowed:
            return web.json_response({"ok": False, "error": "Запрос с чужого сайта отклонён"}, status=403)
        # application/json нельзя отправить с чужого сайта без CORS-разрешения, которого мы не даём
        if request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "Неверный формат запроса"}, status=415)
    response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    return response


pending_panel = None


async def start_web_server():
    global pending_panel
    app = web.Application(middlewares=[same_origin_only])
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/status", handle_status)
    app.router.add_post("/api/browse_folders", handle_browse_folders)
    app.router.add_post("/api/set_folder", handle_set_folder)
    app.router.add_post("/api/play_remote", handle_play_remote)
    app.router.add_post("/api/pause", handle_pause)
    app.router.add_post("/api/skip", handle_skip)
    app.router.add_post("/api/toggle_shuffle", handle_toggle_shuffle)
    app.router.add_post("/api/stop", handle_stop)
    app.router.add_post("/api/clear_queue", handle_clear_queue)
    app.router.add_post("/api/admin_add", handle_admin_add)
    app.router.add_post("/api/back", handle_back)
    app.router.add_post("/api/restart", handle_restart)
    app.router.add_post("/api/history_play", handle_history_play)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()

    url = f"http://{WEB_HOST}:{runner.addresses[0][1]}"
    print(f"[OK] Web Admin Panel: {url}")
    if not bot.guilds and bot.application_id:
        from setup_bot import invitation
        print(f"Добавить бота на сервер — {invitation(bot.application_id)}")
        if first_setup:
            # Не перекрываем вкладку с приглашением, пока бот не добавлен на сервер.
            pending_panel = url
            return
    webbrowser.open(url)


_started = False


@bot.event
async def on_ready():
    global _started, gateway_available
    gateway_available = True
    print(f"[OK] Discord Bot connected as {bot.user}")
    # on_ready может прилететь повторно после переподключения — не запускаем всё второй раз
    if _started:
        return
    _started = True
    bot.loop.create_task(player_loop())
    bot.loop.create_task(start_web_server())
    for guild in bot.guilds:
        await sync_slash_commands(guild)


@bot.event
async def on_disconnect():
    global gateway_available
    gateway_available = False
    log.warning("Discord connection lost; waiting for the gateway")


@bot.event
async def on_resumed():
    global gateway_available
    gateway_available = True
    log.info("Discord gateway resumed")


if __name__ == "__main__":
    load_queue()
    raise_priority()
    try:
        bot.run(DISCORD_TOKEN, reconnect=True)
    except discord.LoginFailure:
        print("Discord отклонил токен. Для замены выполните py -3 start.py --setup.")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        print("Включите Message Content Intent в разделе Bot на портале Discord и перезапустите DSBot.")
        sys.exit(1)
    except (OSError, ClientError, discord.GatewayNotFound, discord.DiscordServerError):
        sys.exit(75)
