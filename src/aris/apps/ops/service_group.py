"""Run independent blocking loops in one process with coordinated shutdown."""

import signal
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from threading import Event, Thread
from time import monotonic


@dataclass(frozen=True)
class ServiceContext:
    stop: Event
    ready: Event = field(default_factory=Event)


Loop = Callable[[ServiceContext], int | None]


def run_group(
    loops: Mapping[str, Loop],
    on_ready: Callable[[], None],
    *,
    startup_seconds: float = 90,
) -> None:
    """Own signals on the main thread. Drain other loops if any loop exits early."""
    if not loops:
        raise ValueError("Empty service group")
    stop = Event()
    contexts = {name: ServiceContext(stop) for name in loops}
    failed: list[str] = []
    requested = False

    def shutdown(_sig: int, _frame: object) -> None:
        nonlocal requested
        # No locks or Event operations in a signal handler.
        requested = True

    def supervise(name: str, target: Loop) -> None:
        try:
            result = target(contexts[name])
            if result or not stop.is_set():
                failed.append(name)
        except BaseException:
            # Never print private job parameters or exception text.
            failed.append(name)
        finally:
            stop.set()

    threads = []
    previous = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        deadline = monotonic() + startup_seconds
        for name, loop in loops.items():
            if requested or stop.is_set():
                break
            thread = Thread(name=name, target=supervise, args=(name, loop))
            thread.start()
            threads.append(thread)
        announced = False
        while not requested and not stop.wait(0.1):
            if not announced:
                if all(c.ready.is_set() for c in contexts.values()):
                    on_ready()
                    announced = True
                elif monotonic() >= deadline:
                    raise TimeoutError("Incomplete service startup")
    finally:
        stop.set()
        for thread in threads:
            thread.join()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if failed:
        raise RuntimeError("Service loop exited: " + ", ".join(sorted(failed)))
