"""One paced 48 kHz stereo PCM stream for OBS and optional Discord."""
import asyncio
import logging
import queue
import discord
from aiohttp import web

STREAM_FILTER = (
    "loudnorm=I=-15:LRA=6:TP=-2,aresample=48000,"
    "acompressor=threshold=0.16:ratio=2:attack=12:release=230:knee=2.1:"
    "makeup=1.23:link=maximum:detection=rms,"
    "alimiter=limit=0.79:attack=5:release=100:level=0:latency=1"
)


class Mirror(discord.AudioSource):
    def __init__(self):
        self.frames = queue.Queue(6)
        self.closed = False

    def read(self):
        if self.closed:
            return b""
        try:
            return self.frames.get(timeout=.04)
        except queue.Empty:
            return bytes(3840)

    def cleanup(self):
        self.closed = True


class Broadcast:
    def __init__(self):
        self.clients = set()
        self.source = self.voice = self.mirror = None
        self.paused = False

    def is_connected(self):
        return True

    def is_playing(self):
        return self.source is not None and not self.paused

    def is_paused(self):
        return self.paused

    def pause(self):
        self.paused = True
        if self.mirror:
            self.voice.pause()

    def resume(self):
        self.paused = False
        if self.mirror:
            self.voice.resume()

    def stop(self):
        self.source = None
        self.paused = False
        if self.mirror:
            self.mirror.cleanup()
            self.voice.stop()
            self.mirror = None

    def attach(self, voice):
        if self.mirror and self.voice is not voice:
            self.mirror.cleanup()
            self.voice.stop()
            self.mirror = None
        self.voice = voice

    def publish(self, data):
        for frames in self.clients:
            if frames.full():
                frames.get_nowait()
            frames.put_nowait(data)
        if self.voice and self.voice.is_connected():
            if not self.mirror or self.mirror.closed:
                self.mirror = Mirror()
                try:
                    self.voice.play(self.mirror, bitrate=min(384, max(32, self.voice.channel.bitrate // 1000)))
                except Exception:
                    logging.exception("Discord audio unavailable")
                    self.mirror = self.voice = None
                    return
            frames = self.mirror.frames
            if frames.full():
                frames.get_nowait()
            frames.put_nowait(data)

    def play(self, source, *, after):
        self.source = source
        self.task = asyncio.create_task(self.pump(source, after))

    async def pump(self, source, after):
        loop = asyncio.get_running_loop()
        due = loop.time()
        error = None
        try:
            while self.source is source:
                data = await asyncio.to_thread(source.read)
                if not data:
                    error = source._current_error
                    break
                while self.paused and self.source is source:
                    await asyncio.sleep(.02)
                if self.source is not source:
                    break
                self.publish(data)
                due = max(due + .02, loop.time())
                await asyncio.sleep(due - loop.time())
        except Exception as exc:
            error = exc
        finally:
            if self.source is source:
                self.stop()
            after(error)
            await asyncio.to_thread(source.cleanup)

    async def stream(self, request):
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=128)
        await ws.prepare(request)
        frames = asyncio.Queue(12)
        self.clients.add(frames)

        async def send():
            try:
                while not ws.closed:
                    await ws.send_bytes(await frames.get())
            finally:
                await ws.close()

        task = asyncio.create_task(send())
        try:
            async for _ in ws:
                break
        finally:
            self.clients.discard(frames)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return ws
