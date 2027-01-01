"""
Ingestion des scrutins et votes nominatifs depuis data.assemblee-nationale.fr.
Handler Scaleway : handle(event, context)

Structure du ZIP :
  json/VTANR5L17Vxxxx.json  — un fichier par scrutin
  Racine : {"scrutin": {...}}
  Votes nominatifs dans scrutin.ventilationVotes.organe.groupes
  .groupe[].vote.decompteNominatif
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import zipfile
from collections.abc import Iterator
from dataclasses import astuple, dataclass
from datetime import date
from typing import Optional
from urllib.parse import unquote

import httpx
import psycopg
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

ZIP_URL = (
    "https://data.assemblee-nationale.fr/static/openData/repository"
    "/17/loi/scrutins/Scrutins.json.zip"
)
LEGISLATURE = 17
TAILLE_LOT = 500  # scrutins écrits par transaction


# ---------------------------------------------------------------------------
# Modèles
# ---------------------------------------------------------------------------


@dataclass
class ScrutinNormalise:
    id: str
    numero: int
    titre: str
    date_seance: date
    type_vote: Optional[str] = None
    sort: Optional[str] = None
    nombre_votants: Optional[int] = None
    nombre_pours: Optional[int] = None
    nombre_contres: Optional[int] = None
    nombre_abstentions: Optional[int] = None
    url_an: Optional[str] = None
    ref_amendement: Optional[str] = None
    objet_libelle: Optional[str] = None
    dossier_ref: Optional[str] = None
    dossier_libelle: Optional[str] = None
    legislature: int = LEGISLATURE


@dataclass
class VoteDepute:
    scrutin_id: str
    depute_id: str
    position: str  # pour / contre / abstention / nonVotant
    groupe_id: Optional[str] = None  # groupe au moment du vote


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _int(value: object) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_list(value: object) -> list:
    """Normalise str/dict/list en list."""
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        return [value]
    return list(value)


def _extract_votes(scrutin_id: str, ventilation: dict) -> list[VoteDepute]:
    """Extrait tous les votes nominatifs d'un scrutin."""
    votes: list[VoteDepute] = []

    groupes = _as_list(ventilation.get("organe", {}).get("groupes", {}).get("groupe"))

    for groupe in groupes:
        decompte = groupe.get("vote", {}).get("decompteNominatif", {})
        if not decompte:
            continue

        for position, cle in (
            ("pour", "pours"),
            ("contre", "contres"),
            ("abstention", "abstentions"),
            ("nonVotant", "nonVotants"),
            ("nonVotant", "nonVotantsVolontaires"),
        ):
            votants = _as_list((decompte.get(cle) or {}).get("votant"))
            for votant in votants:
                depute_ref = votant.get("acteurRef", "")
                if depute_ref:
                    votes.append(
                        VoteDepute(
                            scrutin_id=scrutin_id,
                            depute_id=depute_ref,
                            position=position,
                            groupe_id=groupe.get("organeRef"),
                        )
                    )

    return votes


