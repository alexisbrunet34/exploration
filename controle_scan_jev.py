"""
Contrôle qualité d'une empreinte numérique implantaire exportée en
plusieurs fichiers STL, avant envoi au prothésiste.

Fichiers attendus (déjà alignés dans le même repère, comme à l'export
de la plupart des scanners intra-oraux) :
    - arcade de travail  (ex. UpperJaw.stl)       obligatoire
    - scan du scanbody   (ex. ScanbodyUpper.stl)  recommandé
    - antagoniste        (ex. LowerJaw.stl)       recommandé
    - pré-opératoire     (ex. PreOpLowerJaw.stl)  facultatif

Sans scan scanbody, l'arcade de travail est celle du scan pré-opératoire
et le site implantaire est la zone qui diffère entre les deux. Sans l'un
ni l'autre, le cas est analysé quand même mais part en contrôle humain.
Les autres STL du dossier sont ignorés et listés dans le rapport.

Étapes :
    1. Analyse : nettoyage, repère de l'arcade, petits trous, localisation
       automatique du scanbody, superposition scanbody/arcade, contacts
       occlusaux.
    2. Rendus : une couleur par fichier, recto/verso identiques, vues
       globales + agrandissements du scanbody et du site implantaire.
    3. Classification par Jev, sécurisée par un seuil de confiance et
       des alertes automatiques.
    4. Rapport HTML autonome (rapport.html dans le dossier de sortie,
       images intégrées) : synthèse de tous les cas, mesures, alertes,
       décision et vues de chacun.
    5. Avec --export : export des cas pour la page de validation par un
       prothésiste (vues sans contours rouges, modèles 3D compressés).
       La décision de Jev est écrite à part et n'est jamais envoyée au
       site : le prothésiste juge à l'aveugle.

Organisation pour un lot de patients (un sous-dossier par patient) :
    cas_patient/
        dupont_jean/   UpperJaw.stl  ScanbodyUpper.stl  LowerJaw.stl
        martin_anne/   ...

Installation (dans un venv) :
    python -m pip install -r requirements.txt

Exemples :
    python controle_scan_jev.py --lot                 # ./cas_patient
    python controle_scan_jev.py --lot ./cas_patient --sans-jev
    python controle_scan_jev.py --dossier ./cas_patient/dupont_jean
    python controle_scan_jev.py --travail UpperJaw.stl \\
        --scanbody ScanbodyUpper.stl --antagoniste LowerJaw.stl
    python controle_scan_jev.py --lot --export ./export --repetitions 3

Export pour la page de validation (--export DOSSIER) :
    DOSSIER/site/   à copier sur le serveur de validation
    DOSSIER/prive/  décisions de Jev, groupes, mesures : reste sur le PC
    --repetitions N appelle Jev N fois par cas (stabilité des décisions).
    --part-test F   réserve une part F des cas à la mesure finale ; un cas
                    garde toujours le même groupe d'un export à l'autre.

Variables d'environnement (ou fichier .env à côté du script, voir
.env.example ; une variable déjà définie dans le système est prioritaire) :
    TYPESAFE_API_KEY   clé API Jev (obligatoire sauf avec --sans-jev)
    TYPESAFE_API_URL   défaut : https://jevtypesafeai.com/api/v1/decide
"""

import argparse
import base64
import hashlib
import html
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
import warnings
from datetime import datetime

import numpy as np
import pyvista as pv
import requests
from PIL import Image


# ============================================================
# CONFIGURATION
# ============================================================

pv.OFF_SCREEN = True
warnings.filterwarnings("ignore", category=pv.PyVistaFutureWarning)


def load_env_file(path: str) -> bool:
    """
    Charge un fichier .env (lignes CLE=valeur, # pour les commentaires).
    Les variables déjà définies dans l'environnement ne sont pas écrasées.
    Accepte l'UTF-8 et l'UTF-16 (fichiers créés par PowerShell).
    """

    if not os.path.isfile(path):
        return False
    raw = open(path, "rb").read()
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    for line in raw.decode(encoding).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
    return True


# .env à côté du script, puis dans le dossier courant
load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
load_env_file(os.path.join(os.getcwd(), ".env"))

TYPESAFE_API_URL = os.getenv(
    "TYPESAFE_API_URL",
    "https://jevtypesafeai.com/api/v1/decide",
)

# Couleur et nom lisible de chaque rôle
ROLES = {
    "travail": ("#E8E4D9", "beige", "arcade de travail"),
    "scanbody": ("#E6A57E", "orange", "scan du scanbody"),
    "antagoniste": ("#9EC1E6", "bleu", "arcade antagoniste"),
    "preop": ("#B7D7A8", "vert", "scan pré-opératoire de l'arcade de travail"),
}

# Ordre de chargement / d'affichage des rôles
ROLE_ORDER = ("travail", "scanbody", "preop", "antagoniste")

# Contour ouvert plus petit que cette diagonale (mm) = trou, pas découpe
HOLE_MAX_SIZE_MM = 25.0

# Objet disjoint plus petit que cette diagonale (mm) = débris ignoré
DEBRIS_MAX_SIZE_MM = 2.0

# Distance (mm) au-delà de laquelle un point du scan scanbody est
# considéré comme absent de l'arcade de travail (= le scanbody lui-même)
SCANBODY_DETECTION_MM = 1.0

# Seuils des alertes automatiques
SUPERPOSITION_P90_MAX_MM = 0.15   # décalage scanbody / arcade
OCCLUSION_GAP_MAX_MM = 0.5        # distance mini arcade / antagoniste
CONTACT_DISTANCE_MM = 0.2         # distance comptée comme contact

ROI_RADIUS_MIN_MM = 7.0
IMAGE_SIZE = 1024


# ============================================================
# CHARGEMENT
# ============================================================

def _jaw_of(name: str):
    n = name.lower()
    if any(k in n for k in ("upper", "maxil", "superieur", "sup_")):
        return "maxillaire"
    if any(k in n for k in ("lower", "mandib", "inferieur", "inf_")):
        return "mandibule"
    return None


def list_stl(folder: str) -> list:
    # os.listdir plutôt que glob *.stl + *.STL : sous Windows les deux
    # motifs renvoient les mêmes fichiers
    return sorted(
        os.path.join(folder, f) for f in os.listdir(folder)
        if f.lower().endswith(".stl")
        and os.path.isfile(os.path.join(folder, f))
    )


def detect_files(folder: str) -> dict:
    """
    Attribue un rôle à chaque STL d'un dossier d'après son nom.

    - *scanbody*            -> scan du scanbody
    - *preop* / *pre_op*    -> scan pré-opératoire (avant traitement)
    - upper/lower/maxil...  -> arcades
    - autres fichiers       -> ignorés (listés dans le rapport)

    Arcade de travail : celle du scanbody, sinon celle du scan
    pré-opératoire, sinon inconnue (le maxillaire est alors pris par
    défaut et une alerte est levée).
    """

    scanbodies, preops, jaws, ignored = {}, {}, {}, []
    for f in list_stl(folder):
        name = os.path.basename(f)
        n = name.lower().replace("-", "").replace("_", "").replace(" ", "")
        jaw = _jaw_of(name)
        if "scanbody" in n:
            scanbodies[jaw] = f
        elif "preop" in n:
            preops[jaw] = f
        elif jaw:
            jaws[jaw] = f
        else:
            ignored.append(name)

    if not jaws:
        raise ValueError(
            "Aucune arcade (UpperJaw / LowerJaw...) trouvée dans le dossier."
        )

    def pick(candidates):
        """(arcade, fichier) d'un scanbody ou préop, si une seule arcade."""
        known = {k: v for k, v in candidates.items() if k in jaws}
        if len(known) >= 1:
            jaw = sorted(known)[0]
            return jaw, known[jaw]
        if None in candidates and len(jaws) == 1:
            jaw = next(iter(jaws))
            return jaw, candidates[None]
        return None, None

    jaw, scanbody = pick(scanbodies)
    preop_jaw, preop = pick(preops)
    if jaw is None:
        jaw = preop_jaw
    if preop_jaw != jaw:
        if preop:
            ignored.append(os.path.basename(preop))
        preop = None
    # Fichiers scanbody / préop non utilisés
    for f in list(scanbodies.values()) + list(preops.values()):
        if f not in (scanbody, preop) and os.path.basename(f) not in ignored:
            ignored.append(os.path.basename(f))

    arcade = jaw
    if jaw is None:
        jaw = "maxillaire" if "maxillaire" in jaws else "mandibule"
    other = "mandibule" if jaw == "maxillaire" else "maxillaire"

    return {
        "travail": jaws[jaw],
        "scanbody": scanbody,
        "preop": preop,
        "antagoniste": jaws.get(other),
        "arcade": arcade,
        "ignores": sorted(ignored),
    }


