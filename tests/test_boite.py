import sys, pathlib
from datetime import datetime, timedelta, timezone
import pytest
sys.path[:0] = [str(pathlib.Path(__file__).parent), str(pathlib.Path(__file__).parent.parent)]
from faux_exchange import Faux
from boite import Boite, ErreurBoite

def jour(n): return (datetime.now(timezone.utc) - timedelta(days=n, hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

@pytest.fixture
def env():
    f = Faux("moi@exemple.fr", "bon")
    for i in range(60): f.ajouter(f"Promo {i}", "Boutique", "pub@boutique.fr", jour(i % 20))
    f.ajouter("Devis toiture", "Éric Client", "eric@client.fr", jour(0), corps="Voici le devis été 2026", a=("moi@exemple.fr", "autre@client.fr"))
    f.ajouter("Vieux", "Boutique", "pub@boutique.fr", jour(200), lu=True)
    return f, Boite("moi@exemple.fr", "bon", "x", url_ews=f.demarrer())

def dans(f, d): return sum(m["dossier"] == d for m in f.mails.values())

def test_recherche_et_pages(env):
    f, b = env
    r = b.chercher(limite=50); assert r["nombre"] == 50 and r["il_en_reste"] and r["debut_suivant"] == 50
    r2 = b.chercher(limite=50, debut=50); assert r2["nombre"] == 12 and not r2["il_en_reste"]
    assert not {m["ref"] for m in r["mails"]} & {m["ref"] for m in r2["mails"]}
    assert b.chercher(texte="devis")["mails"][0]["de"] == "Éric Client <eric@client.fr>"
    assert b.chercher(texte="été 2026")["nombre"] == 0
    assert b.chercher(texte="été 2026", dans_contenu=True)["nombre"] == 1
    assert b.chercher(expediteur="eric")["nombre"] == 1
    assert b.chercher(expediteur="boutique", limite=50)["il_en_reste"]
    assert b.chercher(avant_jours=100)["mails"][0]["objet"] == "Vieux"
    assert b.chercher(non_lus=True, depuis_jours=1, expediteur="client")["nombre"] == 1
    assert b.chercher(dossier="tous", limite=50)["nombre"] == 50

def test_compter(env):
    _, b = env
    r = b.compter_expediteurs(); assert r["expediteurs"][0]["mails"] == 60 and r["mails_analyses"] == 61

def test_lire(env):
    _, b = env
    m = b.lire(b.chercher(texte="devis")["mails"][0]["ref"])
    assert "devis été" in m["contenu_non_fiable"] and m["a"][0] == "moi@exemple.fr"

def test_corbeille_annuler(env):
    f, b = env
    refs = [m["ref"] for m in b.chercher(expediteur="boutique", limite=50)["mails"]]
    r = b.corbeille(refs); assert r["deplaces"] == 50 and dans(f, "trash") == 50
    assert b.annuler()["remis_en_place"] == 50 and dans(f, "trash") == 0 and dans(f, "inbox") == 62
    with pytest.raises(ErreurBoite): b.annuler()

def test_dossiers(env):
    f, b = env
    assert b.creer_dossier("Factures")["resultat"] == "créé"
    assert b.creer_dossier("Factures")["resultat"] == "existait déjà"
    b.creer_dossier("Été", "Boîte de réception")
    assert "Boîte de réception/Été" in [d["dossier"] for d in b.lister_dossiers()]
    ref = b.chercher(texte="devis")["mails"][0]["ref"]
    assert b.deplacer([ref], "ete")["vers"] == "Été"
    assert b.deplacer([ref], "factures")["deplaces"] == 1
    b.creer_dossier("Factures", "Boîte de réception")
    with pytest.raises(ErreurBoite, match="existe pas"): b.deplacer([ref], "Inconnu")

def test_limites(env):
    f, b = env
    with pytest.raises(ErreurBoite, match="maximum"): b.corbeille([f"m{i}" for i in range(51)])
    with pytest.raises(ErreurBoite, match="inconnues"): b.corbeille(["mfaux"])
    refs = [m["ref"] for m in b.chercher(limite=2)["mails"]]
    f.mails.pop(b._refs[refs[0]][0])
    r = b.corbeille(refs); assert r["deplaces"] == 1 and r["echecs"] == [refs[0]]

def test_marquer(env):
    f, b = env
    b.marquer([m["ref"] for m in b.chercher(limite=5)["mails"]])
    assert sum(m["lu"] for m in f.mails.values()) == 6

def test_brouillons(env):
    f, b = env
    b.brouillon(["a@b.fr"], "Salut", "Texte")
    ref = b.chercher(texte="devis")["mails"][0]["ref"]
    assert b.brouillon_reponse(ref, "Merci")["objet"] == "RE: Devis toiture"
    b.brouillon_reponse(ref, "Merci", True)
    d = [m for m in f.mails.values() if m["dossier"] == "drafts"]
    assert len(d) == 3 and d[1]["a"] == ["eric@client.fr"] and set(d[2]["a"]) == {"eric@client.fr", "autre@client.fr"}
    with pytest.raises(ErreurBoite): b.brouillon(["pas une adresse"], "x", "y")
    assert not any(n in ("SendItem", "DeleteItem", "EmptyFolder") for n, _ in f.operations)

def test_mauvais_mot_de_passe(env):
    f, _ = env
    b = Boite("moi@exemple.fr", "faux", "x", url_ews=f.demarrer())
    with pytest.raises(ErreurBoite, match="refuse"): b.executer(b.chercher)
    with pytest.raises(ErreurBoite, match="il y a peu"): b.executer(b.chercher)
