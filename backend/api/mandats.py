"""Savoir quels députés siégeaient à une date donnée."""

from datetime import date
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Depute, Mandat

LEGISLATURE_DEBUT = date(2024, 6, 18)

# Seuls les votes favorables à une motion de censure sont recensés (article 49 de la
# Constitution) : ne pas la voter n'est pas une absence.
MOTION_DE_CENSURE = "motion de censure"


def en_poste(jour: Any) -> ColumnElement[bool]:
    """Condition SQL : le député (table deputes) siégeait ce jour-là.

    Sans mandat connu en base, on se rabat sur les colonnes de deputes, pour les seuls
    députés en exercice.
    """
    a_un_mandat = exists().where(Mandat.depute_id == Depute.id)
    mandat_couvre = exists().where(
        Mandat.depute_id == Depute.id,
        Mandat.date_debut <= jour,
        or_(Mandat.date_fin.is_(None), Mandat.date_fin >= jour),
    )
    return or_(
        mandat_couvre,
        and_(
            ~a_un_mandat,
            Depute.actif.is_(True),
            or_(Depute.mandat_debut.is_(None), Depute.mandat_debut <= jour),
        ),
    )


async def periodes(session: AsyncSession, depute: Depute) -> list[tuple[date, date]]:
    """Périodes (début, fin incluse) pendant lesquelles le député a siégé."""
    rows = await session.execute(
        select(Mandat.date_debut, Mandat.date_fin).where(Mandat.depute_id == depute.id)
    )
    mandats = [(debut, fin or date.max) for debut, fin in rows.all()]
    if not mandats and depute.actif:
        mandats = [(depute.mandat_debut or LEGISLATURE_DEBUT, date.max)]
    return mandats
