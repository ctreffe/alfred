"""Recovery bookkeeping owned exclusively by the process-wide saving worker."""

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from heapq import heappop, heappush
from itertools import count
from random import SystemRandom
from weakref import ref

from .exceptions import SavingAgentRunException

_logger = logging.getLogger(__name__)
_jitter = SystemRandom()
_WINDOW = 60
_OFFSETS = (1, 5, 15, 45)
_MIN_INTERVAL = 0.01  # At most 100 additional attempts per second per process.


@dataclass
class _Pending:
    started: float
    version: int
    required: set = field(default_factory=set)
    replay: Callable | None = None
    attempts: int = 0
    queued: bool = False

    @property
    def deadline(self):
        return self.started + _WINDOW


def _fields(data):
    """Later snapshots may change answers, but must still contain their fields."""
    fields = {(None, key) for key in data}
    for section in ("exp_data", "additional_data"):
        values = data.get(section)
        if isinstance(values, dict):
            fields.update((section, key) for key in values)
    return fields


class Recovery:
    """One outstanding snapshot per standard controller (session and data type)."""

    def __init__(self):
        self.pending = {}
        self.available = 0
        self._timers = []
        self._sequence = count()
        # Abort hooks may themselves save synchronously. Keep the writer free.
        self._aborts = ThreadPoolExecutor(max_workers=1, thread_name_prefix="SaveAbort")

    def _cancel(self, controller):
        self.pending.pop(controller).replay = None
        if not self.pending:
            self._timers.clear()

    def check(self, controller, version, data, final):
        session = controller.experiment
        if session.aborted and controller in self.pending:
            self._cancel(controller)
        if session._saving_failed and not session.aborted:
            raise SavingAgentRunException("Background saving expired.")
        if (
            final
            and data.get("exp_finished")
            and session.data_saver.unlinked in self.pending
        ):
            raise SavingAgentRunException("Separate data still outstanding.")
        if version < controller._confirmed:
            return False
        pending = self.pending.get(controller)
        if pending and version < pending.version:
            return False
        if pending and not pending.required <= _fields(data):
            raise SavingAgentRunException("Snapshot omits outstanding fields.")
        return True

    def saved(self, controller, version):
        controller._confirmed = version
        pending = self.pending.get(controller)
        if pending and version >= pending.version:
            self._cancel(controller)

    def failed(self, controller, version, data, replay):
        session = controller.experiment
        if session.aborted or session.finished or session._saving_failed:
            return
        if version <= controller._confirmed:
            return
        pending = self.pending.get(controller)
        if pending is None:
            pending = _Pending(time.monotonic(), version)
            self.pending[controller] = pending
        if version > pending.version:
            pending.version = version
            pending.replay = None
        if version == pending.version:
            pending.required.update(_fields(data))
            if pending.replay is None:
                pending.replay = replay
                self._schedule(pending)

    def _schedule(self, pending):
        if pending.queued or not pending.replay or pending.attempts >= len(_OFFSETS):
            return
        offset = _OFFSETS[pending.attempts] * _jitter.uniform(0.9, 1.1)
        # A cancelled timer must not keep the payload or session alive.
        timer = (pending.started + offset, next(self._sequence), ref(pending))
        heappush(self._timers, timer)
        pending.queued = True

    def poll(self):
        """Expire losses even under load. Return seconds until the next wake-up."""
        now = time.monotonic()
        wake = now + _WINDOW
        # Insertion order is deadline order. New failures never reset the clock.
        while self.pending:
            controller = next(iter(self.pending))
            pending = self.pending[controller]
            session = controller.experiment
            if session.aborted or session.finished or session._saving_failed:
                self._cancel(controller)
                continue
            if now < pending.deadline:
                wake = pending.deadline
                break
            self._cancel(controller)
            session._saving_failed = True
            self._aborts.submit(session._abort_saving_failure)
        if self._timers:
            wake = min(wake, max(self.available, self._timers[0][0]))
        return max(0, wake - now)

    def retry(self):
        """Run at most one due write, only when the regular queue is empty."""
        now = time.monotonic()
        if not self._timers or now < max(self.available, self._timers[0][0]):
            return
        pending = heappop(self._timers)[2]()
        if pending is None:
            return
        pending.queued = False
        if not pending.replay or now >= pending.deadline:
            return
        self.available = now + _MIN_INTERVAL
        pending.attempts += 1
        try:
            pending.replay()
        except Exception:
            _logger.exception("Background save retry failed.")
        self._schedule(pending)