def _normalise_scrutin(
    scrutin: dict,
) -> Optional[tuple["ScrutinNormalise", list[VoteDepute]]]:
    try:
        uid = scrutin.get("uid", "")
        if not uid:
            return None

        synthese = scrutin.get("syntheseVote", {})
        decompte = synthese.get("decompte", {})

        numero_raw = scrutin.get("numero", "")
        try:
            numero = int(numero_raw)
        except (TypeError, ValueError):
            return None

        titre = scrutin.get("titre", "").strip() or f"Scrutin n°{numero}"

        date_seance_raw = scrutin.get("dateScrutin", "")
        try:
            date_seance = date.fromisoformat(str(date_seance_raw)[:10])
        except (ValueError, TypeError):
            return None

        type_vote = scrutin.get("typeVote", {}).get("libelleTypeVote")
        sort = scrutin.get("sort", {}).get("code")

        url_an = (
            f"https://www.assemblee-nationale.fr/dyn/{LEGISLATURE}/scrutins/{numero}"
        )

        objet = scrutin.get("objet") or {}
        ref_amendement = (objet.get("amendement") or {}).get("refAmendement") or None
        if isinstance(ref_amendement, dict):  # xsi:nil node
            ref_amendement = None
        objet_libelle_raw = objet.get("libelle")
        objet_libelle = (
            str(objet_libelle_raw).strip()
            if objet_libelle_raw and not isinstance(objet_libelle_raw, dict)
            else None
        )
        dossier = objet.get("dossierLegislatif")
        if isinstance(dossier, dict):
            dossier_ref = dossier.get("dossierRef") or None
            dossier_libelle_raw = dossier.get("libelle")
            dossier_libelle = (
                str(dossier_libelle_raw).strip()
                if dossier_libelle_raw and not isinstance(dossier_libelle_raw, dict)
                else None
            )
        else:
            dossier_ref = None
            dossier_libelle = None

        s = ScrutinNormalise(
            id=uid,
            numero=numero,
            titre=titre,
            date_seance=date_seance,
            type_vote=type_vote,
            sort=sort,
            nombre_votants=_int(synthese.get("nombreVotants")),
            nombre_pours=_int(decompte.get("pour")),
            nombre_contres=_int(decompte.get("contre")),
            nombre_abstentions=_int(decompte.get("abstentions")),
            url_an=url_an,
            ref_amendement=ref_amendement,
            objet_libelle=objet_libelle,
            dossier_ref=dossier_ref,
            dossier_libelle=dossier_libelle,
        )

        votes = _extract_votes(uid, scrutin.get("ventilationVotes", {}))
        return s, votes

    except Exception:
        logger.warning(
            "Normalisation échouée pour scrutin %s",
            scrutin.get("uid"),
            exc_info=True,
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
    r = await client.get(ZIP_URL, timeout=120, follow_redirects=True)
    r.raise_for_status()
    # En maintenance, l'AN répond 200 avec une page HTML à la place du ZIP
    if not r.content.startswith(b"PK"):
        raise ValueError(f"Réponse inattendue (pas un ZIP) pour {ZIP_URL}")
    return r.content


def _parse_zip(content: bytes) -> Iterator[tuple[ScrutinNormalise, list[VoteDepute]]]:
    """Lit les scrutins un par un, pour ne pas garder tous les votes en mémoire."""
    errors = 0

    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        json_files = [n for n in zf.namelist() if n.endswith(".json")]
        logger.info("%d fichiers scrutin dans le ZIP", len(json_files))

        for name in json_files:
            try:
                data = json.loads(zf.read(name))
                result = _normalise_scrutin(data.get("scrutin", data))
            except Exception:
                logger.warning("Fichier ignoré : %s", name, exc_info=True)
                errors += 1
                continue
            if result:
                yield result

    if errors:
        logger.warning("%d fichiers n'ont pas pu être parsés", errors)


# ---------------------------------------------------------------------------
# Connexion DB
# ---------------------------------------------------------------------------


def _get_conn_params() -> dict:
    """Parse DATABASE_URL → kwargs pour psycopg.AsyncConnection.connect().

    Parsing manuel avec rfind('@') pour gérer les mots de passe contenant
    des caractères spéciaux ('@', '$', etc.) sans dépendre de urlparse.
    """
    url = os.environ["DATABASE_URL"]
    # Strip driver prefix : postgresql+asyncpg:// → postgresql://
    url = url.split("://", 1)[1]  # retire le schème complet

    # Sépare user:pass de host:port/db en cherchant le DERNIER @
    at = url.rfind("@")
    userinfo = url[:at]
    hostinfo = url[at + 1 :]

    # user:pass
    if ":" in userinfo:
        user, password = userinfo.split(":", 1)
    else:
        user, password = userinfo, ""

    # host:port/dbname?params
    slash = hostinfo.find("/")
    if slash >= 0:
        hostport, dbname_raw = hostinfo[:slash], hostinfo[slash + 1 :]
    else:
        hostport, dbname_raw = hostinfo, ""
    # Strip query string from dbname (e.g. "an577?ssl=require" → "an577")
    dbname = dbname_raw.split("?", 1)[0]

    # host:port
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

_COLONNES = (
    "id",
    "numero",
    "titre",
    "date_seance",
    "type_vote",
    "sort",
    "nombre_votants",
    "nombre_pours",
    "nombre_contres",
    "nombre_abstentions",
    "url_an",
    "ref_amendement",
    "objet_libelle",
    "dossier_ref",
    "dossier_libelle",
    "legislature",
    "empreinte",
)

_UPSERT_SCRUTIN = f"""
    INSERT INTO scrutins ({", ".join(_COLONNES)}, updated_at)
    VALUES ({", ".join(["%s"] * len(_COLONNES))}, now())
    ON CONFLICT (id) DO UPDATE SET
        {", ".join(f"{c} = EXCLUDED.{c}" for c in _COLONNES if c != "id")},
        updated_at = now()
"""

# (député, position, groupe au moment du vote)
LigneVote = tuple[str, str, Optional[str]]


@dataclass
class ScrutinAEcrire:
    scrutin: ScrutinNormalise
    votes: list[LigneVote]
    empreinte: str


def _preparer(
    scrutin: ScrutinNormalise,
    votes: list[VoteDepute],
    depute_ids: set[str],
    organe_ids: set[str],
) -> ScrutinAEcrire:
    """Filtre les votes et calcule l'empreinte de ce qui serait écrit en base.

    L'empreinte porte sur les votes filtrés : si un député inconnu arrive en base plus
    tard, elle change, et ses votes sont ajoutés au passage suivant.
    """
    # Un seul vote par député, même si l'AN le cite deux fois
    par_depute = {
        v.depute_id: (
            v.depute_id,
            v.position,
            v.groupe_id if v.groupe_id in organe_ids else None,
        )
        for v in votes
        if v.depute_id in depute_ids
    }
    lignes = [par_depute[d] for d in sorted(par_depute)]
    contenu = json.dumps([astuple(scrutin), lignes], default=str)
    empreinte = hashlib.sha256(contenu.encode()).hexdigest()[:32]
    return ScrutinAEcrire(scrutin, lignes, empreinte)


async def _ecrire_lot(conn: psycopg.AsyncConnection, lot: list[ScrutinAEcrire]) -> None:
    """Écrit des scrutins et remplace leurs votes, dans une seule transaction."""
    async with conn.transaction(), conn.cursor() as cur:
        await cur.executemany(
            _UPSERT_SCRUTIN, [(*astuple(e.scrutin), e.empreinte) for e in lot]
        )
        await cur.execute(
            "DELETE FROM votes_deputes WHERE scrutin_id = ANY(%s)",
            ([e.scrutin.id for e in lot],),
        )
        async with cur.copy(
            "COPY votes_deputes (scrutin_id, depute_id, position, groupe_id) FROM STDIN"
        ) as copy:
            for e in lot:
                for ligne in e.votes:
                    await copy.write_row((e.scrutin.id, *ligne))


async def persist(content: bytes) -> dict[str, int]:
    """Écrit les scrutins nouveaux ou modifiés depuis le dernier passage."""
    lus = ecrits = votes_ecrits = 0

    async with await psycopg.AsyncConnection.connect(
        **_get_conn_params(), autocommit=True
    ) as conn:
        cur = await conn.execute("SELECT id FROM deputes")
        depute_ids = {row[0] for row in await cur.fetchall()}
        cur = await conn.execute("SELECT id FROM organes")
        organe_ids = {row[0] for row in await cur.fetchall()}
        cur = await conn.execute("SELECT id, empreinte FROM scrutins")
        connues = dict(await cur.fetchall())

        lot: list[ScrutinAEcrire] = []
        for scrutin, votes in _parse_zip(content):
            lus += 1
            entree = _preparer(scrutin, votes, depute_ids, organe_ids)
            if connues.get(scrutin.id) == entree.empreinte:
                continue
            connues[scrutin.id] = entree.empreinte
            ecrits += 1
            votes_ecrits += len(entree.votes)
            lot.append(entree)
            if len(lot) == TAILLE_LOT:
                await _ecrire_lot(conn, lot)
                lot = []
        if lot:
            await _ecrire_lot(conn, lot)

        # Dossier manquant : repris de l'amendement voté…
        await conn.execute("""
            UPDATE scrutins s
            SET dossier_ref = a.dossier_ref
            FROM amendements a
            WHERE s.ref_amendement = a.id
              AND s.dossier_ref IS NULL
              AND a.dossier_ref IS NOT NULL
            """)
        # … et son libellé, d'un autre scrutin du même dossier
        await conn.execute("""
            UPDATE scrutins s
            SET dossier_libelle = d.libelle
            FROM (
                SELECT dossier_ref, max(dossier_libelle) AS libelle
                FROM scrutins
                WHERE dossier_libelle IS NOT NULL
                GROUP BY dossier_ref
            ) d
            WHERE s.dossier_ref = d.dossier_ref
              AND s.dossier_libelle IS NULL
            """)

    return {"lus": lus, "ecrits": ecrits, "votes_ecrits": votes_ecrits}


# ---------------------------------------------------------------------------
# Orchestration + handler Scaleway
# ---------------------------------------------------------------------------


async def _main() -> dict:
    logger.info("Démarrage ingestion scrutins — législature %d", LEGISLATURE)

    async with httpx.AsyncClient() as client:
        content = await _download_zip(client)
    bilan = await persist(content)

    logger.info(
        "Terminé : %(lus)d scrutins lus, %(ecrits)d nouveaux ou modifiés,"
        " %(votes_ecrits)d votes écrits",
        bilan,
    )
    return {"status": "ok", **bilan}


def handle(event: dict, context: object) -> dict:
    """Point d'entrée Scaleway Serverless Functions."""
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(_main())


if __name__ == "__main__":
    asyncio.run(_main())
