"""Chiffres publiés sur le site et Bluesky : qui siégeait, qui a voté, qui manquait."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Amendement, Depute, Mandat, Organe, Scrutin, VoteDepute
from ingestion.assemblee import deputes as ingestion_deputes
from ingestion.assemblee import scrutins as ingestion_scrutins
from ingestion.bluesky import post_stats_hebdo
from tests.conftest import TEST_DATABASE_URL


@pytest.fixture(autouse=True)
def database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)


def _depute(id_: str, groupe: str | None = "PO1", **champs: object) -> Depute:
    return Depute(
        id=id_, nom=id_, prenom="A", nom_de_famille=id_, groupe_id=groupe, **champs
    )


def _scrutin(id_: str, jour: date, type_vote: str = "scrutin public ordinaire"):
    return Scrutin(
        id=id_, numero=int(id_[1:]), titre=id_, date_seance=jour, type_vote=type_vote
    )


@pytest.fixture
async def base(session: AsyncSession) -> None:
    """Deux groupes ; PA2 parti, PA3 son successeur, PA4 ministre puis de retour."""
    session.add_all(
        [
            Organe(id="PO1", sigle="AAA", libelle="Groupe A"),
            Organe(id="PO2", sigle="BBB", libelle="Groupe B"),
        ]
    )
    await session.flush()
    session.add_all(
        [
            _depute("PA1", sexe="M"),
            _depute("PA2", actif=False, sexe="F"),
            _depute("PA3", sexe="F"),
            _depute("PA4", sexe="M"),
        ]
    )
    await session.flush()
    session.add_all(
        [
            Mandat(depute_id="PA1", date_debut=date(2024, 7, 8)),
            Mandat(
                depute_id="PA2",
                date_debut=date(2024, 7, 8),
                date_fin=date(2026, 1, 31),
            ),
            Mandat(depute_id="PA3", date_debut=date(2026, 2, 1)),
            Mandat(
                depute_id="PA4",
                date_debut=date(2024, 7, 8),
                date_fin=date(2024, 10, 21),
            ),
            Mandat(depute_id="PA4", date_debut=date(2025, 11, 6)),
            _scrutin("V1", date(2024, 10, 1)),
            _scrutin("V2", date(2025, 3, 1)),
            _scrutin("V3", date(2026, 3, 1)),
        ]
    )
    await session.commit()


async def _positions(client: AsyncClient, scrutin: str) -> dict[str, str]:
    r = await client.get(f"/votes/{scrutin}")
    return {v["depute_id"]: v["position"] for v in r.json()["votes"]}


async def _jours_absent(client: AsyncClient, depute: str) -> list[str]:
    r = await client.get(f"/deputes/{depute}/activites")
    return [a["date"] for a in r.json() if not a["present"]]


async def test_ancien_scrutin_avec_les_deputes_de_l_epoque(
    base: None, client: AsyncClient, session: AsyncSession
) -> None:
    session.add(VoteDepute(scrutin_id="V1", depute_id="PA2", position="pour"))
    await session.commit()
    # PA2 est parti depuis mais a voté ; PA3 n'était pas encore élu
    assert await _positions(client, "V1") == {
        "PA1": "absent",
        "PA2": "pour",
        "PA4": "absent",
    }
    assert set(await _positions(client, "V2")) == {"PA1", "PA2"}
    assert set(await _positions(client, "V3")) == {"PA1", "PA3", "PA4"}


async def test_groupe_au_moment_du_vote(
    base: None, client: AsyncClient, session: AsyncSession
) -> None:
    session.add(
        VoteDepute(scrutin_id="V1", depute_id="PA1", position="pour", groupe_id="PO2")
    )
    await session.commit()
    votes = (await client.get("/votes/V1")).json()["votes"]
    assert {v["depute_id"]: v["groupe_sigle"] for v in votes}["PA1"] == "BBB"


async def test_absences_limitees_aux_periodes_de_mandat(
    base: None, client: AsyncClient
) -> None:
    assert await _jours_absent(client, "PA1") == [
        "2024-10-01",
        "2025-03-01",
        "2026-03-01",
    ]
    assert await _jours_absent(client, "PA2") == ["2024-10-01", "2025-03-01"]
    assert await _jours_absent(client, "PA3") == ["2026-03-01"]
    assert await _jours_absent(client, "PA4") == ["2024-10-01", "2026-03-01"]


async def test_ancien_depute_sans_mandat_connu_jamais_absent(
    base: None, client: AsyncClient, session: AsyncSession
) -> None:
    session.add(_depute("PA9", actif=False, mandat_debut=date(2024, 7, 8)))
    await session.commit()
    assert await _jours_absent(client, "PA9") == []
    assert "PA9" not in await _positions(client, "V1")


async def test_motion_de_censure_sans_absents(
    base: None, client: AsyncClient, session: AsyncSession
) -> None:
    session.add(_scrutin("V4", date(2026, 3, 5), "motion de censure"))
    await session.flush()
    session.add(VoteDepute(scrutin_id="V4", depute_id="PA1", position="pour"))
    await session.commit()
    assert await _positions(client, "V4") == {
        "PA1": "pour",
        "PA3": "sansVote",
        "PA4": "sansVote",
    }
    assert "2026-03-05" not in await _jours_absent(client, "PA3")


async def test_totaux_de_la_fiche_non_limites(
    base: None, client: AsyncClient, session: AsyncSession
) -> None:
    for i in range(10, 70):
        session.add(_scrutin(f"V{i}", date(2026, 3, 10)))
        session.add(Amendement(id=f"A{i}", depute_id="PA1"))
    await session.flush()
    for i in range(10, 70):
        position = "pour" if i < 50 else "contre"
        session.add(VoteDepute(scrutin_id=f"V{i}", depute_id="PA1", position=position))
    await session.commit()
    fiche = (await client.get("/deputes/PA1")).json()
    assert len(fiche["votes"]) == 50
    assert fiche["nb_votes"] == {"pour": 40, "contre": 20}
    assert fiche["nb_amendements"] == 60


async def test_parite_du_groupe(base: None, client: AsyncClient) -> None:
    groupe = (await client.get("/groupes/PO1")).json()
    assert (groupe["nb_femmes"], groupe["nb_hommes"]) == (1, 2)


async def test_participation_hebdo_compte_les_absents(session: AsyncSession) -> None:
    session.add(Organe(id="PO1", sigle="AAA", libelle="Groupe A"))
    await session.flush()
    for i in range(10):
        session.add(_depute(f"PA{i}"))
    await session.flush()
    for i in range(10):
        session.add(Mandat(depute_id=f"PA{i}", date_debut=date(2024, 7, 8)))
    session.add_all(
        [
            _scrutin("V1", date(2026, 12, 15)),
            _scrutin("V2", date(2026, 12, 16)),
            _scrutin("V3", date(2026, 12, 18), "motion de censure"),
        ]
    )
    await session.flush()
    # V1 : 4 votants sur 10. V2 : 1 votant, et PA9 préside (non-votant), donc 1 sur 9.
    for i in range(4):
        session.add(VoteDepute(scrutin_id="V1", depute_id=f"PA{i}", position="pour"))
    session.add(VoteDepute(scrutin_id="V2", depute_id="PA0", position="contre"))
    session.add(VoteDepute(scrutin_id="V2", depute_id="PA9", position="nonVotant"))
    await session.commit()

    nb, groupes = await post_stats_hebdo._get_stats(
        date(2026, 12, 14), date(2026, 12, 20)
    )
    assert nb == 3
    assert groupes == [{"sigle": "AAA", "taux": 26, "nb_membres": 10}]  # 5 / 19


# ---------------------------------------------------------------------------
# Ingestion : structure des fichiers identique à l'open data de l'AN
# ---------------------------------------------------------------------------


def _acteur(id_: str, assemblee: list[dict], groupes: list[dict]) -> dict:
    return {
        "uid": {"#text": id_},
        "etatCivil": {"ident": {"civ": "Mme", "prenom": "A", "nom": id_}},
        "mandats": {
            "mandat": [
                {"typeOrgane": "ASSEMBLEE", "legislature": "17", **m} for m in assemblee
            ]
            + [{"typeOrgane": "GP", "legislature": "17", **m} for m in groupes]
        },
    }


def test_ministre_revenu_a_deux_periodes() -> None:
    """dateDebut reste celle de l'élection : c'est datePriseFonction qui compte."""
    d = ingestion_deputes._normalise_acteur(
        _acteur(
            "PA795050",
            [
                {
                    "dateDebut": "2024-07-07",
                    "dateFin": "2026-08-04",
                    "mandature": {"datePriseFonction": "2025-11-06"},
                },
                {
                    "dateDebut": "2024-07-07",
                    "dateFin": "2024-10-21",
                    "mandature": {"datePriseFonction": "2024-07-08"},
                },
            ],
            [
                {
                    "dateDebut": "2025-11-06",
                    "dateFin": "2026-08-04",
                    "organes": {"organeRef": "PO845407"},
                },
                {
                    "dateDebut": "2024-07-08",
                    "dateFin": "2024-07-18",
                    "organes": {"organeRef": "PO840056"},
                },
            ],
        )
    )
    assert d is not None
    assert d.periodes == [
        (date(2024, 7, 8), date(2024, 10, 21)),
        (date(2025, 11, 6), date(2026, 8, 4)),
    ]
    assert (d.mandat_debut, d.mandat_fin) == (date(2025, 11, 6), date(2026, 8, 4))
    assert d.groupe_id == "PO845407"


async def test_depute_parti_recoit_sa_date_de_fin(
    base: None, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingestion_deputes, "NB_DEPUTES_MIN", 1)
    parti = ingestion_deputes.DeputeNormalise(
        id="PA2",
        nom="x",
        prenom="x",
        nom_de_famille="x",
        mandat_debut=date(2024, 7, 8),
        mandat_fin=date(2026, 1, 31),
        periodes=[(date(2024, 7, 8), date(2026, 1, 31))],
    )
    await ingestion_deputes.upsert_deputes_historiques([parti])
    await ingestion_deputes.remplacer_mandats([parti])
    fin, groupe = (
        await session.execute(
            select(Depute.mandat_fin, Depute.groupe_id).where(Depute.id == "PA2")
        )
    ).one()
    assert (fin, groupe) == (date(2026, 1, 31), "PO1")
    assert (await session.execute(select(Mandat.depute_id))).scalars().all() == ["PA2"]


async def test_archive_tronquee_ne_desactive_personne(
    base: None, session: AsyncSession
) -> None:
    with pytest.raises(ValueError, match="incomplète"):
        await ingestion_deputes.upsert_deputes([])
    actifs = select(Depute.id).where(Depute.actif.is_(True))
    assert len((await session.execute(actifs)).all()) == 3


async def test_ingestion_scrutins_enregistre_le_groupe(
    base: None, session: AsyncSession
) -> None:
    votes = ingestion_scrutins._extract_votes(
        "V9",
        {
            "organe": {
                "groupes": {
                    "groupe": [
                        {
                            "organeRef": ref,
                            "vote": {
                                "decompteNominatif": {
                                    "pours": {"votant": {"acteurRef": depute}},
                                    "contres": None,
                                }
                            },
                        }
                        for ref, depute in (("PO2", "PA1"), ("PO404", "PA2"))
                    ]
                }
            }
        },
    )
    scrutin = ingestion_scrutins.ScrutinNormalise(
        id="V9", numero=9, titre="t", date_seance=date(2024, 10, 1)
    )
    await ingestion_scrutins.persist_all([scrutin], {"V9": votes})
    rows = await session.execute(
        select(VoteDepute.depute_id, VoteDepute.groupe_id).where(
            VoteDepute.scrutin_id == "V9"
        )
    )
    assert dict(rows.tuples().all()) == {"PA1": "PO2", "PA2": None}
