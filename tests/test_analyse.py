"""Tests de l'analyse de l'accord prothésiste / script."""

import csv
import json
import os
import sys
import types

import pytest

import analyse_accord as aa
from serveur.base import Base


def _decision(cid, decision, groupe="ajustement", choix=None, confiance=0.9,
              stabilite=None, alertes=()):
    choix = choix or decision
    return {
        "id": cid, "patient": cid, "groupe": groupe, "statut": "ok",
        "decision": decision, "motif": "décision Jev", "sur_le_site": True,
        "confiance": confiance, "alertes_automatiques": list(alertes),
        "jev_appels": [{"choix": choix, "confiance": confiance}],
        "stabilite_jev": None if stabilite is None else {"accord": stabilite},
    }


@pytest.fixture
def donnees(tmp_path):
    """Export (décisions de Jev) et archive de réponses comme celle du Pi."""
    export = tmp_path / "export"
    (export / "prive").mkdir(parents=True)
    cas = [
        _decision("c1", "CONFORME_PRODUCTION"),                      # accord
        _decision("c2", "CONFORME_PRODUCTION"),                      # défaut manqué
        _decision("c3", "NON_CONFORME", choix="NON_CONFORME"),       # accord
        _decision("c4", "CONTROLE_HUMAIN", choix="CONFORME_PRODUCTION",
                  confiance=0.3, stabilite=0.67),                    # contrôle en trop
        _decision("t1", "CONFORME_PRODUCTION", groupe="test"),       # défaut manqué (test)
        _decision("t2", "NON_CONFORME", groupe="test"),              # accord
        _decision("e1", "ERREUR"),                                   # écarté
        _decision("n1", "NON_CONFORME"),                             # pas encore jugé
    ]
    (export / "prive" / "decisions_jev.json").write_text(json.dumps({
        "version": 1, "date": "2026-12-01T10:00:00", "version_prompt": "abc123",
        "seuil_confiance": 0.5, "cas": cas}), encoding="utf-8")

    donnees_pi = tmp_path / "pi"
    (donnees_pi / "audio" / "ludo").mkdir(parents=True)
    base = Base(str(donnees_pi / "validation.db"))
    rep = lambda cid, d, **kw: base.ajouter_reponse(
        "ludo", cid, None, d, kw.get("duree", 12000), ["occlusale_travail"],
        kw.get("zooms", 1), "swipe", kw.get("v3d", 0))
    rep("c1", "conforme")
    r2 = rep("c2", "non_conforme", duree=2000, zooms=0)
    base.completer_reponse("ludo", r2, ["trou_dent"], "trou en 26")
    (donnees_pi / "audio" / "ludo" / "2-1.webm").write_bytes(b"son")
    base.ajouter_audio("ludo", r2, "ludo/2-1.webm", "audio/webm", 3, 4000)
    rep("c3", "non_conforme")
    rep("c4", "impossible")          # remplacé juste après
    rep("c4", "conforme", v3d=2)
    r = rep("c1", "non_conforme")    # annulé : la réponse « conforme » compte
    base.annuler_reponse("ludo", r)
    # la réponse annulée de c1 a remplacé la première : on la recrée
    rep("c1", "conforme")
    rep("t1", "non_conforme")
    rep("t2", "non_conforme")
    rep("e1", "conforme")
    rep("inconnu", "conforme")
    base.ajouter_reponse("alexis", "c1", None, "non_conforme", 1, [], 0, "swipe")

    # Archive produite comme sur le Pi (python -m serveur sauvegarder)
    from serveur.__main__ import main as serveur_cli
    os.environ["VALIDATION_DONNEES"] = str(donnees_pi)
    try:
        serveur_cli(["sauvegarder"])
    finally:
        del os.environ["VALIDATION_DONNEES"]
    (archive,) = (donnees_pi / "sauvegardes").glob("validation-*.tar.gz")
    return export, archive, donnees_pi


def test_kappa():
    from collections import Counter
    parfait = Counter({("conforme", "conforme"): 5, ("non_conforme", "non_conforme"): 5})
    assert aa.kappa(parfait) == pytest.approx(1)
    # Exemple classique : po = 0.7, pe = 0.5 -> kappa 0.4
    m = Counter({("conforme", "conforme"): 20, ("conforme", "non_conforme"): 5,
                 ("non_conforme", "conforme"): 10, ("non_conforme", "non_conforme"): 15})
    assert aa.kappa(m) == pytest.approx(0.4)
    assert aa.kappa(Counter()) is None


