"""Tests du serveur de validation : comptes, connexion, protection."""

import json
import os

import pytest
from fastapi.testclient import TestClient

from serveur import __main__ as cli
from serveur.app import (COOKIE, ECHECS_MAX_COMPTE, ECHECS_MAX_IP, Config,
                         create_app)
from serveur.comptes import Comptes, generer_phrase, hacher, verifier

MDP = "tortue-violette-escalier"


@pytest.fixture
def config(tmp_path):
    lot = tmp_path / "lot"
    (lot / "cas" / "cas_a" / "vues").mkdir(parents=True)
    (lot / "cas" / "cas_a" / "vues" / "occlusale_travail.jpg").write_bytes(b"jpg")
    (lot / "lot.json").write_text(json.dumps({"version": 1, "cas": [
        {"id": "cas_a", "vues": [{"fichier": "vues/occlusale_travail.jpg"}],
         "modeles": []}]}))
    (tmp_path / "secret.txt").write_text("hors du lot")
    return Config(donnees=str(tmp_path / "donnees"), lot=str(lot),
                  cookie_secure=False)


@pytest.fixture
def client(config):
    Comptes(config.chemin_comptes).definir("ludo", MDP)
    return TestClient(create_app(config))


def _connecter(client, nom="ludo", mdp=MDP):
    return client.post("/connexion", data={"nom": nom, "mdp": mdp},
                       follow_redirects=False)


# --- comptes --------------------------------------------------------------

def test_empreinte():
    h = hacher(MDP)
    assert MDP not in h and verifier(MDP, h)
    assert not verifier("autre-mot-de-passe", h)
    assert hacher(MDP) != h  # sel aléatoire
    assert not verifier(MDP, "n'importe quoi")


def test_fichier_comptes_sans_mot_de_passe(config):
    Comptes(config.chemin_comptes).definir("ludo", MDP)
    texte = open(config.chemin_comptes).read()
    assert MDP not in texte
    assert oct(os.stat(config.chemin_comptes).st_mode)[-3:] == "600"


def test_regles_comptes(config):
    comptes = Comptes(config.chemin_comptes)
    with pytest.raises(ValueError):
        comptes.definir("ludo", "court")
    with pytest.raises(ValueError):
        comptes.definir("Nom Invalide", MDP)


def test_phrase_generee():
    phrase = generer_phrase()
    assert len(phrase.split("-")) == 5 and phrase != generer_phrase()


# --- connexion ------------------------------------------------------------