def load_scan(path: str):
    """Lit un STL, fusionne les sommets et retire les débris."""

    mesh = pv.read(path).clean()
    blocks = mesh.split_bodies()
    bodies = [blocks[i].extract_surface() for i in range(blocks.n_blocks)]
    kept = [
        b for b in bodies
        if b.n_points >= 10 and b.length > DEBRIS_MAX_SIZE_MM
    ]
    if not kept:
        raise ValueError(f"Aucune surface exploitable dans {path}")

    merged = kept[0] if len(kept) == 1 else pv.merge(kept).extract_surface()
    return merged, len(bodies) - len(kept)


# ============================================================
# ANALYSE
# ============================================================

def _normalize(v):
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def boundary_analysis(mesh: pv.PolyData):
    """Retourne (points de bord, liste des petits trous)."""

    edges = mesh.extract_feature_edges(
        boundary_edges=True,
        feature_edges=False,
        manifold_edges=False,
        non_manifold_edges=False,
    )
    holes = []
    if edges.n_points == 0:
        return np.empty((0, 3)), holes

    conn = edges.connectivity(extraction_mode="all")
    for region_id in np.unique(conn.point_data["RegionId"]):
        sub = conn.threshold([region_id, region_id], scalars="RegionId")
        if sub.length < HOLE_MAX_SIZE_MM:
            holes.append(sub)

    return np.asarray(edges.points), holes


def arch_frame(travail, boundary_points, antagoniste=None):
    """
    Repère de l'arcade de travail :
      occ   : direction occlusale (vers l'antagoniste s'il existe, sinon
              opposée à la découpe gingivale du scan)
      long  : axe mésio-distal (ACP)
      trans : perpendiculaire (vestibulaire OU lingual, signe inconnu)
    """

    pts = np.asarray(travail.points)
    center = pts.mean(axis=0)

    if antagoniste is not None:
        occ = _normalize(np.asarray(antagoniste.points).mean(axis=0) - center)
    elif len(boundary_points):
        occ = _normalize(center - boundary_points.mean(axis=0))
    else:
        _, _, vt = np.linalg.svd(pts - center, full_matrices=False)
        occ = vt[2]

    _, _, vt = np.linalg.svd(pts - center, full_matrices=False)
    long_ax = vt[0] - np.dot(vt[0], occ) * occ
    if np.linalg.norm(long_ax) < 1e-6:
        long_ax = vt[1] - np.dot(vt[1], occ) * occ
    long_ax = _normalize(long_ax)
    trans = _normalize(np.cross(occ, long_ax))

    return center, occ, long_ax, trans


def locate_scanbody(scanbody, travail):
    """
    Le scan scanbody recouvre une partie de l'arcade de travail. Les
    zones identiques se superposent ; le scanbody, lui, n'existe que
    dans ce fichier. On le localise donc comme la plus grande zone du
    scan scanbody éloignée de l'arcade de travail.
    """

    dist = np.abs(
        scanbody.compute_implicit_distance(travail)["implicit_distance"]
    )

    overlap = dist < 0.5
    superposition = {
        "fraction_recouvrement": round(float(overlap.mean()), 3),
        "ecart_median_mm": (
            round(float(np.median(dist[overlap])), 4) if overlap.any() else None
        ),
        "ecart_p90_mm": (
            round(float(np.percentile(dist[overlap], 90)), 4)
            if overlap.any() else None
        ),
    }

    far = dist > SCANBODY_DETECTION_MM
    if far.sum() < 50:
        return None, superposition

    region = scanbody.extract_points(far, adjacent_cells=False)
    region = region.connectivity(extraction_mode="largest")
    if region.n_points < 50:
        return None, superposition

    sb = {
        "centre": np.asarray(region.points).mean(axis=0),
        "taille_mm": float(region.length),
        "nb_points": int(region.n_points),
    }
    return sb, superposition


def occlusion_analysis(antagoniste, travail):
    dist = np.abs(
        antagoniste.compute_implicit_distance(travail)["implicit_distance"]
    )
    return {
        "distance_min_mm": round(float(dist.min()), 3),
        "points_en_contact": int((dist < CONTACT_DISTANCE_MM).sum()),
        "seuil_contact_mm": CONTACT_DISTANCE_MM,
    }


def clip_region(mesh, center, radius, axis):
    """
    Découpe cylindrique nette, d'axe occlusal. Un cylindre conserve
    toute la profondeur du puits d'émergence (une sphère en couperait
    le fond, ce qui ressemblerait à un trou) et donne un bord net (un
    bord en escalier ressemblerait à un défaut).
    """

    rel = np.asarray(mesh.points) - center
    d = np.linalg.norm(rel - np.outer(rel @ axis, axis), axis=1)
    if not np.any(d < radius):
        return None
    m = mesh.copy()
    m.point_data["_d"] = d
    part = m.clip_scalar(scalars="_d", value=radius, invert=True)
    part = part.extract_surface()
    return part if part.n_points else None


def holes_near(holes, center, radius):
    return [
        h for h in holes
        if np.any(np.linalg.norm(np.asarray(h.points) - center, axis=1) < radius)
    ]


def analyze_case(files: dict, roi_override=None) -> dict:
    scans, debris = {}, {}
    for role in ROLE_ORDER:
        if files.get(role):
            scans[role], debris[role] = load_scan(files[role])

    travail = scans["travail"]
    boundary_pts, _ = boundary_analysis(travail)
    center, occ, long_ax, trans = arch_frame(
        travail, boundary_pts, scans.get("antagoniste")
    )

    holes = {role: boundary_analysis(m)[1] for role, m in scans.items()}

    sb, superposition = None, None
    if "scanbody" in scans:
        sb, superposition = locate_scanbody(scans["scanbody"], travail)

    # Sans scanbody séparé : le site implantaire est la zone de l'arcade
    # de travail absente du scan pré-opératoire (scanbody vissé sur
    # l'arcade, pilier de cicatrisation retiré...)
    zone_preop, diff_preop = None, None
    if "scanbody" not in scans and "preop" in scans:
        zone_preop, diff_preop = locate_scanbody(travail, scans["preop"])

    occlusion = None
    if "antagoniste" in scans:
        occlusion = occlusion_analysis(scans["antagoniste"], travail)

    # Zone d'intérêt : scanbody détecté, ou coordonnées imposées
    roi_center, roi_radius = None, None
    if roi_override is not None:
        roi_center = np.asarray(roi_override, dtype=float)
        roi_radius = ROI_RADIUS_MIN_MM
    elif sb is not None or zone_preop is not None:
        site = sb if sb is not None else zone_preop
        roi_center = site["centre"]
        roi_radius = max(ROI_RADIUS_MIN_MM, 0.75 * site["taille_mm"])

    # Alertes déterministes. Le but est de vérifier que le scan est propre :
    # - alertes : défaut de qualité du scan -> bloquent une validation ;
    # - informations : contexte du dossier (pas de scanbody, arcade non
    #   identifiée...) -> transmises à Jev, sans bloquer la validation.
    alertes, informations = [], []
    if files.get("arcade") is None:
        informations.append(
            "Arcade de travail inconnue (ni fichier scanbody ni scan "
            "pré-opératoire) : maxillaire pris par défaut, site implantaire "
            "non localisé."
        )
    if "scanbody" not in scans:
        informations.append("Aucun fichier scanbody fourni.")
        if "preop" in scans and zone_preop is None:
            informations.append(
                "Aucune différence nette entre l'arcade de travail et le "
                "scan pré-opératoire : site implantaire non localisé."
            )
    elif sb is None:
        alertes.append(
            "Scanbody non détecté : le scan scanbody ne diffère pas de "
            "l'arcade de travail."
        )
    if superposition and superposition["ecart_p90_mm"] is not None \
            and superposition["ecart_p90_mm"] > SUPERPOSITION_P90_MAX_MM:
        alertes.append(
            f"Décalage scanbody/arcade élevé "
            f"(p90 = {superposition['ecart_p90_mm']} mm)."
        )
    if "antagoniste" not in scans:
        alertes.append("Aucun fichier antagoniste fourni.")
    elif occlusion["distance_min_mm"] > OCCLUSION_GAP_MAX_MM:
        alertes.append(
            f"Occlusion non calée : distance minimale "
            f"{occlusion['distance_min_mm']} mm entre les arcades."
        )
    if roi_center is not None:
        for role in ("travail", "scanbody"):
            if role in holes and holes_near(holes[role], roi_center, roi_radius):
                alertes.append(
                    f"Trou détecté près du site implantaire ({ROLES[role][2]})."
                )

    return {
        "files": files,
        "scans": scans,
        "debris": debris,
        "holes": holes,
        "center": center,
        "occ": occ,
        "long": long_ax,
        "trans": trans,
        "scanbody_site": sb,
        "superposition": superposition,
        "zone_preop": zone_preop,
        "diff_preop": diff_preop,
        "occlusion": occlusion,
        "roi_center": roi_center,
        "roi_radius": roi_radius,
        "alertes": alertes,
        "informations": informations,
    }


