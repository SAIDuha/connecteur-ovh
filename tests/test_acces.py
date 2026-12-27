import base64, hashlib, sys, pathlib, re
from urllib.parse import parse_qs, urlparse
import pytest
from starlette.testclient import TestClient
sys.path[:0] = [str(pathlib.Path(__file__).parent), str(pathlib.Path(__file__).parent.parent)]
from test_boite import env
from acces import Acces
from app import creer_app
URL, CODE, RET = "https://test.example", "code-de-test-1234567", "https://claude.ai/api/mcp/auth_callback"
VERIF = "v" * 60
DEFI = base64.urlsafe_b64encode(hashlib.sha256(VERIF.encode()).digest()).rstrip(b"=").decode()

@pytest.fixture
def c(env):
    with TestClient(creer_app(env[1], Acces(URL, CODE, "s" * 40)), base_url=URL, follow_redirects=False) as c:
        c.faux = env[0]; yield c

def inscrire(c, methode="client_secret_post", retour=RET):
    return c.post("/register", json={"redirect_uris": [retour], "token_endpoint_auth_method": methode, "client_name": "Claude"})

def connecter(c, methode="client_secret_post"):
    cl = inscrire(c, methode).json()
    r = c.get("/authorize", params=dict(response_type="code", client_id=cl["client_id"], redirect_uri=RET, code_challenge=DEFI,
              code_challenge_method="S256", state="etat", scope="boite", resource=URL + "/mcp"))
    assert r.status_code == 302, r.text
    demande = parse_qs(urlparse(r.headers["location"]).query)["demande"][0]
    assert c.get(r.headers["location"]).status_code == 200
    assert c.post("/connexion", data={"demande": demande, "code": "faux"}).status_code == 401
    r = c.post("/connexion", data={"demande": demande, "code": CODE}); assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query); assert q["state"] == ["etat"] and r.headers["location"].startswith(RET)
    assert c.post("/connexion", data={"demande": demande, "code": CODE}).status_code == 400
    d = dict(grant_type="authorization_code", code=q["code"][0], redirect_uri=RET, client_id=cl["client_id"], code_verifier=VERIF, resource=URL + "/mcp")
    if "client_secret" in cl: d["client_secret"] = cl["client_secret"]
    mauvais = c.post("/token", data={**d, "code_verifier": "w" * 60}); assert mauvais.status_code == 400
    r = c.post("/token", data=d); assert r.status_code == 200, r.text
    assert c.post("/token", data=d).status_code == 400
    return cl, r.json()

def appel(c, jeton, methode, params=None):
    return c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": methode, "params": params or {}},
                  headers={"Authorization": f"Bearer {jeton}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"})

def test_sans_acces(c):
    r = appel(c, "nimporte", "tools/list"); assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]
    assert c.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == URL + "/mcp"
    assert c.get("/.well-known/oauth-authorization-server").status_code == 200
    assert inscrire(c, retour="https://pirate.example/x").status_code == 400

@pytest.mark.parametrize("m", ["client_secret_post", "none"])
def test_parcours_complet(c, m):
    cl, j = connecter(c, m)
    outils = appel(c, j["access_token"], "tools/list").json()["result"]["tools"]
    assert len(outils) == 11 and not any(re.search("envoy|supprim", o["name"]) for o in outils)
    r = appel(c, j["access_token"], "tools/call", {"name": "chercher_mails", "arguments": {"expediteur": "boutique", "limite": 50}}).json()["result"]
    refs = [x["ref"] for x in r["structuredContent"]["mails"]]
    r = appel(c, j["access_token"], "tools/call", {"name": "mettre_a_la_corbeille", "arguments": {"refs": refs}}).json()["result"]
    assert r["structuredContent"]["deplaces"] == 50
    r = appel(c, j["access_token"], "tools/call", {"name": "lire_mail", "arguments": {"ref": "mfaux"}}).json()["result"]
    assert r["isError"] and "Refais une recherche" in r["content"][0]["text"]
    d = dict(grant_type="refresh_token", refresh_token=j["refresh_token"], client_id=cl["client_id"])
    if "client_secret" in cl: d["client_secret"] = cl["client_secret"]
    n = c.post("/token", data=d); assert n.status_code == 200
    assert appel(c, n.json()["access_token"], "tools/list").status_code == 200
    assert appel(c, j["refresh_token"], "tools/list").status_code == 401

def test_trop_d_essais(c):
    cl = inscrire(c).json()
    r = c.get("/authorize", params=dict(response_type="code", client_id=cl["client_id"], redirect_uri=RET, code_challenge=DEFI, code_challenge_method="S256", state="e"))
    d = parse_qs(urlparse(r.headers["location"]).query)["demande"][0]
    for _ in range(10): c.post("/connexion", data={"demande": d, "code": "faux"})
    assert c.post("/connexion", data={"demande": d, "code": CODE}).status_code == 429
