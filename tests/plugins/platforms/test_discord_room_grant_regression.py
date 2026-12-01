"""Discord ingress must honor the gateway's room-scoped sender grant."""
import unittest
from types import SimpleNamespace
from typing import Any

import discord
from gateway.config import PlatformConfig
from plugins.platforms.discord.adapter import DiscordAdapter

ROOM = '1565729944103952466'
VENKAT = '1308267666682941462'


def adapter():
    a: Any = object.__new__(DiscordAdapter)
    a.config = PlatformConfig(extra={'group_allowed_chats': ROOM})
    a._allowed_user_ids = {'385088012662472714'}
    a._allowed_role_ids = set()
    a._is_pairing_approved_user = lambda _: False
    a._client = SimpleNamespace(user=SimpleNamespace(id=1559733662554132601))
    a._dedup = SimpleNamespace(contains=lambda _: False)
    return a


class RoomGrantRegression(unittest.TestCase):
    def test_venkat_admitted_in_granted_room_before_gateway_dispatch(self):
        a = adapter()
        message = SimpleNamespace(
            id=1, type=discord.MessageType.default,
            author=SimpleNamespace(id=int(VENKAT), bot=False),
            channel=SimpleNamespace(id=int(ROOM)),
            guild=SimpleNamespace(id=1485619803371864134),
            mentions=[], content='Review everything in this channel',
        )
        self.assertTrue(a._discord_message_admission(message, claim=False)[0])

    def test_unrelated_channel_denied(self):
        self.assertFalse(adapter()._is_allowed_user(VENKAT, channel_ids={'1559738650810384394'}))

    def test_dm_denied_even_with_room_id(self):
        self.assertFalse(adapter()._is_allowed_user(VENKAT, is_dm=True, channel_ids={ROOM}))

    def test_missing_channel_context_denied(self):
        self.assertFalse(adapter()._is_allowed_user(VENKAT))
        self.assertFalse(adapter()._is_allowed_user(VENKAT, channel_ids=set()))

    def test_existing_brian_grant_preserved(self):
        self.assertTrue(adapter()._is_allowed_user('385088012662472714'))

    def test_no_room_grant_denied(self):
        a = adapter()
        a.config.extra.clear()
        self.assertFalse(a._is_allowed_user(VENKAT, channel_ids={ROOM}))

    def test_yaml_integer_and_list_grants(self):
        for value in [int(ROOM), [ROOM]]:
            with self.subTest(value=value):
                a = adapter()
                a.config.extra['group_allowed_chats'] = value
                self.assertTrue(a._is_allowed_user(VENKAT, channel_ids={ROOM}))

    def test_thread_parent_context_matches_room(self):
        self.assertTrue(adapter()._is_allowed_user(VENKAT, channel_ids={'999', ROOM}))


if __name__ == '__main__':
    unittest.main()
