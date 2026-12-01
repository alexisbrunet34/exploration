"""
Accord entre le prothésiste et le script de contrôle.

Compare, cas par cas, la décision du prothésiste (page de validation) à
celle du script (Jev, après les sécurités du script), et produit :

    SORTIE/analyse.html   rapport autonome (matrices, taux, désaccords)
    SORTIE/cas.csv        une ligne par cas, pour un tableur

Entrées :
    --export DOSSIER      export du script (--export) : prive/decisions_jev.json
                          et site/cas/<id>/vues/ (vignettes du rapport)
    --reponses CHEMIN     archive récupérée du Pi (validation-*.tar.gz,
                          scripts/recuperer_donnees.ps1) ou base validation.db

Le groupe « test » (voir --part-test à l'export) sert à la mesure finale :
ses désaccords ne sont détaillés qu'avec --details-test, pour ne pas s'en
servir, même sans le vouloir, pour ajuster le prompt.

Pour comparer une nouvelle version du prompt : refaire l'export (dans un
autre dossier) puis relancer l'analyse sur les mêmes réponses.

Exemples :
    python analyse_accord.py --export ./export --reponses ./sauvegardes/validation-20261201-031700.tar.gz
    python analyse_accord.py --export ./export --reponses ./donnees/validation.db --transcrire
"""

import argparse
import base64
import csv
import html
import io
import json
import os
import sqlite3
import statistics
import tarfile
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path

DECISIONS = ["conforme", "non_conforme", "impossible"]
LIBELLES = {
    "conforme": "Conforme",
    "non_conforme": "Non conforme",
    "impossible": "Impossible à juger / contrôle humain",
}
LIBELLES_COURTS = {"conforme": "Conforme", "non_conforme": "Non conforme",
                   "impossible": "Impossible"}

# Décision du script -> catégorie comparable à celle du prothésiste
CORRESPONDANCE_SCRIPT = {
    "CONFORME_PRODUCTION": "conforme",
    "NON_CONFORME": "non_conforme",
    "CONTROLE_HUMAIN": "impossible",
}

# Libellés des motifs (identiques à ceux du serveur)
MOTIFS = {
    "trou_dent": "Trou sur une dent",
    "scanbody": "Scanbody incomplet ou flou",
    "occlusion": "Occlusion absente ou décalée",
    "deformation": "Déformation ou surface dédoublée",
    "artefact": "Artefact (langue, joue, salive…)",
    "zone_manquante": "Zone utile non scannée",
    "vues_insuffisantes": "Vues insuffisantes",
    "besoin_3d": "Besoin de voir en 3D",
    "besoin_ordinateur": "Besoin d'un écran d'ordinateur",
    "autre": "Autre",
}

# Type de désaccord (prothésiste, script) -> (code, libellé, gravité)
DESACCORDS = {
    ("non_conforme", "conforme"): (
        "defaut_manque", "Défaut manqué : le script envoie en production", 3),
    ("impossible", "conforme"): (
        "conforme_douteux", "Le script valide un cas que le prothésiste ne peut pas juger", 2),
    ("conforme", "non_conforme"): (
        "refus_a_tort", "Refus à tort : nouvelle empreinte demandée sans raison", 1),
    ("conforme", "impossible"): (
        "controle_en_trop", "Contrôle humain en trop", 0),
    ("non_conforme", "impossible"): (
        "prudent", "Le script demande un contrôle (défaut non identifié)", 0),
    ("impossible", "non_conforme"): (
        "refus_non_confirme", "Refus que le prothésiste ne peut pas confirmer", 1),
}

DECISION_RAPIDE_MS = 5000


# ============================================================
# LECTURE
# ============================================================

def charger_decisions(export_dir: str):
    chemin = os.path.join(export_dir, "prive", "decisions_jev.json")
    if not os.path.isfile(chemin):
        raise SystemExit(f"Introuvable : {chemin} (lance l'export avec --export).")
    with open(chemin, encoding="utf-8") as f:
        data = json.load(f)
    return data, {c["id"]: c for c in data.get("cas", [])}


