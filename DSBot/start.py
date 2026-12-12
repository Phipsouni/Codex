"""Локальное окружение и перезапуск после временного сбоя."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import venv
import zipfile

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
REQUIREMENTS = ROOT / "requirements.txt"
# Gyan.FFmpeg.Essentials 9.0.2, SHA-256 from microsoft/winget-pkgs.
BUILD = "ffmpeg-9.0.2-essentials_build"
DIGEST = "60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba"
AUDIO = ENV / "audio" / DIGEST[:12]


def prepare_audio():
    if os.name != "nt":
        if not all(shutil.which(name) for name in ("ffmpeg", "ffprobe")):
            raise RuntimeError("Установите FFmpeg и FFprobe версии 8 или новее в PATH.")
        return
    names = ("ffmpeg.exe", "ffprobe.exe")
    target = AUDIO
    if not all((target / name).is_file() for name in names):
        target.mkdir(parents=True, exist_ok=True)
        print("DSBot · Загружаю FFmpeg и FFprobe для Windows x64…", flush=True)
        with tempfile.TemporaryDirectory(dir=target) as folder:
            archive = Path(folder) / "audio.zip"
            for base in ("https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/",
                         "https://www.gyan.dev/ffmpeg/builds/packages/"):
                try:
                    with urllib.request.urlopen(base + BUILD + ".zip", timeout=60) as source, archive.open("wb") as out:
                        shutil.copyfileobj(source, out)
                    with archive.open("rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() == DIGEST:
                            break
                except OSError:
                    continue
            else:
                raise RuntimeError("Не удалось загрузить и проверить FFmpeg. Проверьте сеть и повторите запуск.")
            with zipfile.ZipFile(archive) as bundle:
                for name in names:
                    temp = Path(folder) / name
                    with bundle.open(f"{BUILD}/bin/{name}") as source, temp.open("wb") as out:
                        shutil.copyfileobj(source, out)
                    os.replace(temp, target / name)
    os.environ["PATH"] = str(target) + os.pathsep + os.environ.get("PATH", "")


def prepare():
    if not (3, 11) <= sys.version_info[:2] <= (3, 14):
        raise RuntimeError("Установите Python 3.11–3.14 x64 с python.org.")
    marker = ENV / ".requirements.sha256"
    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()
    if not PYTHON.is_file():
        print("DSBot · Создаю отдельное окружение…", flush=True)
        venv.create(ENV, with_pip=True)
        marker.unlink(missing_ok=True)
    if marker.is_file() and marker.read_text(encoding="ascii") == digest:
        return
    print("DSBot · Устанавливаю библиотеки…", flush=True)
    subprocess.run([str(PYTHON), "-m", "pip", "--disable-pip-version-check", "install",
                    "--timeout", "60", "-r", str(REQUIREMENTS)], cwd=ROOT, check=True)
    subprocess.run([str(PYTHON), "-c", "import discord, nacl, davey, yt_dlp, dotenv, aiohttp"],
                   cwd=ROOT, check=True)
    marker.write_text(digest, encoding="ascii")


def main():
    try:
        prepare()
        prepare_audio()
        args = sys.argv[1:]
        while True:
            result = subprocess.run([str(PYTHON), "Bot.py", *args], cwd=ROOT)
            if result.returncode != 75:
                return result.returncode
            print("Нет связи с Discord. Повтор через 10 секунд…", flush=True)
            time.sleep(10)
            args = []
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"DSBot · Ошибка запуска: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
