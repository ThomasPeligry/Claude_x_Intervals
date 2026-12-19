#!/usr/bin/env python3
"""
Connecteur MCP local entre Claude Desktop et le plan d'entraînement.

Claude Desktop lance ce fichier (déclaré dans son claude_desktop_config.json, voir README.md).
Il donne au coach des outils pour lire et modifier plans entrainement/plan.xml : chaque
nouvelle version est validée par Xml_to_Strava.py, l'ancienne est archivée dans
plans entrainement/historique/, puis le plan est envoyé sur intervals.icu. Il permet aussi
de lire les séances réalisées et les métriques de santé (VFC, sommeil, FC de repos…).

Mode distant : avec CONNECTEUR_URL (et CONNECTEUR_MOT_DE_PASSE), le même fichier devient un
serveur HTTP protégé par OAuth, joignable depuis Claude web et mobile (voir serveur/README.md).

Test manuel hors Claude Desktop :
    .venv\\Scripts\\python.exe -c "import connecteur_intervals as c; print(c.activites(7))"
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

import Xml_to_Strava as plan703

ICI = Path(__file__).resolve().parent
SCRIPT = ICI / "Xml_to_Strava.py"
PLAN = plan703.DEFAULT_PLAN
HISTORIQUE = PLAN.parent / "historique"
CANDIDAT = PLAN.parent / ".candidat.xml"

MAX_SUPPRESSIONS_AUTO = 3
DELAI_SCRIPT = 50  # Claude Desktop abandonne tout appel d'outil au bout de 60 s

# Le SDK exécute les outils dans des threads et Claude peut en lancer plusieurs à la fois :
# deux écritures simultanées perdraient l'une des deux modifications.
_ecriture = threading.Lock()

LECTURE = ToolAnnotations(read_only_hint=True, open_world_hint=True)
ECRITURE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

# Mode distant (serveur HTTP joignable par Claude web, Desktop et mobile) : activé quand
# CONNECTEUR_URL est défini, avec authentification OAuth par mot de passe.
URL_PUBLIQUE = os.environ.get("CONNECTEUR_URL", "").strip().rstrip("/")


def _options_auth() -> dict:
    if not URL_PUBLIQUE:
        return {}
    from mcp.server.auth.provider import ProviderTokenVerifier
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions

    from oauth_mot_de_passe import REDIRECTIONS_PAR_DEFAUT, FournisseurMotDePasse

    mot_de_passe = os.environ.get("CONNECTEUR_MOT_DE_PASSE", "")
    etat = Path(os.environ.get("CONNECTEUR_ETAT") or PLAN.parent / ".oauth.json")
    fournisseur = FournisseurMotDePasse(
        URL_PUBLIQUE, mot_de_passe, etat,
        os.environ.get("CONNECTEUR_REDIRECTIONS") or REDIRECTIONS_PAR_DEFAUT)
    return {
        "auth_server_provider": fournisseur,
        "auth": AuthSettings(
            issuer_url=URL_PUBLIQUE,
            resource_server_url=f"{URL_PUBLIQUE}/mcp",
            validate_token_resource=False,  # un seul utilisateur, un seul serveur
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    }


serveur = MCPServer(
    "plan-intervals",
    instructions=(
        "Plan d'entraînement de l'athlète. plans entrainement/plan.xml est la version de "
        "référence : relis-la avec lire_plan avant de la modifier. Toute écriture est validée "
        "par Xml_to_Strava.py, archivée, puis envoyée automatiquement sur intervals.icu."
    ),
    **_options_auth(),
)

if URL_PUBLIQUE:
    from starlette.responses import PlainTextResponse

    _fournisseur = serveur._auth_server_provider
    serveur.custom_route("/connexion", methods=["GET", "POST"])(_fournisseur.page_connexion)

    @serveur.custom_route("/sante", methods=["GET"])
    async def _sante_http(request):  # pour la supervision : ne révèle rien
        return PlainTextResponse("ok")


# --------------------------------------------------------------------------
# Plan : validation, archivage, synchro
# --------------------------------------------------------------------------


def _script(*args: str) -> tuple[int, str]:
    """Lance Xml_to_Strava.py et renvoie (code de sortie, stdout + stderr)."""
    try:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=ICI,
            stdin=subprocess.DEVNULL,  # le stdin de ce serveur porte le protocole MCP
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONUTF8": "1"},
            timeout=DELAI_SCRIPT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ToolError(f"Xml_to_Strava.py n'a pas répondu en {DELAI_SCRIPT} s. La synchro peut "
                        "être relancée sans risque avec synchroniser().")
    return r.returncode, (r.stdout + r.stderr).strip()


def _identite(xml: str) -> tuple[str | None, str | None] | None:
    """(prefix, start) du plan, ou None si le XML est illisible."""
    try:
        racine = plan703.ET.fromstring(xml)
    except Exception:
        return None
    return racine.get("prefix"), racine.get("start")


def _versions() -> list[Path]:
    """Versions archivées, de la plus ancienne à la plus récente."""
    return sorted(HISTORIQUE.glob("plan_*.xml"), key=lambda p: p.name)


def _archiver() -> Path:
    HISTORIQUE.mkdir(exist_ok=True)
    base = f"plan_{datetime.now():%Y-%m-%d_%H%M%S}"
    cible, n = HISTORIQUE / f"{base}.xml", 1
    while cible.exists():
        n += 1
        cible = HISTORIQUE / f"{base}_{n}.xml"
    shutil.copy2(PLAN, cible)
    return cible


def _synchro(autoriser_suppressions: bool) -> str:
    args = ["--file", str(PLAN), "--apply"]
    if not autoriser_suppressions:
        args += ["--max-deletes", str(MAX_SUPPRESSIONS_AUTO)]
    code, sortie = _script(*args)
    if code == plan703.EXIT_TOO_MANY_DELETES:
        return (f"SYNCHRO BLOQUÉE, rien n'a été envoyé sur intervals.icu :\n{sortie}\n\n"
                "Le plan est enregistré localement mais intervals.icu a toujours l'ancienne "
                "version. Montre ces suppressions à l'athlète : s'il confirme, appelle "
                "synchroniser(autoriser_suppressions=True), sinon restaurer_version().")
    if code != 0:
        raise ToolError(f"Le plan est enregistré mais la synchro intervals.icu a échoué :\n"
                        f"{sortie}\n\nRelance synchroniser() une fois le problème réglé.")
    return f"Synchro intervals.icu :\n{sortie}"


def _publier(contenu: str) -> str:
    """Valide le nouveau plan, archive l'ancien, remplace plan.xml puis synchronise."""
    actuel = PLAN.read_text(encoding="utf-8") if PLAN.exists() else None
    if contenu == actuel:
        return "Aucun changement : ce contenu est déjà celui du plan actif."

    CANDIDAT.write_text(contenu, encoding="utf-8", newline="\n")
    try:
        code, apercu = _script("--file", str(CANDIDAT), "--preview")
        if code != 0:
            raise ToolError(f"Plan refusé par Xml_to_Strava.py, rien n'a été modifié :\n{apercu}")
        if actuel is not None:
            avant, apres = _identite(actuel), _identite(contenu)
            if avant is not None and avant != apres:
                raise ToolError(
                    f"Plan refusé, rien n'a été modifié : (prefix, start) passerait de {avant} à "
                    f"{apres}. Ces deux attributs doivent rester identiques, sinon les séances "
                    "déjà envoyées seraient dupliquées ou décalées.")
            archive = _archiver()
        os.replace(CANDIDAT, PLAN)
    finally:
        CANDIDAT.unlink(missing_ok=True)

    note = f" Ancienne version archivée : historique/{archive.name}." if actuel is not None else ""
    return f"Plan enregistré.{note}\n\n{apercu}\n\n{_synchro(autoriser_suppressions=False)}"


