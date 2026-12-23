# backend/app/services/journal_scheduling.py
"""Shared persist-scheduling for the failure-isolated journals.

Phase 44 Batch C: ``director_learning.journal.DecisionJournal`` and
``observer_pilot.pov_journal.POVJournal`` carried identical
``_schedule``/``drain`` copies. One mixin, same semantics:

- ``_schedule(factory)``: run the persist coroutine on the running
  loop; with no loop running, stash the factory (never drop, never
  raise into the sync caller).
- ``drain()``: flush stashed factories and await all in-flight
  persists (tests / shutdown).

The host class owns ``self._tasks: set`` and ``self._pending: list``
(initialised in its ``__init__``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable


class JournalSchedulingMixin:
    _tasks: set
    _pending: list

    def _schedule(self, coro_factory: Callable[[], Any]) -> None:
        """Schedule an async persist; stash it if no loop is running."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._pending.append(coro_factory)
            return
        task = loop.create_task(coro_factory())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Flush stashed persists and await all in-flight ones (tests)."""
        pending, self._pending = self._pending, []
        for factory in pending:
            task = asyncio.ensure_future(factory())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


__all__ = ["JournalSchedulingMixin"]