def _extraire_archive(chemin: str, dossier: str):
    with tarfile.open(chemin) as tar:
        try:
            tar.extractall(dossier, filter="data")
        except TypeError:
            # Python sans filtre d'extraction : on vérifie nous-mêmes que rien
            # ne sort du dossier temporaire (chemins absolus, « .. », liens)
            racine = os.path.realpath(dossier)
            for m in tar.getmembers():
                cible = os.path.realpath(os.path.join(dossier, m.name))
                if (not (m.isfile() or m.isdir())
                        or os.path.commonpath([racine, cible]) != racine):
                    raise SystemExit(f"Archive refusée : entrée suspecte {m.name!r}")
            tar.extractall(dossier)
    return os.path.join(dossier, "validation.db"), os.path.join(dossier, "audio")


def charger_reponses(chemin: str, compte: str, tmp: str, lot=None):
    """
    Dernière réponse non annulée du compte pour chaque cas, et ses
    commentaires vocaux non supprimés. Avec lot, seulement les réponses de
    ce lot (numéro affiché dans l'administration du serveur).
    """
    if chemin.endswith((".tar.gz", ".tgz")):
        base, audio_racine = _extraire_archive(chemin, tmp)
    else:
        base = chemin
        audio_racine = os.path.join(os.path.dirname(os.path.abspath(chemin)), "audio")
    if not os.path.isfile(base):
        raise SystemExit(f"Base de réponses introuvable : {base}")

    c = sqlite3.connect(Path(base).resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    sql, params = "SELECT * FROM reponses WHERE compte = ? AND annulee_le IS NULL", [compte]
    if lot is not None:
        colonnes = {r[1] for r in c.execute("PRAGMA table_info(reponses)")}
        if "lot" not in colonnes:
            raise SystemExit("Cette base ne contient pas de lots (--lot inutilisable).")
        sql += " AND lot = ?"
        params.append(lot)
    lignes = c.execute(sql + " ORDER BY cree_le, id", params).fetchall()
    reponses = {}
    for r in lignes:
        d = dict(r)
        d["motifs"] = json.loads(d.get("motifs") or "[]")
        d["vues_vues"] = json.loads(d.get("vues_vues") or "[]")
        reponses[d["cas_id"]] = d       # la plus récente l'emporte

    audios = {}
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "audios" in tables:
        for a in c.execute(
            "SELECT * FROM audios WHERE compte = ? AND supprime_le IS NULL ORDER BY id",
            (compte,),
        ):
            audios.setdefault(a["reponse_id"], []).append(dict(a))
    comptes = [r[0] for r in c.execute("SELECT DISTINCT compte FROM reponses")]
    c.close()
    return reponses, audios, audio_racine, comptes


# ============================================================
# TRANSCRIPTION (facultative, locale)
# ============================================================

def lire_cache(cache_path: str) -> dict:
    """Cache des transcriptions : {fichier: {"modele", "texte"}}."""
    if not os.path.isfile(cache_path):
        return {}
    try:
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        print(f"Cache de transcription illisible, ignoré : {cache_path}")
        return {}
    if not isinstance(data, dict):
        return {}
    # Ancien format : {fichier: texte}
    return {k: v if isinstance(v, dict) else {"modele": None, "texte": v}
            for k, v in data.items()}


def textes(cache: dict) -> dict:
    return {k: v["texte"] for k, v in cache.items() if v.get("texte")}


def _ecrire_cache(cache: dict, cache_path: str):
    # Fichier temporaire puis remplacement : une interruption ne laisse
    # jamais un cache à moitié écrit
    tmp = cache_path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    os.replace(tmp, cache_path)


def transcrire(fichiers: list, audio_racine: str, cache_path: str, modele: str) -> dict:
    """
    Transcrit les commentaires vocaux avec faster-whisper, sur ce PC (aucun
    envoi à un service externe). Les transcriptions sont gardées dans
    cache_path et ne sont pas refaites, sauf avec un autre modèle. Un
    fichier absent ou illisible est signalé et retenté la fois suivante.
    """
    cache = lire_cache(cache_path)
    a_faire = [f for f in fichiers
               if f not in cache or cache[f].get("modele") != modele
               or not cache[f].get("texte")]
    if a_faire:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise SystemExit(
                "La transcription demande faster-whisper : "
                "python -m pip install faster-whisper"
            ) from exc
        print(f"Transcription de {len(a_faire)} commentaire(s) vocal(aux) "
              f"(modèle {modele})...")
        whisper = WhisperModel(modele, device="cpu", compute_type="int8")
        echecs = 0
        for k, fichier in enumerate(a_faire, 1):
            chemin = os.path.join(audio_racine, fichier)   # <compte>/<nom>
            if not os.path.isfile(chemin):
                print(f"  {k}/{len(a_faire)} {fichier} : fichier absent de l'archive")
                echecs += 1
                continue
            try:
                segments, _ = whisper.transcribe(chemin, language="fr")
                texte = " ".join(s.text.strip() for s in segments).strip()
            except Exception as exc:  # enregistrement tronqué, format inconnu…
                print(f"  {k}/{len(a_faire)} {fichier} : illisible ({exc})")
                echecs += 1
                continue
            cache[fichier] = {"modele": modele, "texte": texte or "(silence)"}
            print(f"  {k}/{len(a_faire)} {fichier}")
            _ecrire_cache(cache, cache_path)
        if echecs:
            print(f"{echecs} commentaire(s) vocal(aux) non transcrit(s).")
    return textes(cache)


# ============================================================
# CALCULS
# ============================================================

def construire_cas(decisions: dict, reponses: dict, audios: dict, transcriptions: dict):
    """Une ligne par cas jugé par les deux ; et les cas écartés, avec la raison."""
    cas, ecartes = [], []
    for cas_id, rep in sorted(reponses.items()):
        jev = decisions.get(cas_id)
        if jev is None:
            ecartes.append((cas_id, "absent de cet export"))
            continue
        if (rep.get("cas_empreinte") and jev.get("empreinte")
                and rep["cas_empreinte"] != jev["empreinte"]):
            ecartes.append((cas_id, "réponse donnée sur une autre version du scan"))
            continue
        script = CORRESPONDANCE_SCRIPT.get(jev.get("decision"))
        if script is None:
            ecartes.append((cas_id, f"décision du script : {jev.get('decision')}"))
            continue
        appels = [a for a in jev.get("jev_appels", []) if "choix" in a]
        brut = CORRESPONDANCE_SCRIPT.get(appels[0]["choix"]) if appels else None
        prothesiste = rep["decision"]
        vocaux = audios.get(rep["id"], [])
        desaccord = DESACCORDS.get((prothesiste, script))
        rapide = (rep.get("duree_ms") is not None
                  and rep["duree_ms"] < DECISION_RAPIDE_MS
                  and not rep.get("vues_3d") and not rep.get("zooms"))
        cas.append({
            "id": cas_id,
            "groupe": jev.get("groupe", "?"),
            "prothesiste": prothesiste,
            "script": script,
            "script_brut": brut,
            "motif_script": jev.get("motif", ""),
            "confiance": jev.get("confiance"),
            "stabilite": (jev.get("stabilite_jev") or {}).get("accord"),
            "alertes": jev.get("alertes_automatiques", []),
            "motifs": rep["motifs"],
            "commentaire": rep.get("commentaire", ""),
            "transcriptions": [transcriptions.get(a["fichier"], "") for a in vocaux],
            "nb_vocaux": len(vocaux),
            "duree_ms": rep.get("duree_ms"),
            "vues_3d": rep.get("vues_3d") or 0,
            "zooms": rep.get("zooms") or 0,
            "nb_vues": len(rep["vues_vues"]),
            "accord": prothesiste == script,
            "desaccord": desaccord,
            "rapide": rapide,
        })
    for cas_id in sorted(set(decisions) - set(reponses)):
        if decisions[cas_id].get("sur_le_site", True):
            ecartes.append((cas_id, "pas encore jugé par le prothésiste"))
    return cas, ecartes


def matrice(cas: list, cle: str = "script") -> dict:
    m = Counter()
    for c in cas:
        if c[cle] is not None:
            m[(c["prothesiste"], c[cle])] += 1
    return m


def kappa(m: Counter):
    """Kappa de Cohen : accord corrigé du hasard (1 = parfait, 0 = hasard)."""
    n = sum(m.values())
    if not n:
        return None
    po = sum(m[(d, d)] for d in DECISIONS) / n
    pe = sum(
        (sum(m[(d, x)] for x in DECISIONS) / n) * (sum(m[(x, d)] for x in DECISIONS) / n)
        for d in DECISIONS
    )
    if pe >= 1:
        return 1.0 if po == 1 else None
    return (po - pe) / (1 - pe)


def taux(num: int, den: int):
    return num / den if den else None


def indicateurs(cas: list, cle: str = "script") -> dict:
    m = matrice(cas, cle)
    n = sum(m.values())
    proth_nc = sum(m[("non_conforme", x)] for x in DECISIONS)
    script_c = sum(m[(x, "conforme")] for x in DECISIONS)
    proth_c = sum(m[("conforme", x)] for x in DECISIONS)
    return {
        "n": n,
        "matrice": m,
        "accord": taux(sum(m[(d, d)] for d in DECISIONS), n),
        "kappa": kappa(m),
        # Le plus grave : un scan refusé par le prothésiste part en production
        "defauts_manques": m[("non_conforme", "conforme")],
        "taux_defauts_manques": taux(m[("non_conforme", "conforme")], proth_nc),
        "nb_non_conformes": proth_nc,
        # Parmi les cas que le script envoie en production, part validée
        "fiabilite_production": taux(m[("conforme", "conforme")], script_c),
        "nb_envoyes_production": script_c,
        # Part des scans conformes que le script laisse passer
        "conformes_reconnus": taux(m[("conforme", "conforme")], proth_c),
        "nb_conformes": proth_c,
    }


# ============================================================
# RAPPORT
# ============================================================

CSS = """
:root { --bg:#f6f7f9; --card:#fff; --text:#1d2330; --muted:#5d6677; --border:#dde1e7;
  --ok:#1f9d55; --ko:#d64545; --warn:#c77c02; --accent:#2f6fdb; }
@media (prefers-color-scheme: dark) { :root { --bg:#14171c; --card:#1d2129; --text:#e6e9ef;
  --muted:#9aa3b2; --border:#2e3440; --ok:#3fc07a; --ko:#ff6b6b; --warn:#f0b429; --accent:#6c9cf0; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,-apple-system,sans-serif; }
main { max-width:1100px; margin:0 auto; padding:24px 16px 60px; }
h1 { margin:0 0 4px; font-size:1.6rem; } h2 { margin:32px 0 10px; font-size:1.2rem; }
h3 { margin:18px 0 8px; font-size:1rem; }
.muted { color:var(--muted); } .petit { font-size:.88rem; }
.cartes { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; }
.carte { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:12px 14px; }
.carte b { display:block; font-size:1.5rem; font-variant-numeric:tabular-nums; }
.carte.alerte b { color:var(--ko); } .carte.bon b { color:var(--ok); }
.bloc .cartes { grid-template-columns:repeat(2,minmax(0,1fr)); }
.groupes { display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:16px; }
.bloc { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 16px; overflow-x:auto; }
table { border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }
th, td { border-bottom:1px solid var(--border); padding:6px 8px; text-align:left; vertical-align:top; }
th { font-weight:600; color:var(--muted); font-size:.85rem; }
.mat td, .mat th { text-align:center; padding:6px 4px; font-size:.85rem; } .mat td:first-child, .mat th:first-child { text-align:left; }
.diag { background:rgba(31,157,85,.14); font-weight:700; }
.grave { background:rgba(214,69,69,.16); font-weight:700; }
.desaccord { display:grid; grid-template-columns:150px 1fr; gap:14px; padding:14px 0; border-bottom:1px solid var(--border); }
.desaccord.sans-image { grid-template-columns:1fr; }
.desaccord img { width:150px; height:150px; object-fit:contain; background:#fff; border-radius:8px; border:1px solid var(--border); }
.badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:.8rem; font-weight:600; background:var(--border); }
.badge.g3 { background:var(--ko); color:#fff; } .badge.g2, .badge.g1 { background:var(--warn); color:#fff; }
.note { border-left:3px solid var(--accent); padding:6px 12px; background:var(--card); margin:10px 0; }
@media (max-width:600px) { .desaccord { grid-template-columns:1fr; } }
"""


def _pct(x):
    return "—" if x is None else f"{100 * x:.0f} %"


def _num(x, d=2):
    return "—" if x is None else f"{x:.{d}f}"


def _e(x):
    return html.escape(str(x))


def _vignette(export_dir: str, cas_id: str):
    dossier = os.path.join(export_dir, "site", "cas", cas_id, "vues")
    for nom in ("occlusale_travail.jpg", "site_oblique.jpg"):
        chemin = os.path.join(dossier, nom)
        if os.path.isfile(chemin):
            try:
                from PIL import Image
                img = Image.open(chemin).convert("RGB")
                img.thumbnail((300, 300))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=80)
                data = buf.getvalue()
            except ImportError:
                with open(chemin, "rb") as f:
                    data = f.read()
            except Exception:  # image abîmée : pas de vignette, l'analyse continue
                return None
            return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    return None