# --------------------------------------------------------------------------
# Outils du plan
# --------------------------------------------------------------------------


@serveur.tool(annotations=LECTURE)
def lire_plan() -> str:
    """Renvoie le plan actif (plans entrainement/plan.xml), au format XML lu par Xml_to_Strava.py.

    C'est la version de référence, celle qui est sur intervals.icu : relis-la avant toute
    modification plutôt que de te fier à une copie plus ancienne.
    """
    if not PLAN.exists():
        raise ToolError(f"Aucun plan actif : {PLAN} est introuvable.")
    return PLAN.read_text(encoding="utf-8")


@serveur.tool(annotations=ECRITURE)
def modifier_plan(ancien: str, nouveau: str, toutes_occurrences: bool = False) -> str:
    """Remplace un passage du plan actif, puis valide et envoie le plan sur intervals.icu.

    À privilégier pour les retouches (allures, charges, déplacement d'une séance…) : seul le
    passage voyage. `ancien` doit être copié tel quel depuis lire_plan, espaces et retours à
    la ligne compris, et n'apparaître qu'une fois sauf si toutes_occurrences=True.
    Mêmes règles, même validation et même compte-rendu qu'enregistrer_plan.
    """
    if not ancien:
        raise ToolError("`ancien` est vide.")
    with _ecriture:
        actuel = lire_plan()
        n = actuel.count(ancien)
        if n == 0:
            raise ToolError("Passage introuvable dans le plan actif. Relis-le avec lire_plan et "
                            "copie le passage exactement.")
        if n > 1 and not toutes_occurrences:
            raise ToolError(f"Passage présent {n} fois : allonge-le pour qu'il soit unique, ou "
                            "passe toutes_occurrences=True pour tous les remplacer.")
        return _publier(actuel.replace(ancien, nouveau, -1 if toutes_occurrences else 1))