def compute_metrics(a: dict) -> dict:
    fichiers = {}
    for role, mesh in a["scans"].items():
        fichiers[role] = {
            "fichier": os.path.basename(a["files"][role]),
            "couleur": ROLES[role][1],
            "nb_sommets": int(mesh.n_points),
            "taille_mm": round(float(mesh.length), 1),
            "debris_retires": a["debris"][role],
            "petits_trous": len(a["holes"][role]),
            "taille_trous_mm": sorted(
                (round(float(h.length), 2) for h in a["holes"][role]),
                reverse=True,
            )[:10],
        }

    metrics = {
        "arcade_de_travail": a["files"].get("arcade") or "inconnue",
        "fichiers": fichiers,
    }
    if a["files"].get("ignores"):
        metrics["fichiers_ignores"] = a["files"]["ignores"]

    if a["superposition"] is not None:
        metrics["superposition_scanbody_arcade"] = a["superposition"]
    if a["scanbody_site"] is not None:
        metrics["scanbody_detecte"] = {
            "taille_mm": round(a["scanbody_site"]["taille_mm"], 1),
            "centre_mm": np.round(a["scanbody_site"]["centre"], 2).tolist(),
        }
    if a["diff_preop"] is not None:
        metrics["comparaison_preop"] = dict(a["diff_preop"])
        if a["zone_preop"] is not None:
            metrics["comparaison_preop"]["zone_modifiee"] = {
                "taille_mm": round(a["zone_preop"]["taille_mm"], 1),
                "centre_mm": np.round(a["zone_preop"]["centre"], 2).tolist(),
            }
    if a["occlusion"] is not None:
        metrics["occlusion"] = a["occlusion"]

    metrics["alertes_automatiques"] = a["alertes"]
    metrics["informations"] = a["informations"]
    return metrics


# ============================================================
# RENDU
# ============================================================

def _shoot(parts, out_path, focal, direction, up, extent, label,
           zoom=1.0, holes=None):
    """parts : liste de (maillage, rôle)."""

    p = pv.Plotter(off_screen=True, window_size=(IMAGE_SIZE, IMAGE_SIZE))
    p.set_background("white")

    for mesh, role in parts:
        color = ROLES[role][0]
        actor = p.add_mesh(
            mesh, color=color, smooth_shading=True,
            specular=0.25, specular_power=20, diffuse=0.85, ambient=0.2,
        )
        # Recto/verso identiques : le dos d'une surface ouverte ne doit
        # pas ressembler à un trou
        actor.backface_prop.color = color
        actor.backface_prop.ambient = 0.2
        actor.backface_prop.diffuse = 0.85

    for h in holes or []:
        p.add_mesh(h, color="red", line_width=6, render_lines_as_tubes=True)

    p.add_text(label, position="upper_left", font_size=14, color="black")

    p.camera.focal_point = tuple(focal)
    p.camera.position = tuple(focal + _normalize(direction) * extent * 3)
    p.camera.up = tuple(up)
    p.reset_camera()
    p.camera.zoom(zoom)
    p.screenshot(out_path)
    p.close()
    return out_path