def _table_matrice(ind: dict, titre_col: str) -> str:
    m = ind["matrice"]
    tete = "".join(f"<th>{_e(LIBELLES_COURTS[d])}</th>" for d in DECISIONS)
    lignes = []
    for p in DECISIONS:
        cellules = []
        for s in DECISIONS:
            classe = "diag" if p == s else ("grave" if (p, s) == ("non_conforme", "conforme") else "")
            cellules.append(f"<td class='{classe}'>{m[(p, s)]}</td>")
        lignes.append(f"<tr><td>{_e(LIBELLES_COURTS[p])}</td>{''.join(cellules)}</tr>")
    return (f"<table class='mat'><tr><th>Prothésiste ↓ / {titre_col} →</th>{tete}</tr>"
            f"{''.join(lignes)}</table>")


def _cartes(ind: dict) -> str:
    dm = ind["defauts_manques"]
    sur = lambda a, b: f"<div class='muted petit'>{a} sur {b}</div>"
    m = ind["matrice"]
    return f"""<div class="cartes">
  <div class="carte"><b>{ind['n']}</b>cas comparés</div>
  <div class="carte"><b>{_pct(ind['accord'])}</b>d'accord</div>
  <div class="carte"><b>{_num(ind['kappa'])}</b>kappa de Cohen</div>
  <div class="carte {'alerte' if dm else ('bon' if ind['nb_non_conformes'] else '')}"><b>{dm}</b>défaut(s) manqué(s)
    {sur(dm, ind['nb_non_conformes'])}</div>
  <div class="carte"><b>{_pct(ind['fiabilite_production'])}</b>envois en production validés
    {sur(m[('conforme', 'conforme')], ind['nb_envoyes_production'])}</div>
  <div class="carte"><b>{_pct(ind['conformes_reconnus'])}</b>scans conformes reconnus
    {sur(m[('conforme', 'conforme')], ind['nb_conformes'])}</div>
</div>"""


