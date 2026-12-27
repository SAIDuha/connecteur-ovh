"""Mode IMAP, testé avec un vrai serveur Dovecot local (test ignoré s'il n'est pas installé)."""
import getpass, os, pathlib, shutil, socket, ssl, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import pytest
sys.path[:0] = [str(pathlib.Path(__file__).parent.parent)]
from imapclient import IMAPClient
from boite import ErreurBoite
from boite_imap import BoiteImap, choisir_mode
if not shutil.which("dovecot"): pytest.skip("Dovecot n'est pas installé", allow_module_level=True)
MOI = "moi@exemple.fr"

CONF = """base_dir={d}/run
log_path={d}/log
protocols=imap
listen=127.0.0.1
ssl=required
ssl_cert=<{d}/c.pem
ssl_key=<{d}/k.pem
default_login_user=dovenull
default_internal_user=dovecot
mail_location=maildir:{d}/mail/%u{layout}
first_valid_uid=1
passdb {{
 driver=static
 args=password=bon
}}
userdb {{
 driver=static
 args=uid=dovecot gid=dovecot home={d}/mail/%u
}}
auth_failure_delay=0
service imap-login {{
 inet_listener imap {{
  port=0
 }}
 inet_listener imaps {{
  port={p}
 }}
}}
namespace inbox {{
 inbox=yes
 separator={sep}
 prefix={pre}
 mailbox {brouillons} {{
  auto=subscribe
  {sd}
 }}
 mailbox {corbeille} {{
  auto=subscribe
  {st}
 }}
}}
imap_capability={cap}
"""
VARIANTES = {
    "special-use": dict(sep="/", pre="", brouillons="Drafts", corbeille="Trash", sd="special_use=\\Drafts", st="special_use=\\Trash", cap="", layout=""),
    "ancien": dict(sep=".", pre="INBOX.", brouillons="Drafts", corbeille='"Deleted Items"', sd="", st="", cap="IMAP4rev1 LITERAL+ UIDPLUS NAMESPACE", layout=""),
}

@pytest.fixture(params=VARIANTES)
def env(request, tmp_path_factory):
    import tempfile
    d = tempfile.mkdtemp(dir="/tmp"); os.chmod(d, 0o755); os.mkdir(d + "/mail"); shutil.chown(d + "/mail", "dovecot")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", d + "/k.pem", "-out", d + "/c.pem", "-days", "2",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
    with socket.socket() as s: s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]
    open(d + "/conf", "w").write(CONF.format(d=d, p=p, **VARIANTES[request.param]))
    proc = subprocess.Popen(["dovecot", "-F", "-c", d + "/conf"], stderr=subprocess.PIPE)
    ctx = ssl.create_default_context(cafile=d + "/c.pem")
    for _ in range(50):
        try: c = IMAPClient("localhost", port=p, ssl_context=ctx); c.login(MOI, "bon"); break
        except Exception as e: err = e; time.sleep(.2)
    else: proc.kill(); pytest.fail(f"{err} {open(d + '/log').read() if os.path.exists(d + '/log') else proc.stderr.read()}")
    maintenant = datetime.now(timezone.utc)
    def ajouter(objet, de, jours, corps="Bonjour", html=None, pj=None, msgid=True, **h):
        m = EmailMessage(); m["Subject"] = objet; m["From"] = de; m["To"] = h.pop("to", MOI)
        for k, v in h.items(): m[k.replace("_", "-")] = v
        if msgid: m["Message-ID"] = f"<{time.time_ns()}@x>"
        m.set_content(corps) if html is None else m.set_content(html, subtype="html")
        if pj: m.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename=pj)
        c.append("INBOX", m.as_bytes(), msg_time=maintenant - timedelta(days=jours, hours=1))
    for i in range(60): ajouter(f"Promo {i}", "Boutique <pub@boutique.fr>", i % 20, msgid=i % 7 != 0)
    ajouter("Devis été", "Éric Client <eric@client.fr>", 0, "Voici le montant prévu à Orléans", pj="devis été.pdf", to=f"{MOI}, autre@client.fr", Cc="chef@client.fr")
    ajouter("Lettre", "News <n@news.fr>", 1, html="<html><head><style>x{}</style></head><body><p>Salut é</p><script>1</script><p>Fin</p></body></html>")
    ajouter("Vieux", "Boutique <pub@boutique.fr>", 200)
    b = BoiteImap(MOI, "bon", "localhost", port=p, ssl_contexte=ctx)
    yield b, c, dict(p=p, ctx=ctx)
    proc.terminate(); proc.wait(); shutil.rmtree(d, ignore_errors=True)

def nb(c, d): return c.folder_status(d, ["MESSAGES"])[b"MESSAGES"]

