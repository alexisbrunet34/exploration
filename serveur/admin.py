"""
Administration (/admin), réservée aux comptes de VALIDATION_ADMINS :

- état du lot actif et avancement du prothésiste ;
- envoi d'un nouveau lot (archive export/lot.zip produite sur le PC) ;
- analyse de l'accord prothésiste / script, verdict et palier suivant ;
- historique des lots.
"""

import html
import logging
import os
import secrets
import shutil
import time
from datetime import datetime

from fastapi import Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse)

from .lots import ArchiveInvalide, importer_archive, palier_conseille

journal = logging.getLogger("validation")

TYPES_ZIP = ("application/zip", "application/x-zip-compressed",
             "application/octet-stream")

STATUTS = {"en_cours": "En cours", "termine": "Terminé", "abandonne": "Abandonné"}

STYLE = """
:root { --bg:#f6f7f9; --card:#fff; --text:#1d2330; --muted:#5d6677;
  --border:#dde1e7; --accent:#2f6fdb; --ok:#1f9d55; --ko:#d64545; --warn:#b26a00; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14171c; --card:#1d2129; --text:#e6e9ef; --muted:#9aa3b2;
    --border:#2e3440; --accent:#6c9cf0; --ok:#3fc07a; --ko:#ff6b6b; --warn:#f0b429; } }
* { box-sizing:border-box; }
body { margin:0; font:15px/1.5 system-ui,-apple-system,sans-serif;
  background:var(--bg); color:var(--text); }
main { max-width:960px; margin:0 auto; padding:20px 16px 60px; }
header { display:flex; flex-wrap:wrap; gap:8px 16px; justify-content:space-between;
  align-items:center; margin-bottom:16px; }
h1 { font-size:1.4rem; margin:0; } h2 { font-size:1.1rem; margin:0 0 12px; }
a { color:var(--accent); }
.card { background:var(--card); border:1px solid var(--border); border-radius:14px;
  padding:16px 18px; margin-bottom:16px; }
.muted { color:var(--muted); } .petit { font-size:.88rem; }
.chiffres { display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr));
  gap:10px; margin:12px 0; }
.chiffres div { border:1px solid var(--border); border-radius:10px; padding:8px 12px; }
.chiffres b { display:block; font-size:1.35rem; font-variant-numeric:tabular-nums; }
.jauge { height:8px; border-radius:4px; background:var(--border); overflow:hidden; }
.jauge > div { height:100%; background:var(--accent); }
.badge { display:inline-block; padding:2px 10px; border-radius:999px; font-size:.82rem;
  font-weight:600; background:var(--border); }
.badge.bon { background:var(--ok); color:#fff; } .badge.mauvais { background:var(--ko); color:#fff; }
.badge.attente { background:var(--warn); color:#fff; }
.verdict { border-left:4px solid var(--border); padding:6px 12px; margin:12px 0; }
.verdict.bon { border-color:var(--ok); } .verdict.mauvais { border-color:var(--ko); }
.erreur { color:var(--ko); }
.actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:12px; }
button, .bouton { font:inherit; padding:9px 16px; border-radius:10px; border:0;
  background:var(--accent); color:#fff; cursor:pointer; text-decoration:none; }
button.secondaire, .bouton.secondaire { background:none; color:var(--accent);
  border:1px solid var(--border); }
button:disabled { opacity:.5; cursor:default; }
label { display:block; margin:10px 0 4px; color:var(--muted); font-size:.9rem; }
select, input[type=file] { font:inherit; max-width:100%; color:var(--text); }
select { padding:8px; border-radius:8px; border:1px solid var(--border); background:var(--bg); }
.case { display:flex; gap:8px; align-items:flex-start; color:var(--text); }
progress { width:100%; height:10px; margin-top:12px; }
.tableau { overflow-x:auto; }
table { border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }
th, td { border-bottom:1px solid var(--border); padding:7px 8px; text-align:left;
  vertical-align:top; white-space:nowrap; }
th { color:var(--muted); font-weight:600; font-size:.85rem; }
form.ligne { display:inline; }
"""


def _e(x) -> str:
    return html.escape("" if x is None else str(x))


def _date(t) -> str:
    return "—" if not t else datetime.fromtimestamp(t).strftime("%d/%m/%Y %H:%M")


def _pct(x) -> str:
    return "—" if x is None else f"{100 * x:.0f} %"


def _num(x) -> str:
    return "—" if x is None else f"{x:.2f}".replace(".", ",")