def _bloc_desaccord(c: dict, export_dir: str) -> str:
    code, libelle, gravite = c["desaccord"]
    img = _vignette(export_dir, c["id"])
    image = f"<img src='{img}' alt='vue du cas'>" if img else ""
    motifs = ", ".join(MOTIFS.get(m, m) for m in c["motifs"]) or "—"
    details = [
        f"<b>Prothésiste</b> : {_e(LIBELLES[c['prothesiste']])} — motifs : {_e(motifs)}",
    ]
    if c["commentaire"]:
        details.append(f"<b>Commentaire</b> : « {_e(c['commentaire'])} »")
    for t in c["transcriptions"]:
        if t:
            details.append(f"<b>Commentaire vocal</b> : « {_e(t)} »")
    if c["nb_vocaux"] and not any(c["transcriptions"]):
        details.append(f"<b>Commentaire vocal</b> : {c['nb_vocaux']} enregistrement(s), "
                       "non transcrit(s) (--transcrire)")
    details.append(
        f"<b>Script</b> : {_e(LIBELLES[c['script']])} ({_e(c['motif_script'])}), "
        f"confiance {_num(c['confiance'])}"
        + (f", stabilité de Jev {_pct(c['stabilite'])}" if c["stabilite"] is not None else "")
    )
    if c["alertes"]:
        details.append("<b>Alertes du script</b> : " + _e(" ; ".join(c["alertes"])))
    duree = "—" if c["duree_ms"] is None else f"{c['duree_ms'] / 1000:.0f} s"
    details.append(
        f"<span class='muted petit'>Temps passé {duree}, {c['nb_vues']} vue(s), "
        f"{c['zooms']} zoom(s), 3D ouverte {c['vues_3d']} fois"
        + (" — décision très rapide, sans zoom ni 3D" if c["rapide"] else "") + "</span>"
    )
    return (f"<div class='desaccord{'' if img else ' sans-image'}'>{image}<div>"
            f"<div><span class='badge g{gravite}'>{_e(libelle)}</span> "
            f"<b>{_e(c['id'])}</b> <span class='muted petit'>({_e(c['groupe'])})</span></div>"
            f"{''.join(f'<div>{d}</div>' for d in details)}</div></div>")


