"""
Lots de cas : import d'une archive envoyée depuis l'administration,
analyse de l'accord prothésiste / script, paliers.

Un lot = une session de validation. Fichiers dans DONNEES/lots/<numéro>/ :

    site/       lot.json et cas/ : servis au prothésiste
    prive/      decisions_jev.json : jamais servis, lus par l'analyse
    analyse/    analyse.html, cas.csv : produits par l'analyse
"""

import json
import logging
import os
import shutil
import sys
import threading
import time
import zipfile
from pathlib import Path

journal = logging.getLogger("validation")

# analyse_accord.py est à la racine du projet (copié à côté du paquet
# serveur dans l'image Docker)
_RACINE = str(Path(__file__).resolve().parent.parent)
if _RACINE not in sys.path:
    sys.path.insert(0, _RACINE)
import analyse_accord  # noqa: E402


class ArchiveInvalide(Exception):
    pass


# ============================================================
# IMPORT D'UNE ARCHIVE lot.zip
# ============================================================

def _entree_sure(nom: str) -> bool:
    parties = nom.split("/")
    return (not nom.startswith("/") and "\\" not in nom and ":" not in parties[0]
            and len(parties) >= 2 and parties[0] in ("site", "prive")
            and all(p not in ("", ".", "..") for p in parties))


