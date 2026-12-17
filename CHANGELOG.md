# Changelog

## v2.0.0 · Move music controls into the player and library

Use /play to start music, /player for playback and volume, /library for favorites, playlists, history and stats, and /help for instructions. These replace the previous slash commands. Stop clears the queue and disconnects. Skip turns off repeat. Managers control Skip, Stop, Shuffle, Repeat, Auto-DJ and Volume.

## 1.0.0 · First self-hosted release

- Set up Echo Deck with your own Discord application and bot token using Docker or Python.
- Control playback from eight slash commands, with a live now-playing card and per-server queues.
- Store data locally in SQLite. No external status service is required.
