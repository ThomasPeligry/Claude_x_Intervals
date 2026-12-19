"""
Serveur d'autorisation OAuth minimal pour le connecteur distant : un seul utilisateur, un
mot de passe.

Claude (web, Desktop, Android, iOS) s'enregistre tout seul (enregistrement dynamique des
clients), puis ouvre la page /connexion. Une fois le mot de passe saisi, il reçoit un jeton
d'accès d'une heure et un jeton de renouvellement de 90 jours, renouvelé à chaque usage :
on ne retape le mot de passe que si le connecteur reste 90 jours sans servir.

Les clients et les jetons sont gardés dans un fichier JSON (CONNECTEUR_ETAT) pour survivre à
un redémarrage. Seule une empreinte SHA-256 de chaque jeton y est écrite.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
from pathlib import Path

from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

DUREE_CODE = 5 * 60
DUREE_ACCES = 60 * 60
DUREE_RENOUVELLEMENT = 90 * 24 * 3600
DUREE_DEMANDE = 15 * 60  # temps laissé pour taper le mot de passe
MAX_ECHECS = 5  # au-delà, la page de connexion se bloque…
BLOCAGE = 15 * 60  # … pendant 15 minutes
MAX_CLIENTS = 50

# Adresses de retour acceptées à l'enregistrement d'un client : celles de Claude.
REDIRECTIONS_PAR_DEFAUT = "https://claude.ai/,https://claude.com/"


def _empreinte(jeton: str) -> str:
    return hashlib.sha256(jeton.encode()).hexdigest()


class FournisseurMotDePasse:
    """Implémente OAuthAuthorizationServerProvider du SDK MCP."""

    def __init__(self, url_publique: str, mot_de_passe: str, fichier_etat: Path,
                 redirections: str = REDIRECTIONS_PAR_DEFAUT) -> None:
        if len(mot_de_passe) < 12:
            raise SystemExit("CONNECTEUR_MOT_DE_PASSE doit faire au moins 12 caractères.")
        self.url_publique = url_publique.rstrip("/")
        self._mot_de_passe = mot_de_passe.encode()
        self._fichier = fichier_etat
        self._prefixes = tuple(p.strip() for p in redirections.split(",") if p.strip())
        self._verrou = threading.Lock()
        self._demandes: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._echecs: list[float] = []
        self._etat = {"clients": {}, "acces": {}, "renouvellement": {}}
        if self._fichier.exists():
            self._etat.update(json.loads(self._fichier.read_text(encoding="utf-8")))

    # ---------------------------------------------------------------- stockage

    def _sauver(self) -> None:
        maintenant = time.time()
        for table in ("acces", "renouvellement"):
            self._etat[table] = {k: v for k, v in self._etat[table].items()
                                 if v.get("expires_at") is None or v["expires_at"] > maintenant}
        self._fichier.parent.mkdir(parents=True, exist_ok=True)
        temporaire = self._fichier.with_suffix(".tmp")
        temporaire.write_text(json.dumps(self._etat, indent=1), encoding="utf-8")
        os.replace(temporaire, self._fichier)

    def _emettre(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        acces, renouvellement = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        maintenant = int(time.time())
        commun = {"client_id": client_id, "scopes": scopes, "resource": resource,
                  "subject": "athlete"}
        self._etat["acces"][_empreinte(acces)] = {**commun, "expires_at": maintenant + DUREE_ACCES}
        self._etat["renouvellement"][_empreinte(renouvellement)] = {
            **commun, "expires_at": maintenant + DUREE_RENOUVELLEMENT}
        self._sauver()
        return OAuthToken(access_token=acces, expires_in=DUREE_ACCES, refresh_token=renouvellement,
                          scope=" ".join(scopes) or None)

    # ---------------------------------------------------------------- clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        brut = self._etat["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(brut) if brut else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        refusees = [u for u in uris if not u.startswith(self._prefixes)]
        if not uris or refusees:
            raise RegistrationError("invalid_redirect_uri",
                                    f"Adresse de retour non autorisée : {refusees or 'aucune'}")
        with self._verrou:
            clients = self._etat["clients"]
            if len(clients) >= MAX_CLIENTS:  # garde les plus récents
                for vieux in sorted(clients, key=lambda c: clients[c].get("client_id_issued_at") or 0)[
                        :len(clients) - MAX_CLIENTS + 1]:
                    del clients[vieux]
            clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
            self._sauver()

    # ---------------------------------------------------------------- autorisation

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        with self._verrou:
            maintenant = time.time()
            self._demandes = {k: v for k, v in self._demandes.items() if v[2] > maintenant}
            if len(self._demandes) > 100:
                raise AuthorizeError("temporarily_unavailable", "Trop de demandes en attente.")
            demande = secrets.token_urlsafe(24)
            self._demandes[demande] = (client.client_id, params, maintenant + DUREE_DEMANDE)
        return f"{self.url_publique}/connexion?demande={demande}"

    def _page(self, demande: str, message: str = "", statut: int = 200) -> HTMLResponse:
        alerte = f'<p class="err">{html.escape(message)}</p>' if message else ""
        return HTMLResponse(status_code=statut, headers={"Cache-Control": "no-store"}, content=f"""\
