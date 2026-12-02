"""
Serveur de la page de validation.

Toutes les adresses demandent une connexion, sauf la page de connexion et
/sante ; /admin est réservé aux comptes administrateurs, et la validation
des cas au compte du prothésiste (VALIDATION_COMPTE_REFERENCE) ; les
administrateurs y ont accès en mode test, sans effet sur l'analyse. Les lots de cas
(envoyés depuis /admin) sont servis en lecture seule sous /lot/<numéro>/.
"""

import html
import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from typing import Literal

from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .base import Base
from .comptes import Comptes
from .lots import Lots, lire_lot_json

COOKIE = "session"

journal = logging.getLogger("validation")

# Blocage après des échecs de connexion
ECHECS_MAX_COMPTE = 5            # par compte...
FENETRE_COMPTE_S = 15 * 60       # ... sur 15 minutes
ECHECS_MAX_IP = 20               # par adresse IP...
FENETRE_IP_S = 60 * 60           # ... sur une heure

# Commentaires vocaux
AUDIO_TAILLE_MAX = 15 * 1024 * 1024       # ~3 min en Opus ou AAC, large marge
AUDIO_EXTENSIONS = {
    "audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3", "audio/aac": ".aac", "audio/wav": ".wav",
}

# Adresses accessibles sans connexion
PUBLIQUES = {"/connexion", "/sante"}

# Validation des cas : réservée au compte du prothésiste
VALIDATION = ("/api/validation", "/api/reponses", "/api/audios")

STATIC = Path(__file__).resolve().parent / "static"

# Décisions possibles et motifs proposés après chacune. Les identifiants
# sont enregistrés en base ; les libellés ne servent qu'à l'affichage.
DECISIONS = {
    "conforme": "Conforme",
    "non_conforme": "Non conforme",
    "impossible": "Impossible à juger",
}
MOTIFS = {
    "conforme": [],
    "non_conforme": [
        ("trou_dent", "Trou sur une dent"),
        ("scanbody", "Scanbody incomplet ou flou"),
        ("occlusion", "Occlusion absente ou décalée"),
        ("deformation", "Déformation ou surface dédoublée"),
        ("artefact", "Artefact (langue, joue, salive…)"),
        ("zone_manquante", "Zone utile non scannée"),
        ("autre", "Autre"),
    ],
    "impossible": [
        ("vues_insuffisantes", "Vues insuffisantes"),
        ("besoin_3d", "Besoin de voir en 3D"),
        ("besoin_ordinateur", "Besoin d'un écran d'ordinateur"),
        ("autre", "Autre"),
    ],
}


MOTIF_CLIENT_ID = r"^[A-Za-z0-9_-]{8,64}$"


class NouvelleReponse(BaseModel):
    cas_id: str = Field(max_length=200)
    client_id: str | None = Field(default=None, pattern=MOTIF_CLIENT_ID)
    horodatage_client: float | None = Field(default=None, ge=0)
    decision: Literal["conforme", "non_conforme", "impossible"]
    duree_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    vues_vues: list[str] = Field(default_factory=list, max_length=50)
    zooms: int = Field(default=0, ge=0, le=10_000)
    vues_3d: int = Field(default=0, ge=0, le=10_000)
    geste: Literal["swipe", "bouton", "3d"] | None = None
    # Lot affiché quand la décision a été prise (absent : lot actif)
    lot: int | None = Field(default=None, ge=1)


class ComplementReponse(BaseModel):
    motifs: list[str] = Field(default_factory=list, max_length=20)
    commentaire: str = Field(default="", max_length=2000)


