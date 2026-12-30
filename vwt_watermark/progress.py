"""Per-call batch observer. Standalone tools do not need a database."""
from collections.abc import Callable
from contextvars import ContextVar


observer: ContextVar[Callable[[int, int | None], None] | None] = ContextVar("export_observer", default=None)


def report_batch(completed: int, total: int | None) -> None:
    callback = observer.get()
    if callback is not None:
        callback(completed, total)
