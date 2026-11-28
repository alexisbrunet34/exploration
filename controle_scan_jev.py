"""
Contrôle qualité d'une empreinte numérique implantaire exportée en
plusieurs fichiers STL, avant envoi au prothésiste.

Fichiers attendus (déjà alignés dans le même repère, comme à l'export
de la plupart des scanners intra-oraux) :
    - arcade de travail  (ex. UpperJaw.stl)       obligatoire
    - scan du scanbody   (ex. ScanbodyUpper.stl)  recommandé
    - antagoniste        (ex. LowerJaw.stl)       recommandé

Étapes :
    1. Analyse : nettoyage, repère de l'arcade, petits trous, localisation
       automatique du scanbody, superposition scanbody/arcade, contacts
       occlusaux.
    2. Rendus : une couleur par fichier, recto/verso identiques, vues
       globales + agrandissements du scanbody et du site implantaire.
    3. Classification par Jev, sécurisée par un seuil de confiance et
       des alertes automatiques.

Exemples :
    python controle_scan_jev.py --dossier ./cas_patient
    python controle_scan_jev.py --travail UpperJaw.stl \\
        --scanbody ScanbodyUpper.stl --antagoniste LowerJaw.stl
    python controle_scan_jev.py --dossier ./cas_patient --sans-jev

Variables d'environnement :
    TYPESAFE_API_KEY   clé API Jev (obligatoire sauf avec --sans-jev)
    TYPESAFE_API_URL   défaut : https://jevtypesafeai.com/api/v1/decide
"""

import argparse
import base64
import glob
import io
import json
import os
import warnings

import numpy as np
import pyvista as pv
import requests
from PIL import Image


# ============================================================
# CONFIGURATION
# ============================================================

pv.OFF_SCREEN = True
warnings.filterwarnings("ignore", category=pv.PyVistaFutureWarning)

TYPESAFE_API_URL = os.getenv(
    "TYPESAFE_API_URL",
    "https://jevtypesafeai.com/api/v1/decide",
)

# Couleur et nom lisible de chaque rôle
ROLES = {
    "travail": ("#E8E4D9", "beige", "arcade de travail"),
    "scanbody": ("#E6A57E", "orange", "scan du scanbody"),
    "antagoniste": ("#9EC1E6", "bleu", "arcade antagoniste"),
}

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

def detect_files(folder: str) -> dict:
    """Attribue un rôle à chaque STL d'un dossier d'après son nom."""

    files = sorted(glob.glob(os.path.join(folder, "*.stl")))
    files += sorted(glob.glob(os.path.join(folder, "*.STL")))

    def jaw_of(name):
        n = name.lower()
        if any(k in n for k in ("upper", "maxil", "superieur", "sup_")):
            return "maxillaire"
        if any(k in n for k in ("lower", "mandib", "inferieur", "inf_")):
            return "mandibule"
        return None

    scanbody, jaws = None, {}
    for f in files:
        name = os.path.basename(f)
        if "scanbody" in name.lower() or "scan_body" in name.lower():
            scanbody = f
        elif jaw_of(name):
            jaws[jaw_of(name)] = f

    if scanbody is None:
        raise ValueError(
            "Aucun fichier contenant 'scanbody' dans le dossier : "
            "utilise --travail / --scanbody / --antagoniste."
        )

    jaw = jaw_of(os.path.basename(scanbody))
    if jaw is None or jaw not in jaws:
        raise ValueError(
            "Impossible de savoir à quelle arcade appartient le scanbody : "
            "utilise --travail / --scanbody / --antagoniste."
        )

    other = "mandibule" if jaw == "maxillaire" else "maxillaire"

    return {
        "travail": jaws[jaw],
        "scanbody": scanbody,
        "antagoniste": jaws.get(other),
        "arcade": jaw,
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
    for role in ("travail", "scanbody", "antagoniste"):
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

    occlusion = None
    if "antagoniste" in scans:
        occlusion = occlusion_analysis(scans["antagoniste"], travail)

    # Zone d'intérêt : scanbody détecté, ou coordonnées imposées
    roi_center, roi_radius = None, None
    if roi_override is not None:
        roi_center = np.asarray(roi_override, dtype=float)
        roi_radius = ROI_RADIUS_MIN_MM
    elif sb is not None:
        roi_center = sb["centre"]
        roi_radius = max(ROI_RADIUS_MIN_MM, 0.75 * sb["taille_mm"])

    # Alertes déterministes
    alertes = []
    if "scanbody" not in scans:
        alertes.append("Aucun fichier scanbody fourni.")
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
        "occlusion": occlusion,
        "roi_center": roi_center,
        "roi_radius": roi_radius,
        "alertes": alertes,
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

    if a["superposition"] is not None:
        metrics["superposition_scanbody_arcade"] = a["superposition"]
    if a["scanbody_site"] is not None:
        metrics["scanbody_detecte"] = {
            "taille_mm": round(a["scanbody_site"]["taille_mm"], 1),
            "centre_mm": np.round(a["scanbody_site"]["centre"], 2).tolist(),
        }
    if a["occlusion"] is not None:
        metrics["occlusion"] = a["occlusion"]

    metrics["alertes_automatiques"] = a["alertes"]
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
    "scanbody_occlusal": "agrandissement du scanbody, vue occlusale",
    "scanbody_a": "agrandissement du scanbody, vue latérale côté A",
    "scanbody_b": "agrandissement du scanbody, vue latérale côté B",
    "scanbody_oblique": "agrandissement du scanbody, vue oblique à 45°",
    "site_occlusal": "arcade de travail autour du site implantaire, vue occlusale",
    "site_oblique": "arcade de travail autour du site implantaire, vue oblique",
}


