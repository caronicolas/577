"""
Poste les stats de participation aux votes de la semaine précédente sur Bluesky.
Handler Scaleway : handle(event, context)
CRON : lundi 08:00 UTC, puis 08:30 pour rattraper un échec

Variables d'environnement requises :
  DATABASE_URL       — URL PostgreSQL (postgresql+asyncpg://...)
  BSKY_IDENTIFIER    — Handle ou DID du compte (ex : les577.fr)
  BSKY_APP_PASSWORD  — App password Bluesky (pas le mot de passe du compte)
"""

import asyncio
import logging
import os
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote

import httpx
import psycopg

logger = logging.getLogger(__name__)

BSKY_PDS = "https://bsky.social/xrpc"
MAX_POST_LENGTH = 300
URL_PATH = "les577.fr/votes"

MOIS = [
    "",
    "jan.",
    "fév.",
    "mars",
    "avr.",
    "mai",
    "juin",
    "juil.",
    "août",
    "sep.",
    "oct.",
    "nov.",
    "déc.",
]


# ---------------------------------------------------------------------------
# Connexion DB
# ---------------------------------------------------------------------------


def _get_conn_params() -> dict:
    url = os.environ["DATABASE_URL"]
    url = url.split("://", 1)[1]
    at = url.rfind("@")
    userinfo = url[:at]
    hostinfo = url[at + 1 :]
    if ":" in userinfo:
        user, password = userinfo.split(":", 1)
    else:
        user, password = userinfo, ""
    slash = hostinfo.find("/")
    if slash >= 0:
        hostport, dbname_raw = hostinfo[:slash], hostinfo[slash + 1 :]
    else:
        hostport, dbname_raw = hostinfo, ""
    dbname = dbname_raw.split("?", 1)[0]
    if ":" in hostport:
        colon = hostport.rfind(":")
        host, port = hostport[:colon], int(hostport[colon + 1 :])
    else:
        host, port = hostport, 5432
    return {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": unquote(user),
        "password": unquote(password),
    }


# ---------------------------------------------------------------------------
# Calcul des stats
# ---------------------------------------------------------------------------


def _semaine_precedente() -> tuple[date, date]:
    """Retourne (lundi, dimanche) de la semaine précédente."""
    today = date.today()
    lundi_cette_semaine = today - timedelta(days=today.weekday())
    lundi = lundi_cette_semaine - timedelta(weeks=1)
    dimanche = lundi_cette_semaine - timedelta(days=1)
    return lundi, dimanche


# Pour chaque scrutin, part des députés du groupe en poste ce jour-là qui ont voté pour,
# contre ou se sont abstenus. Les absents n'ont pas de ligne dans votes_deputes : il
# faut partir des députés en poste, pas des votes. Sont exclus les non-votants
# (président de séance, ministres) et les motions de censure, où seuls les votes
# favorables sont recensés. Groupes d'au moins 10 députés.
_PARTICIPATION = """
    SELECT
        o.sigle,
        COUNT(*) FILTER (WHERE vd.position IN ('pour', 'contre', 'abstention')) * 100.0
            / NULLIF(COUNT(*) FILTER (WHERE vd.position IS DISTINCT FROM 'nonVotant'),
                     0) AS taux,
        COUNT(DISTINCT d.id) AS nb_membres
    FROM scrutins s
    JOIN mandats m
      ON m.date_debut <= s.date_seance
     AND (m.date_fin IS NULL OR m.date_fin >= s.date_seance)
    JOIN deputes d ON d.id = m.depute_id
    LEFT JOIN votes_deputes vd ON vd.scrutin_id = s.id AND vd.depute_id = d.id
    JOIN organes o ON o.id = COALESCE(vd.groupe_id, d.groupe_id)
    WHERE s.date_seance BETWEEN %(debut)s AND %(fin)s
      AND LOWER(COALESCE(s.type_vote, '')) <> 'motion de censure'
    GROUP BY o.id, o.sigle
    HAVING COUNT(DISTINCT d.id) >= 10
    ORDER BY taux DESC NULLS LAST, o.sigle
"""


async def _get_stats(lundi: date, dimanche: date) -> tuple[int, list[dict]]:
    """Retourne (nb_scrutins, participation_par_groupe)."""
    conn_params = _get_conn_params()
    async with await psycopg.AsyncConnection.connect(**conn_params) as conn:
        # Nombre de scrutins de la semaine
        row = await (
            await conn.execute(
                "SELECT COUNT(*) FROM scrutins"
                " WHERE date_seance >= %s AND date_seance <= %s",
                (lundi, dimanche),
            )
        ).fetchone()
        nb_scrutins = row[0] if row else 0

        if nb_scrutins == 0:
            return 0, []

        rows = await (
            await conn.execute(_PARTICIPATION, {"debut": lundi, "fin": dimanche})
        ).fetchall()

    groupes = [
        {"sigle": r[0], "taux": round(r[1]), "nb_membres": int(r[2])}
        for r in rows
        if r[1] is not None
    ]
    return nb_scrutins, groupes


# ---------------------------------------------------------------------------
# Formatage
# ---------------------------------------------------------------------------

MEDAILLES = ["🥇", "🥈", "🥉"]


def _formate_date(d: date) -> str:
    return f"{d.day} {MOIS[d.month]}"


