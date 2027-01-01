from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.mandats import MOTION_DE_CENSURE, en_poste
from db.models import Amendement, Depute, Organe, Scrutin, VoteDepute
from db.session import get_session

router = APIRouter()

# Le numéro départage les scrutins d'un même jour : sans lui, leur ordre change d'une
# page à l'autre, et un scrutin peut apparaître deux fois ou jamais
PLUS_RECENTS = (Scrutin.date_seance.desc(), Scrutin.numero.desc())


# ---------------------------------------------------------------------------
# Schémas
# ---------------------------------------------------------------------------


class ScrutinListItem(BaseModel):
    id: str
    numero: int
    titre: str
    date_seance: date
    sort: Optional[str]
    nombre_votants: Optional[int]
    nombre_pours: Optional[int]
    nombre_contres: Optional[int]
    nombre_abstentions: Optional[int]
    dossier_ref: Optional[str] = None
    dossier_libelle: Optional[str] = None
    position: Optional[str] = None  # présent uniquement quand filtré par depute_id


class ScrutinListResponse(BaseModel):
    total: int
    items: list[ScrutinListItem]


class VoteDeputeItem(BaseModel):
    depute_id: str
    nom: str
    url_photo: Optional[str] = None
    groupe_id: Optional[str]
    groupe_sigle: Optional[str]
    groupe_couleur: Optional[str]
    place_hemicycle: Optional[int]
    position: str  # pour / contre / abstention / nonVotant / absent / sansVote


class ScrutinDetail(BaseModel):
    id: str
    numero: int
    titre: str
    date_seance: date
    type_vote: Optional[str]
    sort: Optional[str]
    nombre_votants: Optional[int]
    nombre_pours: Optional[int]
    nombre_contres: Optional[int]
    nombre_abstentions: Optional[int]
    url_an: Optional[str]
    expose_sommaire: Optional[str] = None
    dossier_ref: Optional[str] = None
    dossier_libelle: Optional[str] = None
    legislature: int
    votes: list[VoteDeputeItem]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


class DossierItem(BaseModel):
    dossier_ref: str
    dossier_libelle: str
    nb_scrutins: int


@router.get("/dossiers", response_model=list[DossierItem])
async def list_dossiers(
    session: AsyncSession = Depends(get_session),
) -> list[DossierItem]:
    """Liste des dossiers législatifs distincts ayant des scrutins."""
    stmt = (
        select(
            Scrutin.dossier_ref,
            Scrutin.dossier_libelle,
            func.count(Scrutin.id).label("nb_scrutins"),
        )
        .where(Scrutin.dossier_ref.is_not(None))
        .group_by(Scrutin.dossier_ref, Scrutin.dossier_libelle)
        .order_by(Scrutin.dossier_libelle)
    )
    rows = (await session.execute(stmt)).all()
    return [
        DossierItem(
            dossier_ref=row.dossier_ref,
            dossier_libelle=row.dossier_libelle or row.dossier_ref,
            nb_scrutins=row.nb_scrutins,
        )
        for row in rows
    ]


