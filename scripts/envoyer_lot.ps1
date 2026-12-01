<#
.SYNOPSIS
    Envoie le lot exporté (export\site) sur le Raspberry Pi.

.DESCRIPTION
    Le lot est d'abord copié à côté de l'ancien, puis les deux sont
    échangés : la page de validation ne voit jamais un lot à moitié copié,
    et les cas retirés du nouvel export disparaissent du site.
    Les réponses déjà données (dans donnees/ sur le Pi) ne sont pas
    touchées.

.EXAMPLE
    .\scripts\envoyer_lot.ps1
    .\scripts\envoyer_lot.ps1 -Pi alexis@raspberrypi -Dossier ~/dentalAi
#>
param(
    # Utilisateur et adresse du Pi (nom Tailscale, nom local ou IP)
    [string]$Pi = "pi@raspberrypi",
    # Dossier du projet sur le Pi
    [string]$Dossier = "~/dentalAi",
    # Lot produit par : python controle_scan_jev.py --lot --export ./export
    [string]$Export = ".\export\site"
)
$ErrorActionPreference = "Stop"

if (-not (Test-Path (Join-Path $Export "lot.json"))) {
    throw "Aucun lot.json dans $Export : lance d'abord l'export (--export ./export)."
}
$nbCas = (Get-Content (Join-Path $Export "lot.json") -Raw -Encoding UTF8 | ConvertFrom-Json).cas.Count
Write-Host "Envoi de $nbCas cas vers ${Pi}:$Dossier/export/site ..."

ssh $Pi "rm -rf $Dossier/export/site.nouveau && mkdir -p $Dossier/export"
if ($LASTEXITCODE -ne 0) { throw "Connexion SSH au Pi impossible." }

scp -r -q $Export "${Pi}:$Dossier/export/site.nouveau"
if ($LASTEXITCODE -ne 0) { throw "Copie interrompue : l'ancien lot reste en place." }

ssh $Pi "cd $Dossier/export && rm -rf site.ancien && if [ -d site ]; then mv site site.ancien; fi && mv site.nouveau site && rm -rf site.ancien"
if ($LASTEXITCODE -ne 0) { throw "Remplacement du lot impossible." }

Write-Host "Lot en ligne : $nbCas cas. Recharge la page de validation pour le voir."