@serveur.tool(annotations=ECRITURE)
def enregistrer_plan(xml: str) -> str:
    """Remplace le plan actif par ce XML complet, le fait valider puis l'envoie sur intervals.icu.

    Pour un nouveau bloc ou une refonte. Pour une retouche, modifier_plan évite de tout renvoyer.

    Règles :
    - Le XML contient tout le plan, semaines passées comprises, avec les mêmes attributs
      prefix et start que le plan actif (sinon refus).
    - Une séance qui change seulement de contenu garde sa semaine et son slug : un nouveau
      slug supprime la séance d'intervals.icu et en crée une autre.
    - Format : <plan prefix start(lundi AAAA-MM-JJ) name> contient des
      <week index block label>, qui contiennent des
      <session day(mon..sun) time(HH:MM) sport(Swim|Ride|Run|WeightTraining|Workout|Other)
      slug name minutes(5-600)><description>…</description></session>
      et des <rest day label>texte</rest>. Pas de DTD ni d'entité.
    - Dans les descriptions, « m » = minutes et « mtr » = mètres (natation : 400mtr, pas 400m).

    Chaque version remplacée est archivée dans plans entrainement/historique/. L'envoi est
    automatique et ne touche jamais au passé ; s'il devait supprimer plus de 3 séances
    futures, il est bloqué et le résultat l'indique. Lis le compte-rendu et résume à
    l'athlète ce qui a changé sur son calendrier.
    """
    with _ecriture:
        return _publier(xml)


@serveur.tool(annotations=ECRITURE)
def restaurer_version(nom: str = "") -> str:
    """Remet en service une version archivée du plan, puis l'envoie sur intervals.icu.

    Sans nom : revient à la version précédente, ce qui annule la dernière modification (un
    second appel ré-applique la version annulée, elle-même archivée entre-temps).
    Avec un nom inconnu : liste les versions disponibles.
    """
    with _ecriture:
        versions = _versions()
        if not versions:
            raise ToolError("Aucune version archivée pour l'instant.")
        if not nom:
            cible = versions[-1]
        else:
            trouvees = [v for v in versions if v.name in (nom, f"{nom}.xml")]
            if not trouvees:
                noms = "\n".join(f"- {v.name}" for v in versions[-15:])
                raise ToolError(f"Version {nom!r} introuvable. Versions disponibles (récentes "
                                f"en dernier) :\n{noms}")
            cible = trouvees[0]
        return f"Restauration de {cible.name}.\n" + _publier(cible.read_text(encoding="utf-8"))


@serveur.tool(annotations=ECRITURE)
def synchroniser(autoriser_suppressions: bool = False) -> str:
    """Renvoie le plan actif sur intervals.icu sans le modifier.

    Utile après une erreur réseau ou une synchro bloquée par le garde-fou des suppressions.
    N'utilise autoriser_suppressions=True qu'après accord explicite de l'athlète sur la liste
    des séances qui seront supprimées.
    """
    with _ecriture:
        return _synchro(autoriser_suppressions)


# --------------------------------------------------------------------------
# Outils des séances réalisées (lecture seule)
# --------------------------------------------------------------------------

