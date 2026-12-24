"""Monotonic inactivity budget for one live stream. Muted time never counts."""
import time


class SilenceClock:
    def __init__(self, limit, *, remaining=None, dirty=True, clock=time.monotonic):
        self.limit = limit
        self.clock = clock
        self.elapsed = max(0, limit - remaining) if remaining is not None else 0
        self.started = None
        self.dirty = dirty
        self.revision = 0

    def mute(self):
        if self.started is not None:
            self.elapsed = max(0, self.clock() - self.started)
            self.started = None

    def unmute(self):
        if self.started is None:
            self.started = self.clock() - self.elapsed

    def activity(self):
        self.dirty = True
        self.revision += 1
        if self.started is not None:
            self.started = self.clock()
            self.elapsed = 0

    def saved(self, revision):
        if revision == self.revision:
            self.dirty = False
            self.elapsed = 0
            if self.started is not None:
                self.started = self.clock()

    def due(self):
        return self.dirty and self.started is not None and self.clock() - self.started >= self.limit
