# AI Tools Collector

Send a link to a Telegram bot — a YouTube video, TikTok, Instagram Reel, GitHub repo or tool website — and it
figures out which AI tools the content is about, enriches them with GitHub data, and stores them in a searchable
SQLite knowledge base. An MCP server lets Claude Code (or any MCP client) search that base.

```
link ──▶ Telegram bot ──▶ SQLite queue ──▶ worker
                                            │
        yt-dlp: description, subtitles, audio (Gemini transcription if no subtitles)
        Gemini: which AI tools are mentioned?
        GitHub API: repo, README, stars, last activity
        Gemini: short and long description, category, tags
        compare with existing entries (new / duplicate / better alternative already known)
                                            │
                   SQLite (tools, sources, links) + one Markdown file per tool
                                            │
                 reply in Telegram  ·  CLI  ·  MCP server (search_ai_tools, get_ai_tool, …)
```

> The bot's messages and the generated descriptions are in **Polish**. Code comments are mostly Polish too.

## Features

- **Sources:** YouTube, TikTok, Instagram (public posts work without login), Facebook reels and videos (including `share/r/` links), GitHub, plain web pages.
- **Reads the video, not only the audio:** short videos (up to `MAX_VIDEO_SECONDS`, default 300 s; Instagram
  reels without a known length too) are sent to Gemini, which copies the on-screen text (tool names, `owner/repo`,
  URLs, GitHub screenshots) and the speech. Music-only reels that show tools as captions now work.
  Set `VIDEO_READING=off` to use audio only.
- **Saves the Gemini quota:** all tools from one source are described in one request, and the "is there a better tool already" checks for them go in one request too. Missing answers fall back to one request per tool.
- **Finds tools mentioned only by name:** several tools/skills per video; when there is no link, it searches GitHub
  by name, by the author's organisation and by keywords, then (with `GITHUB_TOKEN`) for `SKILL.md` files in code,
  and finally the web (DuckDuckGo). A skill that lives in a folder of a larger repo is stored with its folder URL.
  Matches found this way are flagged in the reply and must contain every key word of the tool's name.
- **Links obfuscated with spaces** (`https:// github .com/a/b`, `example[.]ai`) are recognised.
- **Persistent queue:** links are queued in SQLite and processed one by one with retries; nothing is lost on restart.
- **De-duplication:** the same tool found in several videos is merged; when a better alternative is already in the
  base, the new entry is marked `alternative`.
- **Markdown export:** one `.md` file per tool (works well as an Obsidian folder).
- **MCP server** (stdio): `search_ai_tools`, `list_ai_tools`, `get_ai_tool`, `add_ai_tool`.
- **Private by default:** the bot only answers chat ids you allow.
- **Hardened systemd unit:** the service can write only to its data directory.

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

## Po polsku

Bot Telegram, który z linku (YouTube, TikTok, Instagram, GitHub, strona) wyciąga opisane narzędzia AI, uzupełnia
je danymi z GitHuba i zapisuje do bazy SQLite oraz plików Markdown. Bazę przeszukuje Claude Code przez serwer MCP.
Instalacja: sekcja *Installation* powyżej — potrzebny token bota z @BotFather i klucz Gemini z AI Studio.

## License

[MIT](LICENSE)