def _grid(paths, out_path):
    cols = 2
    rows = (len(paths) + cols - 1) // cols
    grid = Image.new("RGB", (cols * IMAGE_SIZE, rows * IMAGE_SIZE), "white")
    for k, path in enumerate(paths):
        grid.paste(
            Image.open(path).convert("RGB"),
            ((k % cols) * IMAGE_SIZE, (k // cols) * IMAGE_SIZE),
        )
    grid.save(out_path)
    return out_path


# Nom de la vue -> description transmise à Jev
VIEW_DESCRIPTIONS = {
    "occlusale_travail": "arcade de travail seule, vue occlusale",
    "occlusale_scanbody": "scan du scanbody seul, vue occlusale",
    "occlusion_a": "arcades en occlusion, vue latérale côté A",
    "occlusion_b": "arcades en occlusion, vue latérale côté B (opposé à A)",
    "occlusale_antagoniste": "arcade antagoniste seule, vue occlusale",
    "occlusale_preop": "scan pré-opératoire seul, vue occlusale",
    "scanbody_occlusal": "agrandissement du scanbody, vue occlusale",
    "scanbody_a": "agrandissement du scanbody, vue latérale côté A",
    "scanbody_b": "agrandissement du scanbody, vue latérale côté B",
    "scanbody_oblique": "agrandissement du scanbody, vue oblique à 45°",
    "site_occlusal": "arcade de travail autour du site implantaire, vue occlusale",
    "site_oblique": "arcade de travail autour du site implantaire, vue oblique",
    "site_preop_occlusal": (
        "scan pré-opératoire autour du site implantaire, vue occlusale"
    ),
}


def render_views(a: dict, output_dir: str, show_holes: bool = True) -> dict:
    """
    Rendus du cas. Avec show_holes=False, les petits trous détectés ne
    sont pas surlignés en rouge et les grilles de contrôle ne sont pas
    produites (vues destinées au prothésiste, jugement à l'aveugle).
    """

    os.makedirs(output_dir, exist_ok=True)
    holes = a["holes"] if show_holes else {r: [] for r in a["holes"]}

    scans = a["scans"]
    center, occ, long_ax, trans = a["center"], a["occ"], a["long"], a["trans"]
    travail = scans["travail"]
    extent = float(travail.length)

    # Vues globales : arcade du haut en haut de l'image
    up_global = -occ if a["files"].get("arcade") != "mandibule" else occ

    def out(name):
        return os.path.join(output_dir, f"{name}.png")

    paths = {}

    paths["occlusale_travail"] = _shoot(
        [(travail, "travail")], out("occlusale_travail"),
        center, occ, long_ax, extent,
        "Arcade de travail - vue occlusale",
        zoom=1.2, holes=holes["travail"],
    )

    if "scanbody" in scans:
        paths["occlusale_scanbody"] = _shoot(
            [(scans["scanbody"], "scanbody")], out("occlusale_scanbody"),
            np.asarray(scans["scanbody"].center), occ, long_ax,
            float(scans["scanbody"].length),
            "Scan scanbody - vue occlusale",
            zoom=1.2, holes=holes["scanbody"],
        )

    if "preop" in scans:
        pre = scans["preop"]
        paths["occlusale_preop"] = _shoot(
            [(pre, "preop")], out("occlusale_preop"),
            np.asarray(pre.center), occ, long_ax, float(pre.length),
            "Pre-operatoire - vue occlusale",
            zoom=1.2, holes=holes["preop"],
        )

    if "antagoniste" in scans:
        both = [(travail, "travail"), (scans["antagoniste"], "antagoniste")]
        full = pv.merge([travail, scans["antagoniste"]])
        both_center = np.asarray(full.center)
        for name, direction, label in [
            ("occlusion_a", trans, "Occlusion - lateral A"),
            ("occlusion_b", -trans, "Occlusion - lateral B"),
        ]:
            paths[name] = _shoot(
                both, out(name), both_center, direction, up_global,
                float(full.length), label, zoom=1.2,
            )

        ant = scans["antagoniste"]
        paths["occlusale_antagoniste"] = _shoot(
            [(ant, "antagoniste")], out("occlusale_antagoniste"),
            np.asarray(ant.center), -occ, long_ax, float(ant.length),
            "Antagoniste - vue occlusale",
            zoom=1.2, holes=holes["antagoniste"],
        )

    roi_c, roi_r = a["roi_center"], a["roi_radius"]

    if roi_c is not None:
        # Les zooms sont orientés face occlusale vers le haut de l'image
        oblique = _normalize(occ + trans + 0.5 * long_ax)

        if "scanbody" in scans:
            sb_part = clip_region(scans["scanbody"], roi_c, roi_r, occ)
            sb_holes = holes_near(holes["scanbody"], roi_c, roi_r)
            if sb_part is not None:
                for name, direction, up, label in [
                    ("scanbody_occlusal", occ, long_ax, "Scanbody - occlusal"),
                    ("scanbody_a", trans, occ, "Scanbody - lateral A"),
                    ("scanbody_b", -trans, occ, "Scanbody - lateral B"),
                    ("scanbody_oblique", oblique, occ, "Scanbody - oblique"),
                ]:
                    paths[name] = _shoot(
                        [(sb_part, "scanbody")], out(name), roi_c,
                        direction, up, roi_r * 2, label, holes=sb_holes,
                    )

        site = clip_region(travail, roi_c, roi_r, occ)
        site_holes = holes_near(holes["travail"], roi_c, roi_r)
        if site is not None:
            for name, direction, up, label in [
                ("site_occlusal", occ, long_ax, "Site implantaire - occlusal"),
                ("site_oblique", oblique, occ, "Site implantaire - oblique"),
            ]:
                paths[name] = _shoot(
                    [(site, "travail")], out(name), roi_c,
                    direction, up, roi_r * 2, label, holes=site_holes,
                )

        if "preop" in scans:
            pre_site = clip_region(scans["preop"], roi_c, roi_r, occ)
            if pre_site is not None:
                paths["site_preop_occlusal"] = _shoot(
                    [(pre_site, "preop")], out("site_preop_occlusal"),
                    roi_c, occ, long_ax, roi_r * 2,
                    "Site - pre-operatoire - occlusal",
                    holes=holes_near(holes["preop"], roi_c, roi_r),
                )

    # Grilles de contrôle visuel local (non envoyées à Jev)
    globales = [paths[k] for k in (
        "occlusale_travail", "occlusale_scanbody", "occlusale_preop",
        "occlusion_a", "occlusion_b",
    ) if k in paths]
    zooms = [paths[k] for k in (
        "scanbody_occlusal", "scanbody_a", "scanbody_b", "scanbody_oblique",
        "site_occlusal", "site_oblique", "site_preop_occlusal",
    ) if k in paths]
    if show_holes and globales:
        _grid(globales, os.path.join(output_dir, "grille_globale.png"))
    if show_holes and zooms:
        _grid(zooms, os.path.join(output_dir, "grille_zoom.png"))

    return paths


# ============================================================
# CLASSIFICATION PAR JEV
# ============================================================

def encode_image_base64(image_path: str, max_size: int = 1024,
                        quality: int = 95) -> str:
    img = Image.open(image_path).convert("RGB")
    img.thumbnail((max_size, max_size))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _context(metrics: dict) -> str:
    """Explique à Jev comment le site implantaire a été localisé."""

    fichiers = metrics["fichiers"]
    if "scanbody" in fichiers:
        return (
            "Le scan du scanbody est une reprise locale de l'arcade de "
            "travail avec le scanbody vissé sur l'implant. Le scanbody a été "
            "localisé automatiquement comme la zone de ce scan absente de "
            "l'arcade de travail ; les agrandissements sont centrés dessus."
        )
    if "preop" in fichiers:
        found = "zone_modifiee" in metrics.get("comparaison_preop", {})
        return (
            "Il n'y a pas de scan scanbody séparé : le scanbody, s'il a été "
            "scanné, se trouve directement sur l'arcade de travail. Le scan "
            "pré-opératoire montre la même arcade avant traitement. "
            + (
                "La zone de l'arcade de travail absente du scan "
                "pré-opératoire a été localisée automatiquement (site "
                "implantaire présumé) ; les agrandissements site_* sont "
                "centrés dessus."
                if found else
                "Aucune zone modifiée n'a pu être localisée "
                "automatiquement ; examine les vues globales."
            )
        )
    return (
        "Il n'y a ni scan scanbody séparé ni scan pré-opératoire : aucun "
        "site implantaire n'a été localisé et le maxillaire est pris comme "
        "arcade de travail par défaut. C'est une situation normale : "
        "l'absence de scanbody n'est PAS un défaut. Évalue la propreté des "
        "deux arcades et de l'occlusion sur les vues globales."
    )


def build_state(metrics: dict, image_names: list) -> str:
    legend = "\n".join(
        f"- {ROLES[role][1]} : {ROLES[role][2]} ({info['fichier']})"
        for role, info in metrics["fichiers"].items()
    )
    views = "\n".join(
        f"- vue_{n} : {VIEW_DESCRIPTIONS[n]}" for n in image_names
    )

    return (
        "Contrôle qualité d'une empreinte numérique (scan intra-oral). "
        "L'export contient des fichiers STL séparés, "
        "alignés dans le même repère :\n"
        f"{legend}\n\n"

        f"{_context(metrics)}\n\n"

        "Vues fournies :\n"
        f"{views}\n\n"

        "Conventions de rendu :\n"
        "- Chaque fichier a sa propre couleur ; recto et verso d'une surface "
        "ont la même couleur.\n"
        "- Chaque scan est une surface ouverte : le bord irrégulier en "
        "périphérie est la découpe normale du scan, pas un défaut.\n"
        "- Les agrandissements sont découpés par un cylindre d'axe occlusal "
        "centré sur le site : leur bord arrondi est artificiel.\n"
        "- Les côtés A et B sont perpendiculaires à l'arcade ; on ne sait pas "
        "lequel est vestibulaire ou lingual.\n"
        "- Les contours ROUGES sont des petits trous détectés "
        "automatiquement. Leur absence signifie qu'aucun trou n'a été "
        "détecté.\n\n"

        "Mesures géométriques, alertes automatiques (défauts de qualité) "
        "et informations (contexte du dossier, ce ne sont pas des "
        "défauts) :\n"
        f"{json.dumps(metrics, ensure_ascii=False)}\n"
    )


INSTRUCTIONS = (
    "Tu es un prothésiste dentaire senior spécialisé en contrôle qualité "
    "des empreintes numériques CAO/FAO.\n\n"

    "OBJECTIF : décider si le scan est PROPRE, c'est-à-dire exploitable au "
    "laboratoire sans nouvelle empreinte.\n\n"

    "Examine :\n"
    "1. Les arcades (vues occlusale_*) : dents complètes et nettes, faces "
    "occlusales et zones de contact proximal capturées, pas de trou, de "
    "surface dédoublée, de déformation, de bavure ni d'artefact (langue, "
    "joue, coton, salive) sur les dents.\n"
    "2. L'occlusion (vues occlusion_*) : antagoniste présent et en contact "
    "avec l'arcade de travail, sans décalage aberrant.\n"
    "3. SEULEMENT si des vues scanbody_* ou site_* sont fournies : "
    "scanbody complet et net (sommet, faces latérales, méplat visible), "
    "site implantaire lisible et sans trou.\n"
    "4. Les alertes automatiques et les petits trous mesurés.\n\n"

    "RÈGLES :\n"
    "- L'absence de scanbody, de scan pré-opératoire ou de site "
    "implantaire n'est PAS un défaut : ne pénalise jamais un dossier pour "
    "cela. Les 'informations' des mesures sont du contexte, pas des "
    "défauts.\n"
    "- Les irrégularités en périphérie des scans (gencive, palais, bords "
    "de découpe) ne justifient pas un refus.\n"
    "- CONFORME_PRODUCTION : scans nets et complets sur les dents, "
    "occlusion enregistrée, aucun défaut visible sur une zone utile.\n"
    "- NON_CONFORME : un défaut VISIBLE et localisable sur une zone utile "
    "(trou ou déformation sur une dent, scanbody incomplet, occlusion "
    "absente ou décalée...).\n"
    "- CONTROLE_HUMAIN : une zone utile ne peut pas être évaluée sur les "
    "images fournies.\n\n"

    "Retourne une seule décision parmi les 3 choix."
)

CRITERIA = {
    "CONFORME_PRODUCTION": (
        "Scans propres : dents complètes et nettes, occlusion enregistrée, "
        "scanbody net s'il y en a un, aucun défaut visible sur une zone "
        "utile."
    ),
    "NON_CONFORME": (
        "Un défaut visible et localisable sur une zone utile impose une "
        "reprise de l'empreinte."
    ),
    "CONTROLE_HUMAIN": (
        "Une zone utile ne peut pas être évaluée avec certitude à partir "
        "des images fournies."
    ),
}


# Empreinte des consignes envoyées à Jev : permet de savoir avec quelle
# version du prompt chaque décision a été prise
PROMPT_VERSION = hashlib.sha256(
    (INSTRUCTIONS + json.dumps(CRITERIA, sort_keys=True, ensure_ascii=False))
    .encode("utf-8")
).hexdigest()[:12]


def classify_with_jev(metrics: dict, image_paths: dict, api_key: str) -> dict:
    image_names = [n for n in VIEW_DESCRIPTIONS if n in image_paths]

    assets = {
        f"vue_{n}": {
            "type": "image",
            "data_base64": encode_image_base64(image_paths[n]),
            "format": "jpg",
        }
        for n in image_names
    }

    payload = {
        "state": build_state(metrics, image_names),
        "assets": assets,
        "questions": {
            "decision_production": {
                "type": "choice",
                "instructions": INSTRUCTIONS,
                "criteria": CRITERIA,
            }
        },
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "TypeSafe-Danger-Zone-Images": "true",
    }

    total_kb = sum(len(x["data_base64"]) for x in assets.values()) / 1024
    print(f"Envoi de {len(assets)} vues à Jev (environ {total_kb:.0f} Ko)...")

    try:
        response = requests.post(
            TYPESAFE_API_URL, headers=headers, json=payload, timeout=180,
        )
    except requests.exceptions.RequestException as exc:
        raise RuntimeError(
            f"Impossible de joindre l'API ({TYPESAFE_API_URL}) : {exc}"
        ) from exc

    if not response.ok:
        print("Erreur API :", response.status_code)
        print(response.text)
        response.raise_for_status()

    return response.json()


def final_decision(result: dict, alertes: list, min_confidence: float):
    """Jev ne valide jamais seul un cas douteux."""

    answer = result["answers"]["decision_production"]
    choice = answer["choice"]
    confidence = answer.get("confidence", 0.0)

    if confidence < min_confidence:
        return "CONTROLE_HUMAIN", f"confiance trop faible ({confidence})"
    if choice == "CONFORME_PRODUCTION" and alertes:
        return "CONTROLE_HUMAIN", "alertes automatiques présentes"
    return choice, "décision Jev"



# ============================================================
# TRAITEMENT D'UN CAS / D'UN LOT
# ============================================================

def find_patient_folders(root: str) -> list:
    """Sous-dossiers de `root` contenant au moins un STL (un par patient)."""

    if not os.path.isdir(root):
        raise SystemExit(f"Dossier introuvable : {root}")

    folders = []
    for entry in sorted(os.listdir(root), key=str.lower):
        path = os.path.join(root, entry)
        if os.path.isdir(path) and list_stl(path):
            folders.append((entry, path))
    return folders


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name).strip("_") or "patient"


def _check_files(files: dict):
    for role in ROLE_ORDER:
        if files.get(role) and not os.path.isfile(files[role]):
            raise FileNotFoundError(f"Fichier introuvable : {files[role]}")


def process_case(patient: str, files: dict, out_dir: str, roi, api_key,
                 min_confidence: float, repetitions: int = 1,
                 export_dir=None) -> dict:
    """
    Analyse, rendus et classification d'un cas. Retourne un résumé.

    repetitions : nombre d'appels à Jev (mesure de stabilité). La décision
    retenue est celle du premier appel ; les suivants sont enregistrés.
    export_dir  : si fourni, exporte aussi le cas pour la page de
    validation (voir export_case).
    """

    _check_files(files)

    print("Fichiers :")
    for role in ROLE_ORDER:
        print(f"  {role:12s} : {files.get(role) or '(absent)'}")
    print(f"  arcade de travail : {files.get('arcade') or 'inconnue'}")
    if files.get("ignores"):
        print(f"  ignorés : {', '.join(files['ignores'])}")

    print("\n1. Analyse...")
    analysis = analyze_case(files, roi_override=roi)
    metrics = compute_metrics(analysis)
    print(json.dumps(metrics, indent=2, ensure_ascii=False))

    print("\n2. Rendus...")
    images = render_views(analysis, out_dir)
    for name, path in images.items():
        print(f"  {name:22s} {path}")
    print(f"Grilles de contrôle visuel dans : {out_dir}")

    res = {
        "patient": patient,
        "statut": "ok",
        "metrics": metrics,
        "images": images,
        "sortie": out_dir,
        "jev": None,
        "confiance": None,
        "jev_repetitions": [],
    }

    if api_key is None:
        res["decision"] = "NON_CLASSE"
        res["motif"] = "analyse sans Jev"
    else:
        print("\n3. Classification par Jev...")
        for k in range(repetitions):
            if repetitions > 1:
                print(f"  Appel {k + 1}/{repetitions}")
            try:
                result = classify_with_jev(metrics, images, api_key)
            except Exception as exc:
                if k == 0:
                    raise
                # Un appel de répétition en échec n'invalide pas le cas
                print(f"  ERREUR : {exc}")
                res["jev_repetitions"].append(
                    {"erreur": f"{type(exc).__name__} : {exc}"}
                )
                continue
            decision, reason = final_decision(
                result, analysis["alertes"], min_confidence,
            )
            answer = result.get("answers", {}).get("decision_production", {})
            res["jev_repetitions"].append({
                "choix": answer.get("choice"),
                "confiance": answer.get("confidence"),
                "decision": decision,
                "motif": reason,
                "reponse": result,
            })
            if k == 0:
                print(json.dumps(result, indent=2, ensure_ascii=False))
                res["jev"] = result
                res["confiance"] = answer.get("confidence")
                res["decision"], res["motif"] = decision, reason
            else:
                print(f"  -> {answer.get('choice')} "
                      f"(confiance {answer.get('confidence')}) : {decision}")

    print(f"\nDÉCISION FINALE : {res['decision']}  ({res['motif']})")

    if export_dir is not None:
        print("\n4. Export pour la page de validation...")
        # Un échec de l'export ne doit pas faire perdre l'analyse ni les
        # appels à Jev déjà faits
        try:
            res["export"] = export_case(patient, files, analysis, export_dir)
        except Exception as exc:
            print(f"ERREUR D'EXPORT : {exc}")
            res["erreur_export"] = f"{type(exc).__name__} : {exc}"

    with open(os.path.join(out_dir, "resultat.json"), "w",
              encoding="utf-8") as f:
        json.dump(
            {k: v for k, v in res.items() if k != "images"} | {
                "images": {k: os.path.basename(v) for k, v in images.items()}
            },
            f, indent=2, ensure_ascii=False,
        )
    return res


# ============================================================
# EXPORT POUR LA PAGE DE VALIDATION
# ============================================================
#
# Structure produite par --export DOSSIER :
#
#   DOSSIER/
#     site/                      à copier sur le serveur de validation
#       lot.json                 liste des cas (ordre de présentation)
#       cas/<id>/vues/*.jpg      vues fixes, sans les contours rouges
#       cas/<id>/modeles/*.drc   fichiers 3D compressés (Draco)
#     prive/                     reste sur le PC, jamais envoyé au site
#       decisions_jev.json       décisions de Jev, groupes, mesures
#
# Le site ne reçoit aucune information sur la décision de Jev ni sur les
# détections automatiques : le prothésiste juge à l'aveugle.

EXPORT_FORMAT_VERSION = 1
EXPORT_JPEG_QUALITY = 85
EXPORT_IMAGE_SIZE = 1024

# 16 bits sur ~80 mm d'arcade : pas de quantification ~1,2 µm, très en
# dessous de la précision d'un scanner intra-oral. L'écart réel est
# mesuré pour chaque fichier et enregistré dans prive/.
DRACO_QUANTIZATION_BITS = 16
DRACO_COMPRESSION_LEVEL = 7

EXPORT_MARKER = ".export_validation"
# Archive site/ + prive/, à déposer dans l'administration du serveur
EXPORT_ARCHIVE = "lot.zip"


def _draco():
    try:
        import DracoPy
    except ImportError as exc:
        raise RuntimeError(
            "Le module DracoPy est nécessaire pour --export : "
            "python -m pip install -r requirements.txt"
        ) from exc
    return DracoPy


def case_id(patient: str) -> str:
    """Identifiant du cas sur le site (nom du dossier, sans caractère gênant)."""
    return _safe_name(patient)


def _hash_unit(text: str) -> float:
    """Nombre stable dans [0, 1) tiré d'un texte."""
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16) / 2**32