def _formate_post(
    lundi: date, dimanche: date, nb_scrutins: int, groupes: list[dict]
) -> str:
    """
    Exemple :
    📊 Semaine du 21 avr. — 8 votes

    Participation moyenne par vote :
    🥇 RN : 41%
    🥈 EPR : 38%
    🥉 SOC : 34%
    ⬇️ LIOT : 18%

    👉 les577.fr/votes
    """
    vote_label = "vote" if nb_scrutins == 1 else "votes"
    header = (
        f"📊 Semaine du {_formate_date(lundi)}"
        f" au {_formate_date(dimanche)} — {nb_scrutins} {vote_label}"
    )
    footer = f"👉 {URL_PATH}"

    lines = ["Participation moyenne par vote :"]
    if len(groupes) >= 2:
        # Top 3 + dernier
        top = groupes[: min(3, len(groupes) - 1)]
        bottom = groupes[-1]
        for i, g in enumerate(top):
            medal = MEDAILLES[i] if i < len(MEDAILLES) else "▪️"
            lines.append(f"{medal} {g['sigle']} : {g['taux']}%")
        if bottom["sigle"] not in {g["sigle"] for g in top}:
            lines.append(f"⬇️ {bottom['sigle']} : {bottom['taux']}%")
    else:
        for g in groupes:
            lines.append(f"▪️ {g['sigle']} : {g['taux']}%")

    body = "\n".join(lines)
    return f"{header}\n\n{body}\n\n{footer}"


# ---------------------------------------------------------------------------
# Bluesky AT Protocol
# ---------------------------------------------------------------------------


async def _create_session(client: httpx.AsyncClient) -> dict:
    r = await client.post(
        f"{BSKY_PDS}/com.atproto.server.createSession",
        json={
            "identifier": os.environ["BSKY_IDENTIFIER"],
            "password": os.environ["BSKY_APP_PASSWORD"],
        },
        timeout=15,
    )
    if not r.is_success:
        logger.error("Connexion Bluesky refusée %s : %s", r.status_code, r.text)
        r.raise_for_status()
    return r.json()


def _build_facets(text: str) -> list[dict]:
    text_bytes = text.encode("utf-8")
    start = text_bytes.find(URL_PATH.encode("utf-8"))
    if start < 0:
        return []
    return [
        {
            "$type": "app.bsky.richtext.facet",
            "index": {
                "byteStart": start,
                "byteEnd": start + len(URL_PATH.encode("utf-8")),
            },
            "features": [
                {
                    "$type": "app.bsky.richtext.facet#link",
                    "uri": f"https://{URL_PATH}",
                }
            ],
        }
    ]


async def _create_record(client: httpx.AsyncClient, session: dict, text: str) -> dict:
    repo = session["did"]
    token = session["accessJwt"]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    record: dict = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "createdAt": now,
        "langs": ["fr"],
    }
    facets = _build_facets(text)
    if facets:
        record["facets"] = facets

    r = await client.post(
        f"{BSKY_PDS}/com.atproto.repo.createRecord",
        headers={"Authorization": f"Bearer {token}"},
        json={"repo": repo, "collection": "app.bsky.feed.post", "record": record},
        timeout=15,
    )
    if not r.is_success:
        logger.error("Bluesky createRecord error %s : %s", r.status_code, r.text)
        r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Suivi des publications : relancer la fonction ne publie jamais deux fois
# ---------------------------------------------------------------------------


async def _deja_publie(conn: psycopg.AsyncConnection, cle: str) -> bool:
    row = await conn.execute("SELECT 1 FROM posts_bluesky WHERE cle = %s", (cle,))
    return await row.fetchone() is not None


async def _enregistrer(conn: psycopg.AsyncConnection, cle: str, ref: dict) -> None:
    await conn.execute(
        "INSERT INTO posts_bluesky (cle, uri, cid) VALUES (%s, %s, %s)",
        (cle, ref["uri"], ref["cid"]),
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _main() -> dict:
    lundi, dimanche = _semaine_precedente()
    logger.info("Stats semaine du %s au %s", lundi, dimanche)

    nb_scrutins, groupes = await _get_stats(lundi, dimanche)

    if nb_scrutins == 0:
        logger.info("Aucun scrutin la semaine précédente, rien à poster.")
        return {"status": "skipped", "reason": "no_scrutins"}

    if not groupes:
        logger.info("Aucun taux de participation calculable, rien à poster.")
        return {"status": "skipped", "reason": "no_stats"}

    text = _formate_post(lundi, dimanche, nb_scrutins, groupes)
    logger.info("Post (%d chars) : %s", len(text), text[:80].replace("\n", " "))

    cle = f"stats-hebdo:{lundi}"
    async with await psycopg.AsyncConnection.connect(
        **_get_conn_params(), autocommit=True
    ) as conn:
        if await _deja_publie(conn, cle):
            logger.info("Stats de la semaine déjà publiées.")
            return {"status": "skipped", "reason": "already_posted"}

        # En cas d'erreur, l'exception remonte pour que Scaleway signale l'échec
        async with httpx.AsyncClient() as client:
            session = await _create_session(client)
            logger.info("Session Bluesky créée pour %s", session.get("handle"))
            result = await _create_record(client, session, text)
            await _enregistrer(conn, cle, result)
            logger.info("Publié : %s", result.get("uri"))

    return {"status": "ok", "nb_scrutins": nb_scrutins, "nb_groupes": len(groupes)}


def handle(event: dict, context: object) -> dict:
    """Point d'entrée Scaleway Serverless Functions."""
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(_main())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main())
