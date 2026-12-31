![AI Tools Collector: a video on a phone turns into a card in a catalogue](docs/cover.png)

# AI Tools Collector

*[Po polsku](README.pl.md)*

Someone in a 30-second reel shows a great AI tool. You save the reel. Two months later you need that tool,
and all you remember is that "there was a guy with a terminal".

This is a small Telegram bot for exactly that problem. Share the link with it, and it works out **which tool the
video was about**, finds its repository or website, writes a short description, and files it in your own database.
Later you search it, or let Claude search it for you.

It runs on your own Linux machine and answers only you.

## What it looks like

You send a link to a video. A moment later the bot replies (its messages are in Polish):

```
✅ Whisper offline w C++ (youtube)

• whisper.cpp — nowe · speech-to-text · ★55826
  Wydajna, natywna implementacja modelu rozpoznawania mowy Whisper od OpenAI w języku C/C++.
  https://github.com/ggml-org/whisper.cpp
```

In English: *new, category speech-to-text, 55,826 stars, "a fast native implementation of OpenAI's Whisper speech
recognition model in C/C++"*, and the link to the repository. (The video title is made up; the entry is real.)

## What it can do

- **Takes links from most places people share tools:** YouTube, TikTok, Instagram, Facebook reels, GitHub and
  ordinary web pages.
- **Watches, not just listens.** Many short videos have only music and text on the screen. The bot reads that text too.
- **Copes with "link in bio".** When a tool is only mentioned by name, it looks for it on GitHub and then on the web.
  Such guesses are marked in the reply, so you know to check them.
- **Doesn't pile up duplicates.** The same tool from five videos is one entry. If you already have something better
  for the job, it tells you.
- **Doesn't lose links.** They wait in a queue, get retried, and survive a restart.
- **Leaves you with plain files.** Besides the database you get one Markdown file per tool, which works nicely as an
  Obsidian folder.
- **Works with Claude Code** and other MCP clients: ask *"do I have anything for reading PDFs?"* and it checks your
  own collection.

## What to know before you start

- **The bot speaks Polish.** Its messages and the descriptions it writes are in Polish, and so are most code comments.
- **It uses Google Gemini.** The content of the links you send (text, sound, short videos) goes to Google for analysis.
- **It can be wrong.** An AI picks the tools and writes the descriptions, so check before you install anything.
- **Video sites change often.** When one stops working, updating `yt-dlp` usually fixes it.

## How it works

```
link ──▶ Telegram bot ──▶ queue (SQLite) ──▶ worker
                                              │
          yt-dlp      description, subtitles, sound or the video itself
          Gemini      which AI tools is this about?
          GitHub      repository, README, stars, last activity
          Gemini      description, category, tags; is there a better one already?
                                              │
                      SQLite database + one Markdown file per tool
                                              │
                      Telegram reply  ·  command line  ·  MCP server
```

## Requirements