def case_group(cid: str, part_test: float) -> str:
    """
    Groupe du cas : 'test' (réservé à la mesure finale) ou 'ajustement'.
    Dépend uniquement de l'identifiant : un cas garde son groupe d'un
    export à l'autre, même si on ajoute des cas au lot.
    """
    return "test" if _hash_unit("groupe:" + cid) < part_test else "ajustement"


def case_order_key(cid: str) -> float:
    """Ordre de présentation mélangé, mais identique d'un export à l'autre."""
    return _hash_unit("ordre:" + cid)


def encode_mesh_draco(path: str):
    """
    Compresse un STL au format Draco, sans retirer ni simplifier aucune
    partie du maillage. Retourne (données, infos).
    """

    draco = _draco()
    mesh = pv.read(path).clean().triangulate()
    points = np.asarray(mesh.points, dtype=np.float32)
    faces = np.asarray(mesh.faces).reshape(-1, 4)[:, 1:]
    params = dict(
        quantization_bits=DRACO_QUANTIZATION_BITS,
        compression_level=DRACO_COMPRESSION_LEVEL,
    )
    data = draco.encode(points, faces, **params)

    # Écart dû à la quantification : mesuré sur un encodage identique qui
    # conserve l'ordre des sommets, pour comparer point à point
    ref = draco.decode(draco.encode(points, faces, preserve_order=True,
                                    **params))
    ref_points = np.asarray(ref.points, dtype=np.float64).reshape(-1, 3)
    if ref_points.shape != points.shape:
        raise RuntimeError(f"Encodage Draco incohérent pour {path}")
    ecart = float(np.linalg.norm(ref_points - points, axis=1).max())

    return data, {
        "nb_sommets": int(points.shape[0]),
        "nb_triangles": int(faces.shape[0]),
        "taille_stl_ko": round(os.path.getsize(path) / 1024),
        "taille_ko": round(len(data) / 1024),
        "ecart_max_um": round(ecart * 1000, 2),
    }


def case_fingerprint(files: dict) -> str:
    """
    Empreinte du contenu des fichiers du cas. Un nouvel export du même scan
    (autre version du prompt) garde la même ; un nouveau scan rangé sous le
    même nom de dossier en a une autre : une réponse donnée sur l'ancien
    scan ne vaut pas pour le nouveau.
    """
    h = hashlib.sha256()
    for role in ROLE_ORDER:
        if not files.get(role):
            continue
        h.update(role.encode("utf-8") + b"\0")
        with open(files[role], "rb") as f:
            for bloc in iter(lambda: f.read(1 << 20), b""):
                h.update(bloc)
        h.update(b"\0")
    return h.hexdigest()[:16]