@router.get("", response_model=ScrutinListResponse)
async def list_scrutins(
    q: Optional[str] = Query(None, description="Recherche dans le titre"),
    depute_id: Optional[str] = Query(
        None, description="Filtrer par député (retourne sa position)"
    ),
    dossier_ref: Optional[str] = Query(
        None, description="Filtrer par dossier législatif"
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> ScrutinListResponse:
    if depute_id:
        # Jointure avec VoteDepute pour filtrer et récupérer la position
        base = (
            select(Scrutin, VoteDepute.position)
            .join(VoteDepute, VoteDepute.scrutin_id == Scrutin.id)
            .where(VoteDepute.depute_id == depute_id)
        )
        if q:
            base = base.where(Scrutin.titre.ilike(f"%{q}%"))
        if dossier_ref:
            base = base.where(Scrutin.dossier_ref == dossier_ref)

        total = (
            await session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()

        rows = (
            await session.execute(
                base.order_by(*PLUS_RECENTS).limit(limit).offset(offset)
            )
        ).all()

        return ScrutinListResponse(
            total=total,
            items=[
                ScrutinListItem(
                    id=s.id,
                    numero=s.numero,
                    titre=s.titre,
                    date_seance=s.date_seance,
                    sort=s.sort,
                    nombre_votants=s.nombre_votants,
                    nombre_pours=s.nombre_pours,
                    nombre_contres=s.nombre_contres,
                    nombre_abstentions=s.nombre_abstentions,
                    dossier_ref=s.dossier_ref,
                    dossier_libelle=s.dossier_libelle,
                    position=position,
                )
                for s, position in rows
            ],
        )

    # Pas de filtre depute_id : liste générale
    base_q = select(Scrutin)
    if q:
        base_q = base_q.where(Scrutin.titre.ilike(f"%{q}%"))
    if dossier_ref:
        base_q = base_q.where(Scrutin.dossier_ref == dossier_ref)

    total = (
        await session.execute(select(func.count()).select_from(base_q.subquery()))
    ).scalar_one()

    scrutins = (
        (
            await session.execute(
                base_q.order_by(*PLUS_RECENTS).limit(limit).offset(offset)
            )
        )
        .scalars()
        .all()
    )

    return ScrutinListResponse(
        total=total,
        items=[
            ScrutinListItem(
                id=s.id,
                numero=s.numero,
                titre=s.titre,
                date_seance=s.date_seance,
                sort=s.sort,
                nombre_votants=s.nombre_votants,
                nombre_pours=s.nombre_pours,
                nombre_contres=s.nombre_contres,
                nombre_abstentions=s.nombre_abstentions,
                dossier_ref=s.dossier_ref,
                dossier_libelle=s.dossier_libelle,
            )
            for s in scrutins
        ],
    )


@router.get("/{scrutin_id}", response_model=ScrutinDetail)
async def get_scrutin(
    scrutin_id: str,
    session: AsyncSession = Depends(get_session),
) -> ScrutinDetail:
    result = (
        await session.execute(
            select(Scrutin, Amendement.expose_sommaire)
            .outerjoin(Amendement, Scrutin.ref_amendement == Amendement.id)
            .where(Scrutin.id == scrutin_id)
        )
    ).one_or_none()
    if result is None:
        raise HTTPException(status_code=404, detail="Scrutin introuvable")
    scrutin, expose_sommaire = result

    # Les députés qui ont voté, plus ceux qui siégeaient ce jour-là sans voter. Se
    # limiter aux députés actuels fausserait les anciens scrutins : il y manquerait
    # les votes de ceux qui sont partis, et leurs successeurs y seraient "absents".
    votes_stmt = (
        select(Depute, Organe, VoteDepute.position)
        .outerjoin(
            VoteDepute,
            (VoteDepute.depute_id == Depute.id) & (VoteDepute.scrutin_id == scrutin_id),
        )
        .outerjoin(
            Organe, func.coalesce(VoteDepute.groupe_id, Depute.groupe_id) == Organe.id
        )
        .where(or_(VoteDepute.position.is_not(None), en_poste(scrutin.date_seance)))
        .order_by(Depute.place_hemicycle)
    )
    motion = (scrutin.type_vote or "").lower() == MOTION_DE_CENSURE
    sans_vote = "sansVote" if motion else "absent"
    votes_rows = (await session.execute(votes_stmt)).all()

    return ScrutinDetail(
        id=scrutin.id,
        numero=scrutin.numero,
        titre=scrutin.titre,
        date_seance=scrutin.date_seance,
        type_vote=scrutin.type_vote,
        sort=scrutin.sort,
        nombre_votants=scrutin.nombre_votants,
        nombre_pours=scrutin.nombre_pours,
        nombre_contres=scrutin.nombre_contres,
        nombre_abstentions=scrutin.nombre_abstentions,
        url_an=scrutin.url_an,
        expose_sommaire=expose_sommaire,
        dossier_ref=scrutin.dossier_ref,
        dossier_libelle=scrutin.dossier_libelle,
        legislature=scrutin.legislature,
        votes=[
            VoteDeputeItem(
                depute_id=depute.id,
                nom=depute.nom,
                url_photo=depute.url_photo,
                groupe_id=organe.id if organe else None,
                groupe_sigle=organe.sigle if organe else None,
                groupe_couleur=organe.couleur if organe else None,
                place_hemicycle=depute.place_hemicycle,
                position=position if position is not None else sans_vote,
            )
            for depute, organe, position in votes_rows
        ],
    )
