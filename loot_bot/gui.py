"""
gui.py (loot_bot)
=================
Okno bota pętli JUST LOOT: wybór urządzenia, Start/Stop, harmonogram,
podgląd ekranu z rozpoznanym ekranem, liczniki (JUST LOOT, walki, pokoje,
rifty, dropy), licznik kliknięć i mapa kliknięć wybranego przycisku.

    python loot_bot/gui.py
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np

import loot
import screens
import arena_bot as ab

CLICKS_FILE = loot.HERE / "clicks.json"
SCREEN_NAMES = {d.name: d.label for d in screens.SCREENS}
MAP_TEMPLATES = {"just_loot": "just_loot", "proceed": "proceed", "leave_room": "leave_room", "leave_confirm": "tap_again", "tap_continue": "tap_continue", "egg_keep": "keep_egg",
                 "keep_current": "keep_current", "continue": "continue", "abyssal": "abyssal"}


def to_photo(img_bgr: np.ndarray) -> tk.PhotoImage:
    _ok, buf = cv2.imencode(".png", img_bgr)
    return tk.PhotoImage(data=base64.b64encode(buf.tobytes()))


class QueueLogHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record):
        self.q.put(("log", self.format(record)))


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Just Loot – Loot")
        root.configure(bg="#111")
        root.geometry("1100x720")
        root.minsize(600, 420)
        self.events: queue.Queue = queue.Queue()
        self.adb_path = os.environ.get("ADB_PATH") or ab.default_adb_path()
        self.stop_event: threading.Event | None = None
        self.thread: threading.Thread | None = None
        self.bot: loot.LootBot | None = None
        self.start_at: float | None = None
        self.stop_at: float | None = None
        self.session_taps: dict[str, int] = {}
        self.clicks: dict[str, list] = self._load_clicks()
        self.crops: dict[str, np.ndarray] = {}
        self.last_frame: loot.LootFrame | None = None
        self._photos = {}
        self._redraw_pending = None

        handler = QueueLogHandler(self.events)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)

        self._build()
        self.refresh_devices()
        self._update_stats()
        root.after(100, self._pump)
        root.after(1000, self._tick)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------ UI
    def _build(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        for w in ("TFrame", "TLabel", "TLabelframe", "TLabelframe.Label"):
            style.configure(w, background="#111", foreground="#ddd")
        style.configure("Big.TLabel", font=("Segoe UI", 14, "bold"), foreground="#7ee08a")
        style.configure("Dim.TLabel", foreground="#888")

        top = ttk.Frame(self.root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Urządzenie:").pack(side="left")
        self.device_var = tk.StringVar()
        self.device_box = ttk.Combobox(top, textvariable=self.device_var, width=22)
        self.device_box.pack(side="left", padx=4)
        ttk.Button(top, text="Odśwież", command=self.refresh_devices).pack(side="left")
        self.start_btn = ttk.Button(top, text="▶ Start", command=self.start)
        self.start_btn.pack(side="left", padx=(12, 4))
        self.stop_btn = ttk.Button(top, text="■ Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left")
        self.status_var = tk.StringVar(value="zatrzymany")
        ttk.Label(top, textvariable=self.status_var).pack(side="left", padx=12)

        timer = ttk.Frame(self.root, padding=(8, 0, 8, 6))
        timer.pack(fill="x")
        ttk.Label(timer, text="⏱ Start od:").pack(side="left")
        self.start_var = tk.StringVar()
        e1 = ttk.Entry(timer, textvariable=self.start_var, width=6)
        e1.pack(side="left", padx=4)
        ttk.Label(timer, text="Koniec:").pack(side="left", padx=(6, 0))
        self.timer_var = tk.StringVar()
        e2 = ttk.Entry(timer, textvariable=self.timer_var, width=6)
        e2.pack(side="left", padx=4)
        for e in (e1, e2):
            e.bind("<Return>", lambda ev: self.set_timer())
        ttk.Label(timer, text="(8:00 · 23:15, 90 = 90 min, 1h30)",
                  style="Dim.TLabel").pack(side="left")
        ttk.Button(timer, text="Ustaw", command=self.set_timer).pack(side="left", padx=(8, 4))
        ttk.Button(timer, text="Anuluj", command=self.cancel_timer).pack(side="left")
        self.timer_info_var = tk.StringVar(value="harmonogram wyłączony")
        self.timer_label = ttk.Label(self.root, textvariable=self.timer_info_var,
                                     padding=(8, 0, 8, 6))
        self.timer_label.pack(fill="x")

        body = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=2, uniform="col")
        body.columnconfigure(1, weight=3, uniform="col")
        body.rowconfigure(0, weight=1)

        left = ttk.LabelFrame(body, text="Ekran", padding=4)
        left.grid(row=0, column=0, sticky="nsew")
        self.screen_var = tk.StringVar(value="–")
        ttk.Label(left, textvariable=self.screen_var).pack(fill="x")
        self.preview = tk.Canvas(left, bg="#000", highlightthickness=0, width=200, height=200)
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Configure>", lambda e: self._schedule_redraw())

        right = ttk.Frame(body, padding=(8, 0, 0, 0))
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        right.rowconfigure(3, weight=1)

        st = ttk.LabelFrame(right, text="Ta sesja", padding=8)
        st.grid(row=0, column=0, sticky="ew")
        self.stats_var = tk.StringVar()
        ttk.Label(st, textvariable=self.stats_var, style="Big.TLabel",
                  wraplength=520).pack(anchor="w")
        self.stats2_var = tk.StringVar()
        ttk.Label(st, textvariable=self.stats2_var, wraplength=520).pack(anchor="w")
        self.timing_var = tk.StringVar()
        ttk.Label(st, textvariable=self.timing_var, style="Dim.TLabel").pack(anchor="w")
        self.sent_var = tk.StringVar()
        ttk.Label(st, textvariable=self.sent_var).pack(anchor="w", pady=(6, 0))
        self.sent_detail_var = tk.StringVar()
        ttk.Label(st, textvariable=self.sent_detail_var, style="Dim.TLabel",
                  wraplength=520).pack(anchor="w")

        mp = ttk.LabelFrame(right, text="Mapa kliknięć", padding=4)
        mp.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        bar = ttk.Frame(mp)
        bar.pack(fill="x")
        self.map_key = tk.StringVar(value="just_loot")
        box = ttk.Combobox(bar, textvariable=self.map_key, state="readonly", width=18,
                           values=list(loot.ACTIONS))
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda e: self.redraw_map())
        self.map_info = tk.StringVar()
        ttk.Label(bar, textvariable=self.map_info, style="Dim.TLabel").pack(side="left", padx=8)
        ttk.Button(bar, text="Wyczyść", command=self.clear_clicks).pack(side="right")
        self.map = tk.Canvas(mp, bg="#000", highlightthickness=0, width=200, height=80)
        self.map.pack(fill="both", expand=True, pady=(4, 0))
        self.map.bind("<Configure>", lambda e: self._schedule_redraw())

        log_box = ttk.LabelFrame(right, text="Log", padding=4)
        log_box.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        self.log = tk.Text(log_box, height=4, width=40, bg="#000", fg="#ccc",
                           relief="flat", font=("Consolas", 9))
        self.log.pack(fill="both", expand=True)

    # ------------------------------------------------------------ urządzenia
    def refresh_devices(self):
        devs = ab.list_devices(self.adb_path)
        for inst in ab.load_instances(loot.CONFIG_PATH):
            s = inst.get("serial")
            if s and s not in devs:
                devs.append(s)
        self.device_box["values"] = devs
        if devs and self.device_var.get() not in devs:
            self.device_var.set(devs[0])
        logging.info("urządzenia: %s", ", ".join(devs) or "brak")

    # ------------------------------------------------------------ start/stop
    def start(self):
        serial = self.device_var.get().strip()
        if not serial or self.thread:
            return
        self.stop_event = threading.Event()
        try:
            self.bot = loot.LootBot(loot.load_config(serial), self.adb_path, self.stop_event,
                                    on_click=lambda e: self.events.put(("click", e)),
                                    on_frame=lambda e: self.events.put(("frame", e)))
        except Exception as e:
            logging.error("nie mogę wystartować: %s", e)
            return
        self.bot.start_at, self.bot.stop_at = self.start_at, self.stop_at
        self.session_taps = {}
        self._update_stats()
        self.thread = threading.Thread(target=self.bot.run, daemon=True)
        self.thread.start()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set(f"działa: {serial}")

    def stop(self):
        if self.stop_event:
            self.stop_event.set()
        self.stop_btn.configure(state="disabled")
        self.status_var.set("zatrzymywanie…")

    def on_close(self):
        if self.stop_event:
            self.stop_event.set()
        self.root.destroy()

    # ------------------------------------------------------------ harmonogram
    def set_timer(self):
        a, b = self.start_var.get().strip(), self.timer_var.get().strip()
        if not a and not b:
            self.cancel_timer()
            return
        try:
            self.start_at, self.stop_at = ab.make_window(a, b)
        except ValueError:
            self.timer_info_var.set("nie rozumiem – start np. 8:00, koniec np. 23:15, 90 albo 1h30")
            self.timer_label.configure(foreground="#ff7b7b")
            return
        if self.bot:
            self.bot.start_at, self.bot.stop_at = self.start_at, self.stop_at
        self._update_timer()

    def cancel_timer(self):
        self.start_at = self.stop_at = None
        if self.bot:
            self.bot.start_at = self.bot.stop_at = None
        self.timer_label.configure(foreground="#ddd")
        self.timer_info_var.set("harmonogram wyłączony")

    def _update_timer(self):
        start = self.bot.start_at if self.bot else self.start_at
        stop = self.bot.stop_at if self.bot else self.stop_at
        if start is None and stop is None:
            return
        now = time.time()
        hm = lambda t: time.strftime("%H:%M", time.localtime(t))

        def left(t):
            h, rem = divmod(max(0, int(t - now)), 3600)
            return f"{h}:{rem // 60:02d}:{rem % 60:02d}"

        idle = "" if self.bot else " (po kliknięciu Start)"
        if start is None:
            txt, col = f"koniec o {hm(stop)} – zostało {left(stop)}{idle}", "#ddd"
        elif now < start:
            span = f"{hm(start)}–{hm(stop)}" if stop else f"od {hm(start)}"
            txt, col = f"okno {span} · gra wyłączona, start za {left(start)}{idle}", "#aaa"
        elif stop is None:
            txt, col = f"od {hm(start)} · gra włączona{idle}", "#7ee08a"
        else:
            txt, col = (f"okno {hm(start)}–{hm(stop)} · gra włączona, koniec za {left(stop)}{idle}",
                        "#7ee08a")
        self.timer_info_var.set(txt)
        self.timer_label.configure(foreground=col)

    # ----------------------------------------------------------- zdarzenia
    def _pump(self):
        frame = None
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "log":
                    self.log.insert("end", data + "\n")
                    self.log.see("end")
                elif kind == "click":
                    self.on_click(data)
                elif kind == "frame":
                    frame = data
        except queue.Empty:
            pass
        if frame is not None:
            self.last_frame = frame
            d = frame.det
            self.screen_var.set(f"{SCREEN_NAMES.get(d.screen, 'nieznany (walka / animacja)')}"
                                f" · {d.score:.2f}")
            self.render_preview()
        self.root.after(100, self._pump)

    def _tick(self):
        self._update_timer()
        self._update_stats()
        if self.thread and not self.thread.is_alive():
            self.thread = None
            self.bot = None
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.status_var.set("zatrzymany")
        self.root.after(1000, self._tick)

    def _update_stats(self):
        s = self.bot.stats if self.bot else None
        if s:
            self.stats_var.set(f"JUST LOOT {s['loot']} · walki {s['fights']} · "
                               f"dropy {s['drops']}")
            self.stats2_var.set(f"pokoje opuszczone {s['rooms']} · rifty {s['rifts']} "
                                f"(abyssal {s['rifts_abyssal']}) · Keep Current {s['keep']} · runy {s['runes']} · jajka {s['eggs']}")
        elif not self.stats_var.get():
            self.stats_var.set("–")
        t = self.bot.timing if self.bot else {}
        if t:
            share = self.bot.source_share()
            if share is not None:
                self._live_share = share
            share = getattr(self, "_live_share", 0.0)
            src = (f"obraz: na żywo {share:.0%}, zrzuty {1 - share:.0%}"
                   + (f" ({t['shot']:.0f} ms)" if "shot" in t else ""))
            self.timing_var.set(f"{src} · rozpoznanie {t.get('detect', 0):.0f} ms · "
                                f"tapnięcie {t.get('tap', 0):.0f} ms")
        sess = sum(self.session_taps.values())
        total = sum(len(v) for v in self.clicks.values())
        self.sent_var.set(f"kliknięcia wysłane do gry: {sess} w tej sesji · łącznie {total}")
        self.sent_detail_var.set(" · ".join(f"{loot.ACTIONS.get(k, k)} {n}"
                                            for k, n in self.session_taps.items())
                                 or "w tej sesji jeszcze nic")

    def on_click(self, e: ab.ClickEvent):
        self.session_taps[e.key] = self.session_taps.get(e.key, 0) + 1
        self.clicks.setdefault(e.key, []).append((round(e.fx, 4), round(e.fy, 4)))
        if e.button is not None and e.button.size:
            self.crops[e.key] = e.button
        self._save_clicks()
        self._update_stats()
        if e.key == self.map_key.get():
            self.redraw_map()

    # ------------------------------------------------------------ rysowanie
    def _schedule_redraw(self):
        if self._redraw_pending:
            self.root.after_cancel(self._redraw_pending)
        self._redraw_pending = self.root.after(60, self._redraw_all)

    def _redraw_all(self):
        self._redraw_pending = None
        self.render_preview()
        self.redraw_map()

    def _show(self, canvas: tk.Canvas, key: str, img: np.ndarray):
        canvas.delete("all")
        self._photos[key] = to_photo(img)
        canvas.create_image(canvas.winfo_width() // 2, canvas.winfo_height() // 2,
                            image=self._photos[key], anchor="center")

    def render_preview(self):
        f = self.last_frame
        if f is None:
            return
        cw, ch = self.preview.winfo_width(), self.preview.winfo_height()
        h, w = f.frame.shape[:2]
        k = min(cw / w, ch / h)
        if k <= 0:
            return
        img = cv2.resize(f.frame, (max(2, int(w * k)), max(2, int(h * k))),
                         interpolation=cv2.INTER_AREA)
        if f.det.button:
            x1, y1, x2, y2 = (int(v * k) for v in f.det.button)
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 220, 0), 2)
        self._show(self.preview, "preview", img)

    def redraw_map(self):
        key = self.map_key.get()
        pts = self.clicks.get(key, [])
        self.map_info.set(f"{len(pts)} kliknięć")
        base = self.crops.get(key)
        if base is None:
            tpl = MAP_TEMPLATES.get(key)
            base = cv2.imread(str(screens.TPL_DIR / f"{tpl}.png")) if tpl else None
        if base is None:
            base = np.full((120, 300, 3), 30, np.uint8)
        cw, ch = self.map.winfo_width(), self.map.winfo_height()
        h, w = base.shape[:2]
        k = min(cw / w, ch / h)
        if k <= 0:
            return
        img = cv2.resize(base, (max(2, int(w * k)), max(2, int(h * k))))
        img = (img * 0.55).astype(np.uint8)
        H, W = img.shape[:2]
        heat = np.zeros((H, W), np.float32)
        for fx, fy in pts[-2000:]:
            x, y = int(fx * (W - 1)), int(fy * (H - 1))
            if 0 <= x < W and 0 <= y < H:
                heat[y, x] += 1
        if heat.max() > 0:
            heat = cv2.GaussianBlur(heat, (0, 0), max(2.0, W / 60))
            heat = (255 * heat / heat.max()).astype(np.uint8)
            col = cv2.applyColorMap(heat, cv2.COLORMAP_JET)
            m = (heat > 12)[..., None]
            img = np.where(m, cv2.addWeighted(img, 0.35, col, 0.65, 0), img)
        for fx, fy in pts[-300:]:
            cv2.circle(img, (int(fx * (W - 1)), int(fy * (H - 1))), 2, (255, 255, 255), -1)
        self._show(self.map, "map", img)

    def clear_clicks(self):
        self.clicks.pop(self.map_key.get(), None)
        self._save_clicks()
        self.redraw_map()
        self._update_stats()

    def _load_clicks(self) -> dict:
        try:
            return json.loads(CLICKS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_clicks(self):
        try:
            CLICKS_FILE.write_text(json.dumps(self.clicks), encoding="utf-8")
        except Exception as e:
            logging.warning("nie zapisano clicks.json: %s", e)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