def _vec(v):
    return None if v is None else np.round(np.asarray(v, dtype=float), 4).tolist()


def export_case(patient: str, files: dict, analysis: dict,
                export_dir: str) -> dict:
    """
    Exporte un cas pour la page de validation. Retourne un dict :
      site  : entrée du cas dans site/lot.json
      prive : mesures de l'export (taille, écart de compression...)
    """

    cid = case_id(patient)
    case_dir = os.path.join(export_dir, "site", "cas", cid)
    if os.path.isdir(case_dir):
        shutil.rmtree(case_dir)
    views_dir = os.path.join(case_dir, "vues")
    models_dir = os.path.join(case_dir, "modeles")
    os.makedirs(views_dir)
    os.makedirs(models_dir)

    # Vues fixes : mêmes cadrages que pour Jev, sans les trous surlignés
    vues = []
    with tempfile.TemporaryDirectory() as tmp:
        pngs = render_views(analysis, tmp, show_holes=False)
        for name in VIEW_DESCRIPTIONS:
            if name not in pngs:
                continue
            img = Image.open(pngs[name]).convert("RGB")
            img.thumbnail((EXPORT_IMAGE_SIZE, EXPORT_IMAGE_SIZE))
            filename = f"{name}.jpg"
            img.save(os.path.join(views_dir, filename), format="JPEG",
                     quality=EXPORT_JPEG_QUALITY)
            vues.append({
                "nom": name,
                "fichier": f"vues/{filename}",
                "description": VIEW_DESCRIPTIONS[name],
            })

    # Modèles 3D : fichiers d'origine complets, dans leur repère commun
    modeles, mesures = [], {}
    for role in ROLE_ORDER:
        if not files.get(role):
            continue
        data, info = encode_mesh_draco(files[role])
        filename = f"{role}.drc"
        with open(os.path.join(models_dir, filename), "wb") as f:
            f.write(data)
        modeles.append({
            "role": role,
            "fichier": f"modeles/{filename}",
            "couleur": ROLES[role][0],
            "libelle": ROLES[role][2],
            "nb_triangles": info["nb_triangles"],
            "taille_ko": info["taille_ko"],
        })
        mesures[role] = {"fichier_source": os.path.basename(files[role])} | info
        print(f"  {role:12s} {info['taille_stl_ko']} Ko -> {info['taille_ko']} Ko"
              f"  (écart max {info['ecart_max_um']} µm)")

    # Repère de l'arcade et site implantaire : servent aux vues
    # prédéfinies du viewer 3D (vue occlusale, zoom sur le site)
    site = None
    if analysis["roi_center"] is not None:
        site = {
            "centre": _vec(analysis["roi_center"]),
            "rayon_mm": round(float(analysis["roi_radius"]), 2),
        }

    entry = {
        "id": cid,
        "empreinte": case_fingerprint(files),
        "arcade_de_travail": files.get("arcade") or "inconnue",
        "vues": vues,
        "modeles": modeles,
        "repere": {
            "centre": _vec(analysis["center"]),
            "occlusal": _vec(analysis["occ"]),
            "longitudinal": _vec(analysis["long"]),
            "transversal": _vec(analysis["trans"]),
        },
        "site_implantaire": site,
    }
    return {"site": entry, "prive": {"modeles": mesures}}


def _prepare_export_dir(export_dir: str):
    """Vide un export précédent ; refuse un dossier qui n'en est pas un."""

    marker = os.path.join(export_dir, EXPORT_MARKER)
    if os.path.isdir(export_dir) and os.listdir(export_dir):
        if not os.path.isfile(marker):
            raise SystemExit(
                f"{export_dir} n'est pas vide et ne vient pas d'un export : "
                "choisis un autre dossier pour --export."
            )
        for sub in ("site", "prive"):
            shutil.rmtree(os.path.join(export_dir, sub), ignore_errors=True)
        if os.path.isfile(os.path.join(export_dir, EXPORT_ARCHIVE)):
            os.remove(os.path.join(export_dir, EXPORT_ARCHIVE))
    os.makedirs(export_dir, exist_ok=True)
    with open(marker, "w", encoding="utf-8") as f:
        f.write("Dossier généré par controle_scan_jev.py --export\n")


def _jev_stability(runs: list):
    """Part des appels réussis qui donnent le choix majoritaire."""

    choices = [r["choix"] for r in runs if "choix" in r]
    if len(choices) < 2:
        return None
    # En cas d'égalité, le choix du premier appel (celui retenu) l'emporte
    top = max(choices, key=lambda c: (choices.count(c), -choices.index(c)))
    return {
        "choix_majoritaire": top,
        "accord": round(choices.count(top) / len(choices), 3),
        "nb_appels": len(choices),
    }


def write_export(results: list, export_dir: str, args) -> tuple:
    """Écrit site/lot.json et prive/decisions_jev.json."""

    date = datetime.now().isoformat(timespec="seconds")
    site_cases, private_cases = [], []

    for r in results:
        cid = case_id(r["patient"])
        record = {
            "id": cid,
            "patient": r["patient"],
            "groupe": case_group(cid, args.part_test),
            "statut": r["statut"],
            "decision": r["decision"],
            "motif": r["motif"],
        }
        if r["statut"] == "erreur" or "export" not in r:
            record["erreur"] = r.get("erreur") or r.get(
                "erreur_export", "export impossible")
            record["sur_le_site"] = False
            private_cases.append(record)
            continue

        runs = r.get("jev_repetitions", [])
        record |= {
            "sur_le_site": True,
            "empreinte": r["export"]["site"]["empreinte"],
            "confiance": r["confiance"],
            "alertes_automatiques": r["metrics"]["alertes_automatiques"],
            "informations": r["metrics"]["informations"],
            "jev_appels": [
                {k: v for k, v in run.items() if k != "reponse"}
                for run in runs
            ],
            "stabilite_jev": _jev_stability(runs),
            "export": r["export"]["prive"],
        }
        private_cases.append(record)
        site_cases.append(r["export"]["site"])

    site_cases.sort(key=lambda c: case_order_key(c["id"]))

    lot = {
        "version": EXPORT_FORMAT_VERSION,
        "date": date,
        "cas": site_cases,
    }
    private = {
        "version": EXPORT_FORMAT_VERSION,
        "date": date,
        "version_prompt": PROMPT_VERSION,
        "seuil_confiance": args.seuil_confiance,
        "repetitions": args.repetitions,
        "part_test": args.part_test,
        "jev": not args.sans_jev,
        "cas": private_cases,
    }

    site_dir = os.path.join(export_dir, "site")
    private_dir = os.path.join(export_dir, "prive")
    os.makedirs(site_dir, exist_ok=True)
    os.makedirs(private_dir, exist_ok=True)
    lot_path = os.path.join(site_dir, "lot.json")
    private_path = os.path.join(private_dir, "decisions_jev.json")
    with open(lot_path, "w", encoding="utf-8") as f:
        json.dump(lot, f, indent=2, ensure_ascii=False)
    with open(private_path, "w", encoding="utf-8") as f:
        json.dump(private, f, indent=2, ensure_ascii=False)
    write_export_archive(export_dir)
    return lot_path, private_path


def write_export_archive(export_dir: str) -> str:
    """
    DOSSIER/lot.zip : site/ et prive/, à déposer tel quel dans
    l'administration du serveur de validation (page /admin). Les vues et
    modèles, déjà compressés, sont stockés sans recompression.
    """
    chemin = os.path.join(export_dir, EXPORT_ARCHIVE)
    with zipfile.ZipFile(chemin + ".part", "w") as z:
        for sub in ("site", "prive"):
            racine = os.path.join(export_dir, sub)
            for dossier, _, fichiers in os.walk(racine):
                for nom in sorted(fichiers):
                    complet = os.path.join(dossier, nom)
                    arc = os.path.relpath(complet, export_dir).replace(os.sep, "/")
                    methode = (zipfile.ZIP_DEFLATED if nom.endswith(".json")
                               else zipfile.ZIP_STORED)
                    z.write(complet, arc, compress_type=methode)
    os.replace(chemin + ".part", chemin)
    return chemin

# ============================================================
# RAPPORT HTML
# ============================================================

# Images intégrées au rapport (JPEG) : le fichier HTML est autonome
REPORT_JPEG_QUALITY = 85

DECISION_STYLES = {
    "CONFORME_PRODUCTION": ("ok", "Conforme production"),
    "NON_CONFORME": ("ko", "Non conforme"),
    "CONTROLE_HUMAIN": ("warn", "Contrôle humain"),
    "NON_CLASSE": ("neutral", "Non classé"),
    "ERREUR": ("err", "Erreur"),
}