CHAMPS_ACTIVITE = (
    "id,start_date_local,type,name,source,moving_time,distance,total_elevation_gain,"
    "average_heartrate,max_heartrate,icu_average_watts,icu_weighted_avg_watts,average_cadence,"
    "average_speed,icu_training_load,icu_rpe,feel,paired_event_id,description"
)
SPORTS_A_PIED = {"Run", "TrailRun", "VirtualRun", "Walk", "Hike"}


def _api(chemin: str) -> object:
    try:
        return plan703.request("GET", chemin)
    except SystemExit as e:  # request() quitte le programme en cas d'erreur
        raise ToolError(f"intervals.icu : {e.code}")


def _duree(secondes: float | None) -> str | None:
    if not secondes:
        return None
    h, reste = divmod(int(round(secondes)), 3600)
    m, s = divmod(reste, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _distance(metres: float | None, sport: str | None) -> str | None:
    if not metres:
        return None
    return f"{metres:.0f} m" if sport == "Swim" else f"{metres / 1000:.2f} km"


def _allure(vitesse: float | None, sport: str | None) -> str | None:
    if not vitesse or vitesse <= 0:
        return None
    if sport == "Swim":
        secondes, unite = 100 / vitesse, "/100m"
    elif sport in SPORTS_A_PIED:
        secondes, unite = 1000 / vitesse, "/km"
    else:
        return f"{vitesse * 3.6:.1f} km/h"
    m, s = divmod(int(round(secondes)), 60)
    return f"{m}:{s:02d}{unite}"


def _sans_vides(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "")}


def _json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


@serveur.tool(annotations=LECTURE)
def activites(jours: int = 14) -> str:
    """Liste les séances réalisées sur les `jours` derniers jours (lecture seule, 120 max).

    Pour chaque activité : identifiant, date, sport, nom, durée, distance, FC moyenne et max,
    puissance moyenne et normalisée, cadence, allure (ou vitesse à vélo), dénivelé, charge,
    RPE, ressenti (échelle 1 à 5 d'intervals.icu) et la séance du plan à laquelle
    intervals.icu l'a associée (seance_prevue = external_id du plan).
    Les activités importées via Strava ne sont pas lisibles par l'API d'intervals.icu : elles
    apparaissent sans détail, demande les chiffres à l'athlète.
    Pour le détail des blocs d'une séance, utilise detail_activite avec son identifiant.
    """
    jours = max(1, min(int(jours), 120))
    fin = date.today()
    debut = fin - timedelta(days=jours)
    brutes = _api(f"/athlete/{plan703.ATHLETE}/activities?oldest={debut}&newest={fin}"
                  f"&fields={CHAMPS_ACTIVITE}") or []
    evenements = _api(f"/athlete/{plan703.ATHLETE}/events?oldest={debut}&newest={fin}") or []
    prevues = {e["id"]: e.get("external_id") or e.get("name") for e in evenements}

    out = []
    for a in sorted(brutes, key=lambda a: a.get("start_date_local") or ""):
        quand = (a.get("start_date_local") or "")[:16].replace("T", " ")
        if a.get("source") == "STRAVA":
            out.append({"date": quand, "source": "Strava",
                        "detail": "non accessible via l'API d'intervals.icu"})
            continue
        sport = a.get("type")
        cadence = a.get("average_cadence")
        out.append(_sans_vides({
            "id": a.get("id"),
            "date": quand,
            "sport": sport,
            "nom": a.get("name"),
            "duree": _duree(a.get("moving_time")),
            "distance": _distance(a.get("distance"), sport),
            "fc_moy": a.get("average_heartrate"),
            "fc_max": a.get("max_heartrate"),
            "puissance_moy": a.get("icu_average_watts"),
            "puissance_norm": a.get("icu_weighted_avg_watts"),
            "cadence": round(cadence) if cadence else None,
            "allure": _allure(a.get("average_speed"), sport),
            "denivele_m": a.get("total_elevation_gain"),
            "charge": a.get("icu_training_load"),
            "rpe": a.get("icu_rpe"),
            "ressenti": a.get("feel"),
            "seance_prevue": prevues.get(a.get("paired_event_id")),
            "description": (a.get("description") or "")[:300],
        }))
    if not out:
        return f"Aucune activité entre le {debut:%d/%m} et le {fin:%d/%m}."
    return _json(out)


