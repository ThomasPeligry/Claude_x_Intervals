# Claude × intervals.icu

Un coach d'entraînement triathlon dans Claude qui lit et modifie son plan sur
[intervals.icu](https://intervals.icu).

Le plan est un fichier XML local. Claude Desktop le modifie par un serveur MCP local,
qui valide chaque version, archive la précédente puis l'envoie sur le calendrier
intervals.icu. Le même serveur donne au coach les séances réalisées et les métriques de
santé (VFC, sommeil, FC de repos…).

```
Conversation coach (Claude Desktop)
        │  outils MCP
        ▼
desktop/connecteur_intervals.py  ──►  desktop/Xml_to_Strava.py  ──►  API intervals.icu
        │
        ▼
desktop/plans entrainement/plan.xml   (+ historique/)
```

## Contenu

| Fichier | Rôle |
|---|---|
| `desktop/connecteur_intervals.py` | Serveur MCP `plan-intervals` lancé par Claude Desktop |
| `desktop/Xml_to_Strava.py` | Lecture du plan XML et synchronisation avec intervals.icu (utilisable seul en ligne de commande) |
| `desktop/.env.example` | Modèle du fichier `.env` qui contient la clé API |
| `desktop/requirements.txt` | Dépendances Python |
| `desktop/oauth_mot_de_passe.py` | Connexion par mot de passe du mode distant |
| `serveur/` | Hébergement du connecteur sur un VPS (Docker + Caddy), pour Android et le web |

Le plan (`desktop/plans entrainement/`) et la clé (`desktop/.env`) restent en local et
ne sont pas versionnés.

## Outils exposés au coach

| Outil | Effet |
|---|---|
| `lire_plan` | Renvoie le plan actif |
| `modifier_plan` | Remplace un passage du plan, valide puis synchronise |
| `enregistrer_plan` | Remplace tout le plan, valide puis synchronise |
| `restaurer_version` | Remet une version archivée (sans nom : annule la dernière modification) |
| `synchroniser` | Renvoie le plan actif sur intervals.icu |
| `activites` | Séances réalisées des N derniers jours |
| `detail_activite` | Intervalles d'une séance |
| `sante` | VFC, FC de repos, sommeil, ressentis, charge (CTL/ATL/forme) et tendances 7 j / 28 j |

Garde-fous : un plan invalide est refusé sans rien modifier, les attributs `prefix` et
`start` du plan ne peuvent pas changer, la synchro ne touche jamais au passé et s'arrête
si elle doit supprimer plus de 3 séances futures sans accord explicite.

## Connecteur distant (Android, iPhone, web)

L'appli mobile de Claude ne lance pas de serveur local : pour l'utiliser depuis le
téléphone, le même connecteur tourne sur un VPS et se branche comme connecteur
personnalisé. Le plan de référence vit alors sur le serveur. Voir
[serveur/README.md](serveur/README.md).

## Installation (Windows)

Prérequis : Python 3.13 et Claude Desktop.

1. Créer l'environnement Python :

   ```powershell
   cd desktop
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. Copier `desktop/.env.example` en `desktop/.env` et y coller sa clé API intervals.icu
   (intervals.icu > Settings > Developer Settings) :

   ```
   INTERVALS_API_KEY=ta_clé
   ```

3. Vérifier l'accès :

   ```powershell
   .venv\Scripts\python.exe Xml_to_Strava.py --check
   ```

4. Déclarer le serveur dans `claude_desktop_config.json` (Claude Desktop > Settings >
   Developer > Edit Config) avec des chemins absolus :

   ```json
   {
     "mcpServers": {
       "plan-intervals": {
         "command": "C:\\chemin\\vers\\desktop\\.venv\\Scripts\\python.exe",
         "args": ["C:\\chemin\\vers\\desktop\\connecteur_intervals.py"]
       }
     }
   }
   ```

5. Quitter complètement Claude Desktop (icône de la zone de notification > Quitter) puis
   le relancer : les outils `plan-intervals` apparaissent dans la conversation.

## Format du plan

```xml
<plan prefix="p703" start="2027-01-04" name="Mon plan">
  <week index="1" block="Base" label="Semaine 1">
    <session day="tue" time="18:30" sport="Run" slug="ef" name="Endurance" minutes="45">
      <description>45m footing en zone 2</description>
    </session>
    <rest day="mon" label="Repos">Récupération</rest>
  </week>
</plan>
```

`start` est un lundi ; `day` vaut `mon`…`sun` ; `sport` vaut `Swim`, `Ride`, `Run`,
`WeightTraining`, `Workout` ou `Other`. Dans les descriptions, `m` = minutes et
`mtr` = mètres.

## Ligne de commande

```powershell
.venv\Scripts\python.exe Xml_to_Strava.py --preview      # lit le XML, aucun appel réseau
.venv\Scripts\python.exe Xml_to_Strava.py --dry-run      # montre les changements sans écrire
.venv\Scripts\python.exe Xml_to_Strava.py --apply        # écrit sur le calendrier
```

## Limites connues

- Claude Desktop abandonne tout appel d'outil au bout d'environ 60 s : la synchro ne
  réécrit que les séances modifiées.
- L'API d'intervals.icu ne donne pas le détail des activités importées depuis Strava.