REPORT_CSS = """
:root {
  --bg: #f6f7f9; --card: #ffffff; --text: #1d2330; --muted: #5d6677;
  --border: #dde1e7; --accent: #2f6fdb;
  --ok-bg: #e3f4e8; --ok-fg: #1d6b38;
  --ko-bg: #fbe4e4; --ko-fg: #a12828;
  --warn-bg: #fdf0d8; --warn-fg: #8a5800;
  --neutral-bg: #e9ecf1; --neutral-fg: #48505e;
  --err-bg: #f1dcea; --err-fg: #85245f;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14171c; --card: #1d2129; --text: #e5e8ee; --muted: #9aa3b2;
    --border: #2f3542; --accent: #6ea0ff;
    --ok-bg: #173523; --ok-fg: #7fd69b;
    --ko-bg: #401c1c; --ko-fg: #ff9b9b;
    --warn-bg: #3d2f12; --warn-fg: #f3c56b;
    --neutral-bg: #2a303b; --neutral-fg: #c3cad6;
    --err-bg: #3b1a31; --err-fg: #f0a0d2;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
}
main { max-width: 1200px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 1.6rem; margin: 0 0 4px; }
h2 { font-size: 1.25rem; margin: 0; }
h3 { font-size: 1rem; margin: 20px 0 8px; color: var(--muted); }
.sub { color: var(--muted); margin: 0 0 24px; }
.card {
  background: var(--card); border: 1px solid var(--border);
  border-radius: 10px; padding: 16px 20px; margin-bottom: 20px;
}
.counters { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }
.counter {
  flex: 1 1 150px; background: var(--card); border: 1px solid var(--border);
  border-radius: 10px; padding: 12px 16px;
}
.counter b { display: block; font-size: 1.6rem; }
.counter span { color: var(--muted); font-size: .9rem; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td {
  text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th { color: var(--muted); font-weight: 600; font-size: .85rem; }
td.num { font-variant-numeric: tabular-nums; }
a { color: var(--accent); }
.badge {
  display: inline-block; padding: 2px 10px; border-radius: 999px;
  font-size: .82rem; font-weight: 600; white-space: nowrap;
}
.ok { background: var(--ok-bg); color: var(--ok-fg); }
.ko { background: var(--ko-bg); color: var(--ko-fg); }
.warn { background: var(--warn-bg); color: var(--warn-fg); }
.neutral { background: var(--neutral-bg); color: var(--neutral-fg); }
.err { background: var(--err-bg); color: var(--err-fg); }
.head { display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
        justify-content: space-between; }
.motif { color: var(--muted); }
ul.alerts { margin: 0; padding-left: 20px; }
ul.alerts li { color: var(--warn-fg); }
.kv { display: grid; grid-template-columns: max-content 1fr; gap: 4px 16px; }
.kv dt { color: var(--muted); }
.kv dd { margin: 0; overflow-wrap: anywhere; }
@media (max-width: 560px) {
  .kv { grid-template-columns: 1fr; gap: 0; }
  .kv dd { margin-bottom: 8px; }
}
.sub { overflow-wrap: anywhere; }
.gallery {
  display: grid; gap: 12px;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
}
.gallery figure { margin: 0; }
.gallery img {
  cursor: zoom-in; width: 100%; height: auto; display: block; border-radius: 6px;
  border: 1px solid var(--border); background: #fff;
}
.gallery figcaption { font-size: .82rem; color: var(--muted); margin-top: 4px; }
pre {
  background: var(--bg); border: 1px solid var(--border); border-radius: 6px;
  padding: 12px; overflow-x: auto; font-size: .8rem;
}
details summary { cursor: pointer; color: var(--accent); margin-top: 12px; }
.error { color: var(--err-fg); white-space: pre-wrap; }
#lightbox {
  position: fixed; inset: 0; display: none; align-items: center;
  justify-content: center; background: rgba(0, 0, 0, .85);
  cursor: zoom-out; padding: 16px; z-index: 10;
}
#lightbox.open { display: flex; }
#lightbox img { max-width: 100%; max-height: 100%; border-radius: 6px; }
"""


def _badge(decision: str) -> str:
    cls, label = DECISION_STYLES.get(decision, ("neutral", decision))
    return f'<span class="badge {cls}">{html.escape(label)}</span>'


def _jev_comments(res: dict) -> list:
    """Champs textuels de la réponse Jev (justification, etc.)."""

    answer = ((res.get("jev") or {}).get("answers") or {}).get(
        "decision_production") or {}
    return [
        (k, v) for k, v in answer.items()
        if k not in ("choice", "confidence") and isinstance(v, str) and v
    ]


def _patient_section(res: dict) -> str:
    e = html.escape
    pid = "p-" + _safe_name(res["patient"])
    parts = [
        f'<section class="card" id="{pid}">',
        '<div class="head">',
        f'<h2>{e(res["patient"])}</h2>',
        f'<div>{_badge(res["decision"])} '
        f'<span class="motif">{e(res.get("motif") or "")}</span></div>',
        "</div>",
    ]

    if res["statut"] == "erreur":
        parts.append(f'<p class="error">{e(res["erreur"])}</p></section>')
        return "\n".join(parts)

    m = res["metrics"]

    # Fichiers
    parts.append("<h3>Fichiers</h3><div class='table-wrap'><table>")
    parts.append(
        "<tr><th>Rôle</th><th>Fichier</th><th>Couleur</th><th>Sommets</th>"
        "<th>Taille (mm)</th><th>Débris retirés</th><th>Petits trous</th></tr>"
    )
    for role, info in m["fichiers"].items():
        parts.append(
            f"<tr><td>{e(ROLES[role][2])}</td><td>{e(info['fichier'])}</td>"
            f"<td>{e(info['couleur'])}</td>"
            f"<td class='num'>{info['nb_sommets']}</td>"
            f"<td class='num'>{info['taille_mm']}</td>"
            f"<td class='num'>{info['debris_retires']}</td>"
            f"<td class='num'>{info['petits_trous']}</td></tr>"
        )
    parts.append("</table></div>")

    # Mesures clés
    kv = [("Arcade de travail", m.get("arcade_de_travail"))]
    sup = m.get("superposition_scanbody_arcade")
    if sup:
        kv.append(("Recouvrement scanbody/arcade",
                   f"{sup['fraction_recouvrement'] * 100:.1f} %"))
        kv.append(("Écart superposition (médian / p90)",
                   f"{sup['ecart_median_mm']} / {sup['ecart_p90_mm']} mm"))
    sb = m.get("scanbody_detecte")
    if "scanbody" in m["fichiers"]:
        kv.append(("Scanbody détecté",
                   f"oui, {sb['taille_mm']} mm" if sb else "non"))
    pre = m.get("comparaison_preop")
    if pre:
        zm = pre.get("zone_modifiee")
        kv.append(("Zone modifiée vs pré-opératoire",
                   f"oui, {zm['taille_mm']} mm" if zm else "non détectée"))
    if m.get("fichiers_ignores"):
        kv.append(("Fichiers ignorés", ", ".join(m["fichiers_ignores"])))
    occ = m.get("occlusion")
    if occ:
        kv.append(("Distance minimale entre arcades",
                   f"{occ['distance_min_mm']} mm"))
        kv.append((f"Points en contact (< {occ['seuil_contact_mm']} mm)",
                   occ["points_en_contact"]))
    if res.get("confiance") is not None:
        kv.append(("Confiance Jev", res["confiance"]))
    parts.append("<h3>Mesures</h3><dl class='kv'>")
    parts += [f"<dt>{e(k)}</dt><dd>{e(str(v))}</dd>" for k, v in kv]
    parts.append("</dl>")

    # Alertes
    parts.append("<h3>Alertes automatiques</h3>")
    if m["alertes_automatiques"]:
        parts.append("<ul class='alerts'>")
        parts += [f"<li>{e(a)}</li>" for a in m["alertes_automatiques"]]
        parts.append("</ul>")
    else:
        parts.append("<p>Aucune.</p>")
    if m.get("informations"):
        parts.append("<h3>Informations</h3><ul>")
        parts += [f"<li>{e(i)}</li>" for i in m["informations"]]
        parts.append("</ul>")

    # Avis Jev
    comments = _jev_comments(res)
    if comments:
        parts.append("<h3>Avis Jev</h3>")
        parts += [
            f"<p><b>{e(k)} :</b> {e(v)}</p>" for k, v in comments
        ]

    # Images
    if res["images"]:
        parts.append("<h3>Vues</h3><div class='gallery'>")
        for name in VIEW_DESCRIPTIONS:
            if name not in res["images"]:
                continue
            src = "data:image/jpeg;base64," + encode_image_base64(
                res["images"][name], quality=REPORT_JPEG_QUALITY,
            )
            parts.append(
                f"<figure><img src='{src}' loading='lazy' alt='{e(name)}' "
                f"title='Cliquer pour agrandir'>"
                f"<figcaption>{e(VIEW_DESCRIPTIONS[name])}</figcaption>"
                "</figure>"
            )
        parts.append("</div>")

    parts.append("<details><summary>Mesures brutes (JSON)</summary><pre>"
                 + e(json.dumps(m, indent=2, ensure_ascii=False))
                 + "</pre></details>")
    if res.get("jev"):
        parts.append("<details><summary>Réponse Jev brute</summary><pre>"
                     + e(json.dumps(res["jev"], indent=2, ensure_ascii=False))
                     + "</pre></details>")

    parts.append("</section>")
    return "\n".join(parts)