<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connecteur plan d'entraînement</title>
<style>body{{font-family:system-ui,sans-serif;max-width:22rem;margin:15vh auto;padding:0 1rem}}
input,button{{font-size:1.1rem;width:100%;padding:.6rem;margin:.4rem 0;box-sizing:border-box}}
.err{{color:#b00020}}</style></head><body>
<h1>Plan d'entraînement</h1>
<p>Claude demande l'accès à ton plan et à intervals.icu.</p>{alerte}
<form method="post" action="/connexion">
<input type="hidden" name="demande" value="{html.escape(demande)}">
<input type="password" name="mot_de_passe" placeholder="Mot de passe" autofocus required
 autocomplete="current-password">
<button type="submit">Autoriser</button></form></body></html>""")

    async def page_connexion(self, request: Request) -> Response:
        if request.method == "GET":
            demande = request.query_params.get("demande", "")
            if demande not in self._demandes:
                return self._page("", "Demande expirée : relance la connexion depuis Claude.", 400)
            return self._page(demande)

        formulaire = await request.form()
        demande = str(formulaire.get("demande", ""))
        essai = str(formulaire.get("mot_de_passe", "")).encode()
        with self._verrou:
            maintenant = time.time()
            self._echecs = [t for t in self._echecs if t > maintenant - BLOCAGE]
            if len(self._echecs) >= MAX_ECHECS:
                return self._page(demande, "Trop d'essais : réessaie dans 15 minutes.", 429)
            attente = self._demandes.get(demande)
            if attente is None or attente[2] < maintenant:
                return self._page("", "Demande expirée : relance la connexion depuis Claude.", 400)
            if not hmac.compare_digest(essai, self._mot_de_passe):
                self._echecs.append(maintenant)
                return self._page(demande, "Mot de passe incorrect.", 401)
            del self._demandes[demande]
            client_id, params, _ = attente
            code = secrets.token_urlsafe(32)
            self._codes[code] = AuthorizationCode(
                code=code, scopes=params.scopes or [], expires_at=maintenant + DUREE_CODE,
                client_id=client_id, code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource, subject="athlete")
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code,
                                                       state=params.state), status_code=302)

    # ---------------------------------------------------------------- jetons

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        with self._verrou:
            if self._codes.pop(authorization_code.code, None) is None:
                raise TokenError("invalid_grant", "Code déjà utilisé.")
            return self._emettre(client.client_id, authorization_code.scopes,
                                 authorization_code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        brut = self._etat["renouvellement"].get(_empreinte(refresh_token))
        if brut is None or brut["client_id"] != client.client_id or brut["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, **brut)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with self._verrou:
            if self._etat["renouvellement"].pop(_empreinte(refresh_token.token), None) is None:
                raise TokenError("invalid_grant", "Jeton de renouvellement déjà utilisé.")
            return self._emettre(client.client_id, scopes or refresh_token.scopes,
                                 refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        brut = self._etat["acces"].get(_empreinte(token))
        if brut is None or brut["expires_at"] < time.time():
            return None
        return AccessToken(token=token, **brut)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._verrou:
            for table in ("acces", "renouvellement"):
                self._etat[table].pop(_empreinte(token.token), None)
            self._sauver()
