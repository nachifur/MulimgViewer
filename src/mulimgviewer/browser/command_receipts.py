"""Bounded, session-local replies for commands whose HTTP response was lost."""
from collections import OrderedDict
from threading import Lock


class CommandReceipts:
    def __init__(self, *, max_items=64, max_bytes=8 * 1024 * 1024):
        self._entries = OrderedDict()
        self._lock = Lock()
        self._bytes = 0
        self._max_items, self._max_bytes = max_items, max_bytes

    def begin(self, identifier):
        if not isinstance(identifier, str) or not identifier or len(identifier) > 64:
            raise ValueError('Invalid command identifier')
        with self._lock:
            if identifier in self._entries:
                raise ValueError('Command identifier has already been used')
            if sum(value is None for value in self._entries.values()) >= self._max_items:
                raise RuntimeError('Too many pending commands')
            self._entries[identifier] = None
            self._prune()

    def finish(self, identifier, status, content, kind, in_status=False):
        with self._lock:
            if identifier not in self._entries or self._entries[identifier] is not None:
                return
            if len(content) > self._max_bytes:
                del self._entries[identifier]
                return
            self._entries[identifier] = status, content, kind, in_status
            self._bytes += len(content)
            self._prune()

    def _prune(self):
        for identifier, reply in list(self._entries.items()):
            if len(self._entries) <= self._max_items and self._bytes <= self._max_bytes:
                break
            if reply is not None:
                self._bytes -= len(reply[1])
                del self._entries[identifier]

    def read(self, identifier):
        if not isinstance(identifier, str):
            raise ValueError('Invalid command identifier')
        with self._lock:
            if identifier not in self._entries:
                return 'unknown', None
            reply = self._entries[identifier]
            return ('pending', None) if reply is None else ('complete', reply)

    def abandon(self, identifier):
        with self._lock:
            if identifier in self._entries and self._entries[identifier] is None:
                del self._entries[identifier]