- Linux with Python 3.11+ and `ffmpeg` (for audio extraction)
- A Telegram bot token — create one with [@BotFather](https://t.me/BotFather) (`/newbot`)
- A Gemini API key — [Google AI Studio](https://aistudio.google.com/apikey) (the free tier is enough for personal use)
- Optional: a GitHub token (no scopes needed) for a higher API rate limit

## Installation

```bash
sudo apt install -y python3-venv ffmpeg git
sudo git clone https://github.com/BartoszOs/ai-tools-collector /opt/ai-tools-collector
cd /opt/ai-tools-collector
sudo python3 -m venv .venv
sudo .venv/bin/pip install .            # add ".[whisper]" for local transcription with faster-whisper

# configuration (secrets stay outside the repo)
sudo install -d -m 700 /etc/ai-tools-collector
sudo install -m 600 .env.example /etc/ai-tools-collector/env
sudo nano /etc/ai-tools-collector/env   # set GEMINI_API_KEY and TELEGRAM_BOT_TOKEN

# data directory and service
sudo install -d -m 750 /var/lib/ai-tools-collector
sudo cp deploy/ai-tools-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ai-tools-bot
```

### Find your chat id

Leave `TELEGRAM_ALLOWED_CHAT_ID` empty on the first start. The bot starts in discovery mode and answers any
message with `Twój chat_id: …` (“your chat id”). Put that number into the env file and restart:

```bash
sudo systemctl restart ai-tools-bot
journalctl -u ai-tools-bot -f
```

## Usage

**Telegram:** send one or more links. The bot confirms the link was queued and replies with the result when it is
done (typically 5–30 s). Commands: `/status` (queue and base size), `/szukaj <words>` (search).

**CLI** (load the env first):

```bash
cd /opt/ai-tools-collector && set -a && . /etc/ai-tools-collector/env && set +a
.venv/bin/ai-tools-cli process https://github.com/ggml-org/whisper.cpp   # run now, without the queue
.venv/bin/ai-tools-cli search "speech to text"
.venv/bin/ai-tools-cli stats
.venv/bin/ai-tools-cli queue                                             # recent failed jobs
.venv/bin/ai-tools-cli export                                            # rebuild all Markdown files
```

**MCP server for Claude Code** (it reads the database only and needs no API keys):

```bash
claude mcp add ai-tools -s user \
  -e AI_TOOLS_DB_PATH=/var/lib/ai-tools-collector/ai_tools.db \
  -e TOOLS_MD_DIR=/var/lib/ai-tools-collector/tools-md \
  -- /opt/ai-tools-collector/.venv/bin/ai-tools-mcp
```

Then ask Claude e.g. *“search my AI tools for RAG over PDFs”*.

## Configuration

All settings are environment variables; see [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | — | required |
| `TELEGRAM_BOT_TOKEN` | — | required |
| `TELEGRAM_ALLOWED_CHAT_ID` | empty = discovery mode | comma-separated chat ids |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | model for analysis and transcription |
| `GITHUB_TOKEN` | — | recommended: 5000 instead of 60 API calls/h, and code search for skills (a fine-grained token with no permissions is enough) |
| `AI_TOOLS_DB_PATH` | `/var/lib/ai-tools-collector/ai_tools.db` | SQLite database |
| `TOOLS_MD_DIR` | `/var/lib/ai-tools-collector/tools-md` | Markdown export |
| `AUDIO_TRANSCRIPTION` | `auto` | `auto`, `whisper`, `gemini` or `off` |
| `MAX_AUDIO_SECONDS` | `900` | longer audio is not transcribed |
| `VIDEO_READING` | `auto` | `off` = do not send videos to Gemini (audio only) |
| `MAX_VIDEO_SECONDS` | `300` | longer videos are not read visually |
| `VIDEO_RESOLUTION` | `low` | frame resolution Gemini uses for video (`low`, `medium`, `high`, `default`); `low` uses about 4× fewer tokens and still reads on-screen text |
| `YTDLP_COOKIES_FILE` | — | cookies for login-only content |
| `MAX_TOOLS_PER_SOURCE` | `8` | tools taken from one link |
| `QUEUE_MAX_ATTEMPTS` | `3` | retries per link |

## Maintenance

- **Keep yt-dlp up to date.** Video platforms change often and old versions stop working. A weekly cron job is enough:
  ```bash
  40 4 * * 0 /opt/ai-tools-collector/.venv/bin/pip install -q -U yt-dlp && systemctl restart ai-tools-bot
  ```
- **Backup:** `sqlite3 /var/lib/ai-tools-collector/ai_tools.db ".backup /path/backup.db"` (safe while running).
- **Retry a failed link:** `UPDATE ingest_queue SET status='pending', attempts=0 WHERE id=…;`
- Exit code **78** means required settings are missing; the unit deliberately does not restart in a loop.

## Development

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q      # offline: no network and no API keys needed
```

## Security notes

- Content from videos, READMEs and web pages is untrusted. It is only passed to Gemini as data and is never executed.
- Secrets live only in `/etc/ai-tools-collector/env` (mode 600); never commit them.
- Restrict the bot with `TELEGRAM_ALLOWED_CHAT_ID`; messages from other chats are ignored and logged.

## Disclaimer

Downloading content from Instagram, TikTok or YouTube with yt-dlp may be against those platforms' terms of
service. Use this project for personal research, respect the platforms' rules and the authors' rights, and use it
at your own risk.

## License

[MIT](LICENSE)
