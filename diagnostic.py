"""Vérifie la connexion à la boîte OVH, sans rien modifier.

Utilisation : python diagnostic.py
"""

import getpass

from boite import ErreurBoite
from boite_imap import choisir_mode, creer_boite

OFFRES = {"1": ("MX Plan", "imap.mail.ovh.net"), "2": ("Exchange", "ex5.mail.ovh.net"), "3": ("Email Pro", "pro1.mail.ovh.net")}


def essayer(adresse, mot_de_passe, serveur, mode):
    """Renvoie None si tout va bien, sinon le message d'erreur."""
    boite = creer_boite(adresse, mot_de_passe, serveur, mode)
    try:
        dossiers = boite.executer(boite.lister_dossiers)
        r = boite.executer(boite.compter_expediteurs, depuis_jours=7)
    except ErreurBoite as e:
        return str(e)
    print(f"\nConnexion réussie en mode {mode}. {len(dossiers)} dossiers :")
    for d in dossiers:
        print(f"  {d['dossier']} : {d['mails']} mails, {d['non_lus']} non lus")
    print(f"\nLecture réussie : {r['mails_analyses']} mails reçus depuis 7 jours.")
    print("Tout est bon. À mettre sur Render :")
    print(f"  OVH_SERVEUR = {serveur}")
    if mode != choisir_mode(serveur):
        print(f"  OVH_MODE = {mode}")
    return None


def main():
    adresse = input("Adresse mail : ").strip()
    print("Offre OVH :")
    for numero, (nom, _) in OFFRES.items():
        print(f"  {numero}. {nom}")
    nom, habituel = OFFRES.get(input("Numéro [1] : ").strip() or "1", OFFRES["1"])
    serveur = input(f"Serveur {nom} (Entrée pour {habituel}) : ").strip() or habituel
    mot_de_passe = getpass.getpass("Mot de passe (rien ne s'affiche, c'est normal) : ")
    print("\nConnexion en cours, jusqu'à 30 secondes...")
    mode = choisir_mode(serveur)
    erreur = essayer(adresse, mot_de_passe, serveur, mode)
    if erreur and mode == "exchange" and "mot de passe" not in erreur:
        print(f"Le mode exchange ne passe pas ({erreur}) Essai en mode imap...")
        erreur = essayer(adresse, mot_de_passe, serveur, "imap")
    if erreur:
        print(f"\nÉchec : {erreur}")
        print("N'insiste pas plus de 2 ou 3 fois : OVH peut bloquer le compte.")


if __name__ == "__main__":
    main()