def rapport_html(meta: dict, cas: list, ecartes: list, export_dir: str,
                 compte: str, details_test: bool, source: str) -> str:
    groupes = [("Tous les cas", cas),
               ("Ajustement", [c for c in cas if c["groupe"] == "ajustement"]),
               ("Test (mesure finale)", [c for c in cas if c["groupe"] == "test"])]

    blocs = []
    for titre, sous in groupes:
        ind = indicateurs(sous)
        blocs.append(f"<div class='bloc'><h3>{_e(titre)}</h3>{_cartes(ind)}"
                     f"<h3>Décision finale du script</h3>{_table_matrice(ind, 'script')}</div>")

    # Jev seul (premier appel, avant les sécurités du script)
    brut = indicateurs([c for c in cas if c["script_brut"]], "script_brut")
    final = indicateurs([c for c in cas if c["script_brut"]], "script")
    securites = f"""<div class="bloc">
<p class="petit muted">Même cas, avant et après les sécurités du script (seuil de confiance,
alertes automatiques qui empêchent une validation).</p>
<table><tr><th></th><th>Jev seul (1er appel)</th><th>Décision finale</th></tr>
<tr><td>Accord</td><td>{_pct(brut['accord'])}</td><td>{_pct(final['accord'])}</td></tr>
<tr><td>Kappa</td><td>{_num(brut['kappa'])}</td><td>{_num(final['kappa'])}</td></tr>
<tr><td>Défauts manqués</td><td>{brut['defauts_manques']}</td><td>{final['defauts_manques']}</td></tr>
<tr><td>Envois en production validés</td><td>{_pct(brut['fiabilite_production'])}</td><td>{_pct(final['fiabilite_production'])}</td></tr>
<tr><td>Scans conformes reconnus</td><td>{_pct(brut['conformes_reconnus'])}</td><td>{_pct(final['conformes_reconnus'])}</td></tr>
</table></div>"""

    # Stabilité de Jev
    stables = [c for c in cas if c["stabilite"] is not None]
    if stables:
        instables = [c for c in stables if c["stabilite"] < 1]
        constants = [c for c in stables if c["stabilite"] == 1]
        phrases = [f"Jev a donné des réponses différentes selon l'appel pour "
                   f"{len(instables)} cas sur {len(stables)}."]
        for groupe, libelle in ((constants, "quand Jev est constant"),
                                (instables, "quand il hésite")):
            if groupe:
                phrases.append(f"Accord avec le prothésiste {libelle} : "
                               f"{_pct(taux(sum(c['accord'] for c in groupe), len(groupe)))} "
                               f"({len(groupe)} cas).")
        stabilite = f"<div class='bloc'><p>{' '.join(phrases)}</p></div>"
    else:
        stabilite = ("<div class='bloc'><p class='muted'>Un seul appel à Jev par cas : "
                     "relance l'export avec --repetitions 3 pour mesurer sa stabilité.</p></div>")

    # Motifs du prothésiste
    motifs = Counter(m for c in cas for m in c["motifs"])
    lignes_motifs = "".join(
        f"<tr><td>{_e(MOTIFS.get(m, m))}</td><td>{n}</td></tr>" for m, n in motifs.most_common())
    bloc_motifs = (f"<div class='bloc'><table><tr><th>Motif</th><th>Cas</th></tr>{lignes_motifs}</table></div>"
                   if motifs else "<div class='bloc muted'>Aucun motif renseigné.</div>")

    # Temps de décision
    durees = {d: [c["duree_ms"] / 1000 for c in cas if c["prothesiste"] == d and c["duree_ms"]]
              for d in DECISIONS}
    lignes_temps = "".join(
        f"<tr><td>{_e(LIBELLES_COURTS[d])}</td><td>{len(v)}</td>"
        f"<td>{(f'{statistics.median(v):.0f} s') if v else '—'}</td></tr>"
        for d, v in durees.items())
    rapides = [c for c in cas if c["rapide"]]
    temps = (f"<div class='bloc'><table><tr><th>Décision</th><th>Cas</th><th>Temps médian</th></tr>"
             f"{lignes_temps}</table><p class='petit muted'>{len(rapides)} décision(s) en moins de "
             f"{DECISION_RAPIDE_MS // 1000} s sans zoom ni 3D, dont "
             f"{sum(not c['accord'] for c in rapides)} en désaccord avec le script.</p></div>")

    # Désaccords détaillés
    visibles = [c for c in cas if not c["accord"] and (details_test or c["groupe"] != "test")]
    visibles.sort(key=lambda c: (-c["desaccord"][2], c["id"]))
    caches = sum(1 for c in cas if not c["accord"] and c["groupe"] == "test" and not details_test)
    liste = "".join(_bloc_desaccord(c, export_dir) for c in visibles) or \
        "<p class='muted'>Aucun désaccord.</p>"
    note_test = (f"<div class='note petit'>{caches} désaccord(s) du groupe test ne sont pas "
                 "détaillés, pour ne pas guider l'ajustement du prompt (option "
                 "--details-test pour les afficher, une fois le prompt figé).</div>"
                 if caches else "")

    ecart = "".join(f"<tr><td>{_e(i)}</td><td>{_e(r)}</td></tr>" for i, r in ecartes)
    bloc_ecartes = (f"<details><summary>{len(ecartes)} cas non comparés</summary>"
                    f"<table>{ecart}</table></details>" if ecartes else "")

    return f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Accord prothésiste et script</title><style>{CSS}</style></head><body><main>
