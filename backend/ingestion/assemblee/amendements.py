"""
Ingestion des amendements depuis data.assemblee-nationale.fr.
Handler Scaleway : handle(event, context)

Structure du ZIP :
  json/{dossier}/{texte}/{uid}.json  — un fichier par amendement
  Racine : {"amendement": {...}}
"""

import asyncio
import io
import json
import logging
import os
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from typing import Optional
from urllib.parse import unquote

import httpx
import psycopg
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

ZIP_URL = (
    "https://data.assemblee-nationale.fr/static/openData/repository"
    "/17/loi/amendements_div_legis/Amendements.json.zip"
)
LEGISLATURE = 17

_HTML_TAG = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
# Modèle
# ---------------------------------------------------------------------------


@dataclass
class AmendementNormalise:
    id: str
    numero: Optional[str] = None
    titre: Optional[str] = None
    texte_legislature: Optional[str] = None
    dossier_ref: Optional[str] = None
    date_depot: Optional[date] = None
    sort: Optional[str] = None
    expose_sommaire: Optional[str] = None
    url_an: Optional[str] = None
    depute_id: Optional[str] = None
    legislature: int = field(default=LEGISLATURE)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _strip_html(value: str | None) -> str | None:
    if not value:
        return None
    return _HTML_TAG.sub("", value).strip() or None


def _nil(value: object) -> bool:
    """Retourne True si la valeur est un nœud xsi:nil."""
    return isinstance(value, dict) and value.get("@xsi:nil") == "true"


def _normalise_amendement(
    amend: dict, dossier_ref: str | None = None
) -> AmendementNormalise | None:
    try:
        uid = amend.get("uid")
        if not uid:
            return None

        identification = amend.get("identification", {})
        numero = identification.get("numeroLong") or identification.get(
            "numeroOrdreDepot"
        )

        # Titre = article visé par l'amendement
        division = amend.get("pointeurFragmentTexte", {}).get("division", {})
        titre = division.get("titre") or division.get("articleDesignation")

        texte_legislature = amend.get("texteLegislatifRef")
        if _nil(texte_legislature):
            texte_legislature = None

        cycle = amend.get("cycleDeVie", {})
        date_depot_raw = cycle.get("dateDepot")
        try:
            date_depot = (
                date.fromisoformat(str(date_depot_raw)[:10]) if date_depot_raw else None
            )
        except (ValueError, TypeError):
            date_depot = None

        sort = cycle.get("sort")
        if _nil(sort):
            sort = None

        url_an = (
            f"https://www.assemblee-nationale.fr/dyn/{LEGISLATURE}/amendements/{uid}"
        )

        # Auteur : seulement si c'est un député (pas le gouvernement)
        auteur = amend.get("signataires", {}).get("auteur", {})
        depute_id = None
        if isinstance(auteur, dict) and auteur.get("typeAuteur") == "Député":
            ref = auteur.get("acteurRef")
            if ref and not _nil(ref):
                depute_id = ref

        corps = amend.get("corps") or {}
        contenu_auteur = corps.get("contenuAuteur") or {}
        expose_sommaire = _strip_html(contenu_auteur.get("exposeSommaire"))

        return AmendementNormalise(
            id=uid,
            numero=numero,
            titre=titre,
            texte_legislature=texte_legislature,
            dossier_ref=dossier_ref,
            date_depot=date_depot,
            sort=sort,
            expose_sommaire=expose_sommaire,
            url_an=url_an,
            depute_id=depute_id,
        )
    except Exception:
        logger.warning(
            "Normalisation échouée pour amendement %s", amend.get("uid"), exc_info=True
        )
        return None


# ---------------------------------------------------------------------------
# Téléchargement ZIP + parsing
# ---------------------------------------------------------------------------


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _download_zip(client: httpx.AsyncClient) -> bytes:
    logger.info("Téléchargement ZIP : %s", ZIP_URL)
    r = await client.get(ZIP_URL, timeout=300, follow_redirects=True)
    r.raise_for_status()
    # En maintenance, l'AN répond 200 avec une page HTML à la place du ZIP
    if not r.content.startswith(b"PK"):
        raise ValueError(f"Réponse inattendue (pas un ZIP) pour {ZIP_URL}")
    return r.content