@dataclass
class Config:
    donnees: str = "/donnees"          # comptes.json et validation.db
    lot: str = "/lot"                  # export/site du script
    cookie_secure: bool = True         # cookie envoyé en HTTPS seulement
    duree_session_jours: float = 60
    # En-tête qui porte l'adresse du visiteur derrière le tunnel (ex.
    # CF-Connecting-IP pour Cloudflare). Vide : adresse de la connexion.
    entete_ip: str = ""
    # Administration (/admin) : comptes autorisés
    admins: tuple = ()
    # Compte dont les réponses servent de référence (le prothésiste)
    compte_reference: str = "ludo"
    # Stats suffisantes pour passer à un lot plus grand
    kappa_min: float = 0.6
    defauts_max: int = 0
    # Analyse lancée dès que le prothésiste a jugé tous les cas du lot
    analyse_auto: bool = True
    taille_max_lot_mo: int = 2048

    @classmethod
    def depuis_env(cls):
        e = os.environ
        liste = lambda v: tuple(x.strip().lower() for x in v.split(",") if x.strip())
        return cls(
            donnees=e.get("VALIDATION_DONNEES", cls.donnees),
            lot=e.get("VALIDATION_LOT", cls.lot),
            cookie_secure=e.get("VALIDATION_COOKIE_SECURE", "1") != "0",
            duree_session_jours=float(
                e.get("VALIDATION_DUREE_SESSION_JOURS", cls.duree_session_jours)
            ),
            entete_ip=e.get("VALIDATION_ENTETE_IP", ""),
            admins=liste(e.get("VALIDATION_ADMINS", "")),
            compte_reference=e.get("VALIDATION_COMPTE_REFERENCE",
                                   cls.compte_reference).strip().lower(),
            kappa_min=float(e.get("VALIDATION_KAPPA_MIN", cls.kappa_min)),
            defauts_max=int(e.get("VALIDATION_DEFAUTS_MAX", cls.defauts_max)),
            analyse_auto=e.get("VALIDATION_ANALYSE_AUTO", "1") != "0",
            taille_max_lot_mo=int(e.get("VALIDATION_TAILLE_MAX_LOT_MO",
                                        cls.taille_max_lot_mo)),
        )

    @property
    def chemin_comptes(self):
        return os.path.join(self.donnees, "comptes.json")

    @property
    def chemin_base(self):
        return os.path.join(self.donnees, "validation.db")


# ============================================================
# PAGES
# ============================================================

STYLE = """
:root { --bg:#f6f7f9; --card:#fff; --text:#1d2330; --muted:#5d6677;
  --border:#dde1e7; --accent:#2f6fdb; --err:#c0392b; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14171c; --card:#1d2129; --text:#e6e9ef; --muted:#9aa3b2;
    --border:#2e3440; --accent:#6c9cf0; --err:#ff7b6b; } }
* { box-sizing:border-box; }
body { margin:0; font:16px/1.45 system-ui,-apple-system,sans-serif;
  background:var(--bg); color:var(--text); }
main { max-width:420px; margin:0 auto; padding:24px 16px; }
.card { background:var(--card); border:1px solid var(--border);
  border-radius:14px; padding:20px; }
h1 { font-size:1.3rem; margin:0 0 16px; }
label { display:block; font-size:.9rem; color:var(--muted); margin:12px 0 4px; }
input { width:100%; font-size:1.05rem; padding:12px; border-radius:10px;
  border:1px solid var(--border); background:var(--bg); color:var(--text); }
button { width:100%; margin-top:20px; padding:14px; font-size:1.05rem;
  border:0; border-radius:10px; background:var(--accent); color:#fff; }
button.lien { background:none; color:var(--accent); width:auto; padding:0;
  margin:0; font-size:.95rem; }
.erreur { color:var(--err); margin:12px 0 0; }
.muted { color:var(--muted); font-size:.9rem; }
ul { padding-left:20px; }
header { display:flex; justify-content:space-between; align-items:center;
  margin-bottom:16px; }
"""


def _page(titre: str, corps: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='fr'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(titre)}</title><style>{STYLE}</style></head>"
        f"<body><main>{corps}</main></body></html>",
        status_code=status,
    )