def render_views(a: dict, output_dir: str) -> dict:
    os.makedirs(output_dir, exist_ok=True)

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
        zoom=1.2, holes=a["holes"]["travail"],
    )

    if "scanbody" in scans:
        paths["occlusale_scanbody"] = _shoot(
            [(scans["scanbody"], "scanbody")], out("occlusale_scanbody"),
            np.asarray(scans["scanbody"].center), occ, long_ax,
            float(scans["scanbody"].length),
            "Scan scanbody - vue occlusale",
            zoom=1.2, holes=a["holes"]["scanbody"],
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
            zoom=1.2, holes=a["holes"]["antagoniste"],
        )

    roi_c, roi_r = a["roi_center"], a["roi_radius"]

    if roi_c is not None:
        # Les zooms sont orientés face occlusale vers le haut de l'image
        oblique = _normalize(occ + trans + 0.5 * long_ax)

        if "scanbody" in scans:
            sb_part = clip_region(scans["scanbody"], roi_c, roi_r, occ)
            sb_holes = holes_near(a["holes"]["scanbody"], roi_c, roi_r)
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
        site_holes = holes_near(a["holes"]["travail"], roi_c, roi_r)
        if site is not None:
            for name, direction, up, label in [
                ("site_occlusal", occ, long_ax, "Site implantaire - occlusal"),
                ("site_oblique", oblique, occ, "Site implantaire - oblique"),
            ]:
                paths[name] = _shoot(
                    [(site, "travail")], out(name), roi_c,
                    direction, up, roi_r * 2, label, holes=site_holes,
                )

    # Grilles de contrôle visuel local (non envoyées à Jev)
    globales = [paths[k] for k in (
        "occlusale_travail", "occlusale_scanbody",
        "occlusion_a", "occlusion_b",
    ) if k in paths]
    zooms = [paths[k] for k in (
        "scanbody_occlusal", "scanbody_a", "scanbody_b", "scanbody_oblique",
        "site_occlusal", "site_oblique",
    ) if k in paths]
    if globales:
        _grid(globales, os.path.join(output_dir, "grille_globale.png"))
    if zooms:
        _grid(zooms, os.path.join(output_dir, "grille_zoom.png"))

    return paths


# ============================================================
# CLASSIFICATION PAR JEV
# ============================================================

def encode_image_base64(image_path: str, max_size: int = 1024) -> str:
    img = Image.open(image_path).convert("RGB")
    img.thumbnail((max_size, max_size))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def build_state(metrics: dict, image_names: list) -> str:
    legend = "\n".join(
        f"- {ROLES[role][1]} : {ROLES[role][2]} ({info['fichier']})"
        for role, info in metrics["fichiers"].items()
    )
    views = "\n".join(
        f"- vue_{n} : {VIEW_DESCRIPTIONS[n]}" for n in image_names
    )

    return (
        "Contrôle qualité d'une empreinte numérique pour une prothèse "
        "implanto-portée. L'export contient des fichiers STL séparés, "
        "alignés dans le même repère :\n"
        f"{legend}\n\n"

        "Le scan du scanbody est une reprise locale de l'arcade de travail "
        "avec le scanbody vissé sur l'implant. Le scanbody a été localisé "
        "automatiquement comme la zone de ce scan absente de l'arcade de "
        "travail ; les agrandissements sont centrés dessus.\n\n"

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

        "Mesures géométriques et alertes automatiques :\n"
        f"{json.dumps(metrics, ensure_ascii=False)}\n"
    )