<h1>Accord entre le prothésiste et le script</h1>
<p class="muted">Compte « {_e(compte)} » · export du {_e(meta.get('date', '?'))} · version du
prompt {_e(meta.get('version_prompt', '?'))} · seuil de confiance {_e(meta.get('seuil_confiance', '?'))}
· réponses : {_e(os.path.basename(source))} · analyse du {datetime.now():%d/%m/%Y %H:%M}</p>
<div class="note petit">La décision du prothésiste sert de référence. « Impossible à juger »
(prothésiste) est rapproché de « contrôle humain » (script). Un <b>défaut manqué</b> est un scan
jugé non conforme par le prothésiste que le script aurait envoyé en production : c'est l'erreur
à ramener à zéro.</div>
<h2>Résultats</h2><div class="groupes">{''.join(blocs)}</div>
<h2>Effet des sécurités du script</h2>{securites}
<h2>Stabilité de Jev</h2>{stabilite}
<h2>Motifs du prothésiste</h2>{bloc_motifs}
<h2>Temps de décision</h2>{temps}
<h2>Désaccords</h2>{note_test}{liste}
{bloc_ecartes}
</main></body></html>"""


def _nombre(x, decimales=None):
    """Nombre pour Excel en français : virgule décimale."""
    if x is None:
        return ""
    if decimales is not None:
        x = round(x, decimales)
    return str(x).replace(".", ",")


def ecrire_csv(cas: list, chemin: str, details_test: bool = False):
    """
    Une ligne par cas. Sans details_test, les cas du groupe test sont
    omis, comme dans le rapport, pour ne pas guider l'ajustement du prompt.
    """
    cas = [c for c in cas if details_test or c["groupe"] != "test"]
    champs = ["id", "groupe", "prothesiste", "script", "script_brut", "accord",
              "type_desaccord", "motif_script", "confiance", "stabilite", "alertes",
              "motifs", "commentaire", "commentaires_vocaux", "duree_s", "nb_vues",
              "zooms", "vues_3d", "decision_rapide"]
    # Point-virgule et BOM : ouverture directe dans Excel en français
    with open(chemin, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(champs)
        for c in cas:
            w.writerow([
                c["id"], c["groupe"], c["prothesiste"], c["script"], c["script_brut"] or "",
                "oui" if c["accord"] else "non",
                c["desaccord"][0] if c["desaccord"] else "",
                c["motif_script"], _nombre(c["confiance"]), _nombre(c["stabilite"]),
                " | ".join(c["alertes"]), ", ".join(c["motifs"]), c["commentaire"],
                " | ".join(t for t in c["transcriptions"] if t),
                _nombre(None if c["duree_ms"] is None else c["duree_ms"] / 1000, 1),
                c["nb_vues"], c["zooms"], c["vues_3d"], "oui" if c["rapide"] else "non",
            ])


# ============================================================
# PROGRAMME PRINCIPAL
# ============================================================

def verdict(ind: dict, kappa_min: float = 0.6, defauts_max: int = 0) -> dict:
    """
    Stats suffisantes pour passer au palier suivant ? Critères : pas plus de
    defauts_max défauts manqués et un kappa d'au moins kappa_min.
    """
    raisons = []
    if ind["defauts_manques"] > defauts_max:
        raisons.append(f"{ind['defauts_manques']} défaut(s) manqué(s) "
                       f"(maximum {defauts_max})")
    if ind["kappa"] is None:
        raisons.append("kappa non calculable")
    elif ind["kappa"] < kappa_min:
        virgule = lambda x: f"{x:.2f}".replace(".", ",")
        raisons.append(f"kappa {virgule(ind['kappa'])} < {virgule(kappa_min)}")
    return {"bon": not raisons, "raisons": raisons,
            "kappa_min": kappa_min, "defauts_max": defauts_max}


def resume(cas: list, ecartes: list) -> dict:
    """Indicateurs principaux en JSON (tous les cas), pour l'administration."""
    ind = indicateurs(cas)
    return {
        "n": ind["n"],
        "accord": ind["accord"],
        "kappa": ind["kappa"],
        "defauts_manques": ind["defauts_manques"],
        "nb_non_conformes": ind["nb_non_conformes"],
        "fiabilite_production": ind["fiabilite_production"],
        "conformes_reconnus": ind["conformes_reconnus"],
        "nb_desaccords": sum(not c["accord"] for c in cas),
        "nb_ecartes": len(ecartes),
    }


