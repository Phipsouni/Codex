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
import queue
import threading

ROOT = Path(__file__).resolve().parent
HOME = ROOT.parent
DATA = HOME / "data"
ENV = HOME / ".venv" if (HOME / ".venv" / "pyvenv.cfg").is_file() else ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
REQUIREMENTS = ROOT / "requirements.txt"
# Gyan.FFmpeg.Essentials 9.0.2, SHA-256 from microsoft/winget-pkgs.
BUILD = "ffmpeg-9.0.2-essentials_build"
DIGEST = "60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba"
AUDIO = ENV / "audio" / DIGEST[:12]


def console_status(step, text, percent=None):
    progress = f" · {percent}%" if percent is not None else ""
    print(f"[{step}/5] {text}{progress}", flush=True)


def prepare_audio(report=console_status):
    if os.name != "nt":
        if not all(shutil.which(name) for name in ("ffmpeg", "ffprobe")):
            raise RuntimeError("Установите FFmpeg и FFprobe версии 8 или новее в PATH.")
        return
    names = ("ffmpeg.exe", "ffprobe.exe")
    target = AUDIO
    if not all((target / name).is_file() for name in names):
        target.mkdir(parents=True, exist_ok=True)
        report(4, "Загрузка FFmpeg и FFprobe для Windows x64")
        with tempfile.TemporaryDirectory(dir=target) as folder:
            archive = Path(folder) / "audio.zip"
            for base in ("https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/",
                         "https://www.gyan.dev/ffmpeg/builds/packages/"):
                try:
                    with urllib.request.urlopen(base + BUILD + ".zip", timeout=60) as source, archive.open("wb") as out:
                        total = int(source.headers.get("Content-Length") or 0)
                        size = 0
                        last = -1
                        while chunk := source.read(1024 * 1024):
                            out.write(chunk)
                            size += len(chunk)
                            percent = min(100, size * 100 // total) if total else None
                            if percent != last or not total:
                                report(4, f"FFmpeg и FFprobe · скачано {size / 1_000_000:.1f} МБ", percent)
                                last = percent
                    report(4, "Проверка контрольной суммы FFmpeg")
                    with archive.open("rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() == DIGEST:
                            break
                except OSError:
                    continue
            else:
                raise RuntimeError("Не удалось загрузить и проверить FFmpeg. Проверьте сеть и повторите запуск.")
            with zipfile.ZipFile(archive) as bundle:
                for name in names:
                    report(4, "Распаковка " + name)
                    temp = Path(folder) / name
                    with bundle.open(f"{BUILD}/bin/{name}") as source, temp.open("wb") as out:
                        shutil.copyfileobj(source, out)
                    os.replace(temp, target / name)
    report(4, "FFmpeg и FFprobe готовы", 100)
    os.environ["PATH"] = str(target) + os.pathsep + os.environ.get("PATH", "")


def prepare(report=console_status):
    if not (3, 11) <= sys.version_info[:2] <= (3, 14):
        raise RuntimeError("Установите Python 3.11–3.14 x64 с python.org.")
    marker = ENV / ".requirements.sha256"
    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()
    if not PYTHON.is_file() or subprocess.run([str(PYTHON), "-V"], capture_output=True).returncode:
        report(2, "Создание отдельного окружения Python")
        venv.create(ENV, with_pip=True)
        marker.unlink(missing_ok=True)
    report(3, "Проверка библиотек Python")
    if marker.is_file() and marker.read_text(encoding="ascii") == digest:
        check = subprocess.run([str(PYTHON), "-c", "import discord, nacl, davey, yt_dlp, dotenv, aiohttp"],
                               capture_output=True)
        if not check.returncode:
            return
    report(3, "Загрузка библиотек Discord, yt-dlp и aiohttp")
    cmd = [str(PYTHON), "-m", "pip", "--disable-pip-version-check", "install",
           "--progress-bar", "off", "--timeout", "60", "-r", str(REQUIREMENTS)]
    with subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf8", errors="replace", env={**os.environ, "PYTHONIOENCODING":"utf-8"}) as pip:
        for line in pip.stdout:
            print(line.rstrip(), flush=True)
            parts = line.split()
            if len(parts) > 1 and parts[0] in ("Collecting", "Downloading"):
                report(3, "Загрузка · " + parts[1].split(".whl")[0][:55])
            elif line.startswith("Installing collected packages"):
                report(3, "Установка загруженных библиотек")
        if pip.wait():
            raise RuntimeError("Не удалось установить библиотеки. Подробности в консоли.")
    report(3, "Проверка установленных библиотек")
    subprocess.run([str(PYTHON), "-c", "import discord, nacl, davey, yt_dlp, dotenv, aiohttp"],
                   cwd=ROOT, check=True)
    marker.write_text(digest, encoding="ascii")


def prepare_with_progress():
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("DSBot  /  Подготовка")
    root.configure(bg="#101326", padx=28, pady=24)
    root.resizable(False, False)
    title = tk.Label(root, text="Подготовка плеера", font=("Segoe UI",16,"bold"),
                     fg="white", bg="#101326")
    title.pack(anchor="w")
    status = tk.Label(root, text="Проверка компонентов", font=("Segoe UI",11),
                      fg="#cccaf8", bg="#101326", anchor="w", justify="left", wraplength=440)
    status.pack(fill="x", pady=(12,16))
    bar = ttk.Progressbar(root, length=440, mode="indeterminate")
    bar.pack()
    bar.start(16)
    hint = tk.Label(root, text="Первый запуск может занять несколько минут.", font=("Segoe UI",10),
                    fg="#b6bddb", bg="#101326")
    hint.pack(anchor="w",pady=(12,0))
    root.eval("tk::PlaceWindow . center")
    events = queue.SimpleQueue()
    errors = []

    def report(step, text, percent=None):
        console_status(step, text, percent)
        events.put((step, text, percent))

    def install():
        try:
            report(2, "Проверка окружения Python")
            prepare(report)
            prepare_audio(report)
            report(5, "Открываю панель управления", 100)
        except Exception as exc:
            errors.append(exc)
        finally:
            events.put(None)

    def poll():
        while not events.empty():
            event = events.get()
            if event is None:
                bar.stop()
                root.after(150, root.destroy)
                return
            step, text, percent = event
            title.config(text=f"Шаг {step} из 5  ·  " + {2:"Окружение",3:"Библиотеки",4:"Аудио",5:"Запуск"}[step])
            status.config(text=text + (f"  ·  {percent}%" if percent is not None else ""))
            if percent is None and str(bar["mode"]) != "indeterminate":
                bar.config(mode="indeterminate")
                bar.start(16)
            elif percent is not None:
                bar.stop()
                bar.config(mode="determinate", value=percent)
        root.after(70, poll)

    root.protocol("WM_DELETE_WINDOW", lambda: hint.config(text="Подготовка завершится автоматически."))
    worker = threading.Thread(target=install)
    worker.start()
    root.after(50, poll)
    root.mainloop()
    worker.join()
    if errors:
        raise RuntimeError(str(errors[0])) from errors[0]


def choose_mode():
    import tkinter as tk
    root = tk.Tk()
    root.title("DSBot  /  Studio")
    root.configure(bg="#101326")
    root.resizable(False, False)
    result = []
    title = tk.Label(root, text="Что запустить?", font=("Segoe UI", 19, "bold"),
                     bg="#101326", fg="white")
    title.pack(pady=22)
    box = tk.Frame(root, bg="#101326")
    box.pack(padx=28, pady=(0, 24))

    def select(key):
        if key in ("both", "back"):
            render(key == "both")
        else:
            result.append(key)
            root.destroy()

    def render(both=False):
        for button in box.winfo_children():
            button.destroy()
        title.config(text="Как играть музыку?" if both else "Что запустить?")
        choices = ([("Совместно   ·   одна очередь", "shared"),
                    ("Отдельно   ·   две очереди", "separate"), ("← Назад", "back")]
                   if both else [("Discord-бот", "discord"), ("Плеер OBS", "obs"),
                                 ("Discord + OBS", "both")])
        for (label, key), color in zip(choices, ("#354baf", "#693ac0", "#993677")):
            tk.Button(box, text=label, width=31, pady=11, relief="flat", cursor="hand2",
                      font=("Segoe UI", 12), bg=color, fg="white", activebackground="#decfff",
                      command=lambda k=key: select(k)).pack(pady=5)

    render()
    root.eval("tk::PlaceWindow . center")
    root.mainloop()
    return result[0] if result else None


def migrate_data():
    DATA.mkdir(exist_ok=True)
    names = [".env", "cookies", "library_state.json", "queue_state.json", "presets.json",
             "obs_queue_state.json", "obs_library_state.json", "hotkeys_obs.json",
             "hotkeys_discord.json", "hotkeys_shared.json"]
    for name in names:
        old, new = HOME / name, DATA / name
        if old.exists() and not new.exists():
            old.rename(new)


def run_modes(mode, args):
    import socket
    modes = ["obs", "discord"] if mode == "separate" else [mode]
    panel_args = ["--paired"] if mode == "separate" else []
    for port in ([8765] if mode == "discord" else [18765] if mode == "obs" else [8765, 18765]):
        with socket.socket() as check:
            try:
                check.bind(("127.0.0.1", port))
            except OSError:
                raise RuntimeError(f"Порт {port} занят. Закройте предыдущий экземпляр плеера.")
    if any((HOME / name).exists() for name in (".env", "queue_state.json", "obs_queue_state.json")):
        for port in (8765, 18765):
            with socket.socket() as check:
                check.settimeout(.3)
                if check.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError("Для переноса настроек сначала закройте оба старых плеера.")
    migrate_data()
    children = {}
    try:
        while True:
            for key in modes:
                child = children.get(key)
                if child is None:
                    children[key] = subprocess.Popen(
                        [str(PYTHON), "Bot.py", "--worker", key, *panel_args, *args], cwd=ROOT)
                elif child.poll() is not None:
                    if child.returncode == 75:
                        print("Нет связи с Discord. Повтор через 10 секунд…", flush=True)
                        time.sleep(10)
                        args = []
                        del children[key]
                    elif len(modes) > 1:
                        print(f"{key} остановлен. Второй плеер продолжает работу.", flush=True)
                        modes = [other for other in modes if other != key]
                        break
                    else:
                        return child.returncode
            time.sleep(.4)
    finally:
        for child in children.values():
            if child.poll() is None:
                child.terminate()


def main():
    try:
        args = sys.argv[1:]
        mode = choose_mode()
        if not mode:
            return 0
        prepare_with_progress()
        return run_modes(mode, args)
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"DSBot · Ошибка запуска: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