@serveur.tool(annotations=LECTURE)
def detail_activite(activite_id: str) -> str:
    """Détaille les intervalles d'une activité (lecture seule).

    Pour chaque bloc WORK ou RECOVERY détecté par intervals.icu : durée, distance, puissance
    moyenne et normalisée, FC moyenne et max, cadence, allure (ou vitesse à vélo) et zone.
    activite_id vient de l'outil activites (par exemple « i194773470 »).
    """
    activite_id = activite_id.strip()
    if not re.fullmatch(r"i?\d+", activite_id):
        raise ToolError(f"Identifiant d'activité invalide : {activite_id!r}.")
    info = _api(f"/activity/{activite_id}") or {}
    if info.get("source") == "STRAVA" or "_note" in info:
        raise ToolError("Activité importée via Strava : son détail n'est pas accessible par l'API "
                        "d'intervals.icu.")
    sport = info.get("type")
    blocs = (_api(f"/activity/{activite_id}/intervals") or {}).get("icu_intervals") or []

    lignes = []
    for i, b in enumerate(blocs, 1):
        cadence = b.get("average_cadence")
        lignes.append(_sans_vides({
            "bloc": i,
            "type": b.get("type"),
            "label": b.get("label"),
            "duree": _duree(b.get("moving_time")),
            "distance": _distance(b.get("distance"), sport),
            "puissance_moy": b.get("average_watts"),
            "puissance_norm": b.get("weighted_average_watts"),
            "fc_moy": b.get("average_heartrate"),
            "fc_max": b.get("max_heartrate"),
            "cadence": round(cadence) if cadence else None,
            "allure": _allure(b.get("average_speed"), sport),
            "zone": b.get("zone"),
        }))
    return _json(_sans_vides({
        "activite": info.get("name"),
        "date": (info.get("start_date_local") or "")[:16].replace("T", " "),
        "sport": sport,
        "intervalles": lignes or "aucun intervalle détecté",
    }))


# --------------------------------------------------------------------------
# Santé et récupération (lecture seule)
# --------------------------------------------------------------------------

# Échelles 1 à 4 des ressentis saisis dans intervals.icu, de 1 = le plus favorable à 4.
ECHELLES = {
    "sleepQuality": ("excellente", "bonne", "moyenne", "mauvaise"),
    "fatigue": ("faible", "moyenne", "élevée", "extrême"),
    "soreness": ("faibles", "moyennes", "fortes", "extrêmes"),
    "stress": ("faible", "moyen", "élevé", "extrême"),
    "mood": ("excellente", "bonne", "moyenne", "mauvaise"),
    "motivation": ("extrême", "forte", "moyenne", "faible"),
    "injury": ("aucune", "légère", "modérée", "sérieuse"),
}
REFERENCE_JOURS = 28  # ligne de base pour comparer les 7 derniers jours


def _echelle(champ: str, valeur: object) -> str | None:
    if not isinstance(valeur, (int, float)) or not 1 <= valeur <= 4:
        return None
    return f"{ECHELLES[champ][int(valeur) - 1]} ({int(valeur)}/4)"


def _arrondi(v: object, n: int = 1) -> object:
    return round(v, n) if isinstance(v, float) else v


def _moyenne(jours: list[dict], champ: str) -> float | None:
    valeurs = [j[champ] for j in jours if isinstance(j.get(champ), (int, float))]
    return round(sum(valeurs) / len(valeurs), 1) if valeurs else None


