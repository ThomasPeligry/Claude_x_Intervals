# Connecteur distant (Android, iPhone, web, Desktop)

Le même connecteur `plan-intervals`, mais hébergé sur un petit serveur : Claude le joint
par HTTPS depuis n'importe quel appareil. Le serveur garde la version de référence du plan
et son historique ; le connecteur local de Claude Desktop est alors retiré.

```
Claude (Android, web, Desktop…) ──HTTPS──► Caddy (certificat auto) ──► connecteur :8000
                                                                     │
                                         serveur/donnees/ ◄──────────┘
                                         ├── plans entrainement/plan.xml (+ historique/)
                                         └── oauth.json (clients et jetons, empreintes seulement)
```

Accès protégé par OAuth : à la première connexion, Claude ouvre une page qui demande le mot
de passe choisi dans `serveur/.env`. Il n'est redemandé qu'après 90 jours sans usage.
Seules les adresses de retour de claude.ai / claude.com sont acceptées, et la page se
bloque 15 minutes après 5 mauvais mots de passe.

## 1. Louer le VPS (une fois)

1. Sur [Hetzner Cloud](https://console.hetzner.cloud), créer un projet puis un serveur :
   image **Ubuntu 24.04**, type **CX22** (ou le plus petit disponible), une clé SSH
   (`ssh-keygen -t ed25519` sous Windows si tu n'en as pas, puis colle
   `~\.ssh\id_ed25519.pub`).
2. Ajouter un pare-feu Hetzner qui n'ouvre que les ports **22, 80 et 443** (TCP) et
   **443** (UDP).
3. Noter l'adresse IPv4 du serveur, par exemple `203.0.113.7`.

## 2. Installer Docker sur le VPS (une fois)

```powershell
ssh root@203.0.113.7
```

Puis, sur le serveur :

```bash
apt update && apt -y upgrade
apt -y install docker.io docker-compose-v2 unattended-upgrades
systemctl enable --now docker
mkdir -p /opt/coach/serveur
```

## 3. Écrire la configuration (une fois)

Toujours sur le serveur, créer `/opt/coach/serveur/.env` (modèle : `.env.example`) :

```bash
nano /opt/coach/serveur/.env && chmod 600 /opt/coach/serveur/.env
```

```
DOMAINE=203-0-113-7.sslip.io
INTERVALS_API_KEY=ta_clé_intervals
CONNECTEUR_MOT_DE_PASSE=un_mot_de_passe_long
```

- `DOMAINE` : sans nom de domaine à toi, `sslip.io` suffit (IP avec des tirets). Caddy
  y obtient seul un vrai certificat HTTPS.
- `CONNECTEUR_MOT_DE_PASSE` : 12 caractères minimum ; `openssl rand -base64 24` en génère
  un. Garde-le dans ton gestionnaire de mots de passe.

## 4. Déployer depuis le PC

Dans PowerShell, à la racine du dépôt. La première fois, `-AvecPlans` copie aussi
`desktop/plans entrainement/` (plan et historique) ; il refuse si le serveur a déjà un plan.

```powershell
.\serveur\deployer.ps1 -Serveur root@203.0.113.7 -AvecPlans
```

Vérifier : `https://203-0-113-7.sslip.io/sante` doit afficher `ok` (le premier certificat
peut prendre une minute).

Ensuite, après toute modification du code :

```powershell
.\serveur\deployer.ps1 -Serveur root@203.0.113.7
```

## 5. Brancher Claude

1. Sur claude.ai (navigateur) : **Paramètres → Connecteurs → Ajouter un connecteur
   personnalisé**. Nom : `Plan intervals`, URL : `https://203-0-113-7.sslip.io/mcp`.
2. **Se connecter** : la page du serveur s'ouvre, taper le mot de passe.
3. Le connecteur apparaît alors dans l'appli Android (et iPhone, Desktop) avec le même
   compte. Dans la conversation coach, l'activer via le menu des outils.
4. Dans Claude Desktop, retirer l'entrée `plan-intervals` de `claude_desktop_config.json`
   puis quitter et relancer Desktop : sinon le coach verrait deux connecteurs et deux
   plans différents.

Le dossier local `desktop/plans entrainement/` n'est plus à jour à partir de là : la
référence est sur le serveur.

## Entretien

| Besoin | Commande (PowerShell sur le PC) |
|---|---|
| Journaux | `ssh root@203.0.113.7 "cd /opt/coach/serveur && docker compose logs --tail 100 connecteur"` |
| Sauvegarde locale du plan et de l'historique | `scp -r "root@203.0.113.7:/opt/coach/serveur/donnees/plans entrainement" .\sauvegarde-plan` |
| Redémarrer | `ssh root@203.0.113.7 "cd /opt/coach/serveur && docker compose restart"` |
| Déconnecter tous les appareils | `ssh root@203.0.113.7 "rm /opt/coach/serveur/donnees/oauth.json && cd /opt/coach/serveur && docker compose restart connecteur"` |

Changer le mot de passe : modifier `.env` puis relancer `deployer.ps1`. Les appareils déjà
connectés le restent ; pour les forcer à le retaper, efface aussi `oauth.json` (ligne
ci-dessus). Les sauvegardes automatiques de Hetzner (option payante) couvrent tout le
disque.

## Test local (sans serveur)

```powershell
cd desktop
$env:CONNECTEUR_URL = "http://127.0.0.1:8765"; $env:CONNECTEUR_PORT = "8765"
$env:CONNECTEUR_MOT_DE_PASSE = "un-mot-de-passe-de-test"
.venv\Scripts\python.exe connecteur_intervals.py
```

Sans `CONNECTEUR_URL`, le script reste le connecteur local stdio de Claude Desktop.