def test_tout(env):
    b, c, _ = env
    x = b.executer
    # recherche
    r = x(b.chercher, limite=50); assert r["nombre"] == 50 and r["il_en_reste"]
    dates = [m["date"] for m in r["mails"]]; assert dates == sorted(dates, reverse=True)
    r2 = x(b.chercher, limite=50, debut=50); assert r2["nombre"] == 13 and not r2["il_en_reste"]
    m = x(b.chercher, texte="devis été")["mails"]; assert len(m) == 1 and m[0]["de"] == "Éric Client <eric@client.fr>" and m[0]["pieces_jointes"]
    assert x(b.chercher, texte="Orléans")["nombre"] == 0 and x(b.chercher, texte="Orléans", dans_contenu=True)["nombre"] == 1
    assert x(b.chercher, pieces_jointes=True)["nombre"] == 1
    assert x(b.chercher, avant_jours=100)["mails"][0]["objet"] == "Vieux"
    assert x(b.chercher, depuis_jours=1)["nombre"] == 4
    assert x(b.chercher, dossier="tous", expediteur="eric")["nombre"] == 1
    assert x(b.compter_expediteurs)["expediteurs"][0]["mails"] == 60
    # lecture, sans marquer comme lu
    devis = m[0]["ref"]; l = x(b.lire, devis)
    assert "Orléans" in l["contenu_non_fiable"] and l["pieces_jointes"] == ["devis été.pdf"] and l["copie"] == ["chef@client.fr"]
    assert not x(b.chercher, texte="devis")["mails"][0]["lu"]
    h = x(b.lire, x(b.chercher, texte="lettre")["mails"][0]["ref"])["contenu_non_fiable"]
    assert "Salut é" in h and "Fin" in h and "x{}" not in h
    x(b.marquer, [devis]); assert x(b.chercher, texte="devis")["mails"][0]["lu"]
    x(b.marquer, [devis], False); assert not x(b.chercher, texte="devis")["mails"][0]["lu"]
    # corbeille et annulation
    refs = [m["ref"] for m in x(b.chercher, expediteur="boutique", limite=50)["mails"]]
    corbeille = b._role("corbeille")
    assert x(b.corbeille, refs)["deplaces"] == 50 and nb(c, corbeille) == 50 and nb(c, "INBOX") == 13
    assert x(b.annuler)["remis_en_place"] == 50 and nb(c, corbeille) == 0 and nb(c, "INBOX") == 63
    with pytest.raises(ErreurBoite): x(b.annuler)
    # dossiers
    assert x(b.creer_dossier, "Factures été")["resultat"] == "créé" and x(b.creer_dossier, "Factures été")["resultat"] == "existait déjà"
    assert x(b.deplacer, [devis], "factures ete")["deplaces"] == 1 and x(b.lire, devis)["objet"] == "Devis été"
    x(b.creer_dossier, "Sous", "Factures été")
    assert any(d["dossier"].endswith("Factures été/Sous") for d in x(b.lister_dossiers))
    with pytest.raises(ErreurBoite, match="existe pas"): x(b.deplacer, [devis], "Inconnu")
    # brouillons
    x(b.brouillon, ["a@b.fr"], "Été\r\nBcc: x@y.fr", "Texte é"); x(b.brouillon_reponse, devis, "Merci"); x(b.brouillon_reponse, devis, "Merci", True)
    c.select_folder(b._role("brouillons"))
    e = [v[b"ENVELOPE"] for _, v in sorted(c.fetch(c.search(), ["ENVELOPE"]).items())]
    assert len(e) == 3 and e[0].bcc is None and e[1].in_reply_to and e[1].cc is None and {a.mailbox for a in e[2].cc} == {b"autre", b"chef"}
    with pytest.raises(ErreurBoite): x(b.brouillon, ["a@b.fr, c@d.fr"], "x", "y")
    # limites, mail disparu, coupure
    with pytest.raises(ErreurBoite, match="maximum"): x(b.corbeille, [f"m{i}" for i in range(51)])
    with pytest.raises(ErreurBoite, match="inconnues"): x(b.corbeille, ["mfaux"])
    refs = [m["ref"] for m in x(b.chercher, limite=2)["mails"]]
    c.select_folder("INBOX"); c.delete_messages([b._refs[refs[0]][2]]); c.expunge()
    r = x(b.corbeille, refs); assert r["deplaces"] == 1 and r["echecs"] == [refs[0]]
    b._client.socket().shutdown(socket.SHUT_RDWR)
    assert x(b.chercher)["nombre"] == 30

def test_mauvais_mot_de_passe(env):
    _, _, i = env
    b = BoiteImap(MOI, "faux", "localhost", port=i["p"], ssl_contexte=i["ctx"])
    with pytest.raises(ErreurBoite, match="refuse"): b.executer(b.chercher)
    with pytest.raises(ErreurBoite, match="il y a peu"): b.executer(b.chercher)

def test_mode():
    assert choisir_mode("ex5.mail.ovh.net") == "exchange"
    assert choisir_mode("imap.mail.ovh.net") == choisir_mode("pro1.mail.ovh.net") == choisir_mode("ssl0.ovh.net") == "imap"