def _depuis(t) -> str:
    if not t:
        return "aucune réponse"
    s = time.time() - t
    if s < 90:
        return "à l'instant"
    if s < 5400:
        return f"il y a {round(s / 60)} min"
    if s < 36 * 3600:
        return f"il y a {round(s / 3600)} h"
    return f"le {_date(t)}"


def _badge_verdict(lot) -> str:
    r = lot.get("resultat") or {}
    if r.get("erreur"):
        return "<span class='badge mauvais'>Erreur</span>"
    v = r.get("verdict")
    if not v:
        return "<span class='muted'>—</span>"
    if not r.get("complet"):
        return "<span class='badge attente'>Partiel</span>"
    return ("<span class='badge bon'>Stats bonnes</span>" if v["bon"]
            else "<span class='badge mauvais'>Insuffisant</span>")


def _liens_rapport(lot, dossier) -> str:
    if not (dossier / "analyse.html").is_file():
        return ""
    n = lot["numero"]
    return (f"<a href='/admin/lots/{n}/analyse.html' target='_blank' rel='noopener'>"
            f"Rapport</a> · <a href='/admin/lots/{n}/cas.csv'>CSV</a>")


def page_admin(config, base, lots, compte: str) -> HTMLResponse:
    tous = base.lots()
    actif = tous[0] if tous else None
    palier, raison = palier_conseille(list(config.paliers), tous)
    criteres = (f"défauts manqués ≤ {config.defauts_max} et kappa ≥ "
                f"{_num(config.kappa_min)}")

    # --- lot actif --------------------------------------------------------------
    entame = False
    if actif is None:
        bloc_actif = ("<p class='muted'>Aucun lot pour le moment : envoie le premier "
                      "ci-dessous.</p>")
    else:
        av = lots.avancement(actif)
        entame = actif["statut"] == "en_cours" and av["faits"] > 0
        r = actif.get("resultat") or {}
        pc = 100 * av["faits"] / av["nb_cas"] if av["nb_cas"] else 0
        verdict = ""
        if r.get("erreur"):
            verdict = f"<p class='erreur'>Analyse impossible : {_e(r['erreur'])}</p>"
        elif r.get("verdict"):
            v = r["verdict"]
            partiel = ("" if r.get("complet") else
                       f" <span class='muted'>(analyse partielle : {r.get('faits')} cas "
                       f"sur {r.get('nb_cas')})</span>")
            if v["bon"]:
                texte = "<b>Stats bonnes</b> : on peut passer au palier suivant."
            else:
                texte = ("<b>Stats insuffisantes</b> : " + _e(" ; ".join(v["raisons"]))
                         + ". On recommence au même palier.")
            verdict = f"""<div class='verdict {"bon" if v["bon"] else "mauvais"}'>
  {texte}{partiel}</div>
<div class='chiffres'>
  <div><b>{r.get('n', '—')}</b>cas comparés</div>
  <div><b>{_pct(r.get('accord'))}</b>d'accord</div>
  <div><b>{_num(r.get('kappa'))}</b>kappa</div>
  <div><b>{r.get('defauts_manques', '—')}</b>défaut(s) manqué(s)</div>
  <div><b>{_pct(r.get('fiabilite_production'))}</b>envois en production validés</div>
</div>"""
        dossier = lots.dossier_analyse(actif["numero"])
        rapport = _liens_rapport(actif, dossier)
        analyse = (f"Analysé le {_date(actif['analyse_le'])}" if actif["analyse_le"]
                   else "Pas encore analysé")
        bouton = (f"""<form class='ligne' method='post'
  action='/admin/lots/{actif["numero"]}/analyse'><button type='submit'>
  {"Relancer" if actif["analyse_le"] else "Lancer"} l'analyse</button></form>"""
                  if actif["prive"] else
                  "<span class='muted petit'>Lot envoyé avant l'administration : "
                  "analyse sur le PC (analyse_accord.py).</span>")
        bloc_actif = f"""
<p>Lot n° <b>{actif['numero']}</b> · palier <b>{_e(actif['palier'] or '—')}</b> ·
  envoyé le {_date(actif['cree_le'])} ·
  <span class='badge'>{_e(STATUTS.get(actif['statut'], actif['statut']))}</span></p>
<p>{_e(config.compte_reference.capitalize())} : <b>{av['faits']} / {av['nb_cas']}</b> cas
  jugés <span class='muted petit'>(dernière réponse : {_e(_depuis(av['derniere']))})</span></p>
<div class='jauge'><div style='width:{pc:.0f}%'></div></div>
{verdict}
<div class='actions'>{bouton} {rapport}
  <span class='muted petit'>{_e(analyse)}</span></div>"""

    # --- envoi ----------------------------------------------------------------------
    options = sorted(set(config.paliers) | {palier})
    choix = "".join(f"<option value='{p}'{' selected' if p == palier else ''}>"
                    f"{p} cas</option>" for p in options)
    abandon = (f"""<label class='case'><input type='checkbox' id='remplacer'>
  Abandonner le lot n° {actif['numero']} en cours ({lots.avancement(actif)['faits']} cas déjà
  jugés : ses réponses restent en base)</label>""" if entame else "")
    bloc_envoi = f"""
<p>Palier conseillé : <b>{palier} cas</b> <span class='muted'>({_e(raison)})</span></p>
<form id='envoi' data-entame='{1 if entame else 0}'>
  <label for='palier'>Palier de ce lot</label>
  <select id='palier'>{choix}</select>
  <label for='archive'>Archive <code>export/lot.zip</code> produite par
    <code>controle_scan_jev.py --lot --export ./export</code></label>
  <input id='archive' type='file' accept='.zip,application/zip' required>
  {abandon}
  <div class='actions'><button type='submit' id='envoyer'>Envoyer le lot</button></div>
  <progress id='progression' max='100' value='0' hidden></progress>
  <p id='envoi-message' role='status'></p>
</form>"""

    # --- historique --------------------------------------------------------------
    lignes = []
    for lot in tous:
        r = lot.get("resultat") or {}
        av = lots.avancement(lot)
        lignes.append(
            f"<tr><td>{lot['numero']}</td><td>{_date(lot['cree_le'])}</td>"
            f"<td>{_e(lot['palier'] or '—')}</td><td>{av['faits']} / {av['nb_cas']}</td>"
            f"<td>{_e(STATUTS.get(lot['statut'], lot['statut']))}</td>"
            f"<td>{_pct(r.get('accord'))}</td><td>{_num(r.get('kappa'))}</td>"
            f"<td>{_e(r.get('defauts_manques', '—'))}</td><td>{_badge_verdict(lot)}</td>"
            f"<td>{_e(lot['meta'].get('version_prompt') or '—')}</td>"
            f"<td>{_liens_rapport(lot, lots.dossier_analyse(lot['numero']))}</td></tr>")
    historique = (f"""<div class='tableau'><table>
<tr><th>Lot</th><th>Envoyé le</th><th>Palier</th><th>Jugés</th><th>Statut</th>
<th>Accord</th><th>Kappa</th><th>Défauts manqués</th><th>Verdict</th><th>Prompt</th><th></th></tr>
{''.join(lignes)}</table></div>""" if lignes else "<p class='muted'>Aucun lot.</p>")

    corps = f"""
<header><h1>Administration</h1>
  <div class='actions' style='margin:0'><a href='/'>Page de validation</a>
  <span class='muted'>{_e(compte)}</span>
  <form class='ligne' method='post' action='/deconnexion'>
    <button class='secondaire' type='submit'>Se déconnecter</button></form></div></header>
<section class='card'><h2>Lot actif</h2>{bloc_actif}</section>
<section class='card'><h2>Envoyer un nouveau lot</h2>{bloc_envoi}</section>
<section class='card'><h2>Historique</h2>{historique}
<p class='muted petit'>Stats bonnes : {_e(criteres)}, sur tous les cas du lot. Paliers :
{_e(', '.join(map(str, config.paliers)))}. L'analyse se lance d'elle-même quand
{_e(config.compte_reference)} a jugé tous les cas du lot, et se refait s'il modifie
ensuite une réponse.</p></section>"""
    return HTMLResponse(
        "<!doctype html><html lang='fr'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Administration</title><style>{STYLE}</style>"
        "<script src='/static/admin.js' defer></script></head>"
        f"<body><main>{corps}</main></body></html>")


