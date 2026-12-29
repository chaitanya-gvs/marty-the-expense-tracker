"""One lock for all use of PyMuPDF, which is not thread-safe.

Statements are extracted, and models tested, in worker threads while the event
loop reads PDFs too. Never hold it across a network call: the event loop waits
for it.
"""
import functools
import threading
from collections.abc import Callable
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

PDF_LOCK = threading.RLock()


def uses_pdf(function: Callable[P, T]) -> Callable[P, T]:
    """Run a function that uses PyMuPDF under the lock."""

    @functools.wraps(function)
    def locked(*args: P.args, **kwargs: P.kwargs) -> T:
        with PDF_LOCK:
            return function(*args, **kwargs)

    return locked
