import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs import manege


class CampVocalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.channel = Mock(spec=discord.VoiceChannel)
        self.channel.name = "⚡・Détente 2"
        self.channel.guild = SimpleNamespace(id=1, voice_client=None)
        self.channel.connect = AsyncMock()
        self.assistant = None
        self.bot = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            guilds=[SimpleNamespace(voice_channels=[self.channel])],
            get_cog=lambda name: self.assistant if name == "AssistantVocal" else None,
        )
        self.receiver = SimpleNamespace(VoiceRecvClient=object())

    async def tick(self):
        with patch.object(manege, "voice_recv", self.receiver), patch.object(
            manege.asyncio, "sleep", side_effect=asyncio.CancelledError
        ):
            with self.assertRaises(asyncio.CancelledError):
                await manege.ManegeCog(self.bot)._camp_loop()

    async def test_sans_assistant_meme_si_extension_installee(self):
        await self.tick()
        self.channel.connect.assert_awaited_once_with(timeout=10, self_deaf=True)

    async def test_assistant_actif_conserve_ecoute(self):
        self.assistant = SimpleNamespace(_move_lock=asyncio.Lock())
        await self.tick()
        self.channel.connect.assert_awaited_once_with(
            timeout=10, cls=self.receiver.VoiceRecvClient
        )

    async def test_pas_de_reconnexion_pendant_un_son(self):
        lock = asyncio.Lock()
        self.bot._entry_sound_locks = {self.channel.guild.id: lock}
        async with lock:
            await self.tick()
        self.channel.connect.assert_not_awaited()

    async def test_deja_connecte_dans_le_bon_salon(self):
        self.channel.guild.voice_client = SimpleNamespace(
            is_playing=lambda: False, is_connected=lambda: True, channel=self.channel
        )
        await self.tick()
        self.channel.connect.assert_not_awaited()
