"""Ingestion de l'agenda : structure des fichiers identique à l'open data de l'AN."""

import io
import json
import zipfile
from datetime import date, datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import (
    Depute,
    Organe,
    PointODJ,
    PresenceCommission,
    ReunionCommission,
    Scrutin,
    Seance,
)
from ingestion.assemblee import agenda
from tests.conftest import TEST_DATABASE_URL

DB_URL = TEST_DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _reunion(
    uid: str,
    jour: str = "2026-11-04",
    etat: str = "Confirmé",
    organe: str | None = "PO1",
    resume: object = "audition",
    participants: list[tuple[str, str]] | None = None,
) -> dict:
    internes = [{"acteurRef": a, "presence": p} for a, p in participants or []]
    return {
        "@xsi:type": "reunionCommission_type",
        "uid": uid,
        "timeStampDebut": f"{jour}T15:00:00.000+01:00",
        "cycleDeVie": {"etat": etat},
        "organeReuniRef": organe,
        "participants": {
            "participantsInternes": (
                {"participantInterne": internes} if internes else None
            )
        },
        "ODJ": {"resumeODJ": {"item": resume}, "pointsODJ": None},
    }


def _seance(uid: str, points: list[str], etat: str = "Confirmé") -> dict:
    return {
        "@xsi:type": "seance_type",
        "uid": uid,
        "timeStampDebut": "2026-11-04T21:30:00.000+01:00",
        "cycleDeVie": {"etat": etat},
        "ODJ": {"pointsODJ": {"pointODJ": [{"objet": p} for p in points]}},
    }


def _archive(*fichiers: dict) -> bytes:
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w") as zf:
        for f in fichiers:
            zf.writestr(f"json/{f['uid']}.json", json.dumps({"reunion": f}))
    return tampon.getvalue()


SEANCE = _seance("RUANR5L17S2027IDS1", ["Budget", "Questions"])


@pytest.fixture
async def base(session: AsyncSession) -> None:
    session.add(Organe(id="PO1", sigle="FIN", libelle="Commission des finances"))
    session.add(Organe(id="PO2", sigle="ENQ", libelle="x" * 480))
    for i in ("PA1", "PA2", "PA3"):
        session.add(Depute(id=i, nom=i, prenom="A", nom_de_famille=i))
    await session.commit()


async def _presents(session: AsyncSession, uid: str) -> set[str]:
    rows = await session.execute(
        select(PresenceCommission.depute_id).where(PresenceCommission.reunion_id == uid)
    )
    return set(rows.scalars())


async def test_seuls_les_presents_sont_comptes(
    base: None, session: AsyncSession
) -> None:
    participants = [
        ("PA1", "présent"),
        ("PA2", "absent"),
        ("PA3", "excusé"),
        ("PA999", "présent"),  # inconnu en base
    ]
    await agenda.persist(
        DB_URL, _archive(SEANCE, _reunion("R1", participants=participants))
    )
    assert await _presents(session, "R1") == {"PA1"}


async def test_presences_corrigees_a_la_reingestion(
    base: None, session: AsyncSession
) -> None:
    un = _reunion("R1", participants=[("PA1", "présent"), ("PA2", "présent")])
    deux = _reunion("R1", participants=[("PA1", "absent"), ("PA3", "présent")])
    await agenda.persist(DB_URL, _archive(SEANCE, un, _reunion("R2")))
    await agenda.persist(DB_URL, _archive(SEANCE, deux, _reunion("R2")))
    assert await _presents(session, "R1") == {"PA3"}


async def test_libelle_long_et_organe_inconnu(
    base: None, session: AsyncSession
) -> None:
    """Un libellé de plus de 300 caractères ne doit plus bloquer l'ingestion."""
    await agenda.persist(
        DB_URL,
        _archive(SEANCE, _reunion("R1", organe="PO2"), _reunion("R2", organe="PO404")),
    )
    longue = await session.get(ReunionCommission, "R1")
    inconnue = await session.get(ReunionCommission, "R2")
    assert longue is not None and len(longue.organe_libelle or "") == 480
    assert inconnue is not None and inconnue.organe_id is None


