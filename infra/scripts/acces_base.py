"""Ouvre l'adresse publique de la base au runner GitHub en cours, puis la referme.

La base n'accepte aucune connexion par son adresse publique. GitHub Actions en a
pourtant besoin, pour les migrations et les imports manuels : ce script autorise l'IP
du runner le temps du job.

    python acces_base.py ouvrir   # avant la première connexion
    python acces_base.py fermer   # en dernier, avec « if: always() »

Variables : SCW_SECRET_KEY, et DATABASE_URL pour « ouvrir » (vérifie la connexion).
Une règle oubliée (job interrompu) est supprimée au passage suivant, après 2 heures.
"""

import ipaddress
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = os.environ.get("SCW_API_URL", "https://api.scaleway.com")
INSTANCES = f"{API}/rdb/v1/regions/fr-par/instances"
NOM_INSTANCE = "an577-db"
SERVICES_IP = ("https://checkip.amazonaws.com", "https://api.ipify.org")
DUREE_MAX = timedelta(hours=2)
DELAI = 120  # secondes : attente maximale de l'API, puis de la connexion
MARQUE = re.compile(r"^github-actions (\S+) (\S+)$")


def _api(methode: str, url: str, corps: dict | None = None) -> dict:
    """Appelle l'API Scaleway, en patientant si l'instance est occupée (409)."""
    limite = time.monotonic() + DELAI
    while True:
        requete = urllib.request.Request(
            url,
            method=methode,
            data=json.dumps(corps).encode() if corps is not None else None,
            headers={
                "X-Auth-Token": os.environ["SCW_SECRET_KEY"],
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(requete, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code not in (409, 429, 502, 503) or time.monotonic() > limite:
                detail = e.read().decode(errors="replace")[:300]
                raise SystemExit(f"API Scaleway : erreur {e.code} — {detail}") from None
        time.sleep(3)


def _regles_url() -> str:
    reponse = _api("GET", f"{INSTANCES}?name={NOM_INSTANCE}")
    ids = [i["id"] for i in reponse["instances"] if i["name"] == NOM_INSTANCE]
    if len(ids) != 1:
        raise SystemExit(f"Instance {NOM_INSTANCE} introuvable")
    return f"{INSTANCES}/{ids[0]}/acls"


def _job() -> str:
    """Identifie le job : deux jobs en parallèle ne doivent pas se fermer l'accès."""
    cles = ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB")
    return "-".join(os.environ.get(c, "local") for c in cles)


def _ip_publique() -> str:
    for service in SERVICES_IP:
        try:
            with urllib.request.urlopen(service, timeout=10) as r:
                return str(ipaddress.IPv4Address(r.read().decode().strip()))
        except (OSError, ValueError):
            continue
    raise SystemExit("Impossible de connaître l'IP publique du runner")


def _supprimer(url: str, *, job: str | None) -> None:
    """Supprime les règles de ce job, et celles oubliées depuis plus de 2 heures."""
    perime = datetime.now(timezone.utc) - DUREE_MAX
    ips = []
    for regle in _api("GET", f"{url}?page_size=100")["rules"]:
        marque = MARQUE.match(regle.get("description") or "")
        if marque and (marque[1] == job or datetime.fromisoformat(marque[2]) < perime):
            ips.append(regle["ip"])
    if ips:
        _api("DELETE", url, {"acl_rule_ips": ips})
    print(f"{len(ips)} accès temporaire(s) supprimé(s)")


def _repond(hote: str, port: int) -> bool:
    """Vrai si PostgreSQL répond à une demande SSL (aucun identifiant envoyé)."""
    try:
        with socket.create_connection((hote, port), timeout=5) as s:
            s.sendall(struct.pack("!ii", 8, 80877103))
            return s.recv(1) in (b"S", b"N")
    except OSError:
        return False


def _attendre_connexion() -> None:
    adresse = os.environ["DATABASE_URL"].rsplit("@", 1)[1].split("/")[0]
    hote, _, port = adresse.partition(":")
    limite = time.monotonic() + DELAI
    while not _repond(hote, int(port or 5432)):
        if time.monotonic() > limite:
            raise SystemExit("La base reste injoignable après ouverture")
        time.sleep(3)


def ouvrir() -> None:
    url = _regles_url()
    _supprimer(url, job=None)
    maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
    regle = {
        "ip": f"{_ip_publique()}/32",
        "description": f"github-actions {_job()} {maintenant}",
    }
    _api("POST", url, {"rules": [regle]})
    _attendre_connexion()
    print("Accès à la base ouvert pour ce job")


def fermer() -> None:
    _supprimer(_regles_url(), job=_job())


if __name__ == "__main__":
    actions = {"ouvrir": ouvrir, "fermer": fermer}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        raise SystemExit("Usage : acces_base.py ouvrir|fermer")
    actions[sys.argv[1]]()
