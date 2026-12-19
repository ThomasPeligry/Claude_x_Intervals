#!/usr/bin/env python3
"""
plan703 — lit un plan d'entraînement décrit en XML et le synchronise avec intervals.icu.

Le plan vit dans plans entrainement/plan.xml, ce script ne contient aucune donnée
d'entraînement. Pour mettre à jour le plan : remplacer ce fichier, relancer `--apply`.

    python3 Xml_to_Strava.py --preview          # lit le XML, aucun appel réseau
    python3 Xml_to_Strava.py --check            # vérifie l'authentification
    python3 Xml_to_Strava.py --dry-run          # diff sans écrire
    python3 Xml_to_Strava.py --apply            # écrit sur le calendrier
    python3 Xml_to_Strava.py --apply --max-deletes 3   # s'arrête si plus de 3 suppressions
    python3 Xml_to_Strava.py --delete           # supprime les séances du plan
    python3 Xml_to_Strava.py --file autre.xml --start 2027-01-04 --apply
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from base64 import b64encode
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

# ==========================================================================
#  CLÉ API intervals.icu (Settings > Developer Settings sur intervals.icu)
#  Elle n'est jamais écrite dans le code : mets-la dans le fichier .env à côté
#  de ce script (INTERVALS_API_KEY=...), ignoré par git. Une variable
#  d'environnement INTERVALS_API_KEY est prioritaire si elle existe.
# ==========================================================================
ENV_FILE = Path(__file__).resolve().parent / ".env"

API_ROOT = "https://intervals.icu/api/v1"
ATHLETE = "0"  # 0 = athlète authentifié
TIMEOUT = 20
MAX_RETRIES = 4
PACE_BETWEEN_WRITES = 0.35
BULK_SIZE = 50                # séances créées par appel groupé
EXIT_TOO_MANY_DELETES = 3     # code de sortie du garde-fou --max-deletes

# PLAN_DIR déplace le dossier du plan (le serveur distant le met sur son disque de données).
DEFAULT_PLAN = (Path(os.environ.get("PLAN_DIR") or Path(__file__).resolve().parent / "plans entrainement")
                / "plan.xml")

# Cloudflare protège intervals.icu et rejette (erreur 1010) les User-Agent
# applicatifs. Il faut une signature de navigateur.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# Garde-fous de lecture XML (voir load_plan)
MAX_XML_BYTES = 2_000_000
VALID_SPORTS = {"Swim", "Ride", "Run", "WeightTraining", "Workout", "Other"}
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

# defusedxml si disponible, repli sur la stdlib sinon.
try:
    from defusedxml import ElementTree as ET  # type: ignore
    XML_HARDENED = True
except ImportError:
    import xml.etree.ElementTree as ET  # type: ignore
    XML_HARDENED = False


# --------------------------------------------------------------------------
# Modèle
# --------------------------------------------------------------------------


@dataclass
class Session:
    week: int
    block: str
    label: str
    day: int
    sport: str
    slug: str
    name: str
    minutes: int
    description: str
    time: str = "00:00"   # heure locale, permet d'ordonner les doubles
    is_rest: bool = False


@dataclass
class Plan:
    prefix: str
    name: str
    start: date
    sessions: list[Session]
    warnings: list[str] = field(default_factory=list)

    @property
    def weeks(self) -> int:
        return max((s.week for s in self.sessions), default=0)


# --------------------------------------------------------------------------
# Cohérence des distances de natation
# --------------------------------------------------------------------------


def described_meters(desc: str) -> int:
    """Somme les distances d'une description au format intervals.icu.

    Dans cette syntaxe, `m` = minutes et `mtr` = mètres : seules les étapes en `mtr`
    (ou `km`) comptent comme distance. Un bloc `Nx` multiplie les étapes qui suivent
    jusqu'à la première ligne qui n'est pas une étape.
    """
    total, mult = 0, 1
    for line in desc.splitlines():
        line = line.strip()
        m = re.fullmatch(r"(\d+)x", line)
        if m:
            mult = int(m.group(1))
            continue
        if not line.startswith("-"):
            mult = 1
            continue
        m = re.search(r"(\d+(?:\.\d+)?)\s*(mtr|km)\b", line)
        if m:
            meters = float(m.group(1)) * (1000 if m.group(2) == "km" else 1)
            total += int(meters) * mult
    return total


def check_swim_distances(sessions: list[Session]) -> list[str]:
    """Deux contrôles sur la natation.

    1. Confusion minutes/mètres : une étape de natation en `Nm` avec N >= 25 est
       presque sûrement une distance écrite en minutes (400m = 400 minutes).
    2. Cohérence titre/contenu : la distance annoncée dans le nom doit être atteinte.

    Avertissements et non erreurs : l'analyse du texte reste heuristique.
    """
    out = []
    for s in sessions:
        if s.sport != "Swim" or s.is_rest:
            continue
        for line in s.description.splitlines():
            m = re.search(r"(?<![\w.])(\d+)m\b(?!tr)", line)
            if line.strip().startswith("-") and m and int(m.group(1)) >= 25:
                out.append(f"S{s.week:02d} {s.slug} : '{m.group(0)}' = {m.group(1)} MINUTES "
                           f"pour intervals.icu, écrire {m.group(1)}mtr")
                break
        m = re.search(r"(\d{3,5})m", s.name)
        if not m:
            continue
        declared, real = int(m.group(1)), described_meters(s.description)
        if declared != real:
            out.append(f"S{s.week:02d} {s.slug} : titre {declared}m, contenu {real}m")
    return out


# --------------------------------------------------------------------------
# Lecture du XML
# --------------------------------------------------------------------------


def fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    sys.exit(f"plan.xml : {msg}")


def load_plan(path: Path, start_override: str | None) -> Plan:
    """Charge et valide le plan.

    Le fichier est censé venir de toi, mais on le traite quand même comme une
    entrée non fiable : un plan.xml récupéré ailleurs ne doit pas pouvoir lire
    /etc/passwd (XXE) ni faire exploser la mémoire (expansion d'entités).
    """
    if not path.exists():
        sys.exit(f"Fichier introuvable : {path}")

    size = path.stat().st_size
    if size > MAX_XML_BYTES:
        fail(f"fichier de {size} octets, au-delà de la limite de {MAX_XML_BYTES}.")

    raw = path.read_bytes()
    # Notre format n'utilise jamais de DTD. La refuser ferme d'un coup les
    # entités externes (XXE) et l'expansion récursive (billion laughs), contre
    # lesquelles ElementTree de la stdlib ne protège pas.
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        fail("déclaration DTD ou entité détectée : refusé.")

    try:
        root = ET.fromstring(raw.decode("utf-8"))
    except Exception as e:
        fail(f"XML illisible ({e}).")

    if root.tag != "plan":
        fail(f"racine attendue <plan>, trouvé <{root.tag}>.")

    prefix = (root.get("prefix") or "").strip()
    if not prefix or not prefix.replace("-", "").replace("_", "").isalnum():
        fail("attribut prefix manquant ou invalide (alphanumérique, - et _).")

    start_str = start_override or root.get("start")
    if not start_str:
        fail("attribut start absent et --start non fourni.")
    try:
        start = datetime.strptime(start_str, "%Y-%m-%d").date()
    except ValueError:
        fail(f"date de départ invalide : {start_str!r} (format attendu AAAA-MM-JJ).")
    if start.weekday() != 0:
        fail(f"la date de départ {start} n'est pas un lundi.")

    sessions: list[Session] = []
    seen: set[str] = set()

    for w in root.findall("week"):
        try:
            index = int(w.get("index", ""))
        except ValueError:
            fail("attribut index d'une <week> manquant ou non entier.")
        if index < 1 or index > 104:
            fail(f"index de semaine hors bornes : {index}.")
        block = w.get("block", "?")
        label = w.get("label", "")

        for s in w.findall("session"):
            day = s.get("day", "")
            if day not in DAYS:
                fail(f"S{index} : jour inconnu {day!r} (attendu {'/'.join(DAYS)}).")
            sport = s.get("sport", "")
            if sport not in VALID_SPORTS:
                fail(f"S{index} : sport inconnu {sport!r}.")
            slug = (s.get("slug") or "").strip()
            if not slug:
                fail(f"S{index} : attribut slug manquant.")
            try:
                minutes = int(s.get("minutes", ""))
            except ValueError:
                fail(f"S{index}/{slug} : minutes manquant ou non entier.")
            if not 5 <= minutes <= 600:  # le repos passe par <rest>, pas par minutes=0
                fail(f"S{index}/{slug} : durée invalide ({minutes} min).")

            key = f"{index}-{slug}"
            if key in seen:
                fail(f"slug dupliqué dans la semaine {index} : {slug!r}.")
            seen.add(key)

            hhmm = (s.get("time") or "00:00").strip()
            if not re.fullmatch(r"[0-2]\d:[0-5]\d", hhmm):
                fail(f"S{index}/{slug} : heure invalide {hhmm!r} (format HH:MM).")

            node = s.find("description")
            desc = (node.text or "").strip() if node is not None else ""

            sessions.append(Session(
                week=index, block=block, label=label, day=DAYS[day], sport=sport,
                slug=slug, name=s.get("name", slug), minutes=minutes, description=desc,
                time=hhmm,
            ))

        for r in w.findall("rest"):
            day = r.get("day", "")
            if day not in DAYS:
                fail(f"S{index} : jour de repos inconnu {day!r}.")
            sessions.append(Session(
                week=index, block=block, label=label, day=DAYS[day], sport="Other",
                slug=f"repos-{day}", name=r.get("label", "Repos complet"), minutes=0,
                description=(r.text or "").strip(), is_rest=True,
            ))

    if not sessions:
        fail("aucune séance trouvée.")
    return Plan(prefix=prefix, name=root.get("name", "Plan"), start=start,
                sessions=sessions, warnings=check_swim_distances(sessions))


def print_warnings(plan: Plan) -> None:
    for w in plan.warnings:
        print(f"  ⚠ {w}")


# --------------------------------------------------------------------------
# Transport HTTP
# --------------------------------------------------------------------------


def _cle_env_file() -> str:
    """Valeur de INTERVALS_API_KEY dans .env (lignes CLE=valeur, # pour commenter)."""
    try:
        lignes = ENV_FILE.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return ""
    for ligne in lignes:
        nom, sep, valeur = ligne.strip().partition("=")
        if sep and nom.strip().removeprefix("export ").strip() == "INTERVALS_API_KEY":
            return valeur.strip().strip("'\"")
    return ""


def api_key() -> str:
    key = os.environ.get("INTERVALS_API_KEY", "").strip() or _cle_env_file()
    if not key:
        sys.exit(
            "Aucune clé API trouvée.\n"
            f"  - soit tu écris INTERVALS_API_KEY=ta_clé dans {ENV_FILE},\n"
            "  - soit tu définis la variable d'environnement INTERVALS_API_KEY."
        )
    if key.startswith("API_KEY:"):
        sys.exit("Retire le préfixe 'API_KEY:' : le script l'ajoute lui-même.")
    return key


def request(method: str, path: str, payload: dict | list | None = None) -> object:
    url = f"{API_ROOT}{path}"
    body = json.dumps(payload).encode() if payload is not None else None
    auth = b64encode(f"API_KEY:{api_key()}".encode()).decode()

    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Basic {auth}")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept-Language", "fr-FR,fr;q=0.9,en;q=0.8")
        req.add_header("Accept-Encoding", "identity")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES - 1:
                time.sleep((2 ** attempt) + random.random())
                continue
            detail = e.read().decode(errors="replace")
            if "1010" in detail or "Cloudflare" in detail:
                sys.exit(f"HTTP {e.code} — blocage Cloudflare (1010), pas un problème de clé.")
            if e.code in (401, 403):
                sys.exit(f"HTTP {e.code} — authentification refusée.\n{detail[:300]}")
            sys.exit(f"HTTP {e.code} sur {method} {path}\n{detail[:300]}")
        except urllib.error.URLError as e:
            if attempt < MAX_RETRIES - 1:
                time.sleep((2 ** attempt) + random.random())
                continue
            sys.exit(f"Erreur réseau sur {method} {path} : {e.reason}")
    return None


# --------------------------------------------------------------------------
# Plan -> événements
# --------------------------------------------------------------------------


def events_for(plan: Plan) -> list[dict]:
    out = []
    for s in plan.sessions:
        monday = plan.start + timedelta(weeks=s.week - 1)
        d = monday + timedelta(days=s.day)
        ev = {
            "external_id": f"{plan.prefix}-{s.block.lower()}-w{s.week:02d}-{s.slug}",
            "name": s.name,
            "start_date_local": f"{d.isoformat()}T{s.time}:00",
            "description": f"[S{s.week:02d} · {s.label}]\n\n{s.description}",
        }
        if s.is_rest:
            ev["category"] = "NOTE"          # simple repère sur le calendrier
        else:
            ev["category"] = "WORKOUT"
            ev["type"] = s.sport
            ev["moving_time"] = s.minutes * 60
        out.append(ev)
    return out


def fetch_existing(plan: Plan, oldest: date | None = None) -> dict[str, dict]:
    oldest = oldest or plan.start
    # Fenêtre large et indépendante de la longueur du plan : si le XML raccourcit,
    # les séances préfixées déjà envoyées au-delà de sa nouvelle fin doivent rester
    # visibles pour être supprimées. Seul le préfixe filtre ce qu'on touche.
    end = plan.start + timedelta(weeks=105)
    got = request("GET", f"/athlete/{ATHLETE}/events?oldest={oldest}&newest={end}") or []
    return {e["external_id"]: e for e in got
            if (e.get("external_id") or "").startswith(plan.prefix)}


def differs(wanted: dict, current: dict) -> bool:
    """Vrai si l'un des champs qu'on envoie diffère de ce qu'intervals.icu a déjà."""
    return any(current.get(k) != v for k, v in wanted.items())


# --------------------------------------------------------------------------
# Commandes
# --------------------------------------------------------------------------

LABELS = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]


