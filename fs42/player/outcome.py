"""What a play call reports back to the main loop."""

from enum import Enum


class PlayerState(Enum):
    FAILED = 1
    EXITED = 2
    SUCCESS = 3
    CHANNEL_CHANGE = 4
    EXIT_COMMAND = 5
    PLAY_FILE = 6
    PARENTAL_CONTROLS = 7
    NO_SCHEDULE = 8
    BREAK_IN = 9
    RELOAD_STATIONS = 10

class PlayerOutcome:
    def __init__(self, status=PlayerState.SUCCESS, payload=None):
        self.status = status
        self.payload = payload
