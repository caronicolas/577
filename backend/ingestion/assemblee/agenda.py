"""
Ingestion de l'agenda (séances + commissions) depuis data.assemblee-nationale.fr.
Handler Scaleway : handle(event, context)

Structure du ZIP :
  json/RUANR5L17Sxxxx.json  — séances plénières (seance_type)
  json/RUANR5L17Cxxxx.json  — réunions de commission (reunionCommission_type)

Champ discriminant : xsi:type dans reunion.cycleDeVie (ou absent pour commissions)
"""

import asyncio
import io
import json
import logging
import os
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import httpx
import psycopg
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

ZIP_URL = (
    "https://data.assemblee-nationale.fr/static/openData/repository"
    "/17/vp/reunions/Agenda.json.zip"
)
LEGISLATURE = 17

# UID préfixe Sénat ou organe Sénat
SENAT_ORGANE_REF = "PO78718"

# L'AN liste tous les députés convoqués, avec "présent", "absent" ou "excusé"
PRESENT = "présent"

# Part minimale des réunions déjà en base que l'archive doit contenir pour qu'on
# s'autorise à supprimer celles qui n'y sont plus (protège d'une archive tronquée)
SEUIL_ARCHIVE_COMPLETE = 0.9


# ---------------------------------------------------------------------------
# Modèles
# ---------------------------------------------------------------------------


@dataclass
class SeanceNorm:
    id: str
    date: date
    titre: Optional[str] = None
    type_seance: Optional[str] = None
    is_senat: bool = False
    legislature: int = LEGISLATURE
    points_odj: list[str] = field(default_factory=list)  # titres des points ODJ


@dataclass
class ReunionCommissionNorm:
    id: str
    date: date
    heure_debut: Optional[str] = None
    heure_fin: Optional[str] = None
    titre: Optional[str] = None
    organe_id: Optional[str] = None
    organe_libelle: Optional[str] = None
    is_senat: bool = False
    legislature: int = LEGISLATURE
    depute_ids: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Retry HTTP
# ---------------------------------------------------------------------------


