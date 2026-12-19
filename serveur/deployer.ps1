<#
.SYNOPSIS
  Envoie le connecteur sur le VPS et le (re)lance.

.EXAMPLE
  .\serveur\deployer.ps1 -Serveur root@203.0.113.7 -AvecPlans   # première fois : copie aussi le plan
  .\serveur\deployer.ps1 -Serveur root@203.0.113.7              # mises à jour du code ensuite
#>
param(
    [Parameter(Mandatory)][string]$Serveur,
    [switch]$AvecPlans
)
$ErrorActionPreference = 'Stop'
$racine = Split-Path $PSScriptRoot -Parent
$dest = '/opt/coach'

function Invoke-Etape([string]$Nom, [scriptblock]$Commande) {
    Write-Host "> $Nom"
    & $Commande
    if ($LASTEXITCODE -ne 0) { throw "Échec : $Nom (code $LASTEXITCODE)" }
}

Invoke-Etape 'Création des dossiers' { ssh $Serveur "mkdir -p $dest/desktop $dest/serveur/donnees" }
Invoke-Etape 'Copie du code' {
    scp "$racine\.dockerignore" "${Serveur}:$dest/"
    if ($LASTEXITCODE -ne 0) { return }
    scp "$racine\desktop\requirements.txt" "$racine\desktop\Xml_to_Strava.py" `
        "$racine\desktop\connecteur_intervals.py" "$racine\desktop\oauth_mot_de_passe.py" "${Serveur}:$dest/desktop/"
    if ($LASTEXITCODE -ne 0) { return }
    scp "$racine\serveur\Dockerfile" "$racine\serveur\docker-compose.yml" "$racine\serveur\Caddyfile" `
        "$racine\serveur\.env.example" "${Serveur}:$dest/serveur/"
}

if ($AvecPlans) {
    $existe = ssh $Serveur "test -e '$dest/serveur/donnees/plans entrainement/plan.xml' && echo oui || echo non"
    if ($existe -eq 'oui') {
        throw "Le serveur a déjà un plan : rien n'est copié, pour ne pas écraser la version de référence."
    }
    Invoke-Etape 'Copie du plan et de son historique' {
        scp -r "$racine\desktop\plans entrainement" "${Serveur}:$dest/serveur/donnees/"
    }
}

Invoke-Etape 'Droits du dossier de données' { ssh $Serveur "chown -R 1000:1000 $dest/serveur/donnees" }

$envPresent = ssh $Serveur "test -f $dest/serveur/.env && echo oui || echo non"
if ($envPresent -ne 'oui') {
    Write-Host "Il manque $dest/serveur/.env sur le serveur : crée-le à partir de .env.example, puis relance ce script."
    exit 1
}
Invoke-Etape 'Construction et démarrage' { ssh $Serveur "cd $dest/serveur && docker compose up -d --build" }
Invoke-Etape 'État des conteneurs' { ssh $Serveur "cd $dest/serveur && docker compose ps" }
