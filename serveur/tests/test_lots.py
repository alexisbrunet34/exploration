"""Tests des lots : administration, envoi, reprise, analyse, conseil."""

import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from serveur.app import Config, create_app
from serveur.comptes import Comptes
from serveur.lots import conseil

MDP = "tortue-violette-escalier"


def _decision(cid, decision):
    return {"id": cid, "patient": cid, "groupe": "ajustement", "statut": "ok",
            "decision": decision, "motif": "décision Jev", "sur_le_site": True,
            "confiance": 0.9, "alertes_automatiques": [],
            "jev_appels": [{"choix": decision, "confiance": 0.9}]}


def archive(decisions: dict, extra=None, sans=()) -> bytes:
    """lot.zip comme celui de controle_scan_jev.py --export."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        if "site/lot.json" not in sans:
            z.writestr("site/lot.json", json.dumps({"version": 1, "date": "2026-12-01",
                       "cas": [{"id": c, "vues": [{"nom": "occlusale_travail", "fichier": "vues/occlusale_travail.jpg", "description": "Vue occlusale"}],
                                "modeles": []} for c in decisions]}))
        for c in decisions:
            z.writestr(f"site/cas/{c}/vues/occlusale_travail.jpg", b"jpg")
        if "prive/decisions_jev.json" not in sans:
            z.writestr("prive/decisions_jev.json", json.dumps({
                "version": 1, "date": "2026-12-01", "version_prompt": "v2",
                "seuil_confiance": 0.5,
                "cas": [_decision(c, d) for c, d in decisions.items()]}))
        for nom, contenu in (extra or {}).items():
            z.writestr(nom, contenu)
    return buf.getvalue()


@pytest.fixture
def config(tmp_path):
    return Config(donnees=str(tmp_path / "donnees"), lot=str(tmp_path / "absent"),
                  cookie_secure=False, admins=("alexis",))


def _client(config, nom):
    comptes = Comptes(config.chemin_comptes)
    for n in ("ludo", "alexis"):
        if n not in comptes.lire():
            comptes.definir(n, MDP)
    c = TestClient(create_app(config))
    assert c.post("/connexion", data={"nom": nom, "mdp": MDP},
                  follow_redirects=False).status_code == 303
    return c


@pytest.fixture
def admin(config):
    return _client(config, "alexis")


@pytest.fixture
def ludo(config, admin):
    return _client(config, "ludo")


def envoyer(client, data, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    return client.post(f"/admin/lots?{q}", content=data,
                       headers={"Content-Type": "application/zip"})


def repondre(client, cas_id, decision, **kw):
    r = client.post("/api/reponses", json={"cas_id": cas_id, "decision": decision,
                                           "duree_ms": 9000} | kw)
    assert r.status_code == 200, r.text
    return r.json()["id"]


LOT_A = {"a1": "CONFORME_PRODUCTION", "a2": "NON_CONFORME", "a3": "NON_CONFORME"}


# --- accès -----------------------------------------------------------------

def test_admin_reserve(ludo, admin):
    assert ludo.get("/admin").status_code == 403
    assert envoyer(ludo, archive(LOT_A)).status_code == 403
    r = admin.get("/admin")
    assert r.status_code == 200 and "Aucun lot" in r.text
    assert "le nombre de cas est libre" in r.text and "palier" not in r.text.lower()
    assert ludo.get("/api/moi").json() == {"compte": "ludo", "admin": False}
    assert admin.get("/api/moi").json()["admin"] is True


def test_origine_verifiee(admin):
    r = admin.post("/admin/lots", content=archive(LOT_A),
                   headers={"Content-Type": "application/zip",
                            "Origin": "https://ailleurs.example"})
    assert r.status_code == 403


# --- envoi -----------------------------------------------------------------

@pytest.mark.parametrize("donnees, attendu", [
    (b"pas un zip", "zip valide"),
    (archive(LOT_A, extra={"site/../../evil.txt": "x"}), "entrée inattendue"),
    (archive(LOT_A, extra={"autre/fichier.txt": "x"}), "entrée inattendue"),
    (archive(LOT_A, sans=("prive/decisions_jev.json",)), "decisions_jev.json manque"),
    (archive({}), "aucun cas"),
])
def test_archive_refusee(admin, config, donnees, attendu):
    r = envoyer(admin, donnees)
    assert r.status_code == 422 and attendu in r.json()["erreur"]
    assert admin.app.state.base.lot_actif() is None


def test_envoi_et_fichiers_servis(admin, ludo):
    r = envoyer(admin, archive(LOT_A))
    assert r.status_code == 200
    assert r.json()["numero"] == 1 and r.json()["nb_cas"] == 3
    assert r.json()["avertissements"] == []

    etat = ludo.get("/api/validation").json()
    assert etat["lot"]["numero"] == 1
    assert [c["id"] for c in etat["lot"]["cas"]] == ["a1", "a2", "a3"]
    assert ludo.get("/lot/1/cas/a1/vues/occlusale_travail.jpg").content == b"jpg"
    # Les décisions du script ne sont jamais servies
    for url in ("/lot/1/../prive/decisions_jev.json", "/lot/1/prive/decisions_jev.json",
                "/lot/1/%2e%2e/prive/decisions_jev.json", "/lot/../lots/1/prive/decisions_jev.json"):
        assert ludo.get(url).status_code == 404, url


def test_lot_en_cours_a_confirmer(admin, ludo):
    envoyer(admin, archive(LOT_A))
    # Pas encore commencé : remplacé sans confirmation
    assert envoyer(admin, archive(LOT_A)).status_code == 200
    repondre(ludo, "a1", "conforme")
    r = envoyer(admin, archive({"b1": "NON_CONFORME"}))
    assert r.status_code == 409 and "confirme" in r.json()["erreur"]
    r = envoyer(admin, archive({"b1": "NON_CONFORME"}), remplacer="true")
    assert r.status_code == 200 and r.json()["numero"] == 3
    statuts = {l["numero"]: l["statut"] for l in admin.app.state.base.lots()}
    assert statuts == {1: "abandonne", 2: "abandonne", 3: "en_cours"}


# --- reprise ---------------------------------------------------------------

def test_reprise_par_lot(admin, ludo):
    envoyer(admin, archive(LOT_A))
    repondre(ludo, "a1", "conforme")
    # Rechargement de la page : la réponse est là, la page reprend à a2
    assert set(ludo.get("/api/validation").json()["reponses"]) == {"a1"}

    # Nouveau lot avec un cas du même nom : à juger à nouveau
    envoyer(admin, archive({"a1": "NON_CONFORME", "b2": "NON_CONFORME"}), remplacer=1)
    etat = ludo.get("/api/validation").json()
    assert etat["lot"]["numero"] == 2 and etat["reponses"] == {}
    rid = repondre(ludo, "a1", "non_conforme")
    # Une réponse restée sur le téléphone pour l'ancien lot y est rattachée
    # et ne remplace pas celle du nouveau lot
    repondre(ludo, "a2", "non_conforme", lot=1)
    base = ludo.app.state.base
    assert {r["cas_id"] for r in base.reponses_valides("ludo", 1)} == {"a1", "a2"}
    assert [r["id"] for r in base.reponses_valides("ludo", 2)] == [rid]
    # Lot inconnu ou cas absent du lot : refusé
    r = ludo.post("/api/reponses", json={"cas_id": "a1", "decision": "conforme", "lot": 9})
    assert r.status_code == 404
    r = ludo.post("/api/reponses", json={"cas_id": "a3", "decision": "conforme"})
    assert r.status_code == 404


def test_migration_ancien_lot(tmp_path):
    """Un export/site copié sur le Pi avant les lots devient le lot n° 1."""
    from serveur.base import Base
    ancien = tmp_path / "site"
    (ancien / "cas" / "x1" / "vues").mkdir(parents=True)
    (ancien / "cas" / "x1" / "vues" / "v.jpg").write_bytes(b"v")
    (ancien / "lot.json").write_text(json.dumps({"cas": [{"id": "x1"}]}))
    donnees = tmp_path / "donnees"
    donnees.mkdir()
    Base(str(donnees / "validation.db")).ajouter_reponse(
        "ludo", "x1", None, "conforme", 1, [], 0, "swipe")

    config = Config(donnees=str(donnees), lot=str(ancien), cookie_secure=False,
                    admins=("alexis",))
    ludo = _client(config, "ludo")
    etat = ludo.get("/api/validation").json()
    assert etat["lot"]["numero"] == 1 and set(etat["reponses"]) == {"x1"}
    assert ludo.get("/lot/1/cas/x1/vues/v.jpg").content == b"v"
    assert ludo.get("/lot/cas/x1/vues/v.jpg").content == b"v"
    # Pas de décisions du script : analyse impossible sur le Pi, expliqué
    admin = _client(config, "alexis")
    assert "analyse sur le PC" in admin.get("/admin").text


# --- analyse ---------------------------------------------------------------

def test_analyse_automatique(admin, ludo):
    envoyer(admin, archive(LOT_A))
    base = admin.app.state.base
    repondre(ludo, "a1", "conforme")
    repondre(ludo, "a2", "non_conforme")
    assert base.lot(1)["analyse_le"] is None and base.lot(1)["statut"] == "en_cours"
    # Une réponse de l'admin (mode test) ne termine pas le lot de Ludo
    repondre(admin, "a3", "non_conforme")
    assert base.lot(1)["statut"] == "en_cours" and base.lot(1)["analyse_le"] is None

    rid = repondre(ludo, "a3", "non_conforme")
    lot = base.lot(1)
    assert lot["statut"] == "termine" and lot["termine_le"]
    r = lot["resultat"]
    assert r["complet"] and r["n"] == 3 and r["accord"] == 1
    assert r["defauts_manques"] == 0 and r["verdict"]["bon"]

    page = admin.get("/admin").text
    assert "Stats bonnes" in page and "passer à un lot plus grand" in page
    rapport = admin.get("/admin/lots/1/analyse.html")
    assert rapport.status_code == 200 and "Accord entre le prothésiste" in rapport.text
    assert "img-src data:" in rapport.headers["content-security-policy"]
    csv = admin.get("/admin/lots/1/cas.csv")
    assert csv.status_code == 200 and "attachment" in csv.headers["content-disposition"]
    assert ludo.get("/admin/lots/1/analyse.html").status_code == 403

    # Annulation : le lot revient en cours ; nouvelle réponse : analyse refaite
    assert ludo.delete(f"/api/reponses/{rid}").status_code == 200
    assert base.lot(1)["statut"] == "en_cours"
    premiere = base.lot(1)["analyse_le"]
    repondre(ludo, "a3", "conforme")          # refus à tort : kappa 0,40
    lot = base.lot(1)
    assert lot["statut"] == "termine" and lot["analyse_le"] > premiere
    assert lot["resultat"]["kappa"] == pytest.approx(0.4)
    assert not lot["resultat"]["verdict"]["bon"]
    assert "kappa 0,40 < 0,60" in lot["resultat"]["verdict"]["raisons"][0]
    page = admin.get("/admin").text
    assert "Stats insuffisantes" in page and "recommence avec un lot de 3 cas" in page

    # Un motif ajouté après coup relance l'analyse
    avant = base.lot(1)["analyse_le"]
    rid = base.reponses_valides("ludo", 1)[-1]["id"]
    assert ludo.patch(f"/api/reponses/{rid}", json={"motifs": [], "commentaire": "ok"}
                      ).status_code == 200
    assert base.lot(1)["analyse_le"] > avant


def test_mode_test_admin(admin, ludo):
    """L'admin teste la page (3D comprise) sans toucher à l'analyse de Ludo."""
    envoyer(admin, archive(LOT_A))
    base = admin.app.state.base
    assert admin.get("/", headers={"accept": "text/html"}).status_code == 200
    etat = admin.get("/api/validation").json()
    assert etat["test"] is True and etat["compte"] == "alexis"
    assert ludo.get("/api/validation").json()["test"] is False
    assert admin.get("/lot/1/cas/a1/vues/occlusale_travail.jpg").status_code == 200
    assert "Tester la page de validation" in admin.get("/admin").text

    # L'admin juge tout le lot, à l'opposé du script : sans effet
    for cas in LOT_A:
        rid = repondre(admin, cas, "conforme", geste="3d", vues_3d=1)
    assert admin.patch(f"/api/reponses/{rid}", json={"motifs": []}).status_code == 200
    lot = base.lot(1)
    assert lot["statut"] == "en_cours" and lot["analyse_le"] is None
    assert admin.app.state.lots.avancement(lot)["faits"] == 0
    # Chacun reprend là où il en est : les réponses ne se mélangent pas
    assert set(admin.get("/api/validation").json()["reponses"]) == set(LOT_A)
    assert ludo.get("/api/validation").json()["reponses"] == {}
    # Ludo ne peut pas toucher aux réponses de l'admin, ni l'inverse
    assert ludo.delete(f"/api/reponses/{rid}").status_code == 404

    # Ludo juge comme le script : l'analyse ne voit que ses réponses
    repondre(ludo, "a1", "conforme")
    repondre(ludo, "a2", "non_conforme")
    repondre(ludo, "a3", "non_conforme")
    r = base.lot(1)["resultat"]
    assert r["n"] == 3 and r["accord"] == 1 and r["verdict"]["bon"]
    # Une réponse de l'admin après coup ne relance pas l'analyse
    avant = base.lot(1)["analyse_le"]
    repondre(admin, "a1", "non_conforme")
    assert base.lot(1)["analyse_le"] == avant


def test_analyse_manuelle_partielle(admin, ludo):
    envoyer(admin, archive(LOT_A))
    r = admin.post("/admin/lots/1/analyse", follow_redirects=False)
    assert r.status_code == 303
    assert "Aucune réponse" in admin.app.state.base.lot(1)["resultat"]["erreur"]
    repondre(ludo, "a1", "conforme")
    admin.post("/admin/lots/1/analyse")
    res = admin.app.state.base.lot(1)["resultat"]
    assert not res["complet"] and res["n"] == 1
    assert "Partiel" in admin.get("/admin").text
    assert admin.post("/admin/lots/7/analyse").status_code == 404


def test_analyse_auto_desactivee(tmp_path):
    config = Config(donnees=str(tmp_path / "d"), lot=str(tmp_path / "x"),
                    cookie_secure=False, admins=("alexis",), analyse_auto=False)
    admin = _client(config, "alexis")
    ludo = _client(config, "ludo")
    envoyer(admin, archive({"a1": "NON_CONFORME"}))
    repondre(ludo, "a1", "non_conforme")
    lot = admin.app.state.base.lot(1)
    assert lot["statut"] == "termine" and lot["analyse_le"] is None


# --- taille libre et conseil ----------------------------------------------

def test_taille_libre(admin, ludo):
    """N'importe quel nombre de cas : 1, 7, 250..."""
    for n in (1, 7, 250):
        cas = {f"c{i}": "NON_CONFORME" for i in range(n)}
        r = envoyer(admin, archive(cas), remplacer=1)
        assert r.status_code == 200 and r.json()["nb_cas"] == n
        assert len(ludo.get("/api/validation").json()["lot"]["cas"]) == n


def test_conseil():
    def lot(n, taille, statut, bon=None, complet=True):
        r = None if bon is None else {"complet": complet, "verdict": {"bon": bon}}
        return {"numero": n, "nb_cas": taille, "statut": statut, "resultat": r}

    assert "libre" in conseil([])
    assert "lot plus grand" in conseil([lot(1, 12, "termine", True)])
    assert "lot de 25 cas" in conseil([lot(2, 25, "termine", False),
                                       lot(1, 12, "termine", True)])
    # Un lot abandonné ne compte pas
    assert "lot plus grand" in conseil([lot(3, 40, "abandonne"),
                                        lot(2, 25, "termine", True)])
    assert "pas encore analysé" in conseil([lot(2, 25, "en_cours")])
    assert "pas encore analysé" in conseil([lot(2, 25, "termine", True, complet=False)])


def test_config_depuis_env(monkeypatch):
    monkeypatch.setenv("VALIDATION_ADMINS", "Alexis, bob")
    monkeypatch.setenv("VALIDATION_KAPPA_MIN", "0.7")
    c = Config.depuis_env()
    assert c.admins == ("alexis", "bob")
    assert c.kappa_min == 0.7 and c.defauts_max == 0 and c.analyse_auto