@retry(
    wait=wait_exponential(min=2, max=30),
    stop=stop_after_attempt(5),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _download_zip(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.get(url, follow_redirects=True)
        r.raise_for_status()
        # En maintenance, l'AN répond 200 avec une page HTML à la place du ZIP
        if not r.content.startswith(b"PK"):
            raise ValueError(f"Réponse inattendue (pas un ZIP) pour {url}")
        return r.content


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _safe_str(val) -> Optional[str]:
    if val is None:
        return None
    # PostgreSQL refuse le caractère NUL dans les champs texte
    s = str(val).replace("\x00", "").strip()
    return s if s else None


def _parse_date(val) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except (ValueError, TypeError):
        return None


def _extract_points_odj(odj_data) -> list[str]:
    """Extrait les titres des points ODJ (peut être dict ou liste)."""
    if not odj_data:
        return []
    if isinstance(odj_data, dict):
        odj_data = [odj_data]
    if not isinstance(odj_data, list):
        return []
    titres = []
    for point in odj_data:
        if not isinstance(point, dict):
            continue
        # Champ réel : "objet" dans les pointODJ
        titre = _safe_str(
            point.get("objet") or point.get("libelle") or point.get("resumeODJ")
        )
        if titre:
            titres.append(titre)
    return titres


def _extract_depute_ids_from_participants(participants: dict) -> list[str]:
    """Extrait les IDs PA* des députés réellement présents.

    participantInterne liste tous les convoqués : ne garder que ceux dont le champ
    presence vaut "présent" (les autres sont "absent" ou "excusé").
    """
    if not isinstance(participants, dict):
        return []
    internes = participants.get("participantsInternes") or {}
    if not isinstance(internes, dict):
        return []
    # participantInterne peut être un dict (un seul) ou une liste
    raw = internes.get("participantInterne") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    ids = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        if (_safe_str(p.get("presence")) or "").lower() != PRESENT:
            continue
        ref = _safe_str(p.get("acteurRef"))
        if ref and ref.startswith("PA"):
            ids.append(ref)
    return ids


def _is_senat(reunion_data: dict) -> bool:
    """Détermine si c'est une réunion du Sénat (UID RUSN* ou organe Sénat)."""
    uid = reunion_data.get("uid", "")
    if isinstance(uid, str) and uid.startswith("RUSN"):
        return True
    organe_ref = _safe_str(reunion_data.get("organeReuniRef"))
    if organe_ref and SENAT_ORGANE_REF in organe_ref:
        return True
    return False


def _est_annulee(reunion_data: dict) -> bool:
    """Vrai si la réunion ou la séance est annulée ou supprimée."""
    etat = (_safe_str((reunion_data.get("cycleDeVie") or {}).get("etat")) or "").lower()
    return etat.startswith(("annul", "supprim"))


def _extract_titre(resume_odj) -> Optional[str]:
    """Titre lisible depuis resumeODJ : texte, liste, ou {"item": texte | liste}."""
    if isinstance(resume_odj, dict):
        resume_odj = resume_odj.get("item") or resume_odj.get("#text")
    items = resume_odj if isinstance(resume_odj, list) else [resume_odj]
    lignes = [
        ligne
        for item in items
        if not isinstance(item, dict)
        and (ligne := (_safe_str(item) or "").lstrip("- "))
    ]
    titre = ""
    for ligne in lignes:
        if not titre:
            titre = ligne
        elif titre.endswith(":"):
            titre += f" {ligne}"
        else:
            titre = f"{titre.rstrip(' .;,')} ; {ligne}"
    return titre or None


def _parse_timestamp(ts) -> Optional[date]:
    """Parse timeStampDebut (ISO datetime) → date."""
    if not ts:
        return None
    return _parse_date(str(ts)[:10])


def _extract_heure(ts) -> Optional[str]:
    """Extrait HH:MM depuis un timeStamp ISO."""
    if not ts:
        return None
    s = str(ts)
    # Format : 2024-10-16T17:00:00.000+02:00
    if "T" in s:
        time_part = s.split("T")[1][:5]  # HH:MM
        return time_part
    return None


def parse_seance(data: dict) -> Optional[SeanceNorm]:
    """Parse un fichier séance_type (UID *IDS*)."""
    reunion = data.get("reunion") or data
    uid = _safe_str(reunion.get("uid"))
    if not uid:
        return None

    ts = reunion.get("timeStampDebut")
    d = _parse_timestamp(ts)
    if not d:
        return None

    is_senat = _is_senat(reunion)
    xsi_type = _safe_str(reunion.get("@xsi:type"))

    # Points ODJ : ODJ.pointsODJ.pointODJ (dict ou liste)
    odj = reunion.get("ODJ") or {}
    points_odj_raw = (odj.get("pointsODJ") or {}).get("pointODJ")
    if points_odj_raw is None:
        points_list: list = []
    elif isinstance(points_odj_raw, dict):
        points_list = [points_odj_raw]
    else:
        points_list = points_odj_raw if isinstance(points_odj_raw, list) else []
    points = _extract_points_odj(points_list)

    return SeanceNorm(
        id=uid,
        date=d,
        titre=None,  # pas de titre global sur les séances
        type_seance=xsi_type,
        is_senat=is_senat,
        legislature=LEGISLATURE,
        points_odj=points,
    )


def parse_reunion_commission(data: dict) -> Optional[ReunionCommissionNorm]:
    """Parse un fichier reunionCommission_type (UID *IDC*)."""
    reunion = data.get("reunion") or data
    uid = _safe_str(reunion.get("uid"))
    if not uid:
        return None

    ts_debut = reunion.get("timeStampDebut")
    ts_fin = reunion.get("timeStampFin")
    d = _parse_timestamp(ts_debut)
    if not d:
        return None

    is_senat = _is_senat(reunion)

    heure_debut = _extract_heure(ts_debut)
    heure_fin = _extract_heure(ts_fin)

    # Organe de la commission
    organe_id = _safe_str(reunion.get("organeReuniRef"))

    # Points ODJ pour avoir le titre de la réunion
    odj = reunion.get("ODJ") or {}
    titre = _extract_titre(odj.get("resumeODJ"))

    # Participants internes (députés)
    participants = reunion.get("participants") or {}
    depute_ids = _extract_depute_ids_from_participants(participants)

    return ReunionCommissionNorm(
        id=uid,
        date=d,
        heure_debut=heure_debut,
        heure_fin=heure_fin,
        titre=titre,
        organe_id=organe_id,
        organe_libelle=None,  # résolu en base depuis la table organes
        is_senat=is_senat,
        legislature=LEGISLATURE,
        depute_ids=depute_ids,
    )


def parse_file(
    filename: str, content: bytes
) -> tuple[Optional[SeanceNorm], Optional[ReunionCommissionNorm]]:
    """Détermine le type et parse le fichier JSON correspondant."""
    try:
        data = json.loads(content)
    except Exception:
        return None, None

    reunion = data.get("reunion") or data
    xsi_type = _safe_str(reunion.get("@xsi:type")) or ""

    if xsi_type == "seance_type":
        return parse_seance(data), None
    elif xsi_type == "reunionCommission_type":
        return None, parse_reunion_commission(data)

    # Fallback par UID : IDS = séance, IDC = commission
    uid = _safe_str(reunion.get("uid")) or ""
    if "IDS" in uid:
        return parse_seance(data), None
    if "IDC" in uid:
        return None, parse_reunion_commission(data)

    return None, None


def parse_archive(
    zip_bytes: bytes,
) -> tuple[list[SeanceNorm], list[ReunionCommissionNorm], set[str]]:
    """Retourne (séances, réunions de commission, uids à écarter car annulés)."""
    seances: dict[str, SeanceNorm] = {}
    reunions: dict[str, ReunionCommissionNorm] = {}
    annulees: set[str] = set()

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        json_files = [n for n in zf.namelist() if n.endswith(".json")]
        logger.info("%d fichiers JSON dans l'archive", len(json_files))
        for name in json_files:
            content = zf.read(name)
            seance, reunion = parse_file(name, content)
            norm = seance or reunion
            if norm is None:
                continue
            data = json.loads(content)
            if _est_annulee(data.get("reunion") or data):
                annulees.add(norm.id)
            elif seance:
                seances[seance.id] = seance
            elif reunion:
                reunions[reunion.id] = reunion

    return list(seances.values()), list(reunions.values()), annulees


# ---------------------------------------------------------------------------
# Écriture en base
#
# Tout passe par des tables temporaires remplies avec COPY, dans une seule
# transaction. L'ancienne version envoyait une requête par ligne (plus de 100 000
# par exécution) : au-delà des 15 min accordées à la fonction, les réunions les plus
# récentes n'étaient jamais atteintes.
# ---------------------------------------------------------------------------


async def _copy(
    conn: psycopg.AsyncConnection, table: str, colonnes: str, lignes: Iterable[tuple]
) -> None:
    async with conn.cursor() as cur:
        async with cur.copy(f"COPY {table} ({colonnes}) FROM STDIN") as copy:
            for ligne in lignes:
                await copy.write_row(ligne)


async def upsert_seances(
    conn: psycopg.AsyncConnection, seances: list[SeanceNorm]
) -> None:
    """Insère ou met à jour les séances et remplace leurs points à l'ordre du jour."""
    await conn.execute("""
        CREATE TEMP TABLE tmp_seances (
            id text PRIMARY KEY, date date, titre text, type_seance text,
            is_senat boolean, legislature integer
        ) ON COMMIT DROP
        """)
    await conn.execute(
        "CREATE TEMP TABLE tmp_points (seance_id text, ordre integer, titre text)"
        " ON COMMIT DROP"
    )
    await _copy(
        conn,
        "tmp_seances",
        "id, date, titre, type_seance, is_senat, legislature",
        (
            (s.id, s.date, s.titre, s.type_seance, s.is_senat, s.legislature)
            for s in seances
        ),
    )
    await _copy(
        conn,
        "tmp_points",
        "seance_id, ordre, titre",
        ((s.id, i, t) for s in seances for i, t in enumerate(s.points_odj, 1)),
    )
    await conn.execute("""
        INSERT INTO seances
            (id, date, titre, type_seance, is_senat, legislature, updated_at)
        SELECT id, date, titre, type_seance, is_senat, legislature, now()
        FROM tmp_seances
        ON CONFLICT (id) DO UPDATE SET
            date = EXCLUDED.date,
            titre = EXCLUDED.titre,
            type_seance = EXCLUDED.type_seance,
            is_senat = EXCLUDED.is_senat,
            updated_at = now()
        """)
    await conn.execute(
        "DELETE FROM points_odj p USING tmp_seances t WHERE p.seance_id = t.id"
    )
    await conn.execute(
        "INSERT INTO points_odj (seance_id, ordre, titre)"
        " SELECT seance_id, ordre, titre FROM tmp_points ORDER BY seance_id, ordre"
    )


async def upsert_reunions(
    conn: psycopg.AsyncConnection, reunions: list[ReunionCommissionNorm]
) -> None:
    """Insère ou met à jour les réunions et synchronise les présences.

    Les organes et députés inconnus en base sont ignorés (clés étrangères).
    bluesky_posted_at n'est jamais modifié.
    """
    await conn.execute("""
        CREATE TEMP TABLE tmp_reunions (
            id text PRIMARY KEY, date date, heure_debut text, heure_fin text,
            titre text, organe_id text, is_senat boolean, legislature integer
        ) ON COMMIT DROP
        """)
    await conn.execute(
        "CREATE TEMP TABLE tmp_presences (reunion_id text, depute_id text)"
        " ON COMMIT DROP"
    )
    await _copy(
        conn,
        "tmp_reunions",
        "id, date, heure_debut, heure_fin, titre, organe_id, is_senat, legislature",
        (
            (
                r.id,
                r.date,
                r.heure_debut,
                r.heure_fin,
                r.titre,
                r.organe_id,
                r.is_senat,
                r.legislature,
            )
            for r in reunions
        ),
    )
    await _copy(
        conn,
        "tmp_presences",
        "reunion_id, depute_id",
        ((r.id, depute_id) for r in reunions for depute_id in set(r.depute_ids)),
    )
    await conn.execute("""
        INSERT INTO reunions_commission
            (id, date, heure_debut, heure_fin, titre, organe_id, organe_libelle,
             is_senat, legislature, updated_at)
        SELECT t.id, t.date, t.heure_debut, t.heure_fin, t.titre, o.id, o.libelle,
               t.is_senat, t.legislature, now()
        FROM tmp_reunions t
        LEFT JOIN organes o ON o.id = t.organe_id
        ON CONFLICT (id) DO UPDATE SET
            date = EXCLUDED.date,
            heure_debut = EXCLUDED.heure_debut,
            heure_fin = EXCLUDED.heure_fin,
            titre = EXCLUDED.titre,
            organe_id = EXCLUDED.organe_id,
            organe_libelle = EXCLUDED.organe_libelle,
            is_senat = EXCLUDED.is_senat,
            updated_at = now()
        """)
    # Présences : retirer celles qui ne sont plus dans la source, ajouter les nouvelles
    await conn.execute("""
        DELETE FROM presences_commission p
        USING tmp_reunions t
        WHERE p.reunion_id = t.id
          AND NOT EXISTS (
              SELECT 1 FROM tmp_presences tp
              WHERE tp.reunion_id = p.reunion_id AND tp.depute_id = p.depute_id
          )
        """)
    await conn.execute("""
        INSERT INTO presences_commission (reunion_id, depute_id)
        SELECT tp.reunion_id, tp.depute_id
        FROM tmp_presences tp
        JOIN deputes d ON d.id = tp.depute_id
        ON CONFLICT DO NOTHING
        """)


async def supprimer_obsoletes(
    conn: psycopg.AsyncConnection, uids_archive: set[str], annulees: set[str]
) -> int:
    """Supprime ce qui est annulé, et ce que l'archive ne contient plus.

    L'AN renomme certains uid (changement de session) : sans cela, l'ancienne
    réunion resterait affichée à côté de la nouvelle. Les disparitions ne sont
    traitées que si l'archive semble complète.
    """
    cur = await conn.execute(
        "SELECT id FROM reunions_commission WHERE legislature = %s"
        " UNION ALL SELECT id FROM seances WHERE legislature = %s",
        (LEGISLATURE, LEGISLATURE),
    )
    en_base = {row[0] for row in await cur.fetchall()}
    a_supprimer = en_base & annulees
    disparues = en_base - uids_archive
    if len(disparues) <= len(en_base) * (1 - SEUIL_ARCHIVE_COMPLETE):
        a_supprimer |= disparues
    else:
        logger.warning(
            "%d entrées sur %d absentes de l'archive : archive incomplète ?"
            " Rien n'est supprimé.",
            len(disparues),
            len(en_base),
        )

    ids = list(a_supprimer)
    await conn.execute(
        "DELETE FROM presences_commission WHERE reunion_id = ANY(%s)", (ids,)
    )
    await conn.execute("DELETE FROM reunions_commission WHERE id = ANY(%s)", (ids,))
    # Une séance rattachée à un scrutin est conservée (clé étrangère)
    await conn.execute(
        "DELETE FROM points_odj p WHERE p.seance_id = ANY(%s) AND NOT EXISTS"
        " (SELECT 1 FROM scrutins s WHERE s.seance_id = p.seance_id)",
        (ids,),
    )
    await conn.execute(
        "DELETE FROM seances se WHERE se.id = ANY(%s) AND NOT EXISTS"
        " (SELECT 1 FROM scrutins s WHERE s.seance_id = se.id)",
        (ids,),
    )
    return len(ids)


async def persist(db_url: str, zip_bytes: bytes) -> dict[str, int]:
    """Parse l'archive et met la base à jour en une seule transaction."""
    seances, reunions, annulees = parse_archive(zip_bytes)
    if not seances or not reunions:
        raise ValueError(
            f"Archive agenda vide : {len(seances)} séances, {len(reunions)} réunions"
        )
    logger.info(
        "Parsé : %d séances, %d réunions, %d annulées (dernière réunion : %s)",
        len(seances),
        len(reunions),
        len(annulees),
        max(r.date for r in reunions),
    )
    uids = {s.id for s in seances} | {r.id for r in reunions} | annulees

    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await upsert_seances(conn, seances)
        await upsert_reunions(conn, reunions)
        supprimees = await supprimer_obsoletes(conn, uids, annulees)

    return {
        "seances": len(seances),
        "reunions": len(reunions),
        "supprimees": supprimees,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def run() -> dict[str, int]:
    # Convertir URL asyncpg → psycopg
    db_url = os.environ["DATABASE_URL"].replace(
        "postgresql+asyncpg://", "postgresql://"
    )
    logger.info("Téléchargement de l'agenda…")
    zip_bytes = await _download_zip(ZIP_URL)
    logger.info("ZIP téléchargé (%d Mo)", len(zip_bytes) // 1_048_576)
    bilan = await persist(db_url, zip_bytes)
    logger.info("Ingestion agenda terminée : %s", bilan)
    return bilan


def handle(event, context):
    """Entrypoint Scaleway Serverless Functions."""
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
    return {"statusCode": 200, "body": "OK"}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
