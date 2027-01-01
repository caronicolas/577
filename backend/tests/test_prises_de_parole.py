"""Prises de parole : structure des fichiers identique aux comptes rendus de l'AN."""

import io
import zipfile
from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Depute, Mandat, PriseDeParole, Scrutin
from ingestion.assemblee import prises_de_parole as ingestion
from tests.conftest import TEST_DATABASE_URL

DB_URL = TEST_DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _paragraphe(
    acteur: str, grammaire: str = "PAROLE_GENERIQUE", role: str = ""
) -> str:
    return (
        f'<paragraphe valeur_ptsodj="1" ordinal_prise="1" id_acteur="{acteur}" '
        f'id_mandat="PM1" code_grammaire="{grammaire}" code_style="NORMAL" '
        f'roledebat="{role}"><orateurs/><texte>Merci, "monsieur" le président.</texte>'
        "</paragraphe>"
    )


def _xml(seance: str, jour: str, *paragraphes: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><compteRendu><uid>CR</uid>'
        f"<seanceRef>{seance}</seanceRef><metadonnees>"
        f"<dateSeance>{jour}150000000</dateSeance></metadonnees>"
        f"<contenu>{''.join(paragraphes)}</contenu></compteRendu>"
    ).encode()


def _archive(*fichiers: bytes) -> bytes:
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w") as zf:
        for i, contenu in enumerate(fichiers):
            zf.writestr(f"xml/compteRendu/CR{i}.xml", contenu)
    return tampon.getvalue()


SEANCE = "RUANR5L17S2027IDS31127"


@pytest.fixture
async def base(session: AsyncSession) -> None:
    """PA4 est devenu ministre le 1er décembre 2026."""
    for i in ("PA1", "PA2", "PA3", "PA4", "PA5"):
        session.add(Depute(id=i, nom=i, prenom="A", nom_de_famille=i))
    await session.flush()
    for i in ("PA1", "PA2", "PA3", "PA5"):
        session.add(Mandat(depute_id=i, date_debut=date(2024, 7, 8)))
    session.add(
        Mandat(
            depute_id="PA4", date_debut=date(2024, 7, 8), date_fin=date(2026, 11, 30)
        )
    )
    session.add(Scrutin(id="V1", numero=1, titre="t", date_seance=date(2026, 12, 15)))
    await session.commit()


@pytest.fixture
def compte_rendu() -> bytes:
    return _xml(
        SEANCE,
        "20261215",
        _paragraphe("PA1", "OUV_SEAN_2_1", role="president"),
        _paragraphe("PA2"),
        _paragraphe("PA2"),
        _paragraphe("PA2", "INTERRUPTION_1_10"),
        _paragraphe("PA3", "INTERRUPTION_1_10"),
        _paragraphe("PA4"),
        _paragraphe("PA0"),
        _paragraphe("PA999"),
        '<paragraphe valeur_ptsodj="0" id_acteur=""><texte/></paragraphe>',
    )


async def test_ingestion(
    base: None, session: AsyncSession, compte_rendu: bytes
) -> None:
    assert await ingestion.persist(DB_URL, _archive(compte_rendu)) == 3
    rows = await session.execute(
        select(
            PriseDeParole.depute_id,
            PriseDeParole.nb_interventions,
            PriseDeParole.nb_interruptions,
            PriseDeParole.a_preside,
        ).order_by(PriseDeParole.depute_id)
    )
    # Ni PA4 (ministre à cette date), ni PA0 (collectif), ni PA999 (inconnu)
    assert [tuple(r) for r in rows] == [
        ("PA1", 0, 0, True),
        ("PA2", 2, 1, False),
        ("PA3", 0, 1, False),
    ]


async def test_reingestion_remplace(
    base: None, session: AsyncSession, compte_rendu: bytes
) -> None:
    await ingestion.persist(DB_URL, _archive(compte_rendu))
    corrige = _xml(SEANCE, "20261215", _paragraphe("PA5"))
    await ingestion.persist(DB_URL, _archive(corrige))
    ids = (await session.execute(select(PriseDeParole.depute_id))).scalars().all()
    assert ids == ["PA5"]


async def test_calendrier(base: None, client: AsyncClient, compte_rendu: bytes) -> None:
    await ingestion.persist(DB_URL, _archive(compte_rendu))
    vus = {}
    for depute in ("PA1", "PA2", "PA3", "PA5"):
        (jour,) = (await client.get(f"/deputes/{depute}/calendrier")).json()["jours"]
        (activite,) = (await client.get(f"/deputes/{depute}/activites")).json()
        champs = ("present", "en_seance", "a_pris_parole", "nb_scrutins_seance")
        assert [jour[c] for c in champs] == [activite[c] for c in champs]
        vus[depute] = tuple(jour[c] for c in champs)
    assert vus == {
        "PA1": (True, True, False, None),  # a présidé
        "PA2": (True, True, True, None),  # a parlé
        "PA3": (True, True, False, None),  # a seulement interrompu
        "PA5": (False, False, False, 1),  # absent
    }


async def test_archive_inexploitable_refusee(base: None) -> None:
    commission = _xml("RUANR5L17S2027IDC1", "20261215", _paragraphe("PA1"))
    with pytest.raises(ValueError, match="Aucun compte rendu"):
        await ingestion.persist(DB_URL, _archive(commission))


def test_garde_la_version_la_plus_complete() -> None:
    provisoire = _xml(SEANCE, "20261215", _paragraphe("PA1"))
    complete = _xml(SEANCE, "20261215", _paragraphe("PA1"), _paragraphe("PA2"))
    (cr,) = ingestion.parse_archive(_archive(complete, provisoire))
    assert set(cr.participations) == {"PA1", "PA2"}
