# Echo Deck

Echo Deck is a Discord music bot you run yourself. It joins a voice channel, plays searches, supported music links and audio uploads, and gives each Discord server its own queue.

## Get started with Docker

1. Download and extract the source archive from the release.
2. Create an application and bot in the [Discord Developer Portal](https://discord.com/developers/applications) and get its bot token.
3. Create a server install link with the `bot` and `applications.commands` scopes. Grant View Channels, Send Messages, Embed Links, Connect, and Speak. Use the link to install the bot on a server you manage.
4. In the extracted folder, copy `.env.example` to a file named `.env`. Replace the placeholder with your bot token. Keep `.env` private.
5. Run `docker compose up -d --build`. Run `docker compose logs -f` to check that the bot synced its commands and connected to Discord.
6. Join a voice channel and run `/play` from a text channel on that server.

## Commands

| Command | What it does |
| --- | --- |
| `/play` | Joins voice and plays a search, supported link, or audio upload. |
| `/queue` | Shows upcoming tracks. |
| `/nowplaying` | Shows the current track. |
| `/pause` and `/resume` | Control playback. |
| `/skip` | Advances to the next track. |
| `/stop` | Clears the queue and leaves voice. |
| `/help` | Lists the commands. |

Skip and Stop require Manage Server permission or equivalent. Music provider availability can change. Some links supply track information that Echo Deck uses to find playable audio.

## Run with Python

Install Python 3.12 or newer, FFmpeg, and Node.js on your PATH. On Linux or macOS, run:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
# Add your Discord bot token to .env before starting.
python bot.py
```

In Windows PowerShell, activate with `.\.venv\Scripts\Activate.ps1` and copy the file with `Copy-Item .env.example .env`.

## Data and upgrades

Docker keeps the local SQLite data in the `echo_deck_data` volume. With a Python install, it defaults to `data/media_stats.db`. Set `ECHO_DECK_STATS_DB` to use a different path. See [the changelog](CHANGELOG.md) before upgrading.
