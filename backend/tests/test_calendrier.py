"""Calendrier allégé de la fiche député, compression et cache HTTP."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import (
    Amendement,
    Depute,
    Mandat,
    PresenceCommission,
    ReunionCommission,
    Scrutin,
    VoteDepute,
)


@pytest.fixture
async def depute(session: AsyncSession) -> None:
    session.add(Depute(id="PA1", nom="A B", prenom="A", nom_de_famille="B"))
    await session.flush()
    session.add(Mandat(depute_id="PA1", date_debut=date(2024, 7, 8)))
    jours = {
        "V1": date(2026, 12, 1),
        "V2": date(2026, 12, 1),
        "V3": date(2026, 12, 2),
        "V4": date(2026, 12, 3),
        "V5": date(2024, 7, 1),  # avant son mandat
    }
    for id_, jour in jours.items():
        session.add(
            Scrutin(id=id_, numero=int(id_[1:]), titre="t" * 300, date_seance=jour)
        )
    session.add(ReunionCommission(id="R1", date=date(2026, 12, 2), titre="audition"))
    session.add(ReunionCommission(id="R2", date=date(2026, 12, 4), titre="examen"))
    await session.flush()
    session.add_all(
        [
            VoteDepute(scrutin_id="V1", depute_id="PA1", position="pour"),
            VoteDepute(scrutin_id="V2", depute_id="PA1", position="contre"),
            VoteDepute(scrutin_id="V3", depute_id="PA1", position="nonVotant"),
            PresenceCommission(reunion_id="R1", depute_id="PA1"),
            PresenceCommission(reunion_id="R2", depute_id="PA1"),
            Amendement(
                id="A1",
                depute_id="PA1",
                date_depot=date(2026, 12, 1),
                expose_sommaire="L&#39;article " + "x" * 5000,
            ),
            Amendement(id="A2", depute_id="PA1", date_depot=None),
        ]
    )
    await session.commit()


async def test_compteurs_par_jour(depute: None, client: AsyncClient) -> None:
    corps = (await client.get("/deputes/PA1/calendrier")).json()
    resume = {
        j["date"]: (
            j["present"],
            j["a_vote"],
            j["nb_votes"],
            j["nb_amendements"],
            j["nb_commissions"],
            j["nb_scrutins_seance"],
        )
        for j in corps["jours"]
    }
    assert resume == {
        "2026-12-01": (True, True, 2, 1, 0, None),
        "2026-12-02": (True, False, 1, 0, 1, None),
        "2026-12-03": (False, False, 0, 0, 0, 1),
        "2026-12-04": (True, False, 0, 0, 1, None),
    }
    assert [c["reunion_id"] for c in corps["commissions"]] == ["R2", "R1"]


async def test_calendrier_coherent_avec_activites(
    depute: None, client: AsyncClient
) -> None:
    """Les deux routes doivent toujours raconter la même chose."""
    jours = (await client.get("/deputes/PA1/calendrier")).json()["jours"]
    activites = (await client.get("/deputes/PA1/activites")).json()
    champs = (
        "date",
        "present",
        "a_vote",
        "a_pris_parole",
        "a_depose_amendement",
        "a_commission",
        "nb_scrutins_seance",
    )
    assert [[j[c] for c in champs] for j in jours] == [
        [a[c] for c in champs] for a in activites
    ]


async def test_detail_d_un_jour(depute: None, client: AsyncClient) -> None:
    r = await client.get("/deputes/PA1/activites?jour=2026-12-01")
    assert [a["date"] for a in r.json()] == ["2026-12-01"]
    assert len(r.json()[0]["votes"]) == 2
    assert (await client.get("/deputes/PA1/activites?jour=2026-12-25")).json() == []


async def test_calendrier_depute_inconnu(client: AsyncClient) -> None:
    assert (await client.get("/deputes/PA404/calendrier")).status_code == 404


async def test_extrait_amendement_court(depute: None, client: AsyncClient) -> None:
    amendements = (await client.get("/deputes/PA1")).json()["amendements"]
    assert [a["id"] for a in amendements] == ["A1", "A2"]  # sans date en dernier
    assert amendements[0]["extrait"].startswith("L'article")
    assert len(amendements[0]["extrait"]) <= 200


async def test_compression_et_cache(depute: None, client: AsyncClient) -> None:
    r = await client.get("/deputes/PA1/activites", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip"
    assert r.headers["cache-control"] == "public, max-age=300"
    assert "cache-control" not in (await client.get("/health")).headers
    assert "cache-control" not in (await client.get("/deputes/PA404")).headers
