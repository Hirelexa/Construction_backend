"""The migrations form one straight line. Two pull requests that each take "the next number" make
two files with the same revision, and Alembic then has two heads and cannot upgrade at all."""

import re
from collections import Counter
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

VERSIONS = Path(__file__).resolve().parent.parent / "migrations" / "versions"
REVISION = re.compile(r'^revision: str = "([^"]+)"', re.MULTILINE)


def test_no_two_migrations_share_a_revision_number() -> None:
    seen = Counter(
        match.group(1)
        for path in VERSIONS.glob("*.py")
        if (match := REVISION.search(path.read_text(encoding="utf-8")))
    )
    clashes = sorted(revision for revision, count in seen.items() if count > 1)
    assert not clashes, f"two migration files share the revision number(s) {clashes}"


def test_there_is_exactly_one_migration_head() -> None:
    config = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1
