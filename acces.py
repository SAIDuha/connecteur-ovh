"""Protection du connecteur : connexion OAuth avec un code d'accès.

Tout est signé avec SECRET_JETONS et rien n'est stocké : la connexion survit donc à un
redémarrage du serveur. Changer SECRET_JETONS déconnecte tout le monde.
"""

import hashlib
import hmac
import html
import secrets
import threading
import time
from collections import deque

import jwt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

# Seul Claude peut recevoir un accès à la boîte.
RETOURS_AUTORISES = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
PORTEE = "boite"
DUREE_ACCES = 3600
DUREE_RENOUVELLEMENT = 90 * 24 * 3600
DUREE_CODE = 300
MAX_ECHECS = 10
FENETRE_ECHECS = 900


class Acces:
    def __init__(self, url, code_acces, secret):
        self.url = url.rstrip("/")
        self.ressource = f"{self.url}/mcp"
        self._code_acces = code_acces
        self._secret = secret
        self._utilises = {}
        self._echecs = deque()
        self._verrou = threading.Lock()

    # ---------- jetons signés ----------

    def _signer(self, genre, duree=None, **donnees):
        maintenant = int(time.time())
        contenu = {**donnees, "genre": genre, "iss": self.url, "iat": maintenant, "jti": secrets.token_urlsafe(24)}
        if duree:
            contenu["exp"] = maintenant + duree
        return jwt.encode(contenu, self._secret, algorithm="HS256")

    def _lire(self, genre, jeton):
        try:
            contenu = jwt.decode(jeton, self._secret, algorithms=["HS256"], issuer=self.url)
        except jwt.PyJWTError:
            return None
        return contenu if contenu.get("genre") == genre else None

    def _usage_unique(self, contenu):
        """Vrai la première fois seulement."""
        with self._verrou:
            maintenant = time.time()
            self._utilises = {j: e for j, e in self._utilises.items() if e > maintenant}
            if contenu["jti"] in self._utilises:
                return False
            self._utilises[contenu["jti"]] = contenu["exp"]
            return True

    # ---------- applications clientes (Claude) ----------

    def _secret_client(self, client_id):
        return hmac.new(self._secret.encode(), b"client:" + client_id.encode(), hashlib.sha256).hexdigest()

    async def register_client(self, client_info):
        retours = [str(u) for u in client_info.redirect_uris or []]
        if not retours or any(u not in RETOURS_AUTORISES for u in retours):
            raise RegistrationError("invalid_redirect_uri", "Ce connecteur n'accepte que Claude.")
        methode = client_info.token_endpoint_auth_method or "client_secret_post"
        client_info.client_id = self._signer("client", retours=retours, methode=methode)
        if methode != "none":
            client_info.client_secret = self._secret_client(client_info.client_id)

    async def get_client(self, client_id):
        contenu = self._lire("client", client_id)
        if not contenu:
            return None
        return OAuthClientInformationFull(
            client_id=client_id,
            client_secret=None if contenu["methode"] == "none" else self._secret_client(client_id),
            redirect_uris=contenu["retours"],
            token_endpoint_auth_method=contenu["methode"],
            grant_types=["authorization_code", "refresh_token"],
            scope=PORTEE,
        )

    # ---------- autorisation ----------

    async def authorize(self, client, params: AuthorizationParams):
        demande = self._signer(
            "demande", DUREE_CODE * 2,
            client=client.client_id, state=params.state, defi=params.code_challenge,
            retour=str(params.redirect_uri), explicite=params.redirect_uri_provided_explicitly,
        )
        return f"{self.url}/connexion?demande={demande}"

    def _bloque(self):
        with self._verrou:
            limite = time.time() - FENETRE_ECHECS
            while self._echecs and self._echecs[0] < limite:
                self._echecs.popleft()
            return len(self._echecs) >= MAX_ECHECS

    async def page_connexion(self, request: Request):
        if request.method == "GET":
            demande = request.query_params.get("demande", "")
            saisie = None
        else:
            formulaire = await request.form()
            demande = str(formulaire.get("demande", ""))
            saisie = str(formulaire.get("code", ""))
        contenu = self._lire("demande", demande)
        if not contenu:
            return page("Lien expiré", "Retourne dans Claude et clique à nouveau sur « Connecter ».", statut=400)
        if saisie is None:
            return page("Connecter la boîte mail à Claude", "Entre ton code d'accès.", demande)
        if self._bloque():
            return page("Trop d'essais", "Attends 15 minutes avant de réessayer.", statut=429)
        if not hmac.compare_digest(saisie.strip().encode(), self._code_acces.encode()):
            with self._verrou:
                self._echecs.append(time.time())
            return page("Connecter la boîte mail à Claude", "Code incorrect, réessaie.", demande, statut=401)
        if not self._usage_unique(contenu):
            return page("Lien déjà utilisé", "Retourne dans Claude et clique à nouveau sur « Connecter ».", statut=400)
        code = self._signer(
            "code", DUREE_CODE, client=contenu["client"], defi=contenu["defi"],
            retour=contenu["retour"], explicite=contenu["explicite"],
        )
        return RedirectResponse(
            construct_redirect_uri(contenu["retour"], code=code, state=contenu["state"], iss=self.url),
            status_code=303, headers={"Cache-Control": "no-store"},
        )

    async def load_authorization_code(self, client, authorization_code):
        c = self._lire("code", authorization_code)
        if not c or c["client"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=[PORTEE], expires_at=c["exp"], client_id=c["client"],
            code_challenge=c["defi"], redirect_uri=c["retour"],
            redirect_uri_provided_explicitly=c["explicite"], resource=self.ressource, subject="proprietaire",
        )

    def _jetons(self, client_id):
        return OAuthToken(
            access_token=self._signer("acces", DUREE_ACCES, client=client_id),
            refresh_token=self._signer("renouvellement", DUREE_RENOUVELLEMENT, client=client_id),
            token_type="Bearer", expires_in=DUREE_ACCES, scope=PORTEE,
        )

    async def exchange_authorization_code(self, client, authorization_code):
        c = self._lire("code", authorization_code.code)
        if not c or not self._usage_unique(c):
            raise TokenError("invalid_grant", "Code expiré ou déjà utilisé.")
        return self._jetons(client.client_id)

    async def load_refresh_token(self, client, refresh_token):
        c = self._lire("renouvellement", refresh_token)
        if not c or c["client"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token, client_id=c["client"], scopes=[PORTEE], expires_at=c["exp"],
            resource=self.ressource, subject="proprietaire",
        )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return self._jetons(client.client_id)

    async def load_access_token(self, token):
        c = self._lire("acces", token)
        if not c:
            return None
        return AccessToken(
            token=token, client_id=c["client"], scopes=[PORTEE], expires_at=c["exp"],
            resource=self.ressource, subject="proprietaire", claims={"iss": self.url},
        )

    async def revoke_token(self, token):
        """Sans stockage, on révoque en changeant SECRET_JETONS sur le serveur."""