def page_connexion(erreur: str = "", nom: str = "", suite: str = "/",
                   status: int = 200):
    err = f"<p class='erreur' role='alert'>{html.escape(erreur)}</p>" if erreur else ""
    return _page("Connexion", f"""
<div class="card">
  <h1>Validation des scans</h1>
  <form method="post" action="/connexion">
    <input type="hidden" name="suite" value="{html.escape(suite)}">
    <label for="nom">Identifiant</label>
    <input id="nom" name="nom" value="{html.escape(nom)}" required
      autocomplete="username" autocapitalize="none" autocorrect="off"
      spellcheck="false">
    <label for="mdp">Mot de passe</label>
    <input id="mdp" name="mdp" type="password" required
      autocomplete="current-password">
    {err}
    <button type="submit">Se connecter</button>
  </form>
</div>""", status)


# ============================================================
# APPLICATION
# ============================================================

def _suite_sure(suite: str) -> str:
    """N'autorise qu'une redirection interne après connexion."""
    if suite.startswith("/") and not suite.startswith("//") and "\\" not in suite:
        return suite
    return "/"


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config.depuis_env()
    os.makedirs(config.donnees, exist_ok=True)
    base = Base(config.chemin_base)
    comptes = Comptes(config.chemin_comptes)
    lots = Lots(base, config)

    # Lot envoyé avant l'administration (export/site copié sur le Pi) : il
    # devient le lot n° 1, avec les réponses déjà données
    if base.lot_actif() is None:
        ancien = Path(config.lot).resolve()
        contenu = lire_lot_json(str(ancien))
        if contenu is not None:
            base.creer_lot(1, None, len(contenu.get("cas", [])), str(ancien),
                           None, {"migre": True})
            n = base.rattacher_reponses_sans_lot(1)
            journal.info("lot existant repris comme lot n° 1 (%s réponse(s))", n)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config, app.state.base, app.state.comptes = config, base, comptes
    app.state.lots = lots

    def ip_client(request: Request):
        """
        Adresse du visiteur, ou None si elle est inconnue. Derrière le
        tunnel, elle vient de l'en-tête configuré ; on prend la DERNIÈRE
        valeur, celle ajoutée par le tunnel : les précédentes peuvent avoir
        été inventées par le visiteur lui-même.
        """
        if config.entete_ip:
            valeur = request.headers.get(config.entete_ip, "")
            if valeur.strip():
                return valeur.split(",")[-1].strip()
        hote = request.client.host if request.client else ""
        try:
            # Adresse non publique (le tunnel sur la machine, la passerelle
            # Docker…) : tous les visiteurs auraient la même, on ne bloque
            # donc pas par adresse (le blocage par compte reste)
            if not ipaddress.ip_address(hote).is_global:
                return None
        except ValueError:
            return None
        return hote

    @app.middleware("http")
    async def securite(request: Request, call_next):
        compte = base.compte_de_session(request.cookies.get(COOKIE, ""))
        request.state.compte = compte
        if compte is None and request.url.path not in PUBLIQUES:
            # Navigation : page de connexion ; fichiers et API : 401
            accepte = request.headers.get("accept", "")
            if request.method == "GET" and "text/html" in accepte:
                suite = request.url.path
                if request.url.query:
                    suite += "?" + request.url.query
                return RedirectResponse(
                    f"/connexion?suite={quote(suite)}", status_code=303
                )
            return PlainTextResponse("Connexion requise", status_code=401)

        chemin = request.url.path
        if (compte is not None and compte != config.compte_reference
                and compte not in config.admins
                and (chemin == "/" or chemin.startswith(VALIDATION))):
            # Seul le prothésiste juge les cas. Les administrateurs ont la
            # page en mode test : leurs réponses sont rangées sous leur
            # propre compte et n'entrent ni dans l'avancement du lot ni
            # dans l'analyse, qui ne lisent que le compte de référence.
            return PlainTextResponse(
                f"La validation des cas est réservée au compte "
                f"« {config.compte_reference} ».", status_code=403)

        if request.url.path == "/admin" or request.url.path.startswith("/admin/"):
            if compte not in config.admins:
                journal.warning("accès refusé à %s pour « %s »", request.url.path, compte)
                return PlainTextResponse("Réservé à l'administration", status_code=403)
            # Écritures : seulement depuis une page de ce site
            origine = request.headers.get("origin")
            if (request.method != "GET" and origine
                    and origine.split("://", 1)[-1] != request.headers.get("host")):
                return PlainTextResponse("Origine refusée", status_code=403)

        # Écritures de l'API : JSON uniquement. Avec le cookie SameSite=Lax,
        # un autre site ne peut pas envoyer de réponse à la place de
        # l'utilisateur.
        # Seule exception : l'envoi d'un commentaire vocal, en audio/*.
        type_attendu = ("audio/" if request.url.path.endswith("/audio")
                        else "application/json")
        if (request.method in ("POST", "PATCH", "PUT")
                and request.url.path.startswith("/api/")
                and not request.headers.get("content-type", "")
                .startswith(type_attendu)):
            return PlainTextResponse(f"{type_attendu} attendu", status_code=415)

        response = await call_next(request)
        h = response.headers
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"
        h["Referrer-Policy"] = "no-referrer"
        # 'wasm-unsafe-eval' et blob: : décodeur Draco du viewer 3D
        # (WebAssembly exécuté dans un worker), servi par ce serveur
        h.setdefault("Content-Security-Policy", (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; "
            "media-src 'self' blob:; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        ))
        if request.url.path.startswith("/static/"):
            # Revalidé à chaque chargement : une mise à jour est vue aussitôt
            h["Cache-Control"] = "no-cache"
        elif compte is not None or request.url.path == "/connexion":
            h.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/sante")
    def sante():
        return PlainTextResponse("ok")

    @app.get("/connexion")
    def connexion_form(request: Request, suite: str = "/"):
        if request.state.compte:
            return RedirectResponse(_suite_sure(suite), status_code=303)
        return page_connexion(suite=_suite_sure(suite))

    @app.post("/connexion")
    def connexion(request: Request, nom: str = Form(""), mdp: str = Form(""),
                  suite: str = Form("/")):
        nom = nom.strip().lower()
        suite = _suite_sure(suite)
        ip = ip_client(request)
        cle_compte = f"compte:{nom}"
        cle_ip = f"ip:{ip}" if ip else None
        limites = [(cle_compte, ECHECS_MAX_COMPTE, FENETRE_COMPTE_S)]
        if cle_ip:
            limites.append((cle_ip, ECHECS_MAX_IP, FENETRE_IP_S))

        for cle, maxi, fenetre in limites:
            n, premier = base.echecs_recents(cle, fenetre)
            if n >= maxi:
                journal.warning("connexion bloquée : %s (adresse %s)", cle, ip or "inconnue")
                minutes = max(1, round((premier + fenetre - time.time()) / 60))
                return page_connexion(
                    f"Trop de tentatives. Réessaie dans {minutes} min.",
                    nom, suite, status=429,
                )

        if not comptes.authentifier(nom, mdp):
            base.noter_echec(*[k for k in (cle_compte, cle_ip) if k])
            journal.warning("échec de connexion : compte « %s », adresse %s",
                            nom, ip or "inconnue")
            return page_connexion(
                "Identifiant ou mot de passe incorrect.", nom, suite, status=401,
            )

        if suite == "/" and nom in config.admins and nom != config.compte_reference:
            suite = "/admin"       # la page de validation reste à « / » (mode test)
        base.effacer_echecs(cle_compte)
        journal.info("connexion : compte « %s », adresse %s", nom, ip or "inconnue")
        duree = config.duree_session_jours * 86400
        jeton = base.creer_session(nom, duree)
        response = RedirectResponse(suite, status_code=303)
        response.set_cookie(
            COOKIE, jeton, max_age=int(duree), httponly=True,
            secure=config.cookie_secure, samesite="lax", path="/",
        )
        return response

    @app.post("/deconnexion")
    def deconnexion(request: Request):
        base.supprimer_session(request.cookies.get(COOKIE, ""))
        response = RedirectResponse("/connexion", status_code=303)
        response.delete_cookie(COOKIE, path="/")
        return response

    def lire_lot(numero=None):
        """(ligne du lot, contenu de lot.json) ; lot actif par défaut."""
        lot = base.lot(numero) if numero is not None else base.lot_actif()
        if lot is None:
            return None, None
        return lot, lots.lot_json(lot)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def accueil():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.get("/api/moi")
    def moi(request: Request):
        return {"compte": request.state.compte,
                "admin": request.state.compte in config.admins}

    def _avec_numero(ligne, contenu):
        return None if contenu is None else contenu | {"numero": ligne["numero"]}

    @app.get("/api/lot")
    def api_lot():
        ligne, contenu = lire_lot()
        if contenu is None:
            return JSONResponse({"erreur": "aucun lot"}, status_code=404)
        return _avec_numero(ligne, contenu)

    @app.get("/api/validation")
    def etat_validation(request: Request):
        """
        Tout ce dont la page a besoin : cas du lot actif, réponses déjà
        données dans ce lot (reprise là où le prothésiste s'est arrêté),
        motifs.
        """
        ligne, lot = lire_lot()
        empreintes = {c["id"]: c.get("empreinte") for c in (lot or {}).get("cas", [])}
        # Une réponse donnée sur une autre version du scan (même nom de
        # dossier, fichiers différents) ne compte pas : le cas est remontré
        reponses = {
            r["cas_id"]: {"id": r["id"], "decision": r["decision"]}
            for r in (base.reponses_valides(request.state.compte, ligne["numero"])
                      if ligne else [])
            if not (r.get("cas_empreinte") and empreintes.get(r["cas_id"])
                    and r["cas_empreinte"] != empreintes[r["cas_id"]])
        }
        return {
            "compte": request.state.compte,
            "admin": request.state.compte in config.admins,
            # Mode test (administrateur) : réponses hors analyse
            "test": request.state.compte != config.compte_reference,
            "lot": _avec_numero(ligne, lot),
            "reponses": reponses,
            "decisions": DECISIONS,
            "motifs": {d: [{"id": i, "libelle": l} for i, l in m]
                       for d, m in MOTIFS.items()},
        }

    def suivre(taches: BackgroundTasks, compte: str, numero):
        """Fin de lot et analyse automatique, après la réponse HTTP."""
        if compte == config.compte_reference and numero is not None:
            taches.add_task(lots.apres_reponse, numero)

    @app.post("/api/reponses")
    def nouvelle_reponse(request: Request, r: NouvelleReponse,
                         taches: BackgroundTasks):
        # Une réponse restée en attente sur le téléphone est rattachée au
        # lot qu'il affichait, même si un autre lot est actif depuis
        ligne, lot = lire_lot(r.lot)
        cas = next((c for c in (lot or {}).get("cas", []) if c["id"] == r.cas_id), None)
        if cas is None:
            return JSONResponse({"erreur": "cas inconnu"}, status_code=404)
        rid = base.ajouter_reponse(
            request.state.compte, r.cas_id, lot.get("date"), r.decision,
            r.duree_ms, r.vues_vues, r.zooms, r.geste, r.vues_3d,
            r.client_id, r.horodatage_client, cas.get("empreinte"),
            lot=ligne["numero"],
        )
        suivre(taches, request.state.compte, ligne["numero"])
        return {"id": rid}

    # Les routes suivantes acceptent le numéro de la réponse ou son
    # identifiant client (réponse créée hors ligne, numéro encore inconnu)

    @app.patch("/api/reponses/{ref}")
    def completer_reponse(request: Request, ref: str, c: ComplementReponse,
                          taches: BackgroundTasks):
        connus = {i for m in MOTIFS.values() for i, _ in m}
        if not set(c.motifs) <= connus:
            return JSONResponse({"erreur": "motif inconnu"}, status_code=422)
        rid = base.resoudre("reponses", request.state.compte, ref)
        if rid is None or not base.completer_reponse(request.state.compte, rid, c.motifs,
                                      c.commentaire.strip()):
            return JSONResponse({"erreur": "réponse introuvable"},
                                status_code=404)
        suivre(taches, request.state.compte,
               base.lot_de_reponse(request.state.compte, rid))
        return {"ok": True}

    @app.post("/api/reponses/{ref}/audio")
    async def ajouter_audio(request: Request, ref: str,
                            duree_ms: int | None = None,
                            client_id: str | None = None):
        """Commentaire vocal d'une réponse : corps brut audio/*."""
        compte = request.state.compte
        if client_id is not None and not re.match(MOTIF_CLIENT_ID, client_id):
            return JSONResponse({"erreur": "client_id invalide"}, status_code=422)
        rid = base.resoudre("reponses", compte, ref)
        if rid is None or not base.reponse_active(compte, rid):
            return JSONResponse({"erreur": "réponse introuvable"},
                                status_code=404)
        # Déjà reçu (renvoi après une coupure) : on ne garde pas de doublon
        existant = base.audio_existant(compte, client_id)
        if existant is not None:
            return {"id": existant}
        type_ = request.headers["content-type"].split(";")[0].strip().lower()
        extension = AUDIO_EXTENSIONS.get(type_, ".audio")

        dossier = Path(config.donnees) / "audio" / compte
        dossier.mkdir(parents=True, exist_ok=True)
        nom = f"{rid}-{int(time.time() * 1000)}{extension}"
        tmp = dossier / f".{nom}.part"
        taille = 0
        try:
            with open(tmp, "wb") as f:
                async for morceau in request.stream():
                    taille += len(morceau)
                    if taille > AUDIO_TAILLE_MAX:
                        raise ValueError("trop gros")
                    f.write(morceau)
        except ValueError:
            tmp.unlink(missing_ok=True)
            return JSONResponse({"erreur": "enregistrement trop long"},
                                status_code=413)
        if taille == 0:
            tmp.unlink(missing_ok=True)
            return JSONResponse({"erreur": "enregistrement vide"},
                                status_code=422)
        os.replace(tmp, dossier / nom)
        if duree_ms is not None:
            duree_ms = max(0, min(duree_ms, 3_600_000))
        aid = base.ajouter_audio(compte, rid, f"{compte}/{nom}", type_,
                                 taille, duree_ms, client_id)
        return {"id": aid}

    @app.delete("/api/audios/{ref}")
    def supprimer_audio(request: Request, ref: str):
        aid = base.resoudre("audios", request.state.compte, ref)
        if aid is None or not base.supprimer_audio(request.state.compte, aid):
            return JSONResponse({"erreur": "audio introuvable"},
                                status_code=404)
        return {"ok": True}

    @app.delete("/api/reponses/{ref}")
    def annuler_reponse(request: Request, ref: str, taches: BackgroundTasks):
        rid = base.resoudre("reponses", request.state.compte, ref)
        if rid is None or not base.annuler_reponse(request.state.compte, rid):
            return JSONResponse({"erreur": "réponse introuvable"},
                                status_code=404)
        suivre(taches, request.state.compte,
               base.lot_de_reponse(request.state.compte, rid))
        return {"ok": True}

    def servir_fichier(lot, chemin: str):
        if lot is None:
            return Response(status_code=404)
        racine = lots.site(lot)
        cible = (racine / chemin).resolve()
        # Refuse toute sortie du dossier servi du lot (../, liens, prive/...)
        if racine not in cible.parents or not cible.is_file():
            return Response(status_code=404)
        media = "application/octet-stream" if cible.suffix == ".drc" else None
        return FileResponse(cible, media_type=media,
                            headers={"Cache-Control": "private, max-age=3600"})

    # Le numéro du lot est dans l'adresse : un fichier d'un ancien lot gardé
    # en cache par le navigateur ne peut pas être pris pour celui d'un
    # nouveau lot qui aurait un cas du même nom
    @app.get("/lot/{numero:int}/{chemin:path}")
    def fichier_lot(numero: int, chemin: str):
        return servir_fichier(base.lot(numero), chemin)

    # Ancienne adresse, sans numéro : lot actif
    @app.get("/lot/{chemin:path}")
    def fichier_lot_actif(chemin: str):
        return servir_fichier(base.lot_actif(), chemin)

    from .admin import installer_admin
    installer_admin(app, config, base, lots)

    return app
