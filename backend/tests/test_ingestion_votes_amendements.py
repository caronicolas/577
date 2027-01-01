"""Ingestion des votes et amendements : seuls les changements sont écrits."""

import io
import json
import zipfile
from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Amendement, Depute, Organe, Scrutin, VoteDepute
from ingestion.assemblee import amendements, scrutins
from tests.conftest import TEST_DATABASE_URL


@pytest.fixture(autouse=True)
async def base(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    session.add(Organe(id="PO1", sigle="A", libelle="Groupe A"))
    for i in ("PA1", "PA2"):
        session.add(Depute(id=i, nom=i, prenom="A", nom_de_famille=i))
    await session.commit()


def _archive(fichiers: list[tuple[str, dict]]) -> bytes:
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w") as zf:
        for nom, contenu in fichiers:
            zf.writestr(nom, json.dumps(contenu))
    return tampon.getvalue()


def _scrutin(numero: int, pours: list[str], groupe: str = "PO1", **objet: object):
    votants = [{"acteurRef": p} for p in pours]
    contenu = {
        "uid": f"V{numero}",
        "numero": str(numero),
        "titre": "l'article 1",
        "dateScrutin": "2026-12-15",
        "typeVote": {"libelleTypeVote": "scrutin public ordinaire"},
        "sort": {"code": "adopté"},
        "objet": objet,
        "syntheseVote": {"decompte": {"pour": str(len(pours))}},
        "ventilationVotes": {
            "organe": {
                "groupes": {
                    "groupe": {
                        "organeRef": groupe,
                        "vote": {"decompteNominatif": {"pours": {"votant": votants}}},
                    }
                }
            }
        },
    }
    return f"json/V{numero}.json", {"scrutin": contenu}


def _amendement(id_: str, sort: str = "Adopté", dossier: str = "D1", auteur="PA1"):
    contenu = {
        "uid": id_,
        "identification": {"numeroLong": id_},
        "cycleDeVie": {"dateDepot": "2026-12-01", "sort": sort},
        "signataires": {"auteur": {"typeAuteur": "Député", "acteurRef": auteur}},
        "corps": {"contenuAuteur": {"exposeSommaire": "<p>Tab\tet\\barre</p>"}},
    }
    return f"json/{dossier}/T1/{id_}.json", {"amendement": contenu}


async def _votes(session: AsyncSession, scrutin: str) -> dict[str, str | None]:
    rows = await session.execute(
        select(VoteDepute.depute_id, VoteDepute.groupe_id).where(
            VoteDepute.scrutin_id == scrutin
        )
    )
    return dict(rows.tuples().all())


async def test_scrutins_seuls_les_changements_sont_ecrits(
    session: AsyncSession,
) -> None:
    v1, v2 = _scrutin(1, ["PA1", "PA2"]), _scrutin(2, ["PA1"])
    bilan = await scrutins.persist(_archive([v1, v2]))
    assert bilan == {"lus": 2, "ecrits": 2, "votes_ecrits": 3}
    bilan = await scrutins.persist(_archive([v1, v2]))
    assert bilan == {"lus": 2, "ecrits": 0, "votes_ecrits": 0}

    # L'AN corrige le scrutin 2, et le 3 vient d'avoir lieu
    v2, v3 = _scrutin(2, ["PA2"]), _scrutin(3, ["PA1"])
    bilan = await scrutins.persist(_archive([v1, v2, v3]))
    assert bilan == {"lus": 3, "ecrits": 2, "votes_ecrits": 2}
    assert await _votes(session, "V1") == {"PA1": "PO1", "PA2": "PO1"}
    assert await _votes(session, "V2") == {"PA2": "PO1"}


async def test_scrutins_depute_ou_groupe_connu_plus_tard(
    session: AsyncSession,
) -> None:
    archive = _archive([_scrutin(1, ["PA1", "PA3"], groupe="PO2")])
    await scrutins.persist(archive)
    assert await _votes(session, "V1") == {"PA1": None}

    session.add(Depute(id="PA3", nom="PA3", prenom="A", nom_de_famille="PA3"))
    session.add(Organe(id="PO2", sigle="B", libelle="Groupe B"))
    await session.commit()
    assert (await scrutins.persist(archive))["ecrits"] == 1
    assert await _votes(session, "V1") == {"PA1": "PO2", "PA3": "PO2"}


async def test_scrutins_vote_en_double(session: AsyncSession) -> None:
    await scrutins.persist(_archive([_scrutin(1, ["PA1", "PA1"])]))
    assert await _votes(session, "V1") == {"PA1": "PO1"}


async def test_scrutins_garde_le_suivi_bluesky_et_le_dossier(
    session: AsyncSession,
) -> None:
    dossier = {"dossierRef": "D1", "libelle": "Budget"}
    await amendements.persist(_archive([_amendement("A1")]))
    fichiers = [
        _scrutin(1, ["PA1"], amendement={"refAmendement": "A1"}),
        _scrutin(2, ["PA1"], dossierLegislatif=dossier),
    ]
    await scrutins.persist(_archive(fichiers))
    await session.execute(text("UPDATE scrutins SET bluesky_posted_at = now()"))
    await session.commit()

    fichiers[0] = _scrutin(1, ["PA2"], amendement={"refAmendement": "A1"})
    await scrutins.persist(_archive(fichiers))
    row = await session.execute(
        select(
            Scrutin.dossier_ref, Scrutin.dossier_libelle, Scrutin.bluesky_posted_at
        ).where(Scrutin.id == "V1")
    )
    ref, libelle, poste = row.one()
    assert (ref, libelle) == ("D1", "Budget")
    assert poste is not None


async def test_amendements_seuls_les_changements_sont_ecrits(
    session: AsyncSession,
) -> None:
    a1, a2 = _amendement("A1"), _amendement("A2", auteur="PA404")
    assert await amendements.persist(_archive([a1, a2])) == {"lus": 2, "ecrits": 2}
    assert await amendements.persist(_archive([a1, a2])) == {"lus": 2, "ecrits": 0}

    a2, a3 = _amendement("A2", sort="Rejeté", auteur="PA404"), _amendement("A3")
    bilan = await amendements.persist(_archive([a1, a2, a3]))
    assert bilan == {"lus": 3, "ecrits": 2}
    rows = await session.execute(
        select(
            Amendement.id,
            Amendement.sort,
            Amendement.depute_id,
            Amendement.expose_sommaire,
        ).order_by(Amendement.id)
    )
    texte = "Tab\tet\\barre"
    assert [tuple(r) for r in rows] == [
        ("A1", "Adopté", "PA1", texte),
        ("A2", "Rejeté", None, texte),  # auteur inconnu
        ("A3", "Adopté", "PA1", texte),
    ]


async def test_amendement_en_double_dans_l_archive(session: AsyncSession) -> None:
    archive = _archive(
        [_amendement("A1", dossier="D2"), _amendement("A1", dossier="D1")]
    )
    assert await amendements.persist(archive) == {"lus": 2, "ecrits": 1}
    dossiers = (await session.execute(select(Amendement.dossier_ref))).scalars().all()
    assert dossiers == ["D1"]


async def test_pagination_sans_doublon(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Tous du même jour : chacun doit apparaître une fois, et une seule."""
    jour = date(2026, 12, 15)
    for i in range(1, 41):
        session.add(Scrutin(id=f"V{i}", numero=i, titre="t", date_seance=jour))
        session.add(Amendement(id=f"A{i:02}", date_depot=jour))
    await session.commit()
    numeros, ids = [], []
    for offset in range(0, 40, 10):
        page = {"limit": 10, "offset": offset}
        r = (await client.get("/votes", params=page)).json()
        numeros += [s["numero"] for s in r["items"]]
        r = (await client.get("/amendements", params=page)).json()
        ids += [a["id"] for a in r["items"]]
    assert numeros == list(range(40, 0, -1))
    assert ids == [f"A{i:02}" for i in range(40, 0, -1)]
