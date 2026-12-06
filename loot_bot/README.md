# Just Loot – pętla JUST LOOT

Osobny bot (niezależny od bota areny z katalogu wyżej, korzysta tylko z jego
ADB i harmonogramu).

| Ekran | Co robi bot |
|---|---|
| ekran główny | tapnięcie **JUST LOOT** (pojedyncze, nie „hold ×50”) |
| Entering combat / walka | czeka |
| koniec walki | **PROCEED** |
| Potion Chamber, Treasure Vault, Cursed Shrine | **LEAVE ROOM**, potem potwierdzenie **TAP AGAIN TO LEAVE** |
| Depth Rift | **ABYSSAL**, potem przeciągnięcie suwaka „SLIDE TO ENTER” w prawo |
| walka w rifcie | czeka (przycisku STOP nigdy nie klika) |
| Through the Rift | **CONTINUE** |
| runa / nagroda „TAP TO CONTINUE” (np. Maxed Duplicate) | tap w środek ekranu |
| jajko (dowolna rzadkość) | **Keep** |
| drop: „Tap anywhere to reveal” | tap w kartę → tap w odkrytą kartę → **Keep Current** |

Każde kliknięcie trafia w losowy punkt przycisku, z ludzkim czasem reakcji.
Jeśli gra nie zareaguje, ten sam przycisk jest klikany ponownie dopiero po
8 s. Jeśli ekran nie zmienia się przez 4 min, bot zapisuje zrzut do
`loot_bot/debug/` (przyda się, gdy pojawi się nowy, nieznany ekran).

## Podgląd na żywo

Bot nie robi osobnego zrzutu przy każdym sprawdzeniu ekranu: odbiera obraz
z emulatora jako strumień wideo (`screenrecord`, dekodowany pakietem `av`,
który instaluje `start.bat`). Każda zmiana na ekranie dociera po ułamku
sekundy, bez czekania na zrzut. Gdy strumień nie działa (brak pakietu `av`,
emulator bez `screenrecord`), bot sam wraca do zrzutów ekranu - w oknie
widać to w linii „obraz: na żywo / zrzuty ekranu”. Wyłączenie:
`"live_view": false` w `config.json`.

## Uruchomienie

Dwuklik `loot_bot\start.bat` (pobiera aktualizacje i otwiera okno), albo:

```bash
python loot_bot\gui.py
```

Bez okna:

```bash
python loot_bot\loot.py --serial emulator-5566
```

W oknie: podgląd ekranu z nazwą rozpoznanego ekranu, liczniki (JUST LOOT,
walki, dropy, opuszczone pokoje, rifty), licznik kliknięć wysłanych do gry,
mapa kliknięć wybranego przycisku i harmonogram „Start od” / „Koniec” jak
w bocie areny.

Ustawienia (opcjonalnie): skopiuj `config.example.json` do `config.json`
w tym katalogu.