def test_pages_protegees(client):
    for url in ("/", "/api/lot", "/api/moi", "/lot/lot.json",
                "/lot/cas/cas_a/vues/occlusale_travail.jpg", "/inexistant"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 401, url
    r = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/connexion")
    assert client.get("/sante").text == "ok"


def test_connexion_et_acces(client):
    r = _connecter(client)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert client.get("/api/moi").json()["compte"] == "ludo"
    assert client.get("/api/lot").json()["cas"][0]["id"] == "cas_a"
    assert client.get("/lot/cas/cas_a/vues/occlusale_travail.jpg").content == b"jpg"
    assert "/static/app.js" in client.get("/").text


def test_cookie_secure_par_defaut(config):
    config.cookie_secure = True
    Comptes(config.chemin_comptes).definir("ludo", MDP)
    r = _connecter(TestClient(create_app(config)))
    assert "secure" in r.headers["set-cookie"].lower()


def test_mauvais_mot_de_passe(client):
    r = _connecter(client, mdp="faux-mot-de-passe")
    assert r.status_code == 401 and COOKIE not in r.cookies
    r2 = _connecter(client, nom="inconnu", mdp="faux-mot-de-passe")
    assert r2.status_code == 401
    # Même message : on ne révèle pas quels comptes existent
    assert "incorrect" in r.text and "incorrect" in r2.text


def test_pas_de_sortie_du_lot(client):
    _connecter(client)
    for url in ("/lot/../secret.txt", "/lot/..%2Fsecret.txt",
                "/lot/%2e%2e/secret.txt", "/lot/cas/../../secret.txt"):
        r = client.get(url)
        assert r.status_code == 404 and "hors du lot" not in r.text, url


def test_blocage_par_compte(client):
    for _ in range(ECHECS_MAX_COMPTE):
        _connecter(client, mdp="faux-mot-de-passe")
    r = _connecter(client)  # bon mot de passe, mais compte bloqué
    assert r.status_code == 429 and "Trop de tentatives" in r.text


def test_blocage_par_ip(config):
    config.entete_ip = "CF-Connecting-IP"
    Comptes(config.chemin_comptes).definir("ludo", MDP)
    client = TestClient(create_app(config))
    for k in range(ECHECS_MAX_IP):
        client.post("/connexion", data={"nom": f"robot{k}", "mdp": "x" * 12},
                    headers={"CF-Connecting-IP": "203.0.113.9"})
    bloque = client.post("/connexion", data={"nom": "ludo", "mdp": MDP},
                         headers={"CF-Connecting-IP": "203.0.113.9"},
                         follow_redirects=False)
    assert bloque.status_code == 429
    ailleurs = client.post("/connexion", data={"nom": "ludo", "mdp": MDP},
                           headers={"CF-Connecting-IP": "198.51.100.7"},
                           follow_redirects=False)
    assert ailleurs.status_code == 303


def test_redirection_interne_seulement(client):
    r = client.post("/connexion", data={"nom": "ludo", "mdp": MDP,
                                        "suite": "//exemple.com"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"


def test_deconnexion(client):
    _connecter(client)
    client.post("/deconnexion")
    assert client.get("/api/moi").status_code == 401


# --- commandes ------------------------------------------------------------

def _env(monkeypatch, config):
    monkeypatch.setenv("VALIDATION_DONNEES", config.donnees)
    monkeypatch.setenv("VALIDATION_LOT", config.lot)


def test_commande_change_mot_de_passe(client, config, monkeypatch):
    _env(monkeypatch, config)
    _connecter(client)
    nouveau = iter(["nouveau-mot-de-passe"] * 2)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(nouveau))
    cli.main(["compte", "ludo"])
    # L'ancienne session est fermée, le nouveau mot de passe fonctionne
    assert client.get("/api/moi").status_code == 401
    assert _connecter(client, mdp=MDP).status_code == 401
    assert _connecter(client, mdp="nouveau-mot-de-passe").status_code == 303


def test_commande_generer_et_supprimer(client, config, monkeypatch, capsys):
    _env(monkeypatch, config)
    cli.main(["compte", "alexis", "--generer"])
    phrase = capsys.readouterr().out.strip().splitlines()[-1].strip()
    assert _connecter(client, "alexis", phrase).status_code == 303
    cli.main(["compte", "alexis", "--supprimer"])
    assert client.get("/api/moi").status_code == 401
    assert _connecter(client, "alexis", phrase).status_code == 401


def test_identifiant_sans_majuscules(client, config, monkeypatch):
    _env(monkeypatch, config)
    mdp = iter(["mot-de-passe-de-test"] * 2)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(mdp))
    cli.main(["compte", "Ludo"])  # enregistré en minuscules
    assert "ludo" in Comptes(config.chemin_comptes).lire()
    r = _connecter(client, nom="Ludo", mdp="mot-de-passe-de-test")
    assert r.status_code == 303
    assert client.get("/api/moi").json()["compte"] == "ludo"


# --- validation -----------------------------------------------------------

def _repondre(client, cas_id="cas_a", decision="non_conforme", **kw):
    return client.post("/api/reponses", json={
        "cas_id": cas_id, "decision": decision, "duree_ms": 4200,
        "vues_vues": ["occlusale_travail"], "zooms": 1, "geste": "swipe"} | kw)


def test_page_validation(client):
    _connecter(client)
    r = client.get("/")
    assert r.status_code == 200 and "/static/app.js" in r.text
    assert client.get("/static/app.js").status_code == 200
    etat = client.get("/api/validation").json()
    assert etat["compte"] == "ludo" and etat["reponses"] == {}
    assert etat["lot"]["cas"][0]["id"] == "cas_a"
    assert {m["id"] for m in etat["motifs"]["non_conforme"]} >= {"trou_dent", "autre"}


def test_static_protege(client):
    assert client.get("/static/app.js").status_code == 401


def test_cycle_reponse(client, config):
    _connecter(client)
    r = _repondre(client)
    assert r.status_code == 200
    rid = r.json()["id"]
    assert client.get("/api/validation").json()["reponses"] == {
        "cas_a": {"id": rid, "decision": "non_conforme"}}

    assert client.patch(f"/api/reponses/{rid}", json={
        "motifs": ["trou_dent"], "commentaire": " trou en 26 "}).status_code == 200
    rep = client.app.state.base.reponses_valides("ludo")[0]
    assert rep["motifs"] == ["trou_dent"] and rep["commentaire"] == "trou en 26"
    assert rep["duree_ms"] == 4200 and rep["vues_vues"] == ["occlusale_travail"]

    assert client.delete(f"/api/reponses/{rid}").status_code == 200
    assert client.get("/api/validation").json()["reponses"] == {}
    # Annuler deux fois ne fait rien
    assert client.delete(f"/api/reponses/{rid}").status_code == 404


def test_nouvelle_reponse_remplace_ancienne(client):
    _connecter(client)
    _repondre(client, decision="conforme")
    rid = _repondre(client, decision="impossible").json()["id"]
    valides = client.app.state.base.reponses_valides("ludo")
    assert [(r["id"], r["decision"]) for r in valides] == [(rid, "impossible")]


def test_reponses_invalides(client):
    _connecter(client)
    assert _repondre(client, cas_id="inconnu").status_code == 404
    assert _repondre(client, decision="peut_etre").status_code == 422
    rid = _repondre(client).json()["id"]
    assert client.patch(f"/api/reponses/{rid}",
                        json={"motifs": ["invente"]}).status_code == 422
    # Écriture sans JSON refusée (protection contre les formulaires externes)
    r = client.post("/api/reponses", data={"cas_id": "cas_a"})
    assert r.status_code == 415


def test_validation_reservee_au_prothesiste(client, config):
    """Seul le compte de référence (ludo) juge les cas."""
    Comptes(config.chemin_comptes).definir("alexis", MDP)
    Comptes(config.chemin_comptes).definir("bob", MDP)
    _connecter(client)
    rid = _repondre(client).json()["id"]
    aid = _audio(client, rid).json()["id"]
    client.post("/deconnexion")

    _connecter(client, nom="bob")
    assert client.get("/", headers={"accept": "text/html"}).status_code == 403
    for r in (client.get("/api/validation"),
              _repondre(client),
              client.patch(f"/api/reponses/{rid}", json={"motifs": []}),
              client.delete(f"/api/reponses/{rid}"),
              _audio(client, rid),
              client.delete(f"/api/audios/{aid}")):
        assert r.status_code == 403 and "réservée au compte « ludo »" in r.text
    assert client.get("/lot/../donnees/audio/ludo").status_code == 404
    client.post("/deconnexion")

    # Un administrateur arrive sur l'administration, mais a la page de
    # validation en mode test : ses réponses restent sous son compte
    client.app.state.config.admins = ("alexis",)
    r = _connecter(client, nom="alexis")
    assert r.headers["location"] == "/admin"
    assert client.get("/", follow_redirects=False).status_code == 200
    assert client.get("/api/validation").json()["test"] is True
    assert _repondre(client).status_code == 200
    assert client.delete(f"/api/reponses/{rid}").status_code == 404
    assert client.delete(f"/api/audios/{aid}").status_code == 404
    assert len(client.app.state.base.reponses_valides("ludo")) == 1
    assert len(client.app.state.base.reponses_valides("alexis")) == 1


# --- vue 3D ---------------------------------------------------------------

def test_reponse_depuis_la_3d(client):
    _connecter(client)
    rid = _repondre(client, geste="3d", vues_3d=2).json()["id"]
    rep = client.app.state.base.reponses_valides("ludo")[0]
    assert rep["id"] == rid and rep["geste"] == "3d" and rep["vues_3d"] == 2


def test_fichiers_3d_servis(client):
    assert client.get("/static/viewer3d.js").status_code == 401
    _connecter(client)
    for url in ("/static/viewer3d.js", "/static/vendor/three/three-viewer.min.js",
                "/static/vendor/three/draco/draco_decoder.wasm",
                "/static/vendor/three/draco/draco_wasm_wrapper.js"):
        assert client.get(url).status_code == 200, url
    csp = client.get("/").headers["content-security-policy"]
    assert "'wasm-unsafe-eval'" in csp and "worker-src 'self' blob:" in csp


def test_migration_base_existante(tmp_path):
    """Une base créée avant l'ajout de vues_3d reçoit la colonne."""
    import sqlite3

    from serveur.base import Base

    chemin = tmp_path / "validation.db"
    c = sqlite3.connect(chemin)
    c.execute("""CREATE TABLE reponses (id INTEGER PRIMARY KEY AUTOINCREMENT,
        compte TEXT NOT NULL, cas_id TEXT NOT NULL, lot_date TEXT,
        decision TEXT NOT NULL, motifs TEXT NOT NULL DEFAULT '[]',
        commentaire TEXT NOT NULL DEFAULT '', duree_ms INTEGER,
        vues_vues TEXT NOT NULL DEFAULT '[]', zooms INTEGER NOT NULL DEFAULT 0,
        geste TEXT, cree_le REAL NOT NULL, modifiee_le REAL, annulee_le REAL)""")
    c.execute("INSERT INTO reponses (compte, cas_id, decision, cree_le) "
              "VALUES ('ludo', 'cas_a', 'conforme', 0)")
    c.commit()
    c.close()

    base = Base(str(chemin))
    anciennes = base.reponses_valides("ludo")
    assert anciennes[0]["vues_3d"] == 0
    base.ajouter_reponse("ludo", "cas_b", None, "impossible", 10, [], 0, "3d", 1)
    assert [r["vues_3d"] for r in base.reponses_valides("ludo")] == [0, 1]


# --- commentaires vocaux --------------------------------------------------

def _audio(client, rid, data=b"OggS-faux-audio", type_="audio/webm;codecs=opus"):
    return client.post(f"/api/reponses/{rid}/audio?duree_ms=12000", content=data,
                       headers={"Content-Type": type_})


def test_audio_enregistre(client, config):
    _connecter(client)
    rid = _repondre(client).json()["id"]
    r = _audio(client, rid)
    assert r.status_code == 200
    audio = client.app.state.base.audios_du_compte("ludo")[0]
    assert audio["reponse_id"] == rid and audio["duree_ms"] == 12000
    assert audio["type"] == "audio/webm" and audio["fichier"].endswith(".webm")
    chemin = os.path.join(config.donnees, "audio", audio["fichier"])
    assert open(chemin, "rb").read() == b"OggS-faux-audio"
    # Pas de fichier temporaire laissé
    assert not [f for f in os.listdir(os.path.dirname(chemin)) if f.endswith(".part")]

    assert client.delete(f"/api/audios/{r.json()['id']}").status_code == 200
    assert client.app.state.base.audios_du_compte("ludo")[0]["supprime_le"]
    assert os.path.exists(chemin)  # supprimé en base, fichier conservé
    assert client.delete(f"/api/audios/{r.json()['id']}").status_code == 404


def test_audio_iphone(client):
    _connecter(client)
    rid = _repondre(client).json()["id"]
    assert _audio(client, rid, type_="audio/mp4").status_code == 200
    assert client.app.state.base.audios_du_compte("ludo")[0]["fichier"].endswith(".m4a")


def test_audio_refuse(client, config, monkeypatch):
    _connecter(client)
    rid = _repondre(client).json()["id"]
    # Mauvais type, corps vide, réponse inconnue
    assert _audio(client, rid, type_="text/plain").status_code == 415
    assert _audio(client, rid, data=b"").status_code == 422
    assert _audio(client, 9999).status_code == 404
    # Trop gros
    monkeypatch.setattr("serveur.app.AUDIO_TAILLE_MAX", 10)
    assert _audio(client, rid, data=b"x" * 11).status_code == 413
    dossier = os.path.join(config.donnees, "audio", "ludo")
    assert os.listdir(dossier) == []
    # Réponse annulée : plus d'audio possible
    client.delete(f"/api/reponses/{rid}")
    assert _audio(client, rid).status_code == 404


def test_csp_audio(client):
    _connecter(client)
    assert "media-src 'self' blob:" in client.get("/").headers["content-security-policy"]


# --- hors ligne : renvois sans doublon ------------------------------------

CID = "0f8e2c1a-7b6d-4e5f-9a8b-1c2d3e4f5a6b"


def test_creation_idempotente(client):
    _connecter(client)
    r1 = _repondre(client, client_id=CID, horodatage_client=1_700_000_000_000)
    r2 = _repondre(client, client_id=CID, horodatage_client=1_700_000_000_000)
    assert r1.json()["id"] == r2.json()["id"]
    valides = client.app.state.base.reponses_valides("ludo")
    assert len(valides) == 1 and valides[0]["client_id"] == CID
    assert valides[0]["horodatage_client"] == 1_700_000_000_000


def test_routes_par_identifiant_client(client):
    _connecter(client)
    _repondre(client, client_id=CID)
    assert client.patch(f"/api/reponses/{CID}",
                        json={"motifs": ["trou_dent"]}).status_code == 200
    aid = "a1b2c3d4-0000-4000-8000-123456789abc"
    url = f"/api/reponses/{CID}/audio?duree_ms=900&client_id={aid}"
    entetes = {"Content-Type": "audio/webm"}
    a1 = client.post(url, content=b"son", headers=entetes).json()["id"]
    a2 = client.post(url, content=b"son", headers=entetes).json()["id"]
    assert a1 == a2 and len(client.app.state.base.audios_du_compte("ludo")) == 1
    assert client.delete(f"/api/audios/{aid}").status_code == 200
    assert client.delete(f"/api/reponses/{CID}").status_code == 200
    # Renvoi de l'annulation : déjà faite
    assert client.delete(f"/api/reponses/{CID}").status_code == 404
    assert client.app.state.base.reponses_valides("ludo") == []


def test_identifiant_client_invalide(client):
    _connecter(client)
    assert _repondre(client, client_id="court").status_code == 422
    assert _repondre(client, client_id="a b c d e f g h").status_code == 422
    rid = _repondre(client).json()["id"]
    r = client.post(f"/api/reponses/{rid}/audio?client_id=../../x", content=b"son",
                    headers={"Content-Type": "audio/webm"})
    assert r.status_code == 422


def test_identifiant_client_par_compte(config):
    """Le même identifiant client n'ouvre pas la réponse d'un autre compte."""
    from serveur.base import Base
    os.makedirs(config.donnees, exist_ok=True)
    base = Base(config.chemin_base)
    r1 = base.ajouter_reponse("ludo", "cas_a", None, "conforme", 1, [], 0, "swipe",
                              client_id=CID)
    r2 = base.ajouter_reponse("bob", "cas_a", None, "conforme", 1, [], 0, "swipe",
                              client_id=CID)
    assert r1 != r2
    assert base.resoudre("reponses", "bob", CID) == r2
    assert not base.annuler_reponse("bob", r1)


# --- déploiement derrière le tunnel ---------------------------------------

def _echecs_depuis(client, valeur_entete, n):
    for k in range(n):
        client.post("/connexion", data={"nom": f"robot{k}", "mdp": "x" * 12},
                    headers={"X-Forwarded-For": valeur_entete})


def test_adresse_ajoutee_par_le_tunnel(config):
    """La dernière valeur de X-Forwarded-For compte : la première peut être
    inventée par le visiteur pour échapper au blocage."""
    config.entete_ip = "X-Forwarded-For"
    Comptes(config.chemin_comptes).definir("ludo", MDP)
    client = TestClient(create_app(config))
    for k in range(ECHECS_MAX_IP):
        client.post("/connexion", data={"nom": f"robot{k}", "mdp": "x" * 12},
                    headers={"X-Forwarded-For": f"10.0.0.{k}, 203.0.113.9"})
    bloque = client.post("/connexion", data={"nom": "ludo", "mdp": MDP},
                         headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.9"},
                         follow_redirects=False)
    assert bloque.status_code == 429


def test_adresse_inconnue_pas_de_blocage_global(client):
    """Sans adresse fiable, des robots ne peuvent pas bloquer tout le monde."""
    for k in range(ECHECS_MAX_IP + 5):
        client.post("/connexion", data={"nom": f"robot{k}", "mdp": "x" * 12})
    assert _connecter(client).status_code == 303


def test_sauvegarde(client, config, monkeypatch, capsys):
    import tarfile

    _env(monkeypatch, config)
    _connecter(client)
    rid = _repondre(client).json()["id"]
    _audio(client, rid)
    cli.main(["sauvegarder"])
    nom = capsys.readouterr().out.strip().splitlines()[-1]
    chemin = os.path.join(config.donnees, "sauvegardes", nom)
    with tarfile.open(chemin) as tar:
        noms = tar.getnames()
        assert "validation.db" in noms and "comptes.json" in noms
        assert any(n.startswith("audio/ludo/") for n in noms)
        tar.extract("validation.db", path=config.donnees + "/x", filter="data")
    import sqlite3
    c = sqlite3.connect(os.path.join(config.donnees, "x", "validation.db"))
    assert c.execute("SELECT COUNT(*) FROM reponses").fetchone()[0] == 1

    # Rotation : seules les N dernières archives restent
    dossier = os.path.join(config.donnees, "sauvegardes")
    for k in range(3):
        open(os.path.join(dossier, f"validation-2000010{k}-000000.tar.gz"), "w").close()
    cli.main(["sauvegarder", "--garder", "2"])
    restantes = sorted(os.listdir(dossier))
    assert len(restantes) == 2 and nom in restantes



def test_blocage_selon_adresse_de_connexion(config):
    """Sans en-tête : passerelle Docker = adresse inconnue (pas de blocage
    commun à tous), adresse publique = blocage après trop d'échecs."""
    Comptes(config.chemin_comptes).definir("ludo", MDP)
    app = create_app(config)
    for hote, attendu in (("172.20.0.1", 303), ("8.8.8.8", 429)):
        client = TestClient(app, client=(hote, 50000))
        for k in range(ECHECS_MAX_IP):
            client.post("/connexion", data={"nom": f"robot-{hote}-{k}", "mdp": "x" * 12})
        r = client.post("/connexion", data={"nom": "ludo", "mdp": MDP},
                        follow_redirects=False)
        assert r.status_code == attendu, hote


# --- empreinte du scan ----------------------------------------------------

def test_reponse_rattachee_au_scan(client, config):
    """Nouveau scan sous le même nom : l'ancienne réponse ne compte plus et
    le cas est remontré au prothésiste."""
    lot_json = os.path.join(config.lot, "lot.json")
    lot = json.load(open(lot_json))
    lot["cas"][0]["empreinte"] = "scan-1"
    json.dump(lot, open(lot_json, "w"))
    _connecter(client)
    _repondre(client)
    assert client.app.state.base.reponses_valides("ludo")[0]["cas_empreinte"] == "scan-1"
    assert "cas_a" in client.get("/api/validation").json()["reponses"]

    lot["cas"][0]["empreinte"] = "scan-2"
    json.dump(lot, open(lot_json, "w"))
    assert client.get("/api/validation").json()["reponses"] == {}
    # Nouvelle réponse sur le nouveau scan
    _repondre(client, decision="conforme")
    assert client.get("/api/validation").json()["reponses"]["cas_a"]["decision"] == "conforme"
