"""
screens.py
==========
Rozpoznawanie ekranów Just Loot (pętla JUST LOOT) po napisach na
przyciskach. Wzorce w templates/ wycięto ze zrzutów 1080x1920; klatka jest
sprowadzana do tej szerokości (a do dopasowania - do połowy, dla szybkości),
więc działa w każdej rozdzielczości o proporcjach telefonu.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

REF_W, REF_H = 1080, 1920
SCALE = 0.5  # dopasowanie na połówce - 4x szybciej, napisy dalej czytelne
TPL_DIR = Path(__file__).resolve().parent / "templates"


@dataclass(frozen=True)
class ScreenDef:
    name: str
    template: str
    search: tuple[int, int, int, int]       # gdzie szukać (px w 1080x1920)
    button: tuple[int, int, int, int] | None  # przycisk względem napisu (dx1, dy1, dx2, dy2)
    label: str


# kolejność = priorytet (pierwszy pasujący wygrywa)
SCREENS: list[ScreenDef] = [
    ScreenDef("keep_current", "keep_current", (0, 1500, 1080, 1920), (-375, -50, 375, 50),
              "drop: Keep Current"),
    ScreenDef("egg_keep", "keep_egg", (0, 1500, 1080, 1920), (-445, -55, 444, 48),
              "jajko: Keep"),
    ScreenDef("reveal", "tap_reveal", (0, 1450, 1080, 1920), None, "drop: zakryta karta"),
    ScreenDef("tap_continue", "tap_continue", (0, 1350, 1080, 1920), None,
              "runa / nagroda: TAP TO CONTINUE"),
    ScreenDef("continue", "continue", (0, 1550, 1080, 1920), (-350, -55, 350, 55),
              "rift: CONTINUE"),
    ScreenDef("proceed", "proceed", (0, 1500, 1080, 1920), (-365, -48, 365, 46),
              "koniec walki: PROCEED"),
    ScreenDef("rift", "depth_rift", (100, 300, 980, 560), None, "Depth Rift"),
    ScreenDef("leave_confirm", "tap_again", (560, 0, 1080, 200), (-32, -31, 33, 28),
              "pokój: TAP AGAIN TO LEAVE"),
    ScreenDef("leave_room", "leave_room", (600, 0, 1080, 200), (-30, -28, 33, 24),
              "pokój: LEAVE ROOM"),
    ScreenDef("main", "just_loot", (330, 1600, 750, 1920), (-15, -5, 15, 15),
              "ekran główny: JUST LOOT"),
    ScreenDef("combat_enter", "entering_combat", (100, 900, 980, 1300), None,
              "wejście do walki"),
]

# przyciski bez własnego ekranu
ABYSSAL = ScreenDef("abyssal", "abyssal", (600, 560, 1080, 800), (-45, -28, 44, 30), "ABYSSAL")
# suwak "SLIDE TO ENTER": gałka i koniec toru (px 1080x1920)
SLIDER_KNOB = (78, 1752, 288, 1896)
SLIDER_END_X = (900, 990)
# karta dropu - "tap anywhere": środek ekranu, wspólna część zwykłej i riftowej
CARD_AREA = (220, 720, 860, 1280)


@dataclass
class Detection:
    screen: str | None          # nazwa ekranu albo None (nieznany - np. trwa walka)
    score: float
    text_rect: tuple[int, int, int, int] | None = None   # px urządzenia
    button: tuple[int, int, int, int] | None = None      # px urządzenia


class ScreenDetector:
    def __init__(self, threshold: float = 0.8):
        self.threshold = threshold
        self.tpls: dict[str, list[np.ndarray]] = {}
        for d in SCREENS + [ABYSSAL]:
            img = cv2.imread(str(TPL_DIR / f"{d.template}.png"), cv2.IMREAD_GRAYSCALE)
            if img is None:
                raise FileNotFoundError(TPL_DIR / f"{d.template}.png")
            self.tpls[d.template] = [
                cv2.resize(img, None, fx=SCALE * s, fy=SCALE * s, interpolation=cv2.INTER_AREA)
                for s in (0.95, 1.0, 1.05)]

    @staticmethod
    def prepare(img: np.ndarray) -> tuple[np.ndarray, float]:
        """Szara klatka w skali SCALE*1080 i współczynnik px urządzenia -> ref."""
        h, w = img.shape[:2]
        k = REF_W / w
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        g = cv2.resize(g, (int(round(w * k * SCALE)), int(round(h * k * SCALE))),
                       interpolation=cv2.INTER_AREA)
        return g, k

    def match(self, g: np.ndarray, k: float, d: ScreenDef) -> Detection:
        x1, y1, x2, y2 = (int(v * SCALE) for v in d.search)
        roi = g[y1:min(y2, g.shape[0]), x1:min(x2, g.shape[1])]
        best = Detection(None, 0.0)
        for t in self.tpls[d.template]:
            if t.shape[0] > roi.shape[0] or t.shape[1] > roi.shape[1]:
                continue
            r = cv2.matchTemplate(roi, t, cv2.TM_CCOEFF_NORMED)
            _, mv, _, ml = cv2.minMaxLoc(r)
            if mv > best.score:
                # z powrotem do px 1080x1920, potem do px urządzenia
                rx1, ry1 = (x1 + ml[0]) / SCALE, (y1 + ml[1]) / SCALE
                rx2, ry2 = rx1 + t.shape[1] / SCALE, ry1 + t.shape[0] / SCALE
                text = (rx1, ry1, rx2, ry2)
                btn = None
                if d.button:
                    btn = (rx1 + d.button[0], ry1 + d.button[1],
                           rx2 + d.button[2], ry2 + d.button[3])
                to_dev = lambda r: tuple(int(round(v / k)) for v in r)
                best = Detection(d.name, float(mv), to_dev(text), to_dev(btn) if btn else None)
        return best

    def detect(self, img: np.ndarray) -> Detection:
        g, k = self.prepare(img)
        top = Detection(None, 0.0)
        for d in SCREENS:
            det = self.match(g, k, d)
            if det.score >= self.threshold:
                return det
            top = det if det.score > top.score else top
        return Detection(None, top.score)

    def find_abyssal(self, img: np.ndarray) -> Detection:
        g, k = self.prepare(img)
        det = self.match(g, k, ABYSSAL)
        return det if det.score >= self.threshold else Detection(None, det.score)


def ref_rect(img: np.ndarray, r) -> tuple[int, int, int, int]:
    """Prostokąt w px 1080x1920 -> px urządzenia."""
    k = img.shape[1] / REF_W
    return tuple(int(round(v * k)) for v in r)


def knob_color(img: np.ndarray) -> str:
    """Kolor gałki suwaka: 'red' (Abyssal), 'blue' (Safe), 'other'."""
    x1, y1, x2, y2 = ref_rect(img, (130, 1770, 236, 1800))
    b, g, r = (float(v) for v in img[y1:y2, x1:x2].reshape(-1, 3).mean(0))
    if r > 170 and r > g + 80 and r > b + 40:
        return "red"
    if b > 170 and b > r + 60:
        return "blue"
    return "other"
