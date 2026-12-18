"""Take a settings module out of the import system for one test — and put it back whole.

A settings module with an import-time check (``raise ImproperlyConfigured``)
is tested by importing it afresh under a patched environment. The fresh
import leaves TWO references behind, and a clean-up has to undo both:

* the entry in ``sys.modules``;
* the attribute on the parent package — ``config.settings.base`` is also
  ``getattr(sys.modules["config.settings"], "base")``, and the import system
  rebinds it to the freshly made module.

Every local fixture used to restore the first and leave the second. The next
``import config.settings.base as base`` in the same process then got the
throw-away module — ``import a.b.c as x`` reads the attribute chain — while
``sys.modules`` held the original, and ``importlib.reload(base)`` refused it:
«module config.settings.base not in sys.modules». Whether a run met that
depended on which test files shared a worker (GitHub #2491).
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

_ABSENT = object()


@contextmanager
def set_aside(name: str) -> Iterator[None]:
    """Remove module ``name`` for the block; afterwards both references are
    what they were before it — absent, if they were absent."""
    package_name, _, attribute = name.rpartition(".")
    package = sys.modules.get(package_name)
    saved_module = sys.modules.pop(name, _ABSENT)
    saved_attribute = getattr(package, attribute, _ABSENT) if package is not None else _ABSENT
    try:
        yield
    finally:
        if saved_module is _ABSENT:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved_module  # type: ignore[assignment]
        package = sys.modules.get(package_name)
        if package is not None:
            if saved_attribute is not _ABSENT:
                setattr(package, attribute, saved_attribute)
            elif hasattr(package, attribute):
                delattr(package, attribute)
