# -*- coding: utf-8 -*-
"""
全域快捷鍵：在任何程式（瀏覽器、Word、PDF、LINE…）選取文字後按快捷鍵，
自動複製選取的文字並交給 on_text 處理。

預設快捷鍵 Ctrl+Alt+J（Mac 為 Ctrl+Option+J），可用環境變數 FJUD_HOTKEY 改，
格式同 pynput，例如 "<ctrl>+<shift>+j"。
"""
from __future__ import annotations

import sys
import threading
import time

DEFAULT_HOTKEY = "<ctrl>+<alt>+j"


def describe(combo: str) -> str:
    names = {"<ctrl>": "Ctrl", "<alt>": "Option" if sys.platform == "darwin" else "Alt",
             "<shift>": "Shift", "<cmd>": "Cmd"}
    return " + ".join(names.get(p, p.upper()) for p in combo.split("+"))


def start(on_text, combo: str = DEFAULT_HOTKEY):
    """啟動快捷鍵監聽（背景執行緒）。失敗時丟出例外，呼叫端可改用手動貼上。"""
    from pynput import keyboard
    import pyperclip

    Key = keyboard.Key
    ctl = keyboard.Controller()
    copy_mod = Key.cmd if sys.platform == "darwin" else Key.ctrl
    lock = threading.Lock()

    def grab():
        if not lock.acquire(blocking=False):      # 連按時只處理一次
            return
        try:
            time.sleep(0.12)
            # 使用者手指可能還按著 Ctrl/Alt，先放開，否則送出的會是 Ctrl+Alt+C
            # （不要放開 AltGr：在 Linux 會讓 X 連線出錯；Cmd 只有 Mac 需要）
            keys = [Key.alt, Key.alt_l, Key.alt_r, Key.shift, Key.shift_r,
                    Key.ctrl, Key.ctrl_l, Key.ctrl_r]
            if sys.platform == "darwin":
                keys.append(Key.cmd)
            for k in keys:
                try:
                    ctl.release(k)
                except Exception:
                    pass
            try:
                old = pyperclip.paste() or ""
            except Exception:
                old = ""
            marker = f"⁣fjud{time.time()}"
            try:
                pyperclip.copy(marker)
            except Exception:
                pass
            with ctl.pressed(copy_mod):
                ctl.tap("c")
            text = ""
            for _ in range(20):                    # 最多等 1 秒讓程式完成複製
                time.sleep(0.05)
                try:
                    cur = pyperclip.paste() or ""
                except Exception:
                    cur = ""
                if cur != marker:
                    text = cur
                    break
            # 還原剪貼簿，不影響使用者原本複製的內容
            try:
                pyperclip.copy(old)
            except Exception:
                pass
            if not text.strip():
                text = old                         # 沒選取文字 → 改用剪貼簿原本的內容
            on_text(text)
        except Exception as e:
            print("快捷鍵處理失敗：", e, file=sys.stderr)
        finally:
            lock.release()

    hk = keyboard.GlobalHotKeys({combo: lambda: threading.Thread(target=grab, daemon=True).start()})
    hk.daemon = True
    hk.start()
    return hk