def cmd_preview(plan: Plan) -> None:
    print(f"{plan.name} — {plan.weeks} semaines, {len(plan.sessions)} séances, "
          f"départ {plan.start:%d/%m/%Y}")
    if not XML_HARDENED:
        print("  (defusedxml absent — `pip install defusedxml` pour durcir la lecture XML)")
    print_warnings(plan)
    for wk in range(1, plan.weeks + 1):
        ses = sorted([s for s in plan.sessions if s.week == wk], key=lambda x: (x.day, x.time))
        if not ses:
            continue
        total = sum(s.minutes for s in ses)
        monday = plan.start + timedelta(weeks=wk - 1)
        print(f"\n## S{wk:02d} — {monday:%d/%m} — {ses[0].label} — {total//60}h{total%60:02d}")
        for s in ses:
            if s.is_rest:
                print(f"  {LABELS[s.day]}  {'— ' + s.name:<48}")
            else:
                print(f"  {LABELS[s.day]}  {s.time}  {s.name:<42} {s.minutes:>3} min")


def print_changes(sign: str, lines: list[str]) -> None:
    for line in lines[:8]:
        print(f"  {sign} {line}")
    if len(lines) > 8:
        print(f"  … et {len(lines)-8} autres")


def cmd_sync(plan: Plan, apply: bool, max_deletes: int | None = None) -> None:
    if plan.warnings:
        print("Incohérences de distance détectées :")
        print_warnings(plan)
    # On ne touche jamais au passé : les jours écoulés portent des séances réalisées
    # auxquelles intervals.icu a pu associer des activités. Seul l'avenir est synchronisé.
    today = date.today()
    first = max(plan.start, today)
    events = events_for(plan)
    wanted = [e for e in events if e["start_date_local"][:10] >= today.isoformat()]
    skipped = len(events) - len(wanted)
    if skipped:
        print(f"{skipped} séance(s) antérieure(s) au {today:%d/%m} ignorée(s).")
    existing = fetch_existing(plan, oldest=first)
    wanted_ids = {e["external_id"] for e in wanted}

    creates = [e for e in wanted if e["external_id"] not in existing]
    # Seules les séances modifiées sont réécrites : le connecteur Claude Desktop
    # abandonne tout appel qui dépasse 60 s.
    updates = [e for e in wanted
               if e["external_id"] in existing and differs(e, existing[e["external_id"]])]
    orphans = [k for k in existing if k not in wanted_ids]
    unchanged = len(wanted) - len(creates) - len(updates)

    print(f"{len(creates)} création(s), {len(updates)} mise(s) à jour, "
          f"{len(orphans)} suppression(s), {unchanged} inchangée(s).")
    print_changes("+", [f"{e['start_date_local'][:10]}  {e['name']}" for e in creates])
    print_changes("~", [f"{e['start_date_local'][:10]}  {e['name']}" for e in updates])
    print_changes("-", [f"{(existing[k].get('start_date_local') or '')[:10]}  "
                        f"{existing[k].get('name') or k}" for k in orphans])

    if max_deletes is not None and len(orphans) > max_deletes:
        print(f"\nArrêt : {len(orphans)} suppressions prévues, au-delà de la limite de "
              f"{max_deletes}. Rien n'a été écrit.", file=sys.stderr)
        sys.exit(EXIT_TOO_MANY_DELETES)
    if not apply:
        print("\nDry-run : rien n'a été écrit. Relancer avec --apply.")
        return

    for i in range(0, len(creates), BULK_SIZE):
        request("POST", f"/athlete/{ATHLETE}/events/bulk", creates[i:i + BULK_SIZE])
        time.sleep(PACE_BETWEEN_WRITES)
    for e in updates:
        request("PUT", f"/athlete/{ATHLETE}/events/{existing[e['external_id']]['id']}", e)
        time.sleep(PACE_BETWEEN_WRITES)
    for k in orphans:
        request("DELETE", f"/athlete/{ATHLETE}/events/{existing[k]['id']}")
        time.sleep(PACE_BETWEEN_WRITES)
    print("Terminé.")


