# v2.1.0 change log and verification

## Playback

- Previously a new request, favorite or playlist could move an active player to a different voice channel. All three now use one join check. Join the existing channel, or use the manager Stop control before changing rooms.
- New connections check Connect and Speak. A reconnecting client is left alone. A missing voice state returns instructions instead of attempting a second connection.
- Pause and resume check the caller’s current channel. Existing Manage Server controls remain available for moderation, including Stop. Queue viewing and saving stay available.
- Voice, link and load errors no longer paste raw provider exceptions into Discord. This reduces accidental disclosure of internal details. Host logs still need private access.

## Library and storage

- Added My recent requests inside /library without adding a command or collecting new data. The query filters by server and requesting member before limiting to ten, excludes Auto-DJ and sorts tied timestamps by record ID. It measures requests played, not listening time.
- Kept Recent tracks as a separate server view. It still names requesters. Replies for history, statistics, leaderboard and other library actions are ephemeral. This changes who sees the response, not access to the underlying server leaderboard or history.
- Split long history lists into individual bounded embed fields. Titles and names escape Markdown. Only short simple HTTPS links render as links. Longer or unusual links still show the track name.
- Acknowledge library work, Save and Auto-DJ before database calls. Open input forms immediately, deferring only after submission. Database failures during library actions get a private retry message.
- SQLite transactions now close their connections on success and failure. Previously handles could remain open and prevent temporary database removal. No table changes, retention changes or transfers of old records.

## Discord and startup

- Request only guild and voice state events. Suppress automatic user, role and everyone mentions by default to avoid pings from user-supplied text.
- Removed the reconnect sweep that fetched and erased all guild-specific app commands. It could erase intentional test commands and issue needless requests. Global sync still runs at startup. Review any legacy server duplicates manually.
- Startup creates storage and reads the bot token at launch. Importing the module for tests does not start a client or initialize a production database.
- No billing, paywall, new credentials or extra slash commands.

## Verification and rollback

Run `python -m unittest -v` after installing requirements. Nine offline tests exercise command names, intents, mentions, all library actions, history isolation and limits, error privacy, channel restrictions, manager controls, modal timing and reconnect behavior. Test data uses a temporary SQLite database. The simulated database failure intentionally logs OperationalError.

Before updating, back up the database with SQLite backup tools. Restart with the existing environment. On a test server, play a track, try a second room, check both history views, pause and stop. Offline tests cannot verify Discord audio delivery, provider availability or real interaction latency. To roll back, restore v2.0.0 code with the same database and restart.

## Review references

- [Discord developer reference](https://github.com/LevyBytes/AI-SKILL-discord-developers) for interactions and gateway events
- [Discord Bot Architect](https://github.com/sickn33/agentic-awesome-skills/tree/main/skills/discord-bot-architect) for permission checks, safe mentions and response timing
- [Discord API rules](https://github.com/sanjeed5/awesome-cursor-rules-mdc/blob/main/rules-mdc/discord-api.mdc) for minimal intents and rate limits
- [Discord documentation MCP](https://github.com/The-LukeZ/discord-docs-mcp) to locate the [interaction response deadline](https://docs.discord.com/developers/interactions/receiving-and-responding#interaction-callback)
