"""
Serveur de la page de validation.

Toutes les adresses demandent une connexion, sauf la page de connexion et
/sante. Le dossier du lot (export/site produit par controle_scan_jev.py
--export) est servi en lecture seule sous /lot/.
"""

import html
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse, Response)

from .base import Base
from .comptes import Comptes

COOKIE = "session"

# Blocage après des échecs de connexion
ECHECS_MAX_COMPTE = 5            # par compte...
FENETRE_COMPTE_S = 15 * 60       # ... sur 15 minutes
ECHECS_MAX_IP = 20               # par adresse IP...
FENETRE_IP_S = 60 * 60           # ... sur une heure

# Adresses accessibles sans connexion
PUBLIQUES = {"/connexion", "/sante"}


@dataclass
class Config:
    donnees: str = "/donnees"          # comptes.json et validation.db
    lot: str = "/lot"                  # export/site du script
    cookie_secure: bool = True         # cookie envoyé en HTTPS seulement
    duree_session_jours: float = 60
    # En-tête qui porte l'adresse du visiteur derrière le tunnel (ex.
    # CF-Connecting-IP pour Cloudflare). Vide : adresse de la connexion.
    entete_ip: str = ""

    @classmethod
    def depuis_env(cls):
        e = os.environ
        return cls(
            donnees=e.get("VALIDATION_DONNEES", cls.donnees),
            lot=e.get("VALIDATION_LOT", cls.lot),
            cookie_secure=e.get("VALIDATION_COOKIE_SECURE", "1") != "0",
            duree_session_jours=float(
                e.get("VALIDATION_DUREE_SESSION_JOURS", cls.duree_session_jours)
            ),
            entete_ip=e.get("VALIDATION_ENTETE_IP", ""),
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


def page_accueil(compte: str, lot: dict | None):
    if lot is None:
        contenu = "<p>Aucun lot de cas n'est disponible pour le moment.</p>"
    else:
        items = "".join(
            f"<li>{html.escape(c['id'])} "
            f"<span class='muted'>({len(c.get('vues', []))} vues, "
            f"{len(c.get('modeles', []))} fichiers 3D)</span></li>"
            for c in lot.get("cas", [])
        )
        contenu = (f"<p>{len(lot.get('cas', []))} cas à valider.</p>"
                   f"<ul>{items}</ul>")
    return _page("Validation des scans", f"""
<header>
  <span class="muted">Connecté : {html.escape(compte)}</span>
  <form method="post" action="/deconnexion">
    <button class="lien" type="submit">Se déconnecter</button>
  </form>
</header>
<div class="card">
  <h1>Validation des scans</h1>
  {contenu}
  <p class="muted">La page de validation arrive bientôt.</p>
</div>""")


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
    racine_lot = Path(config.lot).resolve()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config, app.state.base, app.state.comptes = config, base, comptes

    def ip_client(request: Request) -> str:
        if config.entete_ip:
            valeur = request.headers.get(config.entete_ip, "")
            if valeur:
                return valeur.split(",")[0].strip()
        return request.client.host if request.client else "inconnue"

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

        response = await call_next(request)
        h = response.headers
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"
        h["Referrer-Policy"] = "no-referrer"
        h["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        if compte is not None or request.url.path == "/connexion":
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
        cle_compte, cle_ip = f"compte:{nom}", f"ip:{ip_client(request)}"

        for cle, maxi, fenetre in (
            (cle_compte, ECHECS_MAX_COMPTE, FENETRE_COMPTE_S),
            (cle_ip, ECHECS_MAX_IP, FENETRE_IP_S),
        ):
            n, premier = base.echecs_recents(cle, fenetre)
            if n >= maxi:
                minutes = max(1, round((premier + fenetre - time.time()) / 60))
                return page_connexion(
                    f"Trop de tentatives. Réessaie dans {minutes} min.",
                    nom, suite, status=429,
                )

        if not comptes.authentifier(nom, mdp):
            base.noter_echec(cle_compte, cle_ip)
            return page_connexion(
                "Identifiant ou mot de passe incorrect.", nom, suite, status=401,
            )

        base.effacer_echecs(cle_compte)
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

    def lire_lot():
        try:
            with open(racine_lot / "lot.json", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    @app.get("/")
    def accueil(request: Request):
        return page_accueil(request.state.compte, lire_lot())

    @app.get("/api/moi")
    def moi(request: Request):
        return {"compte": request.state.compte}

    @app.get("/api/lot")
    def api_lot():
        lot = lire_lot()
        if lot is None:
            return JSONResponse({"erreur": "aucun lot"}, status_code=404)
        return lot

    @app.get("/lot/{chemin:path}")
    def fichier_lot(chemin: str):
        cible = (racine_lot / chemin).resolve()
        # Refuse toute sortie du dossier du lot (../, liens...)
        if racine_lot not in cible.parents or not cible.is_file():
            return Response(status_code=404)
        media = "application/octet-stream" if cible.suffix == ".drc" else None
        return FileResponse(cible, media_type=media,
                            headers={"Cache-Control": "private, max-age=3600"})

    return app