@serveur.tool(annotations=LECTURE)
def sante(jours: int = 14) -> str:
    """Métriques de santé et de récupération des `jours` derniers jours (lecture seule, 90 max).

    Par jour, quand la montre ou l'athlète les a renseignées : VFC (rMSSD, et SDNN), FC de
    repos, sommeil (durée, score, qualité, FC moyenne de nuit), readiness, SpO2, respiration,
    tension, poids, masse grasse, pas, VO2max, ressentis saisis (fatigue, courbatures, stress,
    humeur, motivation, blessure) et commentaire, ainsi que la charge d'intervals.icu :
    fitness (CTL), fatigue (ATL) et forme (CTL - ATL).

    `tendances` compare la moyenne des 7 derniers jours à celle des 28 jours précédents pour la
    VFC, la FC de repos et le sommeil : une VFC en baisse avec une FC de repos en hausse signale
    en général une récupération incomplète. Une métrique absente n'a pas été mesurée ce jour-là.
    """
    jours = max(1, min(int(jours), 90))
    fin = date.today()
    debut_affiche = fin - timedelta(days=jours - 1)
    debut = min(debut_affiche, fin - timedelta(days=7 + REFERENCE_JOURS - 1))
    brutes = _api(f"/athlete/{plan703.ATHLETE}/wellness?oldest={debut}&newest={fin}") or []
    brutes = sorted(brutes, key=lambda w: w.get("id") or "")

    out = []
    for w in brutes:
        if (w.get("id") or "") < str(debut_affiche):
            continue
        ctl, atl = w.get("ctl"), w.get("atl")
        sommeil = w.get("sleepSecs")
        tension = (f"{w['systolic']}/{w['diastolic']}"
                   if w.get("systolic") and w.get("diastolic") else None)
        ligne = _sans_vides({
            "vfc_rmssd": _arrondi(w.get("hrv")),
            "vfc_sdnn": _arrondi(w.get("hrvSDNN")),
            "fc_repos": w.get("restingHR"),
            "sommeil": f"{int(sommeil) // 3600}h{int(sommeil) % 3600 // 60:02d}" if sommeil else None,
            "sommeil_score": _arrondi(w.get("sleepScore"), 0),
            "sommeil_qualite": _echelle("sleepQuality", w.get("sleepQuality")),
            "fc_moy_nuit": _arrondi(w.get("avgSleepingHR")),
            "readiness": _arrondi(w.get("readiness"), 0),
            "spo2": _arrondi(w.get("spO2")),
            "respiration": _arrondi(w.get("respiration")),
            "tension": tension,
            "poids": _arrondi(w.get("weight")),
            "masse_grasse": _arrondi(w.get("bodyFat")),
            "pas": w.get("steps"),
            "vo2max": _arrondi(w.get("vo2max")),
            "fatigue_ressentie": _echelle("fatigue", w.get("fatigue")),
            "courbatures": _echelle("soreness", w.get("soreness")),
            "stress": _echelle("stress", w.get("stress")),
            "humeur": _echelle("mood", w.get("mood")),
            "motivation": _echelle("motivation", w.get("motivation")),
            "blessure": _echelle("injury", w.get("injury")),
            "commentaire": w.get("comments"),
        })
        if not ligne and ctl is None:
            continue
        ligne = {"date": w.get("id"), **ligne}
        if ctl is not None and atl is not None:
            ligne["charge"] = {"fitness": round(ctl), "fatigue": round(atl),
                               "forme": round(ctl - atl)}
        out.append(ligne)

    if not out:
        return f"Aucune donnée de santé entre le {debut_affiche:%d/%m} et le {fin:%d/%m}."

    limite = str(fin - timedelta(days=6))
    recents = [w for w in brutes if (w.get("id") or "") >= limite]
    debut_ref = str(fin - timedelta(days=7 + REFERENCE_JOURS - 1))
    reference = [w for w in brutes if debut_ref <= (w.get("id") or "") < limite]
    tendances = {}
    for nom, champ in (("vfc_rmssd", "hrv"), ("fc_repos", "restingHR"),
                       ("sommeil_h", "sleepSecs"), ("sommeil_score", "sleepScore")):
        a, b = _moyenne(recents, champ), _moyenne(reference, champ)
        if champ == "sleepSecs":
            a, b = (round(a / 3600, 1) if a else None), (round(b / 3600, 1) if b else None)
        if a is not None and b is not None:
            tendances[nom] = {"7_derniers_jours": a, "28_jours_precedents": b,
                              "ecart_pct": round((a - b) / b * 100, 1) if b else None}

    return _json(_sans_vides({"jours": out, "tendances": tendances or None}))


def _lancer_http() -> None:
    """Serveur HTTP derrière le proxy HTTPS (Caddy) : point MCP sur /mcp."""
    from urllib.parse import urlparse

    from mcp.server.transport_security import TransportSecuritySettings

    hote = urlparse(URL_PUBLIQUE).netloc
    serveur.run(
        transport="streamable-http",
        host=os.environ.get("CONNECTEUR_ECOUTE", "0.0.0.0"),
        port=int(os.environ.get("CONNECTEUR_PORT", "8000")),
        stateless_http=True,  # aucune session à perdre lors d'un redémarrage
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[hote, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[f"https://{hote}", "https://claude.ai", "https://claude.com"],
        ),
    )


if __name__ == "__main__":
    if URL_PUBLIQUE:
        _lancer_http()
    else:
        serveur.run(transport="stdio")