INSTRUCTIONS = (
    "Tu es un prothésiste dentaire senior spécialisé en implantologie "
    "numérique et en contrôle qualité des empreintes CAO/FAO.\n\n"

    "OBJECTIF : décider si la prothèse implanto-portée peut être fabriquée "
    "à partir de ces fichiers, sans nouvelle empreinte.\n\n"

    "Examine en priorité :\n"
    "1. Le scanbody (vues scanbody_*) : géométrie complète et nette, sommet "
    "et faces latérales capturés, méplat ou repère d'indexation visible, "
    "pas de trou, de surface dédoublée ni de déformation.\n"
    "2. Le site implantaire sur l'arcade de travail (vues site_*) : profil "
    "d'émergence et gencive autour de l'implant lisibles, sans trou.\n"
    "3. Les dents adjacentes et les zones de contact proximal.\n"
    "4. L'occlusion (vues occlusion_*) : antagoniste présent et en contact "
    "avec l'arcade de travail.\n"
    "5. Les alertes automatiques fournies dans les mesures.\n\n"

    "RÈGLES :\n"
    "- CONFORME_PRODUCTION : scanbody complet et net, site lisible, "
    "occlusion enregistrée, aucun défaut critique visible. Les "
    "irrégularités en périphérie des scans ne justifient pas un refus.\n"
    "- NON_CONFORME : uniquement si un défaut VISIBLE et localisable "
    "compromet la fabrication (scanbody incomplet, trou sur le site, "
    "occlusion absente...).\n"
    "- CONTROLE_HUMAIN : une zone critique ne peut pas être évaluée sur "
    "les images fournies.\n\n"

    "Retourne une seule décision parmi les 3 choix."
)

CRITERIA = {
    "CONFORME_PRODUCTION": (
        "Scanbody complet et net, site implantaire et occlusion "
        "exploitables, aucun défaut critique visible."
    ),
    "NON_CONFORME": (
        "Un défaut critique visible et localisable empêche la fabrication "
        "fiable sans reprise de l'empreinte."
    ),
    "CONTROLE_HUMAIN": (
        "Une zone critique indispensable ne peut pas être évaluée avec "
        "certitude à partir des images fournies."
    ),
}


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
# PROGRAMME PRINCIPAL
# ============================================================

def parse_args():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dossier", help="dossier contenant les STL (détection "
                   "automatique des rôles d'après les noms de fichiers)")
    p.add_argument("--travail", help="STL de l'arcade de travail")
    p.add_argument("--scanbody", help="STL du scan scanbody")
    p.add_argument("--antagoniste", help="STL de l'arcade antagoniste")
    p.add_argument("--arcade", choices=["maxillaire", "mandibule"],
                   help="arcade de travail (sinon déduite des noms)")
    p.add_argument("--roi", help="impose le centre des agrandissements "
                   "'x,y,z' en mm (sinon : scanbody détecté)")
    p.add_argument("--sortie", default="./renders_test",
                   help="dossier des images (défaut : ./renders_test)")
    p.add_argument("--seuil-confiance", type=float, default=0.5)
    p.add_argument("--sans-jev", action="store_true",
                   help="analyse et rendus uniquement, sans appel à Jev")
    return p.parse_args()


def main():
    args = parse_args()

    if args.dossier:
        files = detect_files(args.dossier)
    elif args.travail:
        name = os.path.basename(args.travail).lower()
        files = {
            "travail": args.travail,
            "scanbody": args.scanbody,
            "antagoniste": args.antagoniste,
            "arcade": (
                "mandibule" if any(k in name for k in ("lower", "mandib"))
                else "maxillaire" if any(k in name for k in ("upper", "maxil"))
                else None
            ),
        }
    else:
        raise SystemExit("Indique --dossier ou --travail.")

    if args.arcade:
        files["arcade"] = args.arcade

    for role in ("travail", "scanbody", "antagoniste"):
        if files.get(role) and not os.path.isfile(files[role]):
            raise FileNotFoundError(f"Fichier introuvable : {files[role]}")

    print("Fichiers :")
    for role in ("travail", "scanbody", "antagoniste"):
        print(f"  {role:12s} : {files.get(role) or '(absent)'}")
    print(f"  arcade de travail : {files.get('arcade') or 'inconnue'}")

    roi = None
    if args.roi:
        roi = [float(x) for x in args.roi.replace(";", ",").split(",")]
        if len(roi) != 3:
            raise SystemExit("--roi doit être de la forme 'x,y,z'.")

    print("\n1. Analyse...")
    analysis = analyze_case(files, roi_override=roi)
    metrics = compute_metrics(analysis)
    print(json.dumps(metrics, indent=2, ensure_ascii=False))

    print("\n2. Rendus...")
    images = render_views(analysis, args.sortie)
    for name, path in images.items():
        print(f"  {name:22s} {path}")
    print(f"Grilles de contrôle visuel dans : {args.sortie}")

    if args.sans_jev:
        return

    api_key = os.getenv("TYPESAFE_API_KEY")
    if not api_key:
        raise SystemExit(
            "TYPESAFE_API_KEY n'est pas définie (utilise --sans-jev pour "
            "ne générer que les rendus)."
        )

    print("\n3. Classification par Jev...")
    result = classify_with_jev(metrics, images, api_key)
    print(json.dumps(result, indent=2, ensure_ascii=False))

    decision, reason = final_decision(
        result, analysis["alertes"], args.seuil_confiance,
    )
    print(f"\nDÉCISION FINALE : {decision}  ({reason})")


if __name__ == "__main__":
    main()