def installer_admin(app, config, base, lots):

    @app.get("/admin")
    def admin(request: Request):
        return page_admin(config, base, lots, request.state.compte)

    @app.get("/admin/api/etat")
    def etat():
        tous = base.lots()
        palier, raison = palier_conseille(list(config.paliers), tous)
        return {"palier_conseille": palier, "raison": raison,
                "lots": [lot | {"avancement": lots.avancement(lot)} for lot in tous]}

    @app.post("/admin/lots")
    async def envoyer_lot(request: Request, palier: int, remplacer: bool = False):
        """Nouveau lot : corps brut = archive export/lot.zip."""
        if palier < 1 or palier > 100_000:
            return JSONResponse({"erreur": "palier invalide"}, status_code=422)
        type_ = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if type_ not in TYPES_ZIP:
            return JSONResponse({"erreur": "archive .zip attendue"}, status_code=415)
        maxi = config.taille_max_lot_mo * 1024 * 1024
        if int(request.headers.get("content-length") or 0) > maxi:
            return JSONResponse({"erreur": "archive trop volumineuse"}, status_code=413)
        actif = base.lot_actif()
        # Vérifié avant de recevoir l'archive : inutile d'envoyer 300 Mo pour
        # un refus
        if (actif and actif["statut"] == "en_cours" and not remplacer
                and lots.avancement(actif)["faits"] > 0):
            return JSONResponse({"erreur": f"le lot n° {actif['numero']} est en cours : "
                                 "confirme son abandon"}, status_code=409)

        lots.racine.mkdir(parents=True, exist_ok=True)
        jeton = secrets.token_hex(8)
        tmp_zip = lots.racine / f".envoi-{jeton}.zip"
        tmp_dir = lots.racine / f".nouveau-{jeton}"
        try:
            taille = 0
            with open(tmp_zip, "wb") as f:
                async for morceau in request.stream():
                    taille += len(morceau)
                    if taille > maxi:
                        return JSONResponse({"erreur": "archive trop volumineuse"},
                                            status_code=413)
                    f.write(morceau)
            try:
                info = importer_archive(str(tmp_zip), tmp_dir, 3 * maxi)
            except ArchiveInvalide as exc:
                return JSONResponse({"erreur": str(exc)}, status_code=422)

            with lots.verrou_envoi:
                numero = base.prochain_numero_lot()
                dest = lots.racine / str(numero)
                if dest.exists():          # reste d'un envoi interrompu
                    shutil.rmtree(dest)
                os.replace(tmp_dir, dest)
                base.creer_lot(numero, palier, info["nb_cas"], f"lots/{numero}/site",
                               f"lots/{numero}/prive",
                               {k: info[k] for k in ("date_export", "version_prompt",
                                                     "seuil_confiance",
                                                     "nb_erreurs_export")})
        finally:
            tmp_zip.unlink(missing_ok=True)
            shutil.rmtree(tmp_dir, ignore_errors=True)

        avertissements = []
        if info["nb_cas"] != palier:
            avertissements.append(f"le lot contient {info['nb_cas']} cas pour un "
                                  f"palier de {palier}")
        if info["nb_erreurs_export"]:
            avertissements.append(f"{info['nb_erreurs_export']} cas en erreur à "
                                  "l'export ne sont pas dans le lot")
        if actif and actif["statut"] == "en_cours":
            avertissements.append(f"le lot n° {actif['numero']} est abandonné")
        journal.info("lot n° %s envoyé par « %s » : %s cas, palier %s", numero,
                     request.state.compte, info["nb_cas"], palier)
        return {"numero": numero, "nb_cas": info["nb_cas"],
                "avertissements": avertissements}

    @app.post("/admin/lots/{numero:int}/analyse")
    def lancer_analyse(numero: int):
        if base.lot(numero) is None:
            return JSONResponse({"erreur": "lot inconnu"}, status_code=404)
        lots.analyser(numero)
        return RedirectResponse("/admin", status_code=303)

    def fichier_analyse(numero: int, nom: str, media: str, telecharger: bool):
        chemin = lots.dossier_analyse(numero) / nom
        if not chemin.is_file():
            return JSONResponse({"erreur": "pas encore d'analyse"}, status_code=404)
        entetes = {"Cache-Control": "no-store"}
        if nom.endswith(".html"):
            # Rapport autonome : styles et images (data:) intégrés, pas de script
            entetes["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        return FileResponse(chemin, media_type=media, headers=entetes,
                            filename=f"lot-{numero}-{nom}" if telecharger else None)

    @app.get("/admin/lots/{numero:int}/analyse.html")
    def rapport(numero: int):
        return fichier_analyse(numero, "analyse.html", "text/html; charset=utf-8", False)

    @app.get("/admin/lots/{numero:int}/cas.csv")
    def tableau(numero: int):
        return fichier_analyse(numero, "cas.csv", "text/csv; charset=utf-8", True)
