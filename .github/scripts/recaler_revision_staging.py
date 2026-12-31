"""Recale la base de staging quand elle est sur une révision Alembic inconnue.

Toutes les PR partagent la même base de staging. Si une autre PR y a appliqué une
migration absente de cette branche, `alembic upgrade head` échoue avec
« Can't locate revision ». Ce script retrouve cette migration dans les branches
distantes, remonte jusqu'au dernier ancêtre connu ici et y repositionne Alembic.

Il ne modifie que la table alembic_version : aucune table ni donnée n'est supprimée.
Conséquence : quand la PR d'origine repasse, sa migration est rejouée. Elle doit donc
supporter une seconde exécution (has_table, IF NOT EXISTS…).

À lancer depuis backend/, avec DATABASE_URL et toutes les branches (fetch-depth: 0).
"""

import asyncio
import os
import re
import subprocess
import sys

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

VERSIONS = "backend/db/migrations/versions"
_REVISION = re.compile(r"^revision\b[^=\n]*=\s*[\"'](\w+)[\"']", re.MULTILINE)
_PARENTS = re.compile(r"^down_revision\b[^=\n]*=\s*(\([^)]*\)|[^\n]*)", re.MULTILINE)


def _git(*args: str) -> str:
    racine = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return subprocess.run(
        ["git", "-C", racine, *args], capture_output=True, text=True, check=True
    ).stdout


def _parents_dans_les_branches() -> dict[str, list[str]]:
    """Retourne {révision: révisions parentes} pour toutes les branches distantes."""
    blobs: set[str] = set()
    for ref in _git("for-each-ref", "--format=%(refname)", "refs/remotes").split():
        for ligne in _git("ls-tree", "-r", ref, "--", VERSIONS).splitlines():
            infos, chemin = ligne.split("\t", 1)
            if chemin.endswith(".py"):
                blobs.add(infos.split()[2])

    parents: dict[str, list[str]] = {}
    for blob in blobs:
        source = _git("cat-file", "blob", blob)
        revision = _REVISION.search(source)
        parent = _PARENTS.search(source)
        if revision and parent:
            parents[revision[1]] = re.findall(r"[\"'](\w+)[\"']", parent[1])
    return parents


async def _revisions_en_base(url: str) -> list[str]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            existe = await conn.scalar(text("SELECT to_regclass('alembic_version')"))
            if existe is None:
                return []
            rows = await conn.execute(text("SELECT version_num FROM alembic_version"))
            return [row[0] for row in rows]
    finally:
        await engine.dispose()


def _ancetres_connus(
    revision: str, connues: set[str], parents: dict[str, list[str]]
) -> set[str]:
    if revision in connues:
        return {revision}
    if not parents.get(revision):
        sys.exit(
            f"Révision {revision} introuvable dans les branches distantes : "
            "recaler la base de staging à la main (alembic stamp --purge)."
        )
    return set().union(
        *(_ancetres_connus(p, connues, parents) for p in parents[revision])
    )


def main() -> None:
    url = os.environ["DATABASE_URL"]
    base = make_url(url).database or ""
    if "staging" not in base:
        sys.exit("Refus : ce script ne doit tourner que sur la base de staging.")

    config = Config("alembic.ini")
    connues = {r.revision for r in ScriptDirectory.from_config(config).walk_revisions()}
    actuelles = asyncio.run(_revisions_en_base(url))
    inconnues = [r for r in actuelles if r not in connues]
    if not inconnues:
        print("Révision de staging connue de cette branche, rien à recaler.")
        return

    parents = _parents_dans_les_branches()
    cibles = sorted(
        set().union(*(_ancetres_connus(r, connues, parents) for r in actuelles))
    )
    print(f"Révision(s) d'une autre PR : {inconnues} -> recalage sur {cibles}")
    command.stamp(config, cibles, purge=True)


if __name__ == "__main__":
    main()
