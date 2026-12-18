"""``set_aside`` puts a module back whole — the ``sys.modules`` entry AND the
attribute on its package (GitHub #2491).

A toy package stands in for ``config.settings``: the mechanism is the import
system's, not Django's.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from tests.support.settings_modules import set_aside

PACKAGE = "toy_settings_2491"
MODULE = f"{PACKAGE}.base"


@pytest.fixture
def toy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / PACKAGE
    root.mkdir()
    (root / "__init__.py").write_text("")
    (root / "base.py").write_text("VALUE = 1\n")
    (root / "other.py").write_text("VALUE = 2\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    yield importlib.import_module(PACKAGE)
    for name in [key for key in sys.modules if key.split(".")[0] == PACKAGE]:
        del sys.modules[name]


def test_a_module_imported_afresh_inside_the_block_does_not_outlive_it(toy) -> None:
    original = importlib.import_module(MODULE)

    with set_aside(MODULE):
        fresh = importlib.import_module(MODULE)
        assert fresh is not original
        assert toy.base is fresh

    assert sys.modules[MODULE] is original
    assert toy.base is original
    # What broke: ``import a.b as x`` reads the package attribute, and
    # ``reload`` refuses a module that is not the one in ``sys.modules``.
    import toy_settings_2491.base as base  # type: ignore[import-not-found]

    assert importlib.reload(base) is original


def test_a_module_that_was_never_imported_is_gone_again(toy) -> None:
    name = f"{PACKAGE}.other"
    assert (
        name not in sys.modules
    )  # empty-assert-ok: the precondition; presence is asserted inside the block

    with set_aside(name):
        importlib.import_module(name)
        assert name in sys.modules
        assert hasattr(toy, "other")

    assert name not in sys.modules
    assert not hasattr(toy, "other")


def test_the_block_restores_after_a_failed_import(toy) -> None:
    original = importlib.import_module(MODULE)

    with pytest.raises(RuntimeError), set_aside(MODULE):
        importlib.import_module(MODULE)
        raise RuntimeError("the import-time check under test")

    assert sys.modules[MODULE] is original
    assert toy.base is original