def cmd_delete(plan: Plan) -> None:
    existing = fetch_existing(plan)
    if not existing:
        print("Rien à supprimer.")
        return
    if input(f"Supprimer {len(existing)} événements préfixés "
             f"'{plan.prefix}' ? [oui/non] ").strip() != "oui":
        print("Annulé.")
        return
    for e in existing.values():
        request("DELETE", f"/athlete/{ATHLETE}/events/{e['id']}")
        time.sleep(PACE_BETWEEN_WRITES)
    print(f"{len(existing)} événements supprimés.")


def cmd_check() -> None:
    me = request("GET", f"/athlete/{ATHLETE}/profile") or {}
    print("Authentification OK.", json.dumps(me, ensure_ascii=False)[:160])


def main() -> None:
    p = argparse.ArgumentParser(description="Plan XML -> intervals.icu")
    p.add_argument("--file", default=None,
                   help="chemin du plan XML (défaut : plans entrainement/plan.xml)")
    p.add_argument("--start", default=None, help="remplace la date de départ du XML (un lundi)")
    p.add_argument("--max-deletes", type=int, default=None, metavar="N",
                   help="avec --dry-run/--apply : s'arrête sans rien écrire au-delà de N suppressions")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--preview", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--delete", action="store_true")
    a = p.parse_args()

    if a.check:
        cmd_check()
        return

    path = Path(a.file) if a.file else DEFAULT_PLAN
    plan = load_plan(path, a.start)

    if a.preview:
        cmd_preview(plan)
    elif a.delete:
        cmd_delete(plan)
    else:
        cmd_sync(plan, apply=a.apply, max_deletes=a.max_deletes)


if __name__ == "__main__":
    main()