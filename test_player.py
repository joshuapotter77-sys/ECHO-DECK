"""Offline checks. Run python -m unittest -v in the project directory."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import bot as music


class PlayerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = patch.object(music, "STATS_DB", Path(temp.name) / "test.db")
        db.start()
        self.addCleanup(db.stop)
        music.init_stats_db()
        self.channel = NS(id=1, connect=AsyncMock(), permissions_for=Mock())
        self.user = NS(id=7, voice=NS(channel=self.channel),
                       guild_permissions=NS(administrator=False, manage_guild=False))
        self.user.guild = NS(id=12, me=object(), owner_id=100, voice_client=None)
        self.i = NS(guild=self.user.guild, guild_id=12, user=self.user, data={},
                    response=AsyncMock(), followup=AsyncMock())

    async def test_commands_and_intents(self):
        self.assertEqual({c.name for c in music.bot.tree.get_commands()},
                         {"play", "player", "library", "help"})
        self.assertEqual({k for k, v in music.bot.intents if v}, {"guilds", "voice_states"})
        self.assertFalse(music.bot.allowed_mentions.everyone)
        self.assertFalse(music.bot.allowed_mentions.users)
        self.assertFalse(music.bot.allowed_mentions.roles)

    async def test_personal_history(self):
        for guild, user, auto in [(12, 7, False), (12, 8, False), (11, 7, False), (12, 7, True)]:
            music._record_play_history_sync(guild, dict(title="Song", requested_by_id=user, auto_dj=auto))
        await music.run_library(self.i, music.my_history)
        self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        reply = self.i.followup.send.await_args.kwargs
        self.assertTrue(reply["ephemeral"])
        self.assertEqual(len(reply["embed"].fields), 1)
        self.assertEqual(len(await music.get_play_history(12)), 3)

    async def test_history_bounds(self):
        for _ in range(15):
            music._record_play_history_sync(12, dict(title="*" * 300, requested_by_name="_" * 100,
                                                     url="https://example.org/" + "a" * 150))
        await music.run_library(self.i, music.history)
        embed = self.i.followup.send.await_args.kwargs["embed"]
        self.assertEqual(len(embed.fields), 10)
        self.assertLessEqual(len(embed), 6000)
        self.assertTrue(all(len(f.value) <= 1024 and len(f.name) <= 256 for f in embed.fields))

    async def test_no_cross_channel_move(self):
        voice = NS(channel=NS(id=2), is_connected=lambda: True, move_to=AsyncMock())
        self.i.guild.voice_client = voice
        with self.assertRaises(music.VoiceUnavailable):
            await music.queue_saved_rows(self.i, [])
        await music.play.callback(self.i, query="music")
        voice.move_to.assert_not_awaited()
        self.channel.connect.assert_not_awaited()
        self.i.data["custom_id"] = "toggle"
        self.assertFalse(await music.MusicView(12).interaction_check(self.i))
        voice.channel = self.channel
        self.assertTrue(await music.MusicView(12).interaction_check(self.i))
        self.assertIs(await music.join_player(self.i), voice)

    async def test_permissions(self):
        self.channel.permissions_for.return_value = NS(connect=True, speak=False)
        with self.assertRaises(music.VoiceUnavailable):
            await music.join_player(self.i)
        self.channel.connect.assert_not_awaited()
        self.i.data["custom_id"] = "stop"
        self.assertFalse(await music.MusicView(12).interaction_check(self.i))
        self.user.guild_permissions.manage_guild = True
        self.assertTrue(await music.MusicView(12).interaction_check(self.i))

    async def test_private_database_failure(self):
        action = AsyncMock(side_effect=music.sqlite3.OperationalError("internal detail"))
        await music.run_library(self.i, action)
        self.assertTrue(self.i.followup.send.await_args.kwargs["ephemeral"])
        self.assertNotIn("internal detail", str(self.i.followup.send.await_args))

    async def test_modal_first(self):
        view = music.LibraryView()
        select = view.children[0]
        select._values = ["Create playlist"]
        await select.callback(self.i)
        self.i.response.send_modal.assert_awaited_once()
        self.i.response.defer.assert_not_awaited()

    async def test_each_library_action_replies_privately(self):
        self.user.display_name = "Tester"
        self.user.display_avatar = NS(url="https://example.org/avatar.png")
        for label, action in music.LIBRARY_ACTIONS.items():
            with self.subTest(label=label):
                self.i.response.reset_mock()
                self.i.followup.reset_mock()
                args = [] if action in (music.favorite, music.favorites, music.history,
                                         music.my_history, music.mystats, music.leaderboard,
                                         music.playlist_list) else ["Mix"]
                if action == music.playlist_remove:
                    args.append(1)
                await music.run_library(self.i, action, *args)
                self.i.response.defer.assert_awaited_once()
                self.i.response.send_message.assert_not_awaited()
                self.i.followup.send.assert_awaited_once()
                self.assertTrue(self.i.followup.send.await_args.kwargs["ephemeral"])

    async def test_ready_keeps_server_commands(self):
        with patch.object(music.bot.tree, "fetch_commands", AsyncMock()) as fetch, \
                patch.object(music.bot.tree, "sync", AsyncMock()) as sync, \
                patch.object(music.bot, "_write_telemetry", create=True):
            await music.bot.on_ready()
            fetch.assert_not_awaited()
            sync.assert_not_awaited()
