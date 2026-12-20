"""Global Windows shortcuts, delivered by the OS without a keyboard hook."""
import asyncio
import concurrent.futures
import ctypes
from ctypes import wintypes
import queue
import threading

ACTIONS = ('pause', 'stop', 'skip', 'back')
KEYS = {**{c: ord(c) for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'},
        **{f'F{i}': 111+i for i in range(1, 25) if i != 12},
        **{f'Num{i}': 96+i for i in range(10)},
        'Space': 32, 'Left': 37, 'Up': 38, 'Right': 39, 'Down': 40,
        'Home': 36, 'End': 35, 'PageUp': 33, 'PageDown': 34,
        'Backspace': 8, 'Tab': 9, 'Enter': 13, 'Pause': 19, 'CapsLock': 20,
        'Escape': 27, 'PrintScreen': 44, 'Insert': 45, 'Delete': 46, 'ContextMenu': 93,
        'NumMultiply': 106, 'NumAdd': 107, 'NumSubtract': 109, 'NumDecimal': 110, 'NumDivide': 111,
        'NumLock': 144, 'ScrollLock': 145, 'BrowserBack': 166, 'BrowserForward': 167,
        'BrowserRefresh': 168, 'BrowserStop': 169, 'BrowserSearch': 170,
        'BrowserFavorites': 171, 'BrowserHome': 172, 'AudioVolumeMute': 173,
        'AudioVolumeDown': 174, 'AudioVolumeUp': 175, 'LaunchMail': 180,
        'LaunchMediaPlayer': 181, 'LaunchApp1': 182, 'LaunchApp2': 183,
        'Semicolon': 186, 'Equal': 187, 'Comma': 188, 'Minus': 189, 'Period': 190,
        'Slash': 191, 'Backquote': 192, 'BracketLeft': 219, 'Backslash': 220,
        'BracketRight': 221, 'Quote': 222, 'IntlBackslash': 226,
        'MediaNext': 176, 'MediaPrev': 177, 'MediaStop': 178, 'MediaPlay': 179}
MODS = {'Ctrl': 2, 'Alt': 1, 'Shift': 4}
UPDATE = 0x8001


def parse(value):
    if not isinstance(value, str):
        raise ValueError('Неверное сочетание.')
    *mods, key = value.split('+')
    if key not in KEYS or not set(mods) <= MODS.keys() or len(mods) != len(set(mods)):
        raise ValueError('Неподдерживаемая клавиша.')
    return sum(MODS[m] for m in mods), KEYS[key]


class Hotkeys:
    def __init__(self, callback):
        self.loop = asyncio.get_running_loop()
        self.callback = callback
        self.pending = queue.SimpleQueue()
        self.ready = threading.Event()
        self.active = {}
        self.serial = 0
        self.api = ctypes.WinDLL('user32', use_last_error=True)
        self.thread = threading.Thread(target=self.run, name='DSBot hotkeys', daemon=True)
        self.thread.start()

    def run(self):
        msg = wintypes.MSG()
        self.api.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.ready.set()
        try:
            while self.api.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == UPDATE:
                    mapping, result = self.pending.get()
                    try:
                        self.replace(mapping)
                    except Exception as exc:
                        result.set_exception(exc)
                    else:
                        result.set_result(None)
                elif msg.message == 0x312:  # WM_HOTKEY
                    for ident, action in self.active.values():
                        if ident == msg.wParam and not self.loop.is_closed():
                            self.loop.call_soon_threadsafe(self.callback, action)
                            break
        finally:
            for ident, _ in self.active.values():
                self.api.UnregisterHotKey(None, ident)

    def replace(self, mapping):
        if not isinstance(mapping, dict) or not mapping.keys() <= set(ACTIONS):
            raise ValueError('Неверная команда.')
        wanted = {parse(value): action for action, value in mapping.items()}
        if len(wanted) != len(mapping):
            raise ValueError('Назначьте разные сочетания для разных действий.')
        new = {}
        for combo, action in wanted.items():
            if combo in self.active:
                ident = self.active[combo][0]
            else:
                self.serial = self.serial % 0xBFFF + 1
                ident = self.serial
                if not self.api.RegisterHotKey(None, ident, combo[0] | 0x4000, combo[1]):
                    for key, (added, _) in new.items():
                        if key not in self.active:
                            self.api.UnregisterHotKey(None, added)
                    raise ValueError(f'{mapping[action]} занято или недоступно. Выберите другое сочетание.')
            new[combo] = ident, action
        for combo, (ident, _) in self.active.items():
            if combo not in new:
                self.api.UnregisterHotKey(None, ident)
        self.active = new

    async def apply(self, mapping):
        if not self.ready.wait(1) or not self.thread.is_alive():
            raise RuntimeError('Нет связи с Windows.')
        result = concurrent.futures.Future()
        self.pending.put((mapping, result))
        if not self.api.PostThreadMessageW(self.thread.native_id, UPDATE, 0, 0):
            self.pending.get()
            raise RuntimeError('Не удалось применить сочетания.')
        await asyncio.shield(asyncio.wrap_future(result))

    def close(self):
        self.api.PostThreadMessageW(self.thread.native_id, 0x12, 0, 0)
        self.thread.join(timeout=1)