def test_rapport(donnees, tmp_path, capsys):
    export, archive, _ = donnees
    sortie = tmp_path / "analyse"
    aa.main(["--export", str(export), "--reponses", str(archive),
             "--sortie", str(sortie)])
    resume = capsys.readouterr().out
    # c1, c2, c3, c4, t1, t2 comparés ; défauts manqués : c2 et t1
    assert "6 cas comparés" in resume and "défauts manqués 2" in resume

    page = (sortie / "analyse.html").read_text(encoding="utf-8")
    assert "Défaut manqué" in page and "trou en 26" in page
    assert "c2" in page and "décision très rapide" in page
    # Détails du groupe test masqués par défaut
    assert "<b>t1</b>" not in page and "1 désaccord(s) du groupe test" in page
    # Cas écartés
    for raison in ("ERREUR", "absent de cet export", "pas encore jugé"):
        assert raison in page
    # Réponse remplacée : la dernière compte (c4 conforme -> contrôle en trop)
    assert "Contrôle humain en trop" in page
    # Stabilité et effet des sécurités
    assert "quand il hésite" in page and "Jev seul" in page

    with open(sortie / "cas.csv", encoding="utf-8-sig") as f:
        lignes = {r["id"]: r for r in csv.DictReader(f, delimiter=";")}
    # Groupe test absent du CSV, comme du détail du rapport
    assert set(lignes) == {"c1", "c2", "c3", "c4"}
    assert lignes["c2"]["type_desaccord"] == "defaut_manque"
    assert lignes["c4"]["script_brut"] == "conforme" and lignes["c4"]["vues_3d"] == "2"
    assert lignes["c1"]["accord"] == "oui"
    # Nombres à la française pour Excel
    assert lignes["c2"]["confiance"] == "0,9" and lignes["c2"]["duree_s"] == "2,0"
    assert lignes["c4"]["stabilite"] == "0,67"


def test_details_test_et_base_directe(donnees, tmp_path):
    export, _, donnees_pi = donnees
    sortie = tmp_path / "analyse"
    aa.main(["--export", str(export), "--reponses", str(donnees_pi / "validation.db"),
             "--sortie", str(sortie), "--details-test"])
    page = (sortie / "analyse.html").read_text(encoding="utf-8")
    assert "<b>t1</b>" in page and "groupe test ne sont pas" not in page
    with open(sortie / "cas.csv", encoding="utf-8-sig") as f:
        assert {"t1", "t2"} <= {r["id"] for r in csv.DictReader(f, delimiter=";")}


def test_compte_sans_reponse(donnees, tmp_path):
    export, archive, _ = donnees
    with pytest.raises(SystemExit, match="autres comptes : alexis"):
        aa.main(["--export", str(export), "--reponses", str(archive),
                 "--compte", "personne", "--sortie", str(tmp_path / "a")])


def test_transcription(donnees, tmp_path, monkeypatch):
    """Transcription locale simulée ; le résultat est gardé en cache."""
    export, archive, _ = donnees
    appels = []

    class FauxModele:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, chemin, language):
            appels.append(chemin)
            assert os.path.isfile(chemin) and language == "fr"
            return [types.SimpleNamespace(text=" il manque la face distale ")], None

    monkeypatch.setitem(sys.modules, "faster_whisper",
                        types.SimpleNamespace(WhisperModel=FauxModele))
    sortie = tmp_path / "analyse"
    args = ["--export", str(export), "--reponses", str(archive),
            "--sortie", str(sortie), "--transcrire"]
    aa.main(args)
    page = (sortie / "analyse.html").read_text(encoding="utf-8")
    assert "« il manque la face distale »" in page
    aa.main(args)
    assert len(appels) == 1   # pas retranscrit
    # Sans --transcrire, le cache est réutilisé
    aa.main(args[:-1])
    assert "il manque la face distale" in (sortie / "analyse.html").read_text(encoding="utf-8")



# --- corrections de la revue ----------------------------------------------

def test_reponse_sur_un_autre_scan(donnees, tmp_path):
    """Même nom de dossier, scan différent : l'ancienne réponse ne compte pas."""
    export, _, donnees_pi = donnees
    chemin = export / "prive" / "decisions_jev.json"
    data = json.loads(chemin.read_text(encoding="utf-8"))
    for c in data["cas"]:
        c["empreinte"] = "nouveau-scan" if c["id"] == "c2" else "meme-scan"
    chemin.write_text(json.dumps(data), encoding="utf-8")
    base = Base(str(donnees_pi / "validation.db"))
    import sqlite3
    c = sqlite3.connect(donnees_pi / "validation.db")
    c.execute("UPDATE reponses SET cas_empreinte = 'meme-scan'")
    c.commit()
    c.close()
    assert base is not None
    sortie = tmp_path / "analyse"
    aa.main(["--export", str(export), "--reponses", str(donnees_pi / "validation.db"),
             "--sortie", str(sortie)])
    page = (sortie / "analyse.html").read_text(encoding="utf-8")
    assert "autre version du scan" in page and "<b>c2</b>" not in page


