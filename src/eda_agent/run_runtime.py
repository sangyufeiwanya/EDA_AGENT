"""Control and progress hooks shared by workflow stages and their AI calls."""

from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Event
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .workflow import State


class RunInterrupted(Exception):
    """The Web worker stopped at a safe point."""


@dataclass(frozen=True)
class RunRuntime:
    enter_stage: Callable[[str, "State"], None]
    wait_if_paused: Callable[[], None]
    interruption_requested: Callable[[], bool]
    event: Callable[[str, str, str | None], None]
    track_ai_attempt: Callable[[], AbstractContextManager[None]] | None = None

    @contextmanager
    def ai_attempt(self):
        if self.track_ai_attempt is None:
            self.wait_if_paused()
            yield
        else:
            with self.track_ai_attempt():
                yield


current_runtime: ContextVar[RunRuntime | None] = ContextVar("eda_run_runtime", default=None)
current_batch_stop: ContextVar[Event | None] = ContextVar("eda_batch_stop", default=None)
