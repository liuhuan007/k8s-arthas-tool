"""The DB singleton reset helper must reach the real ``models.db`` globals.

``models/__init__.py`` re-exports ``db`` as a ``_DbProxy`` instance, so
``from models import db as db_module; db_module._db_instance = None`` writes an
attribute on the proxy and leaves the cached ``Database`` alive. Every fixture
that did this was silently sharing whichever DB the first import locked in.
"""
import os
import subprocess
import sys

from tests.db_singletons import reset_db_singletons


def _probe(code: str) -> str:
    env = {**os.environ, "PYTHONUTF8": "1", "ADMIN_PASSWORD": "probe-admin-password", "SECRET_KEY": "probe-secret-key"}
    completed = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def test_reset_clears_the_real_module_global_not_the_proxy_attribute():
    output = _probe(
        "import sys\n"
        "sys.path.insert(0, '.')\n"
        "from models import db as proxy\n"
        "from models.db import get_db\n"
        "first = get_db()\n"
        "proxy._db_instance = None\n"
        "print('same_after_proxy_reset=' + str(get_db() is first))\n"
        "sys.modules.pop('tests', None)\n"
        "from tests.db_singletons import reset_db_singletons\n"
        "reset_db_singletons()\n"
        "print('same_after_helper_reset=' + str(get_db() is first))\n"
    )
    assert "same_after_proxy_reset=True" in output
    assert "same_after_helper_reset=False" in output


def test_reset_clears_both_the_class_singleton_and_the_module_global():
    output = _probe(
        "import sys\n"
        "sys.path.insert(0, '.')\n"
        "import models.db  # binds models.db attribute to the _DbProxy\n"
        "m = sys.modules['models.db']\n"
        "m.Database()\n"
        "m.get_db()\n"
        "print('before=' + str((m.Database._instance is not None, m._db_instance is not None)))\n"
        "from tests.db_singletons import reset_db_singletons\n"
        "reset_db_singletons()\n"
        "print('after=' + str((m.Database._instance, m._db_instance)))\n"
    )
    assert "before=(True, True)" in output
    assert "after=(None, None)" in output