def analyser(export_dir: str, reponses_chemin: str, compte: str, sortie: str,
             lot=None, details_test: bool = False, transcrire_vocaux: bool = False,
             modele_whisper: str = "small", source=None) -> dict:
    """
    Analyse complète : écrit SORTIE/analyse.html et SORTIE/cas.csv et
    renvoie {"cas", "ecartes", "resume", "html", "csv"}.
    """
    meta, decisions = charger_decisions(export_dir)
    os.makedirs(sortie, exist_ok=True)
    cache = os.path.join(sortie, "transcriptions.json")

    with tempfile.TemporaryDirectory() as tmp:
        reponses, audios, audio_racine, comptes = charger_reponses(
            reponses_chemin, compte, tmp, lot)
        if not reponses:
            autres = ", ".join(c for c in comptes if c != compte) or "aucun"
            raise SystemExit(f"Aucune réponse du compte « {compte} » "
                             f"(autres comptes : {autres}).")
        if transcrire_vocaux:
            fichiers = [a["fichier"] for liste in audios.values() for a in liste]
            transcriptions = transcrire(fichiers, audio_racine, cache, modele_whisper)
        else:
            transcriptions = textes(lire_cache(cache))

    cas, ecartes = construire_cas(decisions, reponses, audios, transcriptions)
    if not cas:
        raise SystemExit("Aucun cas jugé à la fois par le prothésiste et par le script "
                         "(vérifie que l'export correspond au lot validé).")

    page = rapport_html(meta, cas, ecartes, export_dir, compte, details_test,
                        source or reponses_chemin)
    chemin_html = os.path.join(sortie, "analyse.html")
    with open(chemin_html + ".part", "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(chemin_html + ".part", chemin_html)
    chemin_csv = os.path.join(sortie, "cas.csv")
    ecrire_csv(cas, chemin_csv + ".part", details_test)
    os.replace(chemin_csv + ".part", chemin_csv)
    return {"cas": cas, "ecartes": ecartes, "resume": resume(cas, ecartes),
            "html": chemin_html, "csv": chemin_csv}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    p.add_argument("--export", default="./export",
                   help="dossier d'export du script (défaut : ./export)")
    p.add_argument("--reponses", required=True,
                   help="archive validation-*.tar.gz récupérée du Pi, ou validation.db")
    p.add_argument("--compte", default="ludo", help="compte du prothésiste (défaut : ludo)")
    p.add_argument("--sortie", default="./analyse", help="dossier du rapport (défaut : ./analyse)")
    p.add_argument("--transcrire", action="store_true",
                   help="transcrit les commentaires vocaux sur ce PC (faster-whisper)")
    p.add_argument("--modele-whisper", default="small",
                   help="modèle de transcription (tiny, base, small, medium ; défaut : small)")
    p.add_argument("--details-test", action="store_true",
                   help="détaille aussi les désaccords du groupe test")
    p.add_argument("--lot", type=int,
                   help="seulement les réponses de ce lot (numéro de l'administration)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    res = analyser(args.export, args.reponses, args.compte, args.sortie,
                   lot=args.lot, details_test=args.details_test,
                   transcrire_vocaux=args.transcrire,
                   modele_whisper=args.modele_whisper)
    tous = res["resume"]
    print(f"{tous['n']} cas comparés : accord {_pct(tous['accord'])}, "
          f"kappa {_num(tous['kappa'])}, défauts manqués {tous['defauts_manques']}")
    if res["ecartes"]:
        print(f"{len(res['ecartes'])} cas non comparés (détail dans le rapport)")
    print(f"Rapport : {res['html']}")
    print(f"Tableau : {res['csv']}")


if __name__ == "__main__":
    main()
