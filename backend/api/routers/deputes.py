from collections import Counter, defaultdict
from datetime import date
from html import unescape
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.mandats import LEGISLATURE_DEBUT, MOTION_DE_CENSURE, periodes
from db.models import (
    Amendement,
    DatanDepute,
    Depute,
    PresenceCommission,
    PriseDeParole,
    ReunionCommission,
    Scrutin,
    VoteDepute,
)
from db.session import get_session

router = APIRouter()


# ---------------------------------------------------------------------------
# Schémas
# ---------------------------------------------------------------------------


class GroupeResume(BaseModel):
    id: str
    sigle: str
    libelle: str
    couleur: Optional[str]

    model_config = {"from_attributes": True}


class DeputeListItem(BaseModel):
    id: str
    nom: str
    prenom: str
    num_departement: Optional[str]
    nom_circonscription: Optional[str]
    num_circonscription: Optional[int]
    place_hemicycle: Optional[int]
    url_photo: Optional[str]
    actif: bool = True
    groupe: Optional[GroupeResume]

    model_config = {"from_attributes": True}


class DeputeListResponse(BaseModel):
    total: int
    items: list[DeputeListItem]


class VoteJour(BaseModel):
    scrutin_id: str
    titre: str
    position: str  # pour / contre / abstention / nonVotant


class AmendementJour(BaseModel):
    id: str
    numero: Optional[str]
    titre: Optional[str]
    url_an: Optional[str]


class CommissionJour(BaseModel):
    reunion_id: str
    titre: Optional[str]
    heure_debut: Optional[str]
    organe_libelle: Optional[str]
    organe_id: Optional[str]


class Activite(BaseModel):
    date: date
    present: bool
    a_vote: bool
    en_seance: bool  # vote, intervention, interruption ou présidence
    a_pris_parole: bool
    a_depose_amendement: bool
    a_commission: bool
    votes: list[VoteJour]
    amendements: list[AmendementJour]
    commissions: list[CommissionJour]
    nb_scrutins_seance: Optional[int] = None  # scrutins ce jour sans participation


class JourCalendrier(BaseModel):
    """Une case du calendrier : des compteurs, sans le détail des votes."""

    date: date
    present: bool
    a_vote: bool
    en_seance: bool  # vote, intervention, interruption ou présidence
    a_pris_parole: bool
    a_depose_amendement: bool
    a_commission: bool
    nb_votes: int
    nb_amendements: int
    nb_commissions: int
    nb_scrutins_seance: Optional[int] = None  # scrutins ce jour sans participation


class CommissionDatee(CommissionJour):
    date: date


class Calendrier(BaseModel):
    jours: list[JourCalendrier]
    commissions: list[CommissionDatee]  # de la plus récente à la plus ancienne


class ScrutinResume(BaseModel):
    id: str
    numero: int
    titre: str
    date_seance: date
    sort: Optional[str]
    position: str  # pour / contre / abstention / nonVotant


class AmendementResume(BaseModel):
    id: str
    numero: Optional[str]
    titre: Optional[str]
    texte_legislature: Optional[str]
    date_depot: Optional[date]
    sort: Optional[str]
    url_an: Optional[str]
    extrait: Optional[str]  # début de l'exposé sommaire


class ScoresDatan(BaseModel):
    score_participation: Optional[float]
    score_participation_specialite: Optional[float]
    score_loyaute: Optional[float]
    score_majorite: Optional[float]


