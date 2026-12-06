"""
loot.py
=======
Bot pętli JUST LOOT w Just Loot (LDPlayer, ADB):

  ekran główny        -> JUST LOOT (pojedyncze tapnięcie, nie "hold")
  walka               -> czeka; po walce PROCEED
  potion / treasure /
  shrine              -> LEAVE ROOM
  Depth Rift          -> ABYSSAL, potem przeciągnięcie suwaka "SLIDE TO ENTER"
  walka w rifcie      -> czeka (STOP nigdy nie jest klikany)
  Through the Rift    -> CONTINUE
  drop (zakryta karta)-> tap w kartę, tap w odkrytą kartę, Keep Current

Każde kliknięcie w losowy punkt przycisku, z ludzkim czasem reakcji.
Harmonogram (start od / koniec) i licznik kliknięć jak w bocie areny.

    python loot_bot/gui.py              # okno
    python loot_bot/loot.py --serial emulator-5566
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parent))  # arena_bot (ADB, harmonogram) z katalogu wyżej

import arena_bot as ab  # noqa: E402
import screens  # noqa: E402
import stream  # noqa: E402

log = logging.getLogger("loot")
DEBUG_DIR = HERE / "debug"
CONFIG_PATH = HERE / "config.json"

# klucze kliknięć -> opis (GUI, log)
ACTIONS = {
    "just_loot": "JUST LOOT",
    "proceed": "PROCEED",
    "leave_room": "LEAVE ROOM",
    "leave_confirm": "TAP AGAIN TO LEAVE",
    "abyssal": "ABYSSAL",
    "rift_swipe": "suwak riftu",
    "continue": "CONTINUE",
    "reveal": "odkrycie karty",
    "card": "odkryta karta",
    "keep_current": "Keep Current",
    "tap_continue": "TAP TO CONTINUE",
    "egg_keep": "Keep (jajko)",
}


@dataclass
class LootConfig(ab.Config):
    screen_threshold: float = 0.8
    # co ile s sprawdzać ekran, gdy nic do kliknięcia / po kliknięciu
    # (po kliknięciu nie trzeba długo czekać - ten sam przycisk i tak nie
    # zostanie kliknięty drugi raz, dopóki ekran się nie zmieni)
    poll_interval: list = field(default_factory=lambda: [0.1, 0.25])
    after_click_wait: list = field(default_factory=lambda: [0.05, 0.15])
    # reakcja na przycisk [min, mediana, max] s - liczona od chwili zrobienia
    # zrzutu, więc czas zrzutu i rozpoznawania już się w nią wlicza
    reaction_s: list = field(default_factory=lambda: [0.2, 0.45, 2.5])
    # szybsza reakcja na powtarzalne JUST LOOT i PROCEED (wprawiona ręka)
    fast_reaction_s: list = field(default_factory=lambda: [0.12, 0.2, 0.7])
    fast_screens: list = field(default_factory=lambda: ["main", "proceed", "leave_confirm"])
    # po dłuższym namyśle (powyżej tylu s) sprawdź ekran jeszcze raz przed kliknięciem
    confirm_after_s: float = 0.7
    distraction_chance: float = 0.0   # bez "zagapień" (dłuższych przerw)
    # "przeczytanie" odkrytej karty przed tapnięciem dalej
    look_card_s: list = field(default_factory=lambda: [0.7, 1.6, 5.0])
    # ten sam przycisk ponownie dopiero po tylu s (gdy gra nie zareagowała)
    retry_after_s: float = 3.0
    swipe_ms: list = field(default_factory=lambda: [600, 1400])   # sam ruch palca
    # bez zmiany ekranu przez tyle s -> zapis zrzutu do loot_bot/debug
    stuck_after_s: float = 240.0
    # podgląd na żywo (strumień wideo z emulatora) zamiast zrzutów ekranu;
    # gdy nie działa, bot sam wraca do zrzutów
    live_view: bool = True
    # klatka z podglądu starsza niż tyle s = sprawdź zwykłym zrzutem (przy
    # nieruchomym ekranie emulator potrafi nie wysłać ostatniej zmiany)
    live_max_age_s: float = 1.0


@dataclass
class LootFrame:
    serial: str
    frame: np.ndarray
    det: screens.Detection


class LootBot(ab.ArenaBot):
    START_MSG = "start - pętla JUST LOOT"

    def __init__(self, cfg: LootConfig, adb_path: str, stop: threading.Event,
                 on_click: Callable[[ab.ClickEvent], None] | None = None,
                 on_frame: Callable[[LootFrame], None] | None = None):
        super().__init__(cfg, adb_path, stop, on_click=on_click)
        self.cfg: LootConfig = cfg
        self.on_loot_frame = on_frame
        self.screens = screens.ScreenDetector(cfg.screen_threshold)
        self.stats = {"loot": 0, "fights": 0, "rooms": 0, "rifts": 0, "rifts_abyssal": 0,
                      "drops": 0, "keep": 0, "runes": 0, "eggs": 0}
        self.screen: str | None = "?"
        self.timing: dict[str, float] = {}   # średnie czasy etapów (ms)
        self.live = (stream.ScreenStream(adb_path, cfg.serial, no_window=ab._NO_WINDOW)
                     if cfg.live_view else None)
        self.live_used = False
        self._src_count = {"live": 0, "shot": 0}   # skąd brane klatki (do okna)
        self._frame_t = time.monotonic()
        self._screen_since = time.monotonic()
        self._stuck_saved = False
        self._last_action: dict[str, float] = {}
        self._revealed_at: float | None = None  # po odkryciu karty czekamy na nią
        self._card_taps = 0

    # ------------------------------------------------------------ pomocnicze
    def _time(self, key: str, t0: float) -> None:
        """Średni czas etapu w ms (do okna i logu)."""
        ms = 1000 * (time.monotonic() - t0)
        old = self.timing.get(key)
        self.timing[key] = ms if old is None else 0.8 * old + 0.2 * ms

    def source_share(self) -> float | None:
        """Ułamek klatek z podglądu na żywo (od ostatniego pytania)."""
        n = self._src_count["live"] + self._src_count["shot"]
        if not n:
            return None
        share = self._src_count["live"] / n
        self._src_count = {"live": 0, "shot": 0}
        return share

    def screenshot(self) -> np.ndarray:
        """Najnowsza klatka podglądu na żywo, a gdy go nie ma - zrzut ekranu."""
        live = self.live.latest() if self.live else None
        if live is not None and time.monotonic() - live[1] <= self.cfg.live_max_age_s:
            img, t = live
            self._frame_t = t
            self.live_used = True
            self._src_count["live"] += 1
            return img
        self.live_used = False
        self._src_count["shot"] += 1
        self._frame_t = t0 = time.monotonic()
        img = self.adb.screenshot()
        self._time("shot", t0)
        return img

    def _detect(self) -> tuple[np.ndarray, screens.Detection]:
        img = self.screenshot()
        t1 = time.monotonic()
        det = self.screens.detect(img)
        self._time("detect", t1)
        if self.on_loot_frame:
            self.on_loot_frame(LootFrame(self.cfg.serial, img, det))
        return img, det

    def _note_screen(self, img: np.ndarray, det: screens.Detection) -> None:
        if det.screen != self.screen:
            if det.screen is not None:
                # nowy znany ekran: przyciski znów można klikać od razu
                # (nieznany = animacja/walka - wtedy blokada zostaje)
                self._last_action = {}
            self.screen = det.screen
            self._screen_since = time.monotonic()
            self._stuck_saved = False
            log.debug("[%s] ekran: %s (%.2f)", self.tag, det.screen or "nieznany", det.score)
            return
        if (not self._stuck_saved
                and time.monotonic() - self._screen_since > self.cfg.stuck_after_s):
            self._stuck_saved = True
            try:
                DEBUG_DIR.mkdir(exist_ok=True)
                path = DEBUG_DIR / time.strftime(f"stuck_{det.screen or 'nieznany'}_%Y%m%d_%H%M%S.png")
                cv2.imwrite(str(path), img)
                log.warning("[%s] ten sam ekran (%s) od %d s - zrzut: %s", self.tag,
                            det.screen or "nieznany", int(self.cfg.stuck_after_s), path.name)
            except Exception as e:
                log.warning("[%s] ten sam ekran od dawna (zrzut nieudany: %s)", self.tag, e)

    def _ready(self, key: str) -> bool:
        return time.monotonic() - self._last_action.get(key, -1e9) >= self.cfg.retry_after_s

    def _react(self, fast: bool = False) -> float | None:
        """Ludzki czas reakcji; zwraca odczekany czas, None = zatrzymano."""
        delay = ab.human_pause(*(self.cfg.fast_reaction_s if fast else self.cfg.reaction_s))
        if random.random() < self.cfg.distraction_chance:
            delay += ab.human_pause(*self.cfg.distraction_s)
        # ekran "widzimy" od chwili zrzutu - zrzut i rozpoznawanie już trwały
        self.stop.wait(max(0.0, delay - (time.monotonic() - self._frame_t)))
        return None if self.stop.is_set() else delay

    def _tap(self, key: str, rect, img, mx=None, my=None, score=1.0) -> None:
        mx = self.cfg.click_margin_x if mx is None else mx
        my = self.cfg.click_margin_y if my is None else my
        t0 = time.monotonic()
        x, y = self.tap_in(key, rect, img, mx, my, score)
        self._time("tap", t0)
        self._last_action[key] = time.monotonic()
        log.info("[%s] %s (%d, %d)", self.tag, ACTIONS.get(key, key), x, y)

    # ------------------------------------------------------------ pętla
    def step(self) -> bool:
        img, det = self._detect()
        self._note_screen(img, det)
        name = det.screen
        if name is None:
            return self._unknown(img)
        if name == "combat_enter":
            return False
        if not self._ready(name):
            return False  # dopiero kliknięte - czekamy, aż gra zareaguje
        delay = self._react(fast=name in self.cfg.fast_screens)
        if delay is None:
            return False
        if delay > self.cfg.confirm_after_s:
            img, det = self._detect()  # po dłuższym namyśle: dalej ten sam ekran?
            if det.screen != name:
                return False

        if name == "main":
            self._tap("just_loot", det.button, img, 0.18, 0.18, det.score)
            self._last_action["main"] = time.monotonic()
            self.stats["loot"] += 1
        elif name == "proceed":
            self._tap("proceed", det.button, img, score=det.score)
            self._last_action["proceed"] = time.monotonic()
            self.stats["fights"] += 1
        elif name == "leave_room":
            self._tap("leave_room", det.button, img, 0.1, 0.22, det.score)
            self.stats["rooms"] += 1
        elif name == "egg_keep":
            self._tap("egg_keep", det.button, img, 0.25, 0.22, det.score)
            self.stats["eggs"] = self.stats.get("eggs", 0) + 1
        elif name == "tap_continue":
            self._tap("tap_continue", screens.ref_rect(img, screens.CARD_AREA), img, 0.0, 0.0)
            self.stats["runes"] = self.stats.get("runes", 0) + 1
        elif name == "leave_confirm":
            self._tap("leave_confirm", det.button, img, 0.1, 0.22, det.score)
        elif name == "continue":
            self._tap("continue", det.button, img, score=det.score)
        elif name == "reveal":
            self._tap("reveal", screens.ref_rect(img, screens.CARD_AREA), img, 0.0, 0.0)
            self._revealed_at = time.monotonic()
            self._card_taps = 0
            self.stats["drops"] += 1
        elif name == "keep_current":
            self._tap("keep_current", det.button, img, 0.25, 0.22, det.score)
            self._last_action["keep_current"] = time.monotonic()
            self._revealed_at = None
            self.stats["keep"] += 1
        elif name == "rift":
            self.enter_rift(img)
            self._last_action["rift"] = time.monotonic()
        return True

    def _unknown(self, img: np.ndarray) -> bool:
        """Nieznany ekran: walka (czekamy) albo odkryta karta dropu (tap)."""
        if self._revealed_at is None:
            return False
        since = time.monotonic() - self._revealed_at
        if since > 45 or self._card_taps >= 3:
            self._revealed_at = None
            return False
        if since < 1.0 or not self._ready("card"):
            return False
        self.stop.wait(ab.human_pause(*self.cfg.look_card_s))
        if self.stop.is_set():
            return False
        img, det = self._detect()
        if det.screen is not None:
            return False
        self._tap("card", screens.ref_rect(img, screens.CARD_AREA), img, 0.0, 0.0)
        self._card_taps += 1
        return True

    def enter_rift(self, img: np.ndarray) -> None:
        """Wybierz ABYSSAL (gałka suwaka robi się czerwona) i przeciągnij suwak."""
        for _ in range(3):
            if screens.knob_color(img) == "red" or self.stop.is_set():
                break
            ab_det = self.screens.find_abyssal(img)
            if ab_det.button is None:
                break
            self._tap("abyssal", ab_det.button, img, 0.12, 0.22, ab_det.score)
            self.stop.wait(ab.human_pause(*self.cfg.nav_reaction_s))
            img = self.screenshot()
        abyssal = screens.knob_color(img) == "red"
        if not abyssal:
            log.warning("[%s] nie udało się wybrać ABYSSAL - wchodzę w wybrany rift", self.tag)
        self.stop.wait(ab.human_pause(0.3, 0.7, 2.5))
        if self.stop.is_set():
            return
        self.swipe_slider(img)
        self.stats["rifts"] += 1
        self.stats["rifts_abyssal"] += int(abyssal)

    def swipe_slider(self, img: np.ndarray) -> None:
        kx1, ky1, kx2, ky2 = screens.ref_rect(img, screens.SLIDER_KNOB)
        fx, fy = self.clickers.setdefault("rift_swipe", ab.RandomClicker()).pick(0.2, 0.25)
        x1 = int(kx1 + fx * (kx2 - kx1))
        y1 = int(ky1 + fy * (ky2 - ky1))
        ex1, ex2 = screens.ref_rect(img, (screens.SLIDER_END_X[0], 0, screens.SLIDER_END_X[1], 0))[::2]
        x2 = random.randint(ex1, ex2)
        y2 = y1 + random.randint(-int(0.012 * img.shape[0]), int(0.012 * img.shape[0]))
        ms = random.randint(*self.cfg.swipe_ms)
        path = human_drag_path(x1, y1, x2, y2, ms, img.shape[1] / screens.REF_W)
        if not self.adb.drag(path):
            self.adb.swipe(x1, y1, x2, y2, ms)
        self.taps_sent["rift_swipe"] = self.taps_sent.get("rift_swipe", 0) + 1
        self._last_action["rift_swipe"] = time.monotonic()
        if self.on_click:
            self.on_click(ab.ClickEvent(self.cfg.serial, "rift_swipe", fx, fy, x1, y1, 1.0,
                                        img[ky1:ky2, kx1:kx2].copy()))
        log.info("[%s] suwak riftu (%d, %d) -> (%d, %d) %d ms, %d punktów", self.tag,
                 x1, y1, x2, y2, ms, len(path))

    def run(self) -> None:
        if self.live and self.live.start():
            # chwila na pierwszą klatkę, żeby nie zaczynać od zbędnego zrzutu
            t0 = time.monotonic()
            while (self.live.latest() is None and self.live.available
                   and time.monotonic() - t0 < 4 and not self.stop.is_set()):
                self.stop.wait(0.05)
        try:
            super().run()
        finally:
            if self.live:
                self.live.stop()
        s = self.stats
        log.info("[%s] podsumowanie: JUST LOOT %d, walki %d, pokoje %d, rifty %d (abyssal %d), "
                 "dropy %d", self.tag, s["loot"], s["fights"], s["rooms"], s["rifts"],
                 s["rifts_abyssal"], s["drops"])


def human_drag_path(x1: int, y1: int, x2: int, y2: int, ms: int,
                    k: float = 1.0) -> list[tuple[int, int, float]]:
    """Ścieżka palca jak u człowieka: [(x, y, pauza_s_przed_punktem)].

    - palec ląduje i lekko się poprawia (1-2 drobne ruchy w miejscu),
    - tor: krzywa Béziera z dwoma losowymi punktami kontrolnymi - raz łuk,
      raz "S", raz prawie prosto, z dryfem w pionie,
    - prędkość: płynnie od zera do maksimum i z powrotem do zera (profil
      "minimum jerk"), z łagodną falą tempa i czasem płynnym zwolnieniem
      w połowie drogi - bez nagłych przyspieszeń i hamowań,
    - drżenie palca: płynne (skorelowane), nie skaczące punkt po punkcie,
    - koniec: przytrzymanie, czasem za daleko i cofnięcie albo
      dociśnięcie do końca toru.
    k = skala px (szerokość ekranu / 1080)."""
    r = random.uniform
    pts: list[tuple[int, int, float]] = [(x1, y1, 0.0)]
    # 1) palec ląduje i się poprawia
    cx0, cy0 = float(x1), float(y1)
    for _ in range(random.choice((0, 1, 1, 2))):
        cx0 += r(-10, 10) * k
        cy0 += r(-8, 8) * k
        pts.append((int(cx0), int(cy0), r(0.04, 0.14)))
    hold = r(0.05, 0.2)

    # 2) tor: dwa punkty kontrolne, każdy wygięty niezależnie
    dx = x2 - cx0
    shape = random.random()
    amp = r(5, 15) * k if shape < 0.08 else r(35, 110) * k   # 8% prawie prosto
    s1 = random.choice((-1, 1))
    s2 = s1 if shape < 0.6 else -s1                      # łuk albo "S"
    c1 = (cx0 + dx * r(0.2, 0.4), cy0 + s1 * amp * r(0.5, 1.0))
    c2 = (cx0 + dx * r(0.55, 0.8), y2 + s2 * amp * r(0.3, 1.0))

    # 3) tempo - wszystko płynne, bez skoków prędkości:
    #   punkty co równy kawałek CZASU, położenie wg profilu "minimum jerk"
    #   (start i koniec z prędkością 0); na czas nakładamy łagodny mnożnik
    #   prędkości: wolna fala tempa, lekka asymetria (szybciej rusza niż
    #   staje) i czasem zawahanie = płynne zwolnienie i ponowne przyspieszenie
    fine = np.linspace(0.0, 1.0, 401)
    m = 1 + r(0.05, 0.18) * np.sin(2 * np.pi * r(0.4, 1.1) * fine + r(0, 2 * np.pi))
    m *= 1 + r(0.0, 0.35) * (0.5 - fine)
    if random.random() < 0.35:
        h, w = r(0.35, 0.65), r(0.11, 0.17)
        m *= 1 - r(0.35, 0.6) * np.exp(-((fine - h) / w) ** 2)
    warp = np.concatenate(([0.0], np.cumsum((m[1:] + m[:-1]) / 2)))
    warp /= warp[-1]
    tail = 0.0
    end = random.random()
    if end < 0.3:      # za daleko - potem cofnięcie
        tail = r(15, 50) * k
    elif end < 0.5:    # dociśnięcie kawałek dalej
        tail = r(5, 15) * k
    xe = x2 + tail

    n = random.randint(20, 28)
    dt = ms / 1000 / n
    amp_t = r(3.0, 7.0) * k
    tremor = [0.0, 0.0]
    for i in range(1, n + 1):
        t = i / n
        tau = float(np.interp(t, fine, warp))
        s = 10 * tau ** 3 - 15 * tau ** 4 + 6 * tau ** 5
        u = 1 - s
        bx = u ** 3 * cx0 + 3 * u * u * s * c1[0] + 3 * u * s * s * c2[0] + s ** 3 * xe
        by = u ** 3 * cy0 + 3 * u * u * s * c1[1] + 3 * u * s * s * c2[1] + s ** 3 * y2
        # drżenie: wolno zmienne, zerowe na starcie i na końcu ruchu
        tremor = [0.8 * v + 0.2 * r(-amp_t, amp_t) * 2.5 for v in tremor]
        env = np.sin(np.pi * t)
        x, y = bx + 0.3 * tremor[0] * env, by + tremor[1] * env
        pts.append((int(round(x)), int(round(y)), (hold if i == 1 else 0.0) + dt))

    # 4) koniec: przy przejechaniu - spokojne cofnięcie (też od prędkości 0)
    if end < 0.3:
        back = tail * r(0.6, 1.0)
        steps = random.randint(3, 5)
        bdt = r(0.15, 0.3) / steps
        lx, ly, _ = pts[-1]
        for j in range(1, steps + 1):
            q = j / steps
            q = 10 * q ** 3 - 15 * q ** 4 + 6 * q ** 5
            pts.append((int(round(lx - back * q)), ly, bdt))
    lx, ly, _ = pts[-1]
    pts.append((lx, ly, r(0.06, 0.22)))   # przytrzymanie przed puszczeniem
    return pts


def load_config(serial: str) -> LootConfig:
    for inst in ab.load_instances(CONFIG_PATH):
        if inst.get("serial") == serial:
            return LootConfig.from_dict(inst)
    return LootConfig(serial=serial)


def main() -> None:
    ap = argparse.ArgumentParser(description="Just Loot - pętla JUST LOOT")
    ap.add_argument("--serial", help="urządzenie (domyślnie pierwsze z adb devices)")
    ap.add_argument("--adb", default=os.environ.get("ADB_PATH") or ab.default_adb_path())
    ap.add_argument("--stop-after", metavar="MIN|HH:MM")
    ap.add_argument("--start-at", metavar="HH:MM")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    serial = args.serial or next(iter(ab.list_devices(args.adb)), None)
    if not serial:
        log.error("Brak urządzeń - sprawdź `adb devices`")
        sys.exit(1)
    stop = threading.Event()
    bot = LootBot(load_config(serial), args.adb, stop)
    if args.stop_after or args.start_at:
        bot.start_at, bot.stop_at = ab.make_window(args.start_at or "", args.stop_after or "")
    try:
        bot.run()
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
