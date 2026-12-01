<#
.SYNOPSIS
    Sauvegarde les réponses du Pi et rapatrie l'archive sur ce PC.

.DESCRIPTION
    Lance une sauvegarde sur le Pi (base des réponses, commentaires vocaux,
    comptes), puis copie l'archive dans .\sauvegardes\. La sauvegarde est
    cohérente même pendant que Ludo valide des cas.

.EXAMPLE
    .\scripts\recuperer_donnees.ps1
    .\scripts\recuperer_donnees.ps1 -Pi alexis@raspberrypi -Dossier ~/dentalAi
#>
param(
    [string]$Pi = "pi@raspberrypi",
    [string]$Dossier = "~/dentalAi",
    [string]$Destination = ".\sauvegardes"
)
$ErrorActionPreference = "Stop"

Write-Host "Sauvegarde sur le Pi ..."
$sortie = ssh $Pi "cd $Dossier && docker compose run --rm -T serveur sauvegarder"
if ($LASTEXITCODE -ne 0) { throw "Sauvegarde impossible sur le Pi." }
$nom = ($sortie | Select-Object -Last 1).Trim()
if ($nom -notmatch '^validation-\d{8}-\d{6}\.tar\.gz$') {
    throw "Réponse inattendue du Pi : $nom"
}

New-Item -ItemType Directory -Force -Path $Destination | Out-Null
scp -q "${Pi}:$Dossier/donnees/sauvegardes/$nom" (Join-Path $Destination $nom)
if ($LASTEXITCODE -ne 0) { throw "Copie de l'archive impossible." }

Write-Host "Archive récupérée : $(Join-Path $Destination $nom)"
Write-Host "Pour l'ouvrir : tar -xzf $(Join-Path $Destination $nom) -C <dossier>"
