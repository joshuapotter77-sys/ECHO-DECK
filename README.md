# Echo Deck

Echo Deck is a Discord music bot you run yourself. It joins a voice channel, plays searches, supported music links and audio uploads, and gives each Discord server its own queue.

## Get started with Docker

1. Download and extract the source archive from the release.
2. Create an application and bot in the [Discord Developer Portal](https://discord.com/developers/applications) and get its bot token.
3. Create a server install link with the `bot` and `applications.commands` scopes. Grant View Channels, Send Messages, Embed Links, Connect, and Speak. Use the link to install the bot on a server you manage.
4. In the extracted folder, copy `.env.example` to a file named `.env`. Replace the placeholder with your bot token. Keep `.env` private.
5. Run `docker compose up -d --build`. Run `docker compose logs -f` to check that the bot synced its commands and connected to Discord.
6. Join a voice channel and run `/play` from a text channel on that server.

## Changes in v2.1.0

Choose **My recent requests** under `/library` to see your last ten tracks played on this server. The reply is visible to you. **Recent tracks** still shows server history, including who requested a song. A private reply does not hide your requests from that shared history.

See [the change log and test plan](REVIEW-2.1.md). No database migration or new bot permissions are required.

## Four slash commands

| Command | Action |
| --- | --- |
| `/play` | Join your voice channel and play a search, link or audio upload. |
| `/player` | Open the current track, queue and playback controls. |
| `/library` | Save and play favorites, manage playlists or check recent tracks and stats. |
| `/help` | Show a quick guide in Discord. |

Join the active voice channel to queue, pause or resume. Queue viewing and Save remain available to everyone. Skip, Stop, Shuffle, Repeat, Auto-DJ and Volume require Manage Server or equivalent. Repeat loops the current track. Skip cancels repeat. Stop clears the queue and disconnects from voice.

Volume is shared across the server and resets when the bot restarts. Auto-DJ, listening history, request stats, favorites and playlists are stored in SQLite. Keep the database when upgrading. Use the same Discord application and restart the bot to sync the new command list.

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
