"""Reach the real ``models.db`` globals from tests.

``models/__init__.py`` re-exports ``db`` as a ``_DbProxy`` instance. Writing
``db_module._db_instance = None`` on that handle sets an attribute on the proxy
and leaves the cached ``Database`` alive, so every fixture that did it was
sharing whichever DB the first import locked in. ``sys.modules`` is the only
handle to the real module global.
"""
import sys


def reset_db_singletons() -> None:
    module = sys.modules.get("models.db")
    if module is None:
        return
    module.Database._instance = None
    module._db_instance = None