def page(titre, message, demande=None, statut=200):
    formulaire = ""
    if demande:
        formulaire = f"""
        <form method="post" action="/connexion">
          <input type="hidden" name="demande" value="{html.escape(demande, quote=True)}">
          <label for="code">Code d'accès</label>
          <input id="code" name="code" type="password" autocomplete="current-password" required autofocus>
          <button type="submit">Connecter</button>
        </form>
        <p class="note">N'entre ce code que si tu viens de cliquer sur « Connecter » dans Claude.</p>"""
    corps = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(titre)}</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#f4f3ef; color:#22252a;
         font:16px/1.5 system-ui, sans-serif; }}
  main {{ width:min(360px, calc(100vw - 48px)); }}
  h1 {{ font-size:22px; line-height:1.3; margin:0 0 8px; }}
  p {{ margin:0 0 20px; }}
  label {{ display:block; font-weight:600; margin-bottom:6px; }}
  input[type=password] {{ width:100%; box-sizing:border-box; padding:12px; font-size:16px;
         border:1px solid #8b8f96; border-radius:6px; background:#fff; color:inherit; }}
  button {{ width:100%; margin-top:14px; padding:12px; font:600 16px system-ui, sans-serif; border:0;
         border-radius:6px; background:#1f4d3a; color:#fff; cursor:pointer; }}
  input:focus-visible, button:focus-visible {{ outline:3px solid #7fb39b; outline-offset:2px; }}
  .note {{ margin-top:20px; font-size:14px; color:#565b63; }}
</style></head>
<body><main><h1>{html.escape(titre)}</h1><p>{html.escape(message)}</p>{formulaire}</main></body></html>"""
    return HTMLResponse(corps, status_code=statut, headers={
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    })
