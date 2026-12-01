"""Tests de l'export pour la page de validation (--export)."""

import json
import os
from argparse import Namespace

import DracoPy
import numpy as np
import pytest

import controle_scan_jev as cs


def _args(**kw):
    base = dict(seuil_confiance=0.5, repetitions=1, part_test=0.3,
                sans_jev=True)
    return Namespace(**(base | kw))


def _run(lot, out, export, api_key=None, repetitions=1):
    cs._prepare_export_dir(str(export))
    results = []
    for name, folder in cs.find_patient_folders(str(lot)):
        files = cs.detect_files(folder)
        results.append(cs.process_case(
            name, files, str(out / name), None, api_key, 0.5,
            repetitions=repetitions, export_dir=str(export),
        ))
    return results


def test_export_structure(synthetic_lot, tmp_path):
    export = tmp_path / "export"
    results = _run(synthetic_lot, tmp_path / "renders", export)
    lot_path, private_path = cs.write_export(results, str(export), _args())

    lot = json.load(open(lot_path, encoding="utf-8"))
    assert sorted(c["id"] for c in lot["cas"]) == ["cas_a", "cas_b"]
    for case in lot["cas"]:
        case_dir = export / "site" / "cas" / case["id"]
        assert case["vues"], "aucune vue exportée"
        for vue in case["vues"]:
            assert (case_dir / vue["fichier"]).is_file()
        roles = {m["role"] for m in case["modeles"]}
        assert roles == {"travail", "scanbody", "antagoniste"}
        assert case["site_implantaire"] is not None
        assert len(case["repere"]["occlusal"]) == 3

    private = json.load(open(private_path, encoding="utf-8"))
    assert private["version_prompt"] == cs.PROMPT_VERSION
    assert all(c["sur_le_site"] for c in private["cas"])

    # Archive à déposer dans l'administration : site/ et prive/ seulement
    import zipfile
    with zipfile.ZipFile(export / cs.EXPORT_ARCHIVE) as z:
        noms = z.namelist()
    assert "site/lot.json" in noms and "prive/decisions_jev.json" in noms
    assert all(n.startswith(("site/", "prive/")) for n in noms)
    assert sum(n.endswith(".drc") for n in noms) == 6
    # Un nouvel export remplace l'archive
    cs._prepare_export_dir(str(export))
    assert not (export / cs.EXPORT_ARCHIVE).exists()


def test_site_ne_contient_rien_de_la_decision(synthetic_lot, tmp_path):
    """Jugement à l'aveugle : aucune trace de Jev ni des alertes."""
    export = tmp_path / "export"
    results = _run(synthetic_lot, tmp_path / "renders", export)
    cs.write_export(results, str(export), _args())

    text = (export / "site" / "lot.json").read_text(encoding="utf-8")
    for word in ("decision", "CONFORME", "CONTROLE", "confiance", "alerte",
                 "groupe", "trou", "motif"):
        assert word.lower() not in text.lower(), word
    site_files = {f for _, _, fs in os.walk(export / "site") for f in fs}
    assert "decisions_jev.json" not in site_files


def test_modele_3d_fidele(synthetic_lot):
    path = synthetic_lot / "cas_a" / "UpperJaw.stl"
    data, info = cs.encode_mesh_draco(str(path))
    mesh = DracoPy.decode(data)
    assert np.asarray(mesh.faces).reshape(-1, 3).shape[0] == info["nb_triangles"]
    # Écart de compression très inférieur à la précision d'un scanner
    assert info["ecart_max_um"] < 5


def test_groupes_stables():
    ids = [f"cas_{k:03d}" for k in range(400)]
    groups = [cs.case_group(i, 0.3) for i in ids]
    assert groups == [cs.case_group(i, 0.3) for i in ids]
    assert 0.2 < groups.count("test") / len(ids) < 0.4
    assert all(cs.case_group(i, 0.0) == "ajustement" for i in ids)


def test_repetitions_jev(synthetic_lot, tmp_path, monkeypatch):
    choices = iter(["NON_CONFORME", "NON_CONFORME", "CONTROLE_HUMAIN"] * 2)

    def fake(metrics, images, api_key):
        return {"answers": {"decision_production": {
            "choice": next(choices), "confidence": 0.9}}}

    monkeypatch.setattr(cs, "classify_with_jev", fake)
    export = tmp_path / "export"
    results = _run(synthetic_lot, tmp_path / "renders", export,
                   api_key="x", repetitions=3)
    _, private_path = cs.write_export(
        results, str(export), _args(repetitions=3, sans_jev=False))

    for r in results:
        assert r["decision"] == "NON_CONFORME"  # premier appel retenu
        assert len(r["jev_repetitions"]) == 3
    private = json.load(open(private_path, encoding="utf-8"))
    stab = private["cas"][0]["stabilite_jev"]
    assert stab["choix_majoritaire"] == "NON_CONFORME"
    assert stab["accord"] == pytest.approx(2 / 3, abs=1e-3)
    assert "reponse" not in private["cas"][0]["jev_appels"][0]


def test_refuse_dossier_etranger(tmp_path):
    other = tmp_path / "autre"
    other.mkdir()
    (other / "important.txt").write_text("ne pas effacer")
    with pytest.raises(SystemExit):
        cs._prepare_export_dir(str(other))
    assert (other / "important.txt").is_file()


def test_empreinte_du_scan(synthetic_lot, tmp_path):
    """Même scan : même empreinte d'un export à l'autre ; scan modifié : autre."""
    export = tmp_path / "export"
    results = _run(synthetic_lot, tmp_path / "renders", export)
    lot_path, private_path = cs.write_export(results, str(export), _args())
    lot = {c["id"]: c for c in json.load(open(lot_path, encoding="utf-8"))["cas"]}
    prive = {c["id"]: c for c in json.load(open(private_path, encoding="utf-8"))["cas"]}
    assert lot["cas_a"]["empreinte"] == prive["cas_a"]["empreinte"]
    # Les deux cas synthétiques ont des fichiers identiques
    assert lot["cas_a"]["empreinte"] == lot["cas_b"]["empreinte"]

    files = cs.detect_files(str(synthetic_lot / "cas_a"))
    e1 = cs.case_fingerprint(files)
    assert e1 == lot["cas_a"]["empreinte"]
    with open(files["travail"], "ab") as f:
        f.write(b"\0")
    assert cs.case_fingerprint(files) != e1