def _parse_zip(content: bytes) -> Iterator[AmendementNormalise]:
    """Lit les amendements un par un, pour ne pas tous les garder en mémoire."""
    errors = 0

    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        json_files = [n for n in zf.namelist() if n.endswith(".json")]
        logger.info("%d fichiers amendement dans le ZIP", len(json_files))

        for name in json_files:
            try:
                data = json.loads(zf.read(name))
                amend = data.get("amendement", data)
                parts = name.split("/")
                dossier_ref = parts[1] if len(parts) >= 3 else None
                a = _normalise_amendement(amend, dossier_ref=dossier_ref)
            except Exception:
                logger.warning("Fichier ignoré : %s", name, exc_info=True)
                errors += 1
                continue
            if a:
                yield a

    if errors:
        logger.warning("%d fichiers n'ont pas pu être parsés", errors)


# ---------------------------------------------------------------------------
# Connexion DB
# ---------------------------------------------------------------------------


def _get_conn_params() -> dict:
    """Parse DATABASE_URL → kwargs pour psycopg.AsyncConnection.connect()."""
    url = os.environ["DATABASE_URL"]
    url = url.split("://", 1)[1]

    at = url.rfind("@")
    userinfo = url[:at]
    hostinfo = url[at + 1 :]

    if ":" in userinfo:
        user, password = userinfo.split(":", 1)
    else:
        user, password = userinfo, ""

    slash = hostinfo.find("/")
    if slash >= 0:
        hostport, dbname_raw = hostinfo[:slash], hostinfo[slash + 1 :]
    else:
        hostport, dbname_raw = hostinfo, ""
    dbname = dbname_raw.split("?", 1)[0]

    if ":" in hostport:
        colon = hostport.rfind(":")
        host, port = hostport[:colon], int(hostport[colon + 1 :])
    else:
        host, port = hostport, 5432

    return {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": unquote(user),
        "password": unquote(password),
    }


# ---------------------------------------------------------------------------
# Upsert PostgreSQL
# ---------------------------------------------------------------------------

_MODIFIABLES = (
    "numero",
    "titre",
    "texte_legislature",
    "dossier_ref",
    "date_depot",
    "sort",
    "expose_sommaire",
    "url_an",
    "depute_id",
)

# Seules les lignes nouvelles ou modifiées sont écrites. Si l'archive contient deux
# fois le même amendement, la dernière version lue l'emporte.
_UPSERT = f"""
    INSERT INTO amendements (id, {", ".join(_MODIFIABLES)}, legislature, updated_at)
    SELECT DISTINCT ON (t.id)
        t.id, t.numero, t.titre, t.texte_legislature, t.dossier_ref, t.date_depot,
        t.sort, t.expose_sommaire, t.url_an, d.id, {LEGISLATURE}, now()
    FROM tmp_amendements t
    LEFT JOIN deputes d ON d.id = t.depute_id
    ORDER BY t.id, t.ordre DESC
    ON CONFLICT (id) DO UPDATE SET
        {", ".join(f"{c} = EXCLUDED.{c}" for c in _MODIFIABLES)},
        updated_at = now()
    WHERE ({", ".join(f"amendements.{c}" for c in _MODIFIABLES)})
        IS DISTINCT FROM ({", ".join(f"EXCLUDED.{c}" for c in _MODIFIABLES)})
"""


async def persist(content: bytes) -> dict[str, int]:
    """Écrit en une transaction les amendements nouveaux ou modifiés."""
    lus = 0
    async with await psycopg.AsyncConnection.connect(**_get_conn_params()) as conn:
        await conn.execute("""
            CREATE TEMP TABLE tmp_amendements (
                ordre integer, id text, numero text, titre text,
                texte_legislature text, dossier_ref text, date_depot date, sort text,
                expose_sommaire text, url_an text, depute_id text
            ) ON COMMIT DROP
            """)
        async with conn.cursor() as cur:
            async with cur.copy("COPY tmp_amendements FROM STDIN") as copy:
                for a in _parse_zip(content):
                    lus += 1
                    valeurs = [getattr(a, c) for c in _MODIFIABLES]
                    await copy.write_row((lus, a.id, *valeurs))
        if not lus:
            raise ValueError("Aucun amendement exploitable dans l'archive")
        cur = await conn.execute(_UPSERT)
        return {"lus": lus, "ecrits": cur.rowcount}


# ---------------------------------------------------------------------------
# Orchestration + handler Scaleway
# ---------------------------------------------------------------------------


async def _main() -> dict:
    logger.info("Démarrage ingestion amendements — législature %d", LEGISLATURE)

    async with httpx.AsyncClient() as client:
        content = await _download_zip(client)
    bilan = await persist(content)

    logger.info(
        "Terminé : %(lus)d amendements lus, %(ecrits)d nouveaux ou modifiés", bilan
    )
    return {"status": "ok", **bilan}


def handle(event: dict, context: object) -> dict:
    """Point d'entrée Scaleway Serverless Functions."""
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(_main())
