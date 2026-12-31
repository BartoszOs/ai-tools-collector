![AI Tools Collector: film z telefonu zamienia się w kartę w katalogu](docs/cover.png)

# AI Tools Collector

*[In English](README.md)*

Ktoś w 30-sekundowej rolce pokazuje świetne narzędzie AI. Zapisujesz rolkę. Dwa miesiące później to narzędzie jest
Ci potrzebne, a pamiętasz tylko, że „był tam jakiś gość z terminalem”.

Ten mały bot na Telegramie rozwiązuje właśnie ten problem. Wysyłasz mu link, a on ustala, **o jakim narzędziu był
film**, znajduje jego repozytorium albo stronę, pisze krótki opis i zapisuje wszystko w Twojej własnej bazie. Potem
szukasz w niej sam albo prosisz o to Claude.

Bot działa na Twoim komputerze z Linuksem i odpowiada tylko Tobie.

## Jak to wygląda

Wysyłasz link do filmu. Po chwili przychodzi odpowiedź:

```
✅ Whisper offline w C++ (youtube)

• whisper.cpp — nowe · speech-to-text · ★55826
  Wydajna, natywna implementacja modelu rozpoznawania mowy Whisper od OpenAI w języku C/C++.
  https://github.com/ggml-org/whisper.cpp
```

(Tytuł filmu jest zmyślony, wpis w bazie prawdziwy).

## Co potrafi

- **Przyjmuje linki z miejsc, w których ludzie pokazują narzędzia:** YouTube, TikTok, Instagram, rolki z Facebooka,
  GitHub i zwykłe strony.
- **Ogląda, a nie tylko słucha.** W wielu rolkach jest sama muzyka i napisy na ekranie. Bot te napisy czyta.
- **Radzi sobie z „link w bio”.** Gdy w filmie pada tylko nazwa, szuka narzędzia na GitHubie, a potem w internecie.
  Takie trafienia oznacza w odpowiedzi, żeby było wiadomo, że warto je sprawdzić.
- **Nie robi bałaganu.** To samo narzędzie z pięciu filmów to jeden wpis. Jeśli masz już w bazie coś lepszego, powie.
- **Nie gubi linków.** Czekają w kolejce, są ponawiane i przetrwają restart.
- **Zostawia zwykłe pliki.** Oprócz bazy powstaje jeden plik Markdown na narzędzie, w sam raz na folder w Obsidianie.
- **Współpracuje z Claude Code** i innymi programami z obsługą MCP: pytasz „mam coś do czytania PDF-ów?”, a on
  sprawdza w Twojej bazie.

## Co warto wiedzieć na początku

- **Korzysta z Google Gemini.** Treść wysłanych linków (tekst, dźwięk, krótkie filmy) trafia do analizy do Google.
- **Może się mylić.** Narzędzia wybiera i opisuje AI, więc sprawdź, zanim coś zainstalujesz.
- **Serwisy z filmami często się zmieniają.** Gdy któryś przestanie działać, zwykle pomaga aktualizacja `yt-dlp`.

## Instalacja

Potrzebujesz:
- komputera z Linuksem, Pythonem 3.11 lub nowszym i `ffmpeg`,
- tokenu bota od [@BotFather](https://t.me/BotFather) (polecenie `/newbot`),
- klucza Gemini z [Google AI Studio](https://aistudio.google.com/apikey).

```bash
sudo apt install -y python3-venv ffmpeg git
sudo git clone https://github.com/BartoszOs/ai-tools-collector /opt/ai-tools-collector
cd /opt/ai-tools-collector
sudo python3 -m venv .venv
sudo .venv/bin/pip install .

# ustawienia; klucze trzymamy poza repozytorium
sudo install -d -m 700 /etc/ai-tools-collector
sudo install -m 600 .env.example /etc/ai-tools-collector/env
sudo nano /etc/ai-tools-collector/env     # wpisz GEMINI_API_KEY i TELEGRAM_BOT_TOKEN

# katalog na dane i usługa
sudo install -d -m 750 /var/lib/ai-tools-collector
sudo cp deploy/ai-tools-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ai-tools-bot
```

Na koniec napisz cokolwiek do bota. Odpowie Twoim numerem czatu. Wpisz go w pliku ustawień jako
`TELEGRAM_ALLOWED_CHAT_ID` i uruchom bota ponownie: `sudo systemctl restart ai-tools-bot`. Od tej chwili słucha tylko Ciebie.

W Telegramie są dwa polecenia: `/szukaj <słowa>` przeszukuje bazę, a `/status` pokazuje jej wielkość i kolejkę.

Wszystkie ustawienia, polecenia w terminalu, podłączenie do Claude Code i kopie zapasowe opisuje
[wersja angielska](README.md#usage).

## Zastrzeżenie

Pobieranie treści z Instagrama, TikToka czy YouTube programem yt-dlp może być niezgodne z regulaminami tych serwisów.
Używaj projektu na własny użytek i na własną odpowiedzialność, szanując zasady serwisów i prawa autorów.

## Licencja

[MIT](LICENSE)
