"""Ouverture temporaire de la base à GitHub Actions (infra/scripts/acces_base.py)."""

import importlib.util
import json
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "infra" / "scripts" / "acces_base.py"
PERSONNE = {"ip": "192.0.2.1/32", "description": "personne"}


class FausseApi(BaseHTTPRequestHandler):
    regles: list[dict] = []
    occupee = 0  # nombre de réponses 409 avant d'accepter

    def _repondre(self) -> None:
        cls = type(self)
        corps = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        code, reponse = 200, {"rules": cls.regles}
        if self.headers["X-Auth-Token"] != "cle":
            code, reponse = 403, {"message": "insufficient permissions"}
        elif "/acls" not in self.path:
            reponse = {"instances": [{"id": "i1", "name": "an577-db"}]}
        elif cls.occupee and self.command != "GET":
            cls.occupee -= 1
            code, reponse = 409, {"type": "transient_state"}
        elif self.command == "POST":
            cls.regles = cls.regles + json.loads(corps)["rules"]
        elif self.command == "DELETE":
            ips = json.loads(corps)["acl_rule_ips"]
            cls.regles = [r for r in cls.regles if r["ip"] not in ips]
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(reponse).encode())

    do_GET = do_POST = do_DELETE = _repondre

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def acces(monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
    serveur = HTTPServer(("127.0.0.1", 0), FausseApi)
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    monkeypatch.setenv("SCW_API_URL", f"http://127.0.0.1:{serveur.server_port}")
    monkeypatch.setenv("SCW_SECRET_KEY", "cle")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/base")
    spec = importlib.util.spec_from_file_location("acces_base", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_ip_publique", lambda: "20.0.0.1")
    monkeypatch.setattr(module, "_repond", lambda hote, port: True)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    FausseApi.regles = [PERSONNE]
    FausseApi.occupee = 0
    yield module
    serveur.shutdown()
    serveur.server_close()


@pytest.mark.parametrize("occupee", [0, 2])
def test_ouvre_puis_referme(acces, occupee: int) -> None:
    FausseApi.occupee = occupee
    acces.ouvrir()
    assert [r["ip"] for r in FausseApi.regles] == ["192.0.2.1/32", "20.0.0.1/32"]
    acces.fermer()
    assert FausseApi.regles == [PERSONNE]


def test_ne_ferme_pas_l_acces_d_un_autre_job(acces) -> None:
    def regle(ip: str, age: timedelta) -> dict:
        date = (datetime.now(timezone.utc) - age).isoformat(timespec="seconds")
        return {"ip": ip, "description": f"github-actions autre-1-job {date}"}

    en_cours = regle("20.0.0.2/32", timedelta(minutes=5))
    oubliee = regle("20.0.0.3/32", timedelta(hours=3))
    manuelle = {"ip": "88.0.0.1/32", "description": "maison"}
    FausseApi.regles = [PERSONNE, en_cours, oubliee, manuelle]
    acces.ouvrir()
    acces.fermer()
    assert FausseApi.regles == [PERSONNE, en_cours, manuelle]


def test_droits_insuffisants(acces, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCW_SECRET_KEY", "autre")
    with pytest.raises(SystemExit, match="insufficient permissions"):
        acces.ouvrir()


def test_base_injoignable(acces, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "postgresql+asyncpg://u:p@ss:w@10.0.0.1:5433/base?ssl=require"
    monkeypatch.setenv("DATABASE_URL", url)
    vus = []
    monkeypatch.setattr(acces, "_repond", lambda h, p: bool(vus.append((h, p))))
    monkeypatch.setattr(acces, "DELAI", 0)
    with pytest.raises(SystemExit, match="injoignable"):
        acces._attendre_connexion()
    assert set(vus) == {("10.0.0.1", 5433)}