def write_html_report(results: list, report_dir: str, source: str) -> str:
    os.makedirs(report_dir, exist_ok=True)
    e = html.escape
    now = datetime.now().strftime("%d/%m/%Y %H:%M")

    counts = {}
    for r in results:
        counts[r["decision"]] = counts.get(r["decision"], 0) + 1

    counters = [
        f"<div class='counter'><b>{len(results)}</b><span>cas analysés</span>"
        "</div>"
    ] + [
        f"<div class='counter'><b>{counts[d]}</b>{_badge(d)}</div>"
        for d in DECISION_STYLES if d in counts
    ]

    rows = []
    for r in results:
        m = r.get("metrics") or {}
        alerts = m.get("alertes_automatiques")
        rows.append(
            "<tr>"
            f"<td><a href='#p-{_safe_name(r['patient'])}'>"
            f"{e(r['patient'])}</a></td>"
            f"<td>{e(m.get('arcade_de_travail', '-'))}</td>"
            f"<td>{_badge(r['decision'])}</td>"
            f"<td class='num'>"
            f"{'-' if r.get('confiance') is None else r['confiance']}</td>"
            f"<td class='num'>{'-' if alerts is None else len(alerts)}</td>"
            f"<td class='motif'>{e(r.get('motif') or '')}</td>"
            "</tr>"
        )

    doc = f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Contrôle des empreintes</title>
<style>{REPORT_CSS}</style>
</head>
<body>
<main>
<h1>Contrôle qualité des empreintes implantaires</h1>
<p class="sub">Source : {e(source)} · généré le {now}</p>
<div class="counters">{''.join(counters)}</div>
<section class="card">
<h2>Synthèse</h2>
<div class="table-wrap"><table>
<tr><th>Patient</th><th>Arcade</th><th>Décision</th><th>Confiance</th>
<th>Alertes</th><th>Motif</th></tr>
{''.join(rows)}
</table></div>
</section>
{''.join(_patient_section(r) for r in results)}
</main>
<div id="lightbox"><img alt=""></div>
<script>
(function () {{
  var box = document.getElementById("lightbox"), big = box.firstChild;
  document.addEventListener("click", function (ev) {{
    var t = ev.target;
    if (t.matches(".gallery img")) {{
      big.src = t.src; big.alt = t.alt; box.classList.add("open");
    }} else if (box.contains(t)) {{
      box.classList.remove("open");
    }}
  }});
  document.addEventListener("keydown", function (ev) {{
    if (ev.key === "Escape") box.classList.remove("open");
  }});
}})();
</script>
</body>
</html>
"""
    path = os.path.join(report_dir, "rapport.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path


# ============================================================
# PROGRAMME PRINCIPAL
# ============================================================

def parse_args():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--lot", nargs="?", const="./cas_patient",
                   help="dossier dont chaque sous-dossier est un cas patient "
                   "(défaut : ./cas_patient)")
    p.add_argument("--dossier", help="dossier contenant les STL d'un seul "
                   "cas (détection automatique des rôles d'après les noms)")
    p.add_argument("--travail", help="STL de l'arcade de travail")
    p.add_argument("--scanbody", help="STL du scan scanbody")
    p.add_argument("--antagoniste", help="STL de l'arcade antagoniste")
    p.add_argument("--preop", help="STL pré-opératoire de l'arcade de travail "
                   "(utilisé pour localiser le site sans scan scanbody)")
    p.add_argument("--arcade", choices=["maxillaire", "mandibule"],
                   help="arcade de travail (sinon déduite des noms)")
    p.add_argument("--roi", help="impose le centre des agrandissements "
                   "'x,y,z' en mm (sinon : scanbody détecté ; pas en mode lot)")
    p.add_argument("--sortie", default="./renders_test",
                   help="dossier des images et du rapport "
                   "(défaut : ./renders_test)")
    p.add_argument("--seuil-confiance", type=float, default=0.5)
    p.add_argument("--sans-jev", action="store_true",
                   help="analyse et rendus uniquement, sans appel à Jev")
    p.add_argument("--repetitions", type=int, default=1,
                   help="nombre d'appels à Jev par cas, pour mesurer la "
                   "stabilité de ses décisions (défaut : 1 ; la décision "
                   "retenue est celle du premier appel)")
    p.add_argument("--export", metavar="DOSSIER",
                   help="exporte aussi les cas pour la page de validation : "
                   "DOSSIER/site (à copier sur le serveur) et DOSSIER/prive "
                   "(décisions de Jev, à garder sur le PC)")
    p.add_argument("--part-test", type=float, default=0.3,
                   help="avec --export : part des cas réservés à la mesure "
                   "finale, jamais utilisés pour ajuster le prompt "
                   "(défaut : 0.3)")
    args = p.parse_args()
    if args.repetitions < 1:
        p.error("--repetitions doit être au moins 1.")
    if not 0 <= args.part_test < 1:
        p.error("--part-test doit être compris entre 0 et 1 (exclu).")
    return args


def _files_from_args(args) -> dict:
    name = os.path.basename(args.travail).lower()
    return {
        "travail": args.travail,
        "scanbody": args.scanbody,
        "antagoniste": args.antagoniste,
        "preop": args.preop,
        "arcade": (
            "mandibule" if any(k in name for k in ("lower", "mandib"))
            else "maxillaire" if any(k in name for k in ("upper", "maxil"))
            else None
        ),
    }


def main():
    args = parse_args()

    roi = None
    if args.roi:
        if args.lot:
            raise SystemExit("--roi n'est pas utilisable avec --lot.")
        roi = [float(x) for x in args.roi.replace(";", ",").split(",")]
        if len(roi) != 3:
            raise SystemExit("--roi doit être de la forme 'x,y,z'.")

    api_key = None
    if not args.sans_jev:
        api_key = os.getenv("TYPESAFE_API_KEY")
        if not api_key:
            raise SystemExit(
                "TYPESAFE_API_KEY n'est pas définie : ajoute-la dans un "
                "fichier .env à côté du script (voir .env.example), ou "
                "utilise --sans-jev pour ne générer que les rendus."
            )

    # Liste des cas : (nom du patient, dossier ou None, fichiers ou None)
    if args.lot:
        folders = find_patient_folders(args.lot)
        if not folders:
            raise SystemExit(
                f"Aucun sous-dossier contenant des STL dans {args.lot}."
            )
        cases = [(name, path, None) for name, path in folders]
        source = args.lot
    elif args.dossier:
        name = os.path.basename(os.path.normpath(args.dossier))
        cases = [(name, args.dossier, None)]
        source = args.dossier
    elif args.travail:
        name = os.path.splitext(os.path.basename(args.travail))[0]
        cases = [(name, None, _files_from_args(args))]
        source = args.travail
    else:
        raise SystemExit("Indique --lot, --dossier ou --travail.")

    if args.export:
        _draco()  # vérifie la dépendance avant de lancer le lot
        _prepare_export_dir(args.export)

    results = []
    for k, (patient, folder, files) in enumerate(cases, 1):
        print("\n" + "=" * 60)
        print(f"[{k}/{len(cases)}] {patient}")
        print("=" * 60)

        out_dir = (
            os.path.join(args.sortie, _safe_name(patient))
            if len(cases) > 1 or args.lot else args.sortie
        )
        try:
            if files is None:
                files = detect_files(folder)
            if args.arcade:
                files["arcade"] = args.arcade
            results.append(process_case(
                patient, files, out_dir, roi, api_key, args.seuil_confiance,
                repetitions=args.repetitions, export_dir=args.export,
            ))
        except Exception as exc:  # un cas en échec ne bloque pas le lot
            print(f"ERREUR : {exc}")
            results.append({
                "patient": patient,
                "statut": "erreur",
                "erreur": f"{type(exc).__name__} : {exc}",
                "decision": "ERREUR",
                "motif": "analyse impossible",
            })

    report = write_html_report(results, args.sortie, source)

    print("\n" + "=" * 60)
    print("RÉCAPITULATIF")
    print("=" * 60)
    for r in results:
        print(f"  {r['patient']:30s} {r['decision']:20s} {r['motif']}")
    print(f"\nRapport HTML : {report}")

    if args.export:
        lot_path, private_path = write_export(results, args.export, args)
        print(f"Export pour le site : {os.path.dirname(lot_path)}")
        print(f"Décisions de Jev (à garder sur le PC) : {private_path}")
        print("Archive à déposer dans l'administration du serveur : "
              f"{os.path.join(args.export, EXPORT_ARCHIVE)}")


if __name__ == "__main__":
    main()