def importer_archive(chemin_zip: str, destination: Path, taille_max: int) -> dict:
    """
    Vérifie l'archive produite par controle_scan_jev.py --export (lot.zip)
    et l'extrait dans destination (qui ne doit pas exister). Renvoie les
    informations du lot. Lève ArchiveInvalide si l'archive est refusée.
    """
    try:
        z = zipfile.ZipFile(chemin_zip)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveInvalide("ce n'est pas une archive zip valide") from exc
    with z:
        fichiers = [i for i in z.infolist() if not i.is_dir()]
        total = 0
        for i in fichiers:
            if not _entree_sure(i.filename):
                raise ArchiveInvalide(
                    f"entrée inattendue « {i.filename} » : l'archive doit "
                    "contenir seulement site/ et prive/ (export/lot.zip)")
            if (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise ArchiveInvalide(f"lien symbolique refusé : {i.filename}")
            total += i.file_size
        if total > taille_max:
            raise ArchiveInvalide("archive trop volumineuse une fois décompressée")
        noms = {i.filename for i in fichiers}
        for requis in ("site/lot.json", "prive/decisions_jev.json"):
            if requis not in noms:
                raise ArchiveInvalide(f"{requis} manque : dépose export/lot.zip "
                                      "produit par --export")
        try:
            lot = json.loads(z.read("site/lot.json"))
            decisions = json.loads(z.read("prive/decisions_jev.json"))
            ids = [c["id"] for c in lot["cas"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise ArchiveInvalide("lot.json ou decisions_jev.json illisible") from exc
        if not ids:
            raise ArchiveInvalide("le lot ne contient aucun cas")
        if not all(isinstance(i, str) and _entree_sure(f"site/{i}") for i in ids):
            raise ArchiveInvalide("identifiant de cas invalide dans lot.json")
        if len(set(ids)) != len(ids):
            raise ArchiveInvalide("identifiant de cas en double dans lot.json")
        prives = {c.get("id") for c in decisions.get("cas", [])}
        sans_decision = [i for i in ids if i not in prives]
        if sans_decision:
            raise ArchiveInvalide(
                "lot.json et decisions_jev.json ne viennent pas du même export "
                f"({len(sans_decision)} cas sans décision du script)")

        destination.mkdir(parents=True)
        for i in fichiers:
            cible = destination / i.filename
            cible.parent.mkdir(parents=True, exist_ok=True)
            with z.open(i) as src, open(cible, "wb") as dst:
                shutil.copyfileobj(src, dst)

    return {
        "nb_cas": len(ids),
        "ids": ids,
        "date_export": lot.get("date"),
        "version_prompt": decisions.get("version_prompt"),
        "seuil_confiance": decisions.get("seuil_confiance"),
        "nb_erreurs_export": sum(1 for c in decisions.get("cas", [])
                                 if not c.get("sur_le_site", True)),
    }


# ============================================================
# PALIERS
# ============================================================

def palier_suivant(paliers: list, palier, bon: bool) -> int:
    """Palier supérieur si les stats sont bonnes, même palier sinon."""
    if palier is None:
        return paliers[0]
    if not bon:
        return palier
    plus_grands = [p for p in paliers if p > palier]
    return plus_grands[0] if plus_grands else palier


def palier_conseille(paliers: list, lots: list):
    """
    (palier, explication) pour le prochain lot, d'après le dernier lot
    non abandonné (lots : du plus récent au plus ancien).
    """
    for lot in lots:
        if lot["statut"] == "abandonne":
            continue
        r = lot.get("resultat") or {}
        verdict = r.get("verdict")
        if lot["statut"] == "termine" and verdict and r.get("complet"):
            suivant = palier_suivant(paliers, lot["palier"], verdict["bon"])
            if verdict["bon"]:
                return suivant, (f"stats bonnes sur le lot n° {lot['numero']} : "
                                 f"palier {suivant}")
            return suivant, (f"stats insuffisantes sur le lot n° {lot['numero']} : "
                             f"on recommence à {suivant}")
        palier = lot["palier"] or paliers[0]
        return palier, f"le lot n° {lot['numero']} n'est pas encore analysé"
    return paliers[0], "premier lot"


# ============================================================
# ANALYSE
# ============================================================

def lire_lot_json(dossier_site: str):
    try:
        with open(os.path.join(dossier_site, "lot.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Lots:
    """Chemins des lots, avancement du prothésiste et analyses."""

    def __init__(self, base, config):
        self.base = base
        self.config = config
        self.racine = Path(config.donnees) / "lots"
        self._verrou_analyse = threading.Lock()
        self.verrou_envoi = threading.Lock()

    # --- chemins -------------------------------------------------------------

    def chemin(self, relatif) -> Path | None:
        if not relatif:
            return None
        p = Path(relatif)
        return (p if p.is_absolute() else Path(self.config.donnees) / p).resolve()

    def site(self, lot) -> Path:
        return self.chemin(lot["site"])

    def dossier_analyse(self, numero: int) -> Path:
        return self.racine / str(numero) / "analyse"

    def lot_json(self, lot):
        return lire_lot_json(str(self.site(lot)))

    # --- avancement -----------------------------------------------------------

    def avancement(self, lot) -> dict:
        """Cas jugés par le compte de référence (le prothésiste) dans le lot."""
        contenu = self.lot_json(lot) or {}
        ids = {c["id"] for c in contenu.get("cas", [])}
        compte = self.config.compte_reference
        faits = {r["cas_id"] for r in self.base.reponses_valides(compte, lot["numero"])}
        return {
            "nb_cas": len(ids),
            "faits": len(ids & faits),
            "complet": bool(ids) and ids <= faits,
            "derniere": self.base.derniere_modification(compte, lot["numero"]),
        }

    def apres_reponse(self, numero):
        """
        Après chaque réponse du prothésiste : le lot passe « terminé » quand
        tous ses cas sont jugés (et revient « en cours » si une réponse est
        annulée), et l'analyse est (re)lancée si les réponses ont changé
        depuis la dernière.
        """
        if numero is None:
            return
        try:
            lot = self.base.lot(numero)
            if lot is None:
                return
            av = self.avancement(lot)
            if av["complet"] and lot["statut"] == "en_cours":
                self.base.maj_lot(numero, statut="termine", termine_le=time.time())
                journal.info("lot n° %s terminé par « %s »", numero,
                             self.config.compte_reference)
            elif not av["complet"] and lot["statut"] == "termine":
                self.base.maj_lot(numero, statut="en_cours", termine_le=None)
            if (av["complet"] and self.config.analyse_auto and lot["prive"]
                    and lot["statut"] != "abandonne"
                    and (lot["analyse_le"] is None
                         or (av["derniere"] or 0) >= lot["analyse_le"])):
                self.analyser(numero)
        except Exception:  # ne jamais faire échouer l'enregistrement d'une réponse
            journal.exception("vérification du lot n° %s impossible", numero)

    def analyser(self, numero: int) -> dict:
        """Analyse de l'accord sur les réponses du lot ; résultat gardé en base."""
        with self._verrou_analyse:
            lot = self.base.lot(numero)
            if lot is None:
                raise ValueError("lot inconnu")
            debut = time.time()
            av = self.avancement(lot)
            resultat = {"complet": av["complet"], "nb_cas": av["nb_cas"],
                        "faits": av["faits"]}
            if not lot["prive"]:
                resultat["erreur"] = ("pas de décisions du script pour ce lot "
                                      "(envoyé avant l'administration) : analyse "
                                      "sur le PC avec analyse_accord.py")
            else:
                racine_export = str(self.chemin(lot["prive"]).parent)
                try:
                    res = analyse_accord.analyser(
                        racine_export, self.config.chemin_base,
                        self.config.compte_reference,
                        str(self.dossier_analyse(numero)), lot=numero,
                        source=f"lot n° {numero}")
                    resultat |= res["resume"]
                    resultat["verdict"] = analyse_accord.verdict(
                        res["resume"], self.config.kappa_min, self.config.defauts_max)
                except SystemExit as exc:      # pas de réponse, export incohérent
                    resultat["erreur"] = str(exc)
                except Exception as exc:
                    journal.exception("analyse du lot n° %s impossible", numero)
                    resultat["erreur"] = f"{type(exc).__name__} : {exc}"
            resultat["duree_s"] = round(time.time() - debut, 2)
            self.base.maj_lot(numero, analyse_le=debut, resultat=resultat)
            journal.info("analyse du lot n° %s : %s", numero,
                         resultat.get("erreur") or
                         f"kappa {resultat.get('kappa')}, "
                         f"défauts manqués {resultat.get('defauts_manques')}")
            return resultat
