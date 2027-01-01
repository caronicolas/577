"""Publications Bluesky : un échec est signalé, et rien n'est publié deux fois."""

import json
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import (
    Depute,
    Mandat,
    Organe,
    PointODJ,
    Scrutin,
    Seance,
    VoteDepute,
)
from ingestion.bluesky import (
    post_agenda,
    post_commissions,
    post_scrutins,
    post_stats_hebdo,
)
from tests.conftest import TEST_DATABASE_URL

ClientHttp = httpx.AsyncClient


class FauxBluesky:
    """Simule l'API Bluesky. `panne(n, record)` vrai = la n-ième publication échoue."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.essais = 0
        self.connexion = 200
        self.panne: Callable[[int, dict], bool] = lambda n, record: False
        self.coupure = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("createSession"):
            return httpx.Response(
                self.connexion, json={"did": "d", "accessJwt": "j", "handle": "h"}
            )
        record = json.loads(request.content)["record"]
        self.essais += 1
        if self.panne(self.essais, record):
            if self.coupure:
                raise httpx.ConnectError("coupure", request=request)
            return httpx.Response(502, text="panne")
        self.posts.append(record)
        n = len(self.posts)
        return httpx.Response(200, json={"uri": f"at://{n}", "cid": f"c{n}"})


@pytest.fixture(autouse=True)
def bluesky(monkeypatch: pytest.MonkeyPatch) -> FauxBluesky:
    faux = FauxBluesky()
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("BSKY_IDENTIFIER", "x")
    monkeypatch.setenv("BSKY_APP_PASSWORD", "x")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda: ClientHttp(transport=httpx.MockTransport(faux))
    )
    return faux


@pytest.fixture
async def agenda(session: AsyncSession) -> None:
    jour = datetime.now(timezone.utc).date()
    session.add(Seance(id="S1", date=jour, is_senat=False))
    await session.flush()
    for i in (1, 2, 3):
        session.add(PointODJ(seance_id="S1", ordre=i, titre=f"Sujet {i}"))
    await session.commit()


@pytest.fixture
async def scrutins(session: AsyncSession) -> None:
    for i in (1, 2):
        session.add(
            Scrutin(
                id=f"V{i}",
                numero=i,
                titre=f"texte {i}",
                date_seance=date.today(),
                type_vote="scrutin public solennel",
                sort="adopté",
                nombre_pours=300,
                nombre_contres=100,
            )
        )
    await session.commit()


async def test_agenda_publie_une_seule_fois(agenda: None, bluesky: FauxBluesky) -> None:
    assert (await post_agenda._main())["status"] == "ok"
    assert (await post_agenda._main())["reason"] == "already_posted"
    assert len(bluesky.posts) == 4


async def test_agenda_reprend_le_fil_interrompu(
    agenda: None, bluesky: FauxBluesky
) -> None:
    bluesky.panne = lambda n, record: n == 3
    with pytest.raises(httpx.HTTPStatusError):
        await post_agenda._main()
    assert len(bluesky.posts) == 2  # le post principal et le premier sujet

    assert (await post_agenda._main())["status"] == "ok"
    textes = [p["text"] for p in bluesky.posts]
    assert textes[1:] == ["1/3 • Sujet 1", "2/3 • Sujet 2", "3/3 • Sujet 3"]
    liens = [(p["reply"]["root"], p["reply"]["parent"]) for p in bluesky.posts[1:]]
    ref = {n: {"uri": f"at://{n}", "cid": f"c{n}"} for n in (1, 2, 3)}
    assert liens == [(ref[1], ref[1]), (ref[1], ref[2]), (ref[1], ref[3])]


async def test_connexion_refusee_signalee(
    agenda: None, scrutins: None, bluesky: FauxBluesky
) -> None:
    bluesky.connexion = 401
    for module in (post_agenda, post_scrutins):
        with pytest.raises(httpx.HTTPStatusError):
            await module._main()
    assert bluesky.posts == []


@pytest.mark.parametrize("coupure", [False, True])
async def test_scrutin_en_echec_signale_puis_rattrape(
    scrutins: None, bluesky: FauxBluesky, session: AsyncSession, coupure: bool
) -> None:
    bluesky.coupure = coupure
    bluesky.panne = lambda n, record: n == 1
    with pytest.raises(RuntimeError, match="1 échec.*1 publication"):
        await post_scrutins._main()
    suivis = select(func.count(Scrutin.bluesky_posted_at))
    assert (await session.execute(suivis)).scalar_one() == 1

    assert await post_scrutins._main() == {"status": "ok", "posted": 1}
    assert (await post_scrutins._main())["status"] == "skipped"
    assert len(bluesky.posts) == 2


async def test_commission_en_echec_signalee_puis_rattrapee(
    bluesky: FauxBluesky, monkeypatch: pytest.MonkeyPatch
) -> None:
    reunion = {
        "id": "R1",
        "heure_debut": "09:00",
        "heure_fin": None,
        "titre": "audition",
        "organe_libelle": "Commission des lois",
    }

    async def reunions(today: str, heure: str) -> list[dict]:
        return [reunion]

    monkeypatch.setattr(post_commissions, "_get_reunions_a_poster", reunions)
    bluesky.panne = lambda n, record: n == 1
    with pytest.raises(RuntimeError, match="1 échec"):
        await post_commissions._main()
    assert await post_commissions._main() == {"status": "ok", "posted": 1}


async def test_stats_hebdo_signalees_puis_publiees_une_fois(
    session: AsyncSession, bluesky: FauxBluesky
) -> None:
    lundi, _ = post_stats_hebdo._semaine_precedente()
    session.add(Organe(id="PO1", sigle="AAA", libelle="Groupe A"))
    await session.flush()
    for i in range(20):
        session.add(
            Depute(
                id=f"PA{i}",
                nom=f"D{i}",
                prenom="A",
                nom_de_famille=f"D{i}",
                groupe_id="PO1",
            )
        )
    await session.flush()
    for i in range(20):
        session.add(Mandat(depute_id=f"PA{i}", date_debut=date(2024, 7, 8)))
    session.add(
        Scrutin(id="V1", numero=1, titre="t", date_seance=lundi + timedelta(days=1))
    )
    await session.flush()
    session.add(VoteDepute(scrutin_id="V1", depute_id="PA1", position="pour"))
    await session.commit()

    bluesky.panne = lambda n, record: n == 1
    with pytest.raises(httpx.HTTPStatusError):
        await post_stats_hebdo._main()
    assert (await post_stats_hebdo._main())["status"] == "ok"
    assert (await post_stats_hebdo._main())["reason"] == "already_posted"
    assert len(bluesky.posts) == 1
