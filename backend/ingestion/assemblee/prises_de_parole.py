"""
Ingestion des prises de parole en séance depuis data.assemblee-nationale.fr.
Handler Scaleway : handle(event, context)

Source : comptes rendus intégraux (SYCERON), un fichier XML par séance :
  <seanceRef>RUANR5L17S2027IDS31127</seanceRef>
  <dateSeance>20261215150000000</dateSeance>
  <paragraphe id_acteur="PA..." roledebat="president" code_grammaire="..." ...>

On garde une ligne par (député, séance), avec le nombre d'interventions, le nombre
d'interruptions et s'il a présidé. Le texte des interventions n'est pas conservé.
"""

import asyncio
import io
import logging
import os
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

import httpx
import psycopg
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

ZIP_URL = (
    "https://data.assemblee-nationale.fr/static/openData/repository"
    "/17/vp/syceronbrut/syseron.xml.zip"
)
LEGISLATURE = 17
LEG_DEBUT = date(2024, 6, 18)

_RE_SEANCE_REF = re.compile(r"<seanceRef>\s*([^<\s]+)\s*</seanceRef>")
_RE_DATE_SEANCE = re.compile(r"<dateSeance>\s*(\d{4})(\d{2})(\d{2})")
_RE_PARAGRAPHE = re.compile(r"<paragraphe\b([^>]*)>")
_RE_ATTRIBUT = re.compile(r'(\w+)="([^"]*)"')


@dataclass
class Participation:
    interventions: int = 0
    interruptions: int = 0
    preside: bool = False


@dataclass
class CompteRendu:
    seance_id: str
    date: date
    participations: dict[str, Participation] = field(default_factory=dict)

    @property
    def nb_paragraphes(self) -> int:
        return sum(
            p.interventions + p.interruptions for p in self.participations.values()
        )


# ---------------------------------------------------------------------------
# Téléchargement et parsing
# ---------------------------------------------------------------------------


@retry(
    wait=wait_exponential(min=2, max=30),
    stop=stop_after_attempt(5),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _download_zip(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.get(url, follow_redirects=True)
        r.raise_for_status()
        # En maintenance, l'AN répond 200 avec une page HTML à la place du ZIP
        if not r.content.startswith(b"PK"):
            raise ValueError(f"Réponse inattendue (pas un ZIP) pour {url}")
        return r.content


def parse_compte_rendu(content: bytes) -> CompteRendu | None:
    """Compte les interventions de chaque acteur, ou None si hors périmètre."""
    texte = content.decode("utf-8", errors="replace")
    seance = _RE_SEANCE_REF.search(texte)
    jour = _RE_DATE_SEANCE.search(texte)
    # Séances de l'AN seulement (IDS), pas les réunions de commission
    if not seance or not jour or "IDS" not in seance[1]:
        return None
    try:
        date_seance = date(int(jour[1]), int(jour[2]), int(jour[3]))
    except ValueError:
        return None
    if date_seance < LEG_DEBUT:
        return None

    participations: dict[str, Participation] = defaultdict(Participation)
    for balise in _RE_PARAGRAPHE.finditer(texte):
        attributs = dict(_RE_ATTRIBUT.findall(balise[1]))
        acteur = attributs.get("id_acteur", "")
        # PA0 désigne un groupe de députés (« Plusieurs députés du groupe… »)
        if not acteur.startswith("PA") or acteur == "PA0":
            continue
        p = participations[acteur]
        if attributs.get("roledebat") == "president":
            p.preside = True
        elif attributs.get("code_grammaire", "").startswith("INTERRUPTION"):
            p.interruptions += 1
        else:
            p.interventions += 1

    if not participations:
        return None
    return CompteRendu(seance[1], date_seance, dict(participations))


def parse_archive(zip_bytes: bytes) -> list[CompteRendu]:
    comptes_rendus: dict[str, CompteRendu] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        noms = [n for n in zf.namelist() if n.endswith(".xml")]
        for nom in noms:
            cr = parse_compte_rendu(zf.read(nom))
            if cr is None:
                continue
            # Plusieurs versions d'une même séance : garder la plus complète
            connu = comptes_rendus.get(cr.seance_id)
            if connu is None or cr.nb_paragraphes > connu.nb_paragraphes:
                comptes_rendus[cr.seance_id] = cr
    logger.info("%d séances lues dans %d fichiers", len(comptes_rendus), len(noms))
    return list(comptes_rendus.values())


# ---------------------------------------------------------------------------
# Écriture en base
# ---------------------------------------------------------------------------


async def persist(db_url: str, zip_bytes: bytes) -> int:
    """Remplace les lignes des séances présentes dans l'archive."""
    comptes_rendus = parse_archive(zip_bytes)
    if not comptes_rendus:
        raise ValueError("Aucun compte rendu exploitable dans l'archive")

    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await conn.execute("""
            CREATE TEMP TABLE tmp_paroles (
                depute_id text, seance_id text, date date, nb_interventions integer,
                nb_interruptions integer, a_preside boolean
            ) ON COMMIT DROP
            """)
        async with conn.cursor() as cur:
            async with cur.copy("COPY tmp_paroles FROM STDIN") as copy:
                for cr in comptes_rendus:
                    for acteur, p in cr.participations.items():
                        await copy.write_row(
                            (
                                acteur,
                                cr.seance_id,
                                cr.date,
                                p.interventions,
                                p.interruptions,
                                p.preside,
                            )
                        )
        await conn.execute(
            "DELETE FROM prises_de_parole WHERE seance_id = ANY(%s)",
            ([cr.seance_id for cr in comptes_rendus],),
        )
        # Seulement si l'orateur siégeait ce jour-là : un ancien député qui parle au
        # nom du gouvernement n'intervient pas comme député
        cur = await conn.execute(
            """
            INSERT INTO prises_de_parole
                (depute_id, seance_id, date, legislature,
                 nb_interventions, nb_interruptions, a_preside)
            SELECT t.depute_id, t.seance_id, t.date, %s,
                   t.nb_interventions, t.nb_interruptions, t.a_preside
            FROM tmp_paroles t
            WHERE EXISTS (
                SELECT 1 FROM mandats m
                WHERE m.depute_id = t.depute_id
                  AND m.date_debut <= t.date
                  AND (m.date_fin IS NULL OR m.date_fin >= t.date)
            )
            """,
            (LEGISLATURE,),
        )
        return cur.rowcount


async def run() -> dict[str, int]:
    db_url = os.environ["DATABASE_URL"].replace(
        "postgresql+asyncpg://", "postgresql://"
    )
    zip_bytes = await _download_zip(ZIP_URL)
    logger.info("ZIP téléchargé : %d Mo", len(zip_bytes) // 1_048_576)
    lignes = await persist(db_url, zip_bytes)
    logger.info("Ingestion prises de parole terminée : %d lignes", lignes)
    return {"lignes": lignes}


def handle(event: dict, context: object) -> dict:
    """Point d'entrée Scaleway Serverless Functions."""
    logging.basicConfig(level=logging.INFO)
    return {"status": "ok", **asyncio.run(run())}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
