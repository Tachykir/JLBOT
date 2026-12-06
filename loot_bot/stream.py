"""
stream.py
=========
Podgląd ekranu na żywo zamiast osobnych zrzutów: `adb exec-out screenrecord`
wysyła obraz jako strumień H.264, a ten wątek go dekoduje (PyAV) i trzyma
zawsze najnowszą klatkę. Odczyt klatki to wtedy kilka ms zamiast setek ms na
`screencap`.

screenrecord wysyła nową klatkę tylko, gdy ekran się zmienia, i kończy się
po 3 min - wtedy wątek od razu uruchamia go ponownie. Na czas restartu (i gdy
strumień w ogóle nie działa, np. brak pakietu `av`) bot wraca do zrzutów.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time

import cv2
import numpy as np

try:
    import av  # PyAV - dekoder H.264
except Exception:  # brak pakietu / brak wheela dla tej wersji Pythona
    av = None

log = logging.getLogger("loot")


class ScreenStream:
    def __init__(self, adb_path: str, serial: str, scale: float = 0.5,
                 bit_rate: int = 6_000_000, no_window: int = 0):
        self.adb_path = adb_path
        self.serial = serial
        self.scale = scale
        self.bit_rate = bit_rate
        self.no_window = no_window
        self.device_size: tuple[int, int] | None = None
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._frame_t = 0.0
        self._alive = False          # screenrecord działa i już dał obraz
        self._failed = False         # strumień nie działa na tym urządzeniu
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.frames = 0

    # ------------------------------------------------------------ API
    @property
    def available(self) -> bool:
        return av is not None and not self._failed

    def start(self) -> bool:
        if av is None:
            log.info("[%s] podgląd na żywo niedostępny (brak pakietu av) - używam zrzutów",
                     self.serial)
            return False
        self._thread = threading.Thread(target=self._run, name=f"stream-{self.serial}",
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._kill()

    def latest(self) -> tuple[np.ndarray, float] | None:
        """(klatka w rozdzielczości urządzenia, czas jej przyjścia) albo None,
        gdy strumień akurat nie działa (wtedy trzeba zrobić zrzut)."""
        with self._lock:
            if not self._alive or self._frame is None:
                return None
            img, t = self._frame, self._frame_t
        if self.device_size and (img.shape[1], img.shape[0]) != self.device_size:
            img = cv2.resize(img, self.device_size, interpolation=cv2.INTER_LINEAR)
        return img, t

    # ------------------------------------------------------------ wątek
    def _adb(self, *args: str) -> list[str]:
        return [self.adb_path, "-s", self.serial, *args]

    def _query_size(self) -> tuple[int, int] | None:
        try:
            out = subprocess.run(self._adb("shell", "wm", "size"), capture_output=True,
                                 timeout=10, creationflags=self.no_window).stdout.decode()
        except Exception:
            return None
        size = None
        for line in out.splitlines():  # "Override size" ma pierwszeństwo
            if "size:" in line:
                try:
                    w, h = line.split(":")[1].strip().split("x")
                    size = (int(w), int(h))
                except ValueError:
                    pass
        return size

    def _kill(self) -> None:
        p = self._proc
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass

    def _run(self) -> None:
        self.device_size = self._query_size()
        use_size = self.device_size is not None
        runs_without_frames = 0
        while not self._stop.is_set():
            cmd = self._adb("exec-out", "screenrecord", "--output-format=h264",
                            "--bit-rate", str(self.bit_rate), "--time-limit", "180")
            if use_size and self.device_size:
                w, h = self.device_size
                # wymiary podzielne przez 16 - tego wymagają kodery wideo
                sw = max(16, int(w * self.scale) // 16 * 16)
                sh = max(16, int(h * self.scale) // 16 * 16)
                cmd += ["--size", f"{sw}x{sh}"]
            cmd.append("-")
            got = self._read_stream(cmd)
            with self._lock:
                self._alive = False
            if self._stop.is_set():
                break
            if got:
                runs_without_frames = 0
                continue  # koniec 3-minutowego limitu - od razu dalej
            runs_without_frames += 1
            if use_size:
                use_size = False  # może koder nie lubi rozmiaru - bez --size
                continue
            if runs_without_frames >= 3:
                self._failed = True
                log.warning("[%s] podgląd na żywo nie działa na tym urządzeniu - używam zrzutów",
                            self.serial)
                break
            self._stop.wait(2.0)

    def _read_stream(self, cmd: list[str]) -> bool:
        """Czyta jeden przebieg screenrecord; True = przyszła choć jedna klatka."""
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, bufsize=0,
                                          creationflags=self.no_window)
        except Exception as e:
            log.warning("[%s] screenrecord: %s", self.serial, e)
            return False
        codec = av.CodecContext.create("h264", "r")
        try:  # klatki od razu, bez buforowania w dekoderze
            codec.flags |= av.codec.context.Flags.low_delay
        except Exception:
            pass
        got = False
        started = time.monotonic()
        # strażnik: jeśli przez 6 s nie ma pierwszej klatki - przerwij
        watchdog = threading.Timer(6.0, lambda: None if got else self._kill())
        watchdog.daemon = True
        watchdog.start()
        try:
            while not self._stop.is_set():
                chunk = self._proc.stdout.read(65536)
                if not chunk:
                    break
                for packet in codec.parse(chunk):
                    for frame in codec.decode(packet):
                        img = frame.to_ndarray(format="bgr24")
                        with self._lock:
                            self._frame = img
                            self._frame_t = time.monotonic()
                            self._alive = True
                        self.frames += 1
                        if not got:
                            got = True
                            log.info("[%s] podgląd na żywo: %dx%d (%.1f s do pierwszej klatki)",
                                     self.serial, img.shape[1], img.shape[0],
                                     time.monotonic() - started)
        except Exception as e:
            log.warning("[%s] podgląd na żywo przerwany: %s", self.serial, e)
        finally:
            watchdog.cancel()
            self._kill()
        return got