async def test_annulee_ecartee_puis_retiree(base: None, session: AsyncSession) -> None:
    await agenda.persist(DB_URL, _archive(SEANCE, _reunion("R1"), _reunion("R2")))
    await agenda.persist(
        DB_URL, _archive(SEANCE, _reunion("R1", etat="Annulé"), _reunion("R2"))
    )
    ids = (await session.execute(select(ReunionCommission.id))).scalars().all()
    assert ids == ["R2"]


async def test_uid_renomme_ne_laisse_pas_de_doublon(
    base: None, session: AsyncSession
) -> None:
    autres = [_reunion(f"R{i}") for i in range(20)]
    await agenda.persist(DB_URL, _archive(SEANCE, _reunion("S2026X"), *autres))
    await agenda.persist(DB_URL, _archive(SEANCE, _reunion("S2027X"), *autres))
    ids = set((await session.execute(select(ReunionCommission.id))).scalars())
    assert "S2027X" in ids and "S2026X" not in ids


async def test_archive_tronquee_ne_supprime_rien(
    base: None, session: AsyncSession
) -> None:
    await agenda.persist(DB_URL, _archive(SEANCE, *[_reunion(f"R{i}") for i in "abcd"]))
    await agenda.persist(DB_URL, _archive(SEANCE, _reunion("Ra")))
    nb = await session.scalar(select(func.count(ReunionCommission.id)))
    assert nb == 4


async def test_archive_vide_refusee(base: None) -> None:
    with pytest.raises(ValueError, match="Archive agenda vide"):
        await agenda.persist(DB_URL, _archive(SEANCE))


async def test_bluesky_posted_at_conserve(base: None, session: AsyncSession) -> None:
    archive = _archive(SEANCE, _reunion("R1"))
    await agenda.persist(DB_URL, archive)
    reunion = await session.get(ReunionCommission, "R1")
    assert reunion is not None
    reunion.bluesky_posted_at = datetime(2026, 11, 4, tzinfo=timezone.utc)
    await session.commit()
    await agenda.persist(DB_URL, archive)
    await session.refresh(reunion)
    assert reunion.bluesky_posted_at is not None


async def test_seance_liee_a_un_scrutin_conservee(
    base: None, session: AsyncSession
) -> None:
    autre = _seance("RUANR5L17S2027IDS2", ["Motion"])
    await agenda.persist(DB_URL, _archive(SEANCE, autre, _reunion("R1")))
    session.add(
        Scrutin(
            id="V1",
            numero=1,
            titre="t",
            date_seance=date(2026, 11, 4),
            seance_id="RUANR5L17S2027IDS2",
        )
    )
    await session.commit()
    annulee = _seance("RUANR5L17S2027IDS2", ["Motion"], etat="Annulé")
    await agenda.persist(DB_URL, _archive(SEANCE, annulee, _reunion("R1")))
    assert await session.get(Seance, "RUANR5L17S2027IDS2") is not None
    points = await session.scalar(select(func.count(PointODJ.id)))
    assert points == 3


async def test_reunions_simultanees_sans_organe_toutes_affichees(
    base: None, client: AsyncClient
) -> None:
    await agenda.persist(
        DB_URL,
        _archive(SEANCE, _reunion("R1", organe=None), _reunion("R2", organe=None)),
    )
    r = await client.get("/agenda?date_debut=2026-11-04&date_fin=2026-11-04")
    assert len(r.json()[0]["reunions"]) == 2


@pytest.mark.parametrize(
    ("brut", "attendu"),
    [
        ({"item": "audition de M. X."}, "audition de M. X."),
        (
            {"item": ["table ronde :", "- M. Philippe L.", "- M. Michael D."]},
            "table ronde : M. Philippe L ; M. Michael D.",
        ),
        ({"item": None}, None),
        ("- simple texte", "simple texte"),
        (None, None),
    ],
)
def test_titre_lisible(brut: object, attendu: str | None) -> None:
    assert agenda._extract_titre(brut) == attendu