class DeputeDetail(BaseModel):
    id: str
    nom: str
    prenom: str
    nom_de_famille: str
    sexe: Optional[str]
    date_naissance: Optional[date]
    profession: Optional[str]
    num_departement: Optional[str]
    nom_circonscription: Optional[str]
    num_circonscription: Optional[int]
    place_hemicycle: Optional[int]
    url_photo: Optional[str]
    url_an: Optional[str]
    twitter: Optional[str]
    facebook_url: Optional[str]
    instagram_url: Optional[str]
    bluesky_url: Optional[str]
    mandat_debut: Optional[date]
    mandat_fin: Optional[date]
    actif: bool = True
    legislature: int
    groupe: Optional[GroupeResume]
    scores_datan: Optional[ScoresDatan]
    votes: list[ScrutinResume]
    amendements: list[AmendementResume]
    # Totaux sur toute la législature (les listes ci-dessus sont limitées)
    nb_votes: dict[str, int]  # par position : pour, contre, abstention, nonVotant
    nb_amendements: int


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("", response_model=DeputeListResponse)
async def list_deputes(
    groupe: Optional[str] = Query(None, description="Sigle du groupe parlementaire"),
    departement: Optional[str] = Query(None, description="Numéro de département"),
    q: Optional[str] = Query(None, description="Recherche par nom"),
    limit: int = Query(50, ge=1, le=600),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> DeputeListResponse:
    base = (
        select(Depute)
        .options(selectinload(Depute.groupe))
        .where(Depute.actif.is_(True))
    )
    if groupe:
        base = base.where(Depute.groupe.has(sigle=groupe))
    if departement:
        base = base.where(Depute.num_departement == departement)
    if q:
        base = base.where(Depute.nom.ilike(f"%{q}%"))

    total_result = await session.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = total_result.scalar_one()

    stmt = base.order_by(Depute.nom_de_famille, Depute.id).limit(limit).offset(offset)
    rows = (await session.execute(stmt)).scalars().all()

    items = [
        DeputeListItem(
            id=d.id,
            nom=d.nom,
            prenom=d.prenom,
            num_departement=d.num_departement,
            nom_circonscription=d.nom_circonscription,
            num_circonscription=d.num_circonscription,
            place_hemicycle=d.place_hemicycle,
            url_photo=d.url_photo,
            actif=d.actif,
            groupe=(
                GroupeResume(
                    id=d.groupe.id,
                    sigle=d.groupe.sigle,
                    libelle=d.groupe.libelle,
                    couleur=d.groupe.couleur,
                )
                if d.groupe
                else None
            ),
        )
        for d in rows
    ]
    return DeputeListResponse(total=total, items=items)


@router.get("/{depute_id}", response_model=DeputeDetail)
async def get_depute(
    depute_id: str,
    votes_limit: int = Query(
        50, ge=1, le=200, description="Nombre de votes à retourner"
    ),
    amendements_limit: int = Query(
        50, ge=1, le=200, description="Nombre d'amendements à retourner"
    ),
    session: AsyncSession = Depends(get_session),
) -> DeputeDetail:
    # Député + groupe
    stmt = (
        select(Depute)
        .options(selectinload(Depute.groupe))
        .where(Depute.id == depute_id)
    )
    depute = (await session.execute(stmt)).scalar_one_or_none()
    if depute is None:
        raise HTTPException(status_code=404, detail="Député introuvable")

    # Votes : jointure avec Scrutin pour avoir les métadonnées, triés par date desc
    votes_stmt = (
        select(VoteDepute, Scrutin)
        .join(Scrutin, VoteDepute.scrutin_id == Scrutin.id)
        .where(VoteDepute.depute_id == depute_id)
        .order_by(Scrutin.date_seance.desc(), Scrutin.numero.desc())
        .limit(votes_limit)
    )
    votes_rows = (await session.execute(votes_stmt)).all()

    # Amendements triés par date de dépôt desc
    # (sans l'exposé complet, qui peut faire plusieurs pages)
    amendements_stmt = (
        select(
            Amendement.id,
            Amendement.numero,
            Amendement.titre,
            Amendement.texte_legislature,
            Amendement.date_depot,
            Amendement.sort,
            Amendement.url_an,
            func.left(Amendement.expose_sommaire, 200).label("extrait"),
        )
        .where(Amendement.depute_id == depute_id)
        .order_by(Amendement.date_depot.desc().nulls_last(), Amendement.id.desc())
        .limit(amendements_limit)
    )
    amendements = (await session.execute(amendements_stmt)).all()

    nb_votes_rows = await session.execute(
        select(VoteDepute.position, func.count())
        .where(VoteDepute.depute_id == depute_id)
        .group_by(VoteDepute.position)
    )
    nb_amendements = (
        await session.execute(
            select(func.count()).where(Amendement.depute_id == depute_id)
        )
    ).scalar_one()

    # Scores Datan (optionnel — absent si non encore ingéré)
    datan = (
        await session.execute(
            select(DatanDepute).where(DatanDepute.identifiant_an == depute_id)
        )
    ).scalar_one_or_none()

    return DeputeDetail(
        id=depute.id,
        nom=depute.nom,
        prenom=depute.prenom,
        nom_de_famille=depute.nom_de_famille,
        sexe=depute.sexe,
        date_naissance=depute.date_naissance,
        profession=depute.profession,
        num_departement=depute.num_departement,
        nom_circonscription=depute.nom_circonscription,
        num_circonscription=depute.num_circonscription,
        place_hemicycle=depute.place_hemicycle,
        url_photo=depute.url_photo,
        url_an=depute.url_an,
        twitter=depute.twitter,
        facebook_url=depute.facebook_url,
        instagram_url=depute.instagram_url,
        bluesky_url=depute.bluesky_url,
        mandat_debut=depute.mandat_debut,
        mandat_fin=depute.mandat_fin,
        actif=depute.actif,
        legislature=depute.legislature,
        groupe=(
            GroupeResume(
                id=depute.groupe.id,
                sigle=depute.groupe.sigle,
                libelle=depute.groupe.libelle,
                couleur=depute.groupe.couleur,
            )
            if depute.groupe
            else None
        ),
        scores_datan=(
            ScoresDatan(
                score_participation=datan.score_participation,
                score_participation_specialite=datan.score_participation_specialite,
                score_loyaute=datan.score_loyaute,
                score_majorite=datan.score_majorite,
            )
            if datan
            else None
        ),
        votes=[
            ScrutinResume(
                id=scrutin.id,
                numero=scrutin.numero,
                titre=scrutin.titre,
                date_seance=scrutin.date_seance,
                sort=scrutin.sort,
                position=vote.position,
            )
            for vote, scrutin in votes_rows
        ],
        amendements=[
            AmendementResume(
                id=a.id,
                numero=a.numero,
                titre=a.titre,
                texte_legislature=a.texte_legislature,
                date_depot=a.date_depot,
                sort=a.sort,
                url_an=a.url_an,
                extrait=unescape(a.extrait) if a.extrait else None,
            )
            for a in amendements
        ],
        nb_votes={position: nb for position, nb in nb_votes_rows.all()},
        nb_amendements=nb_amendements,
    )


async def _paroles(
    session: AsyncSession, depute_id: str, debut: date, fin: date
) -> dict[date, bool]:
    """Jours où le député est cité au compte rendu ; vrai s'il a pris la parole.

    Faux s'il a seulement interrompu un orateur ou présidé : il était présent, mais ce
    n'est pas une prise de parole.
    """
    rows = await session.execute(
        select(PriseDeParole.date, func.sum(PriseDeParole.nb_interventions) > 0)
        .where(
            PriseDeParole.depute_id == depute_id,
            PriseDeParole.date.between(debut, fin),
        )
        .group_by(PriseDeParole.date)
    )
    return {jour: a_parle for jour, a_parle in rows.all()}


async def _scrutins_manques(
    session: AsyncSession, depute: Depute, debut: date, fin: date
) -> dict[date, int]:
    """Nombre de scrutins par jour où le député siégeait, hors motions de censure.

    Personne n'est absent avant son élection, après son départ ou pendant qu'il est au
    gouvernement.
    """
    rows = await session.execute(
        select(Scrutin.date_seance, func.count(Scrutin.id))
        .where(
            Scrutin.date_seance >= debut,
            Scrutin.date_seance <= fin,
            func.lower(func.coalesce(Scrutin.type_vote, "")) != MOTION_DE_CENSURE,
        )
        .group_by(Scrutin.date_seance)
    )
    mandats = await periodes(session, depute)
    return {
        jour: nb for jour, nb in rows.all() if any(d <= jour <= f for d, f in mandats)
    }


@router.get("/{depute_id}/calendrier", response_model=Calendrier)
async def get_calendrier(
    depute_id: str,
    session: AsyncSession = Depends(get_session),
) -> Calendrier:
    """
    Activité jour par jour sous forme de compteurs, et liste des commissions.
    Le détail d'un jour s'obtient avec /activites?jour=AAAA-MM-JJ.
    """
    depute = await session.get(Depute, depute_id)
    if depute is None:
        raise HTTPException(status_code=404, detail="Député introuvable")

    debut, fin = LEGISLATURE_DEBUT, date.today()

    votes = {
        jour: (nb, exprimes)
        for jour, nb, exprimes in (
            await session.execute(
                select(
                    Scrutin.date_seance,
                    func.count(),
                    func.count().filter(
                        VoteDepute.position.in_(("pour", "contre", "abstention"))
                    ),
                )
                .join(VoteDepute, VoteDepute.scrutin_id == Scrutin.id)
                .where(
                    VoteDepute.depute_id == depute_id,
                    Scrutin.date_seance.between(debut, fin),
                )
                .group_by(Scrutin.date_seance)
            )
        ).all()
    }
    amendements = {
        jour: nb
        for jour, nb in (
            await session.execute(
                select(Amendement.date_depot, func.count())
                .where(
                    Amendement.depute_id == depute_id,
                    Amendement.date_depot.between(debut, fin),
                )
                .group_by(Amendement.date_depot)
            )
        ).all()
    }
    commissions = (
        await session.execute(
            select(
                ReunionCommission.date,
                ReunionCommission.id.label("reunion_id"),
                ReunionCommission.titre,
                ReunionCommission.heure_debut,
                ReunionCommission.organe_libelle,
                ReunionCommission.organe_id,
            )
            .join(
                PresenceCommission,
                PresenceCommission.reunion_id == ReunionCommission.id,
            )
            .where(
                PresenceCommission.depute_id == depute_id,
                ReunionCommission.date.between(debut, fin),
            )
            .order_by(
                ReunionCommission.date.desc(), ReunionCommission.heure_debut.desc()
            )
        )
    ).all()
    nb_commissions = Counter(c.date for c in commissions)
    paroles = await _paroles(session, depute_id, debut, fin)
    manques = await _scrutins_manques(session, depute, debut, fin)

    actifs = set(votes) | set(amendements) | set(nb_commissions) | set(paroles)
    jours = []
    for jour in sorted(actifs | set(manques)):
        nb_votes, exprimes = votes.get(jour, (0, 0))
        jours.append(
            JourCalendrier(
                date=jour,
                present=jour in actifs,
                a_vote=exprimes > 0,
                en_seance=jour in votes or jour in paroles,
                a_pris_parole=paroles.get(jour, False),
                a_depose_amendement=jour in amendements,
                a_commission=jour in nb_commissions,
                nb_votes=nb_votes,
                nb_amendements=amendements.get(jour, 0),
                nb_commissions=nb_commissions[jour],
                nb_scrutins_seance=None if jour in actifs else manques[jour],
            )
        )

    return Calendrier(
        jours=jours,
        commissions=[CommissionDatee(**c._mapping) for c in commissions],
    )


@router.get("/{depute_id}/activites", response_model=list[Activite])
async def get_activites(
    depute_id: str,
    jour: Optional[date] = Query(None, description="Limiter à un seul jour"),
    session: AsyncSession = Depends(get_session),
) -> list[Activite]:
    """
    Retourne l'activité journalière du député sur la 17e législature
    (depuis 2024-06-18). Agrège votes (VoteDepute + Scrutin) et
    amendements (Amendement). Seules les dates avec au moins un
    événement sont retournées, plus les jours de scrutin où il siégeait sans
    participer.
    """
    depute = await session.get(Depute, depute_id)
    if depute is None:
        raise HTTPException(status_code=404, detail="Député introuvable")

    leg_debut = LEGISLATURE_DEBUT
    today = date.today()
    if jour is not None:
        leg_debut, today = max(leg_debut, jour), min(today, jour)

    # -- Votes : date + position + titre scrutin ---------------------------------
    votes_stmt = (
        select(Scrutin.date_seance, Scrutin.id, Scrutin.titre, VoteDepute.position)
        .join(VoteDepute, VoteDepute.scrutin_id == Scrutin.id)
        .where(
            VoteDepute.depute_id == depute_id,
            Scrutin.date_seance >= leg_debut,
            Scrutin.date_seance <= today,
        )
    )
    votes_rows = (await session.execute(votes_stmt)).all()

    # -- Amendements : date + numéro + titre + url -------------------------------
    amend_stmt = select(
        Amendement.id,
        Amendement.date_depot,
        Amendement.numero,
        Amendement.titre,
        Amendement.url_an,
    ).where(
        Amendement.depute_id == depute_id,
        Amendement.date_depot >= leg_debut,
        Amendement.date_depot <= today,
        Amendement.date_depot.is_not(None),
    )
    amend_rows = (await session.execute(amend_stmt)).all()

    # -- Commissions : réunions auxquelles le député a participé -----------------
    commissions_stmt = (
        select(
            ReunionCommission.id,
            ReunionCommission.date,
            ReunionCommission.titre,
            ReunionCommission.heure_debut,
            ReunionCommission.organe_libelle,
            ReunionCommission.organe_id,
        )
        .join(
            PresenceCommission,
            PresenceCommission.reunion_id == ReunionCommission.id,
        )
        .where(
            PresenceCommission.depute_id == depute_id,
            ReunionCommission.date >= leg_debut,
            ReunionCommission.date <= today,
        )
    )
    commission_rows = (await session.execute(commissions_stmt)).all()

    # -- Agrégation par date -----------------------------------------------------
    POSITIONS_VOTEES = {"pour", "contre", "abstention"}

    data: dict[date, dict] = defaultdict(
        lambda: {
            "present": False,
            "a_vote": False,
            "a_depose_amendement": False,
            "a_commission": False,
            "votes": [],
            "amendements": [],
            "commissions": [],
        }
    )

    for d, scrutin_id, titre, position in votes_rows:
        entry = data[d]
        entry["present"] = True
        if position.lower() in POSITIONS_VOTEES:
            entry["a_vote"] = True
        entry["votes"].append(
            VoteJour(scrutin_id=scrutin_id, titre=titre, position=position)
        )

    for amend_id, d, numero, titre, url_an in amend_rows:
        data[d]["a_depose_amendement"] = True
        data[d]["present"] = True
        data[d]["amendements"].append(
            AmendementJour(id=amend_id, numero=numero, titre=titre, url_an=url_an)
        )

    for reunion_id, d, titre, heure_debut, organe_libelle, organe_id in commission_rows:
        data[d]["a_commission"] = True
        data[d]["present"] = True
        data[d]["commissions"].append(
            CommissionJour(
                reunion_id=reunion_id,
                titre=titre,
                heure_debut=heure_debut,
                organe_libelle=organe_libelle,
                organe_id=organe_id,
            )
        )

    # -- Comptes rendus : prises de parole, interruptions, présidence ------------
    paroles = await _paroles(session, depute_id, leg_debut, today)
    for d in paroles:
        data[d]["present"] = True

    # -- Jours de séance sans participation (absent) -----------------------------
    manques = await _scrutins_manques(session, depute, leg_debut, today)
    for seance_date, nb_scrutins in manques.items():
        if seance_date not in data:
            # Aucune activité ce jour → absent
            data[seance_date] = {
                "present": False,
                "a_vote": False,
                "a_depose_amendement": False,
                "a_commission": False,
                "votes": [],
                "amendements": [],
                "commissions": [],
                "nb_scrutins_seance": nb_scrutins,
            }

    return [
        Activite(
            date=d,
            present=v["present"],
            a_vote=v["a_vote"],
            en_seance=bool(v["votes"]) or d in paroles,
            a_pris_parole=paroles.get(d, False),
            a_depose_amendement=v["a_depose_amendement"],
            a_commission=v["a_commission"],
            votes=v["votes"],
            amendements=v["amendements"],
            commissions=v["commissions"],
            nb_scrutins_seance=v.get("nb_scrutins_seance"),
        )
        for d, v in sorted(data.items())
    ]