def test_chemin_avec_caracteres_speciaux(donnees, tmp_path):
    export, _, donnees_pi = donnees
    dossier = tmp_path / "Cabinet #2 ?%20"
    dossier.mkdir()
    import shutil
    shutil.copy(donnees_pi / "validation.db", dossier / "validation.db")
    for suffixe in ("-wal", "-shm"):
        if (donnees_pi / f"validation.db{suffixe}").exists():
            shutil.copy(donnees_pi / f"validation.db{suffixe}", dossier / f"validation.db{suffixe}")
    aa.main(["--export", str(export), "--reponses", str(dossier / "validation.db"),
             "--sortie", str(tmp_path / "a")])
    assert (tmp_path / "a" / "analyse.html").is_file()


def test_transcription_robuste(donnees, tmp_path, monkeypatch, capsys):
    """Un audio illisible n'empêche pas le rapport ; il est retenté ensuite.
    Un autre modèle retranscrit ; un cache abîmé est ignoré."""
    export, archive, _ = donnees
    etat = {"casse": True, "appels": 0}

    class Modele:
        def __init__(self, nom, **kw):
            self.nom = nom

        def transcribe(self, chemin, language):
            etat["appels"] += 1
            if etat["casse"]:
                raise RuntimeError("Invalid data found when processing input")
            return [types.SimpleNamespace(text=f"texte {self.nom}")], None

    monkeypatch.setitem(sys.modules, "faster_whisper",
                        types.SimpleNamespace(WhisperModel=Modele))
    sortie = tmp_path / "analyse"
    args = ["--export", str(export), "--reponses", str(archive),
            "--sortie", str(sortie), "--transcrire"]
    aa.main(args)
    assert (sortie / "analyse.html").is_file()
    assert "non transcrit" in capsys.readouterr().out

    etat["casse"] = False
    aa.main(args)
    assert "« texte small »" in (sortie / "analyse.html").read_text(encoding="utf-8")
    appels = etat["appels"]
    aa.main(args)
    assert etat["appels"] == appels          # en cache
    aa.main(args + ["--modele-whisper", "medium"])
    assert etat["appels"] == appels + 1      # autre modèle : retranscrit
    assert "« texte medium »" in (sortie / "analyse.html").read_text(encoding="utf-8")

    (sortie / "transcriptions.json").write_text("{tronqué", encoding="utf-8")
    aa.main(args[:-1])                       # sans --transcrire : ignoré
    assert (sortie / "analyse.html").is_file()


def test_carte_neutre_sans_non_conforme():
    ind = aa.indicateurs([])
    assert "class=\"carte \"" in aa._cartes(ind)


def test_filtre_par_lot(donnees, tmp_path, capsys):
    """--lot : seulement les réponses du lot donné (lots de l'administration)."""
    export, _, donnees_pi = donnees
    base = Base(str(donnees_pi / "validation.db"))
    base.ajouter_reponse("ludo", "c3", None, "conforme", 9000, [], 1, "swipe", lot=2)
    base.ajouter_reponse("ludo", "c1", None, "conforme", 9000, [], 1, "swipe", lot=2)
    sortie = tmp_path / "analyse"
    aa.main(["--export", str(export), "--reponses", str(donnees_pi / "validation.db"),
             "--sortie", str(sortie), "--lot", "2"])
    # c1 accord, c3 refus à tort ; les réponses sans lot sont ignorées
    assert "2 cas comparés" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="Aucune réponse"):
        aa.main(["--export", str(export), "--reponses", str(donnees_pi / "validation.db"),
                 "--sortie", str(sortie), "--lot", "5"])


def test_verdict():
    bon = {"defauts_manques": 0, "kappa": 0.8}
    assert aa.verdict(bon)["bon"]
    v = aa.verdict({"defauts_manques": 1, "kappa": 0.5})
    assert not v["bon"] and len(v["raisons"]) == 2
    assert not aa.verdict({"defauts_manques": 0, "kappa": None})["bon"]
    assert aa.verdict({"defauts_manques": 1, "kappa": 0.7}, defauts_max=1)["bon"]
