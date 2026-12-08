"""Short-lived reply format preferences for each AstrBot conversation."""

import re
import time
from collections import OrderedDict

REPLY_MODE_KEY = "wechat_native_reply_mode"
REPLY_MODE_SECONDS = 120

VOICE_REQUEST = re.compile(
    r"(?:请|可以|能不能)?(?:用语音(?:回(?:复)?|说|回答|讲)|发(?:一条|个|段)?语音)"
    r"(?:吧|吗|一下|一遍)?(?:[，,：:].*)?"
)
TEXT_REQUEST = re.compile(
    r"(?:请|可以|能不能)?(?:用文字(?:回(?:复)?|说|回答)|打字(?:回(?:复)?|说)?|别发语音|不要发语音)"
    r"(?:吧|吗|一下|一遍)?(?:[，,：:].*)?"
)


def requested_mode(message):
    text = message.strip().rstrip("。！!？?~～").strip()
    if VOICE_REQUEST.fullmatch(text):
        return "voice"
    if TEXT_REQUEST.fullmatch(text):
        return "text"
    return None


class ReplyModes:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.delivered = OrderedDict()
        self.pending = OrderedDict()

    def current(self, session):
        now = self.clock()
        for entries in (self.pending, self.delivered):
            while entries and next(iter(entries.values()))[0] <= now:
                entries.popitem(last=False)
            if entry := entries.get(session):
                return entry[1]
        return None

    def begin(self, session, mode):
        selection = (mode, object())
        self._store(self.pending, session, *selection)
        return selection

    def finish(self, session, selection, *, delivered):
        pending = self.pending.get(session)
        if pending and pending[1:] == selection:
            del self.pending[session]
        if delivered:
            self._store(self.delivered, session, selection[0], selection[1])

    def _store(self, entries, session, mode, token):
        entries[session] = (self.clock() + REPLY_MODE_SECONDS, mode, token)
        entries.move_to_end(session)
        if len(entries) > 1024:
            entries.popitem(last=False)
