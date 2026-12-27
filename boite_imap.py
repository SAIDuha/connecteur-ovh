"""Accès à une boîte OVH en IMAP : MX Plan, Zimbra et Email Pro.

Mêmes actions que boite.py (Exchange), avec les mêmes limites : ni envoi, ni suppression
définitive.
"""

import hashlib
import imaplib
import logging
import re
import ssl
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import lxml.html
from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, LoginError

from boite import MAX_ANALYSES, MAX_PAR_ACTION, MAX_TEXTE, PAUSE_APRES_REFUS, Boite, ErreurBoite, simplifier

journal = logging.getLogger("connecteur")

MAX_OCTETS_LUS = 2_000_000
COUPURES = (imaplib.IMAP4.abort, OSError, ssl.SSLError)

# rôle -> (attribut IMAP, noms possibles si le serveur ne l'indique pas)
ROLES = {
    "corbeille": (b"\\Trash", ("trash", "corbeille", "elements supprimes", "deleted items", "deleted messages")),
    "brouillons": (b"\\Drafts", ("drafts", "brouillons", "draft")),
    "envoyes": (b"\\Sent", ("sent", "elements envoyes", "sent items", "envoyes", "sent messages")),
    "indesirables": (b"\\Junk", ("junk", "spam", "courrier indesirable", "junk email", "junk e-mail")),
}
SYNONYMES = {
    "corbeille": "corbeille", "elements supprimes": "corbeille", "trash": "corbeille",
    "brouillons": "brouillons", "drafts": "brouillons",
    "envoyes": "envoyes", "elements envoyes": "envoyes", "sent": "envoyes",
    "indesirables": "indesirables", "courrier indesirable": "indesirables", "spam": "indesirables",
    "junk": "indesirables",
}
RECEPTION = ("inbox", "reception", "boite de reception")


def texte_entete(valeur):
    if not valeur:
        return ""
    if isinstance(valeur, bytes):
        valeur = valeur.decode("utf-8", "replace")
    try:
        valeur = str(make_header(decode_header(valeur)))
    except (LookupError, UnicodeError, ValueError):
        pass
    return re.sub(r"\s+", " ", valeur).strip()


def nom_fichier(valeur):
    """Décode un nom de fichier, y compris sous la forme utf-8''devis%20%C3%A9t%C3%A9.pdf"""
    texte = valeur.decode("utf-8", "replace") if isinstance(valeur, bytes) else str(valeur or "")
    m = re.fullmatch(r"([\w-]+)'[^']*'(.*)", texte, re.S)
    if m:
        try:
            return unquote(m[2], encoding=m[1], errors="replace")
        except LookupError:
            pass
    return texte_entete(texte)


def adresse(a):
    boite, hote = (a.mailbox or b"").decode("utf-8", "replace"), (a.host or b"").decode("utf-8", "replace")
    return f"{boite}@{hote}" if hote else boite


def noms_pieces_jointes(structure):
    """Noms des pièces jointes, d'après la structure du mail (sans les télécharger)."""
    noms = []

    def parametres(liste):
        if not isinstance(liste, tuple):
            return {}
        cles = [c.lower() if isinstance(c, bytes) else c for c in liste[::2]]
        return dict(zip(cles, liste[1::2]))

    def parcourir(partie):
        if isinstance(partie[0], (list, tuple)):  # plusieurs parties
            enfants = partie[0] if isinstance(partie[0], list) else [p for p in partie if isinstance(p, tuple)]
            for enfant in enfants:
                parcourir(enfant)
            return
        type_principal = (partie[0] or b"").lower()
        nom = parametres(partie[2]).get(b"name") if len(partie) > 2 else None
        jointe = False
        for champ in partie[3:]:
            if isinstance(champ, tuple) and champ and isinstance(champ[0], bytes) \
                    and champ[0].lower() in (b"attachment", b"inline"):
                jointe = champ[0].lower() == b"attachment"
                infos = parametres(champ[1]) if len(champ) > 1 else {}
                nom = infos.get(b"filename") or infos.get(b"filename*") or nom
        if jointe or (nom and type_principal not in (b"text", b"image")):
            noms.append(nom_fichier(nom) or "(sans nom)")

    if structure:
        parcourir(structure)
    return noms


def texte_du_mail(message):
    partie = message.get_body(preferencelist=("plain", "html"))
    if partie is None:
        return ""
    try:
        contenu = partie.get_content()
    except (LookupError, UnicodeError, ValueError):
        contenu = (partie.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if partie.get_content_subtype() == "html" and contenu.strip():
        arbre = lxml.html.fromstring(contenu.encode("utf-8"), parser=lxml.html.HTMLParser(encoding="utf-8"))
        for inutile in arbre.xpath("//script|//style|//head"):
            inutile.drop_tree()
        for bloc in arbre.xpath("//br|//p|//div|//tr|//li"):
            bloc.tail = "\n" + (bloc.tail or "")
        contenu = arbre.text_content()
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", contenu).strip()


class BoiteImap:
    def __init__(self, adresse_mail, mot_de_passe, serveur, port=993, ssl_contexte=None, fuseau="Europe/Paris"):
        self.adresse = adresse_mail
        self._mot_de_passe = mot_de_passe
        self._serveur, self._port, self._ssl = serveur, port, ssl_contexte
        self._fuseau = ZoneInfo(fuseau)
        self._client = None
        self._refus = 0.0
        self._verrou = threading.RLock()  # une connexion IMAP ne fait qu'une chose à la fois
        self._refs = OrderedDict()  # référence -> (dossier, uidvalidity, uid)
        self._lots = deque(maxlen=20)

    # ---------- connexion ----------

    def _connecter(self):
        if time.time() - self._refus < PAUSE_APRES_REFUS:
            raise ErreurBoite(
                "OVH a refusé le mot de passe il y a peu. Nouvel essai possible dans "
                "quelques minutes, après vérification du mot de passe sur le serveur."
            )
        client = IMAPClient(self._serveur, port=self._port, ssl=True, ssl_context=self._ssl, timeout=25)
        try:
            client.login(self.adresse, self._mot_de_passe)
        except LoginError:
            self._refus = time.time()
            self._fermer(client)
            raise ErreurBoite("OVH refuse la connexion : l'adresse ou le mot de passe est faux.") from None
        client.normalise_times = False
        self._client = client

    @staticmethod
    def _fermer(client):
        try:
            client.shutdown()
        except (IMAPClientError, *COUPURES):
            pass

    def executer(self, action, *args, **kwargs):
        """Lance une action et traduit les erreurs du serveur en français."""
        with self._verrou:
            try:
                if self._client is not None:
                    try:
                        self._client.noop()
                    except (IMAPClientError, *COUPURES):
                        self._fermer(self._client)
                        self._client = None
                if self._client is None:
                    self._connecter()
                return action(*args, **kwargs)
            except ErreurBoite:
                raise
            except COUPURES as e:
                self._client = None
                journal.warning("Connexion coupée : %s", type(e).__name__)
                raise ErreurBoite(
                    "La connexion avec le serveur mail a échoué. Vérifie où en sont les mails, puis réessaie."
                ) from None
            except IMAPClientError as e:
                journal.warning("Erreur IMAP : %s", type(e).__name__)
                raise ErreurBoite("Le serveur mail a refusé cette action. Réessaie dans un instant.") from None

    # ---------- références courtes ----------

    def _ref(self, dossier, validite, uid):
        ref = "m" + hashlib.sha256(f"{dossier}\0{validite}\0{uid}".encode()).hexdigest()[:10]
        self._refs[ref] = (dossier, validite, uid)
        self._refs.move_to_end(ref)
        while len(self._refs) > 20000:
            self._refs.popitem(last=False)
        return ref

    def _par_dossier(self, refs):
        """Regroupe les références : {(dossier, validite): {uid: ref}}"""
        refs = list(dict.fromkeys(refs))
        if not refs:
            raise ErreurBoite("Aucun mail indiqué.")
        if len(refs) > MAX_PAR_ACTION:
            raise ErreurBoite(f"{len(refs)} mails demandés : le maximum est {MAX_PAR_ACTION} par action.")
        inconnues = [r for r in refs if r not in self._refs]
        if inconnues:
            raise ErreurBoite(
                f"Références inconnues ou expirées : {', '.join(inconnues[:5])}. Refais une recherche."
            )
        groupes = {}
        for r in refs:
            dossier, validite, uid = self._refs[r]
            groupes.setdefault((dossier, validite), {})[uid] = r
        return groupes

    def _ouvrir(self, dossier, validite=None, ecriture=False):
        infos = self._client.select_folder(dossier, readonly=not ecriture)
        actuelle = infos[b"UIDVALIDITY"]
        if validite is not None and actuelle != validite:
            raise ErreurBoite("Le dossier a été recréé entre-temps. Refais une recherche.")
        return actuelle

    # ---------- dossiers ----------

    def _dossiers(self):
        """Liste de (chemin affiché, nom réel, attributs, séparateur)."""
        resultat = []
        for attributs, sep, nom in self._client.list_folders():
            sep = sep.decode() if isinstance(sep, bytes) else sep
            attributs = {a.lower() for a in attributs}
            if b"\\noselect" in attributs or b"\\nonexistent" in attributs:
                continue
            parties = nom.split(sep) if sep else [nom]
            if parties[0].upper() == "INBOX":
                parties[0] = "Boîte de réception"
            resultat.append(("/".join(parties), nom, attributs, sep))
        return resultat

    def _role(self, role, liste=None):
        attribut, noms = ROLES[role]
        liste = liste or self._dossiers()
        for _, nom, attributs, _ in liste:
            if attribut.lower() in attributs:
                return nom
        for candidat in noms:
            for chemin, nom, _, _ in liste:
                if simplifier(chemin).removeprefix("boite de reception/") == candidat:
                    return nom
        return None

    def _dossier(self, demande):
        cle = simplifier(demande)
        if cle in RECEPTION:
            return "INBOX"
        liste = self._dossiers()
        if cle in SYNONYMES:
            nom = self._role(SYNONYMES[cle], liste)
            if nom:
                return nom
        exacts = [nom for chemin, nom, _, _ in liste if simplifier(chemin) == cle]
        if exacts:
            return exacts[0]
        proches = [(chemin, nom) for chemin, nom, _, _ in liste if simplifier(chemin.rsplit("/", 1)[-1]) == cle]
        if len(proches) == 1:
            return proches[0][1]
        if proches:
            raise ErreurBoite(
                "Plusieurs dossiers portent ce nom, précise le chemin : " + ", ".join(c for c, _ in proches)
            )
        raise ErreurBoite(f"Le dossier « {demande} » n'existe pas. Il faut d'abord le créer.")

    def _affiche(self, nom):
        return next((chemin for chemin, reel, _, _ in self._dossiers() if reel == nom), nom)

    def lister_dossiers(self):
        resultat = []
        for chemin, nom, _, _ in self._dossiers():
            etat = self._client.folder_status(nom, ["MESSAGES", "UNSEEN"])
            resultat.append({"dossier": chemin, "mails": etat[b"MESSAGES"], "non_lus": etat[b"UNSEEN"]})
        return resultat

    def creer_dossier(self, nom, parent=None):
        nom = (nom or "").strip()
        liste = self._dossiers()
        sep = next((s for _, _, _, s in liste if s), "/")
        if not nom or "/" in nom or sep in nom or len(nom) > 80 or not nom.isprintable():
            raise ErreurBoite(f"Nom de dossier invalide (80 caractères maximum, sans « / » ni « {sep} »).")
        if parent:
            complet = self._dossier(parent) + sep + nom
        else:
            prefixe = ""
            if self._client.has_capability("NAMESPACE"):
                personnel = self._client.namespace().personal
                prefixe = personnel[0][0] if personnel else ""
            complet = prefixe + nom
        if any(reel == complet for _, reel, _, _ in liste):
            return {"dossier": nom, "resultat": "existait déjà"}
        self._client.create_folder(complet)
        try:
            self._client.subscribe_folder(complet)  # pour qu'il apparaisse dans Outlook et le webmail
        except IMAPClientError:
            pass
        journal.info("Dossier créé")
        return {"dossier": nom, "resultat": "créé"}

    # ---------- recherche et lecture ----------

    def _trouver(self, dossier, texte=None, dans_contenu=False, expediteur=None, non_lus=False,
                 depuis_jours=None, avant_jours=None):
        """Renvoie [(date, dossier, validite, uid)] du plus récent au plus ancien."""
        liste = self._dossiers()
        if simplifier(dossier) in ("tous", "tout", "partout"):
            exclus = {self._role(r, liste) for r in ("corbeille", "brouillons", "indesirables")}
            cibles = [nom for _, nom, _, _ in liste if nom not in exclus]
        else:
            cibles = [self._dossier(dossier)]
        maintenant = datetime.now(self._fuseau)
        debut = maintenant - timedelta(days=depuis_jours) if depuis_jours else None
        fin = maintenant - timedelta(days=avant_jours) if avant_jours else None
        criteres = []
        if texte:
            texte = re.sub(r"[\r\n]+", " ", texte)
            criteres += ["OR", "SUBJECT", texte, "BODY", texte] if dans_contenu else ["SUBJECT", texte]
        if expediteur:
            criteres += ["FROM", re.sub(r"[\r\n]+", " ", expediteur)]
        if non_lus:
            criteres.append("UNSEEN")
        # IMAP ne filtre qu'au jour près : on prend un jour de marge, puis on affine avec l'heure.
        if debut:
            criteres += ["SINCE", (debut - timedelta(days=1)).date()]
        if fin:
            criteres += ["BEFORE", (fin + timedelta(days=2)).date()]
        charset = None if all(str(c).isascii() for c in criteres) else "UTF-8"
        trouves = []
        for nom in cibles:
            validite = self._ouvrir(nom)
            uids = self._client.search(criteres or ["ALL"], charset)
            if not uids:
                continue
            for i in range(0, len(uids), 5000):
                for uid, d in self._client.fetch(uids[i:i + 5000], ["INTERNALDATE"]).items():
                    date = d[b"INTERNALDATE"]
                    if (debut and date < debut) or (fin and date >= fin):
                        continue
                    trouves.append((date, nom, validite, uid))
        trouves.sort(key=lambda t: (t[0], t[3]), reverse=True)
        return trouves

    def _details(self, trouves):
        """Complète une liste issue de _trouver, en gardant l'ordre."""
        par_dossier = {}
        for _, nom, validite, uid in trouves:
            par_dossier.setdefault((nom, validite), []).append(uid)
        donnees = {}
        for (nom, validite), uids in par_dossier.items():
            self._ouvrir(nom, validite)
            for uid, d in self._client.fetch(uids, ["ENVELOPE", "FLAGS", "BODYSTRUCTURE"]).items():
                donnees[(nom, uid)] = d
        for date, nom, validite, uid in trouves:
            d = donnees.get((nom, uid))
            if not d or not d.get(b"ENVELOPE"):
                continue
            env = d[b"ENVELOPE"]
            exp = (env.from_ or env.sender or (None,))[0]
            yield {
                "cle": (nom, validite, uid),
                "date": date.astimezone(self._fuseau).strftime("%Y-%m-%d %H:%M"),
                "nom": texte_entete(exp.name) if exp else "",
                "email": adresse(exp) if exp else "",
                "objet": texte_entete(env.subject) or "(sans objet)",
                "lu": b"\\Seen" in d.get(b"FLAGS", ()),
                "pj": bool(noms_pieces_jointes(d.get(b"BODYSTRUCTURE"))),
            }

    def chercher(self, dossier="Boîte de réception", texte=None, dans_contenu=False, expediteur=None,
                 non_lus=False, depuis_jours=None, avant_jours=None, pieces_jointes=False,
                 limite=30, debut=0):
        limite = max(1, min(limite, MAX_PAR_ACTION))
        debut = max(0, debut)
        trouves = self._trouver(dossier, texte, dans_contenu, expediteur, non_lus, depuis_jours, avant_jours)
        attention = None
        if pieces_jointes:
            if len(trouves) > MAX_ANALYSES:
                attention = f"Seuls les {MAX_ANALYSES} mails les plus récents ont été parcourus."
            tous = [m for m in self._details(trouves[:MAX_ANALYSES]) if m["pj"]]
            suite = len(tous) > debut + limite
            mails = tous[debut:debut + limite]
        else:
            suite = len(trouves) > debut + limite
            mails = list(self._details(trouves[debut:debut + limite]))
        reponse = {
            "mails": [{
                "ref": self._ref(*m["cle"]),
                "date": m["date"],
                "de": f"{m['nom']} <{m['email']}>" if m["nom"] else m["email"],
                "objet": m["objet"],
                "lu": m["lu"],
                "pieces_jointes": m["pj"],
            } for m in mails],
            "nombre": len(mails),
            "il_en_reste": suite,
        }
        if suite:
            reponse["debut_suivant"] = debut + limite
        if attention:
            reponse["attention"] = attention
        return reponse

    def compter_expediteurs(self, dossier="Boîte de réception", depuis_jours=30, non_lus=False):
        trouves = self._trouver(dossier, non_lus=non_lus, depuis_jours=depuis_jours)
        groupes, total = {}, 0
        for m in self._details(trouves[:MAX_ANALYSES]):
            total += 1
            g = groupes.setdefault(m["email"].lower(), {
                "de": m["nom"] or m["email"], "adresse": m["email"], "mails": 0, "non_lus": 0, "exemples": [],
            })
            g["mails"] += 1
            g["non_lus"] += 0 if m["lu"] else 1
            if len(g["exemples"]) < 2:
                g["exemples"].append(m["objet"])
        classes = sorted(groupes.values(), key=lambda g: -g["mails"])
        return {
            "mails_analyses": total,
            "analyse_complete": len(trouves) <= MAX_ANALYSES,
            "expediteurs": classes[:60],
            "autres_expediteurs": max(0, len(classes) - 60),
        }

    def _charger(self, ref):
        ((dossier, validite), uids), = self._par_dossier([ref]).items()
        uid = next(iter(uids))
        self._ouvrir(dossier, validite)
        # PEEK : lire le mail ici ne le marque pas comme lu.
        d = self._client.fetch([uid], [f"BODY.PEEK[]<0.{MAX_OCTETS_LUS}>", "INTERNALDATE", "BODYSTRUCTURE"]).get(uid)
        if not d:
            raise ErreurBoite("Ce mail n'existe plus à cet endroit. Refais une recherche.")
        brut = next(v for k, v in d.items() if k.startswith(b"BODY["))
        return message_from_bytes(brut, policy=policy.default), d

    @staticmethod
    def _adresses(message, *champs):
        return [(n, a) for n, a in getaddresses([str(v) for c in champs for v in message.get_all(c, [])]) if "@" in a]

    def lire(self, ref):
        message, d = self._charger(ref)
        texte = texte_du_mail(message)
        exp = (self._adresses(message, "From") or [("", "")])[0]
        return {
            "ref": ref,
            "date": d[b"INTERNALDATE"].astimezone(self._fuseau).strftime("%Y-%m-%d %H:%M"),
            "de": f"{exp[0]} <{exp[1]}>" if exp[0] else exp[1],
            "a": [a for _, a in self._adresses(message, "To")],
            "copie": [a for _, a in self._adresses(message, "Cc")],
            "objet": texte_entete(str(message.get("Subject", ""))) or "(sans objet)",
            "pieces_jointes": noms_pieces_jointes(d.get(b"BODYSTRUCTURE")),
            "contenu_non_fiable": texte[:MAX_TEXTE],
            "coupe": len(texte) > MAX_TEXTE,
        }

    # ---------- rangement ----------

    EMPREINTE = ["INTERNALDATE", "RFC822.SIZE", "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"]

    @staticmethod
    def _empreinte(d):
        identifiant = next((v for k, v in d.items() if k.startswith(b"BODY[")), b"").strip()
        return d[b"INTERNALDATE"], d[b"RFC822.SIZE"], identifiant

    def _deplacer_uids(self, source, validite, uids, cible):
        """Déplace {uid: ref} et met les références à jour. Renvoie les références déplacées."""
        self._ouvrir(source, validite, ecriture=True)
        presents = self._client.fetch(list(uids), self.EMPREINTE)
        if not presents:
            return []
        prochain = self._client.folder_status(cible, ["UIDNEXT"])[b"UIDNEXT"]
        if self._client.has_capability("MOVE"):
            self._client.move(list(presents), cible)
        elif self._client.has_capability("UIDPLUS"):
            self._client.copy(list(presents), cible)
            self._client.add_flags(list(presents), [b"\\Deleted"], silent=True)
            self._client.uid_expunge(list(presents))  # uniquement ces mails, déjà copiés
        else:
            raise ErreurBoite("Ce serveur mail ne permet pas de déplacer des mails sans risque.")
        # Le mail change de numéro en changeant de dossier : on le retrouve par son empreinte.
        nouveaux = {}
        validite_cible = self._ouvrir(cible)
        arrives = [u for u in self._client.search(["UID", f"{prochain}:*"]) if u >= prochain]
        if arrives:
            for uid, d in sorted(self._client.fetch(arrives, self.EMPREINTE).items()):
                nouveaux.setdefault(self._empreinte(d), []).append(uid)
        deplaces = []
        for uid, d in presents.items():
            ref = uids[uid]
            deplaces.append(ref)
            retrouves = nouveaux.get(self._empreinte(d))
            if retrouves:
                self._refs[ref] = (cible, validite_cible, retrouves.pop(0))
            else:
                self._refs.pop(ref, None)
        return deplaces

    def deplacer(self, refs, dossier):
        groupes = self._par_dossier(refs)
        cible = self._dossier(dossier)
        origines, echecs = {}, []
        lot = f"L{int(time.time() * 1000) % 10**9}"
        try:
            for (source, validite), uids in groupes.items():
                if source == cible:
                    continue
                reussis = self._deplacer_uids(source, validite, uids, cible)
                origines.update({r: source for r in reussis})
                echecs += [r for r in uids.values() if r not in reussis]
        finally:
            if origines:
                self._lots.append((lot, origines))
        affiche = self._affiche(cible)
        journal.info("%d mail(s) déplacé(s), %d échec(s)", len(origines), len(echecs))
        reponse = {"deplaces": len(origines), "vers": affiche, "action": lot if origines else None}
        if echecs:
            reponse["echecs"] = echecs
        return reponse

    def corbeille(self, refs):
        if not self._role("corbeille"):
            raise ErreurBoite("Aucune corbeille trouvée. Crée d'abord un dossier « Corbeille ».")
        return self.deplacer(refs, "corbeille")

    def annuler(self, action=None):
        candidats = [lot for lot in self._lots if action is None or lot[0] == action]
        if not candidats:
            raise ErreurBoite(
                "Aucune action à annuler (l'historique s'efface quand le serveur redémarre). "
                "Les mails restent dans leur dossier ou dans la corbeille : cherche-les là-bas."
            )
        lot = candidats[-1]
        groupes = {}
        for ref, origine in lot[1].items():
            if ref in self._refs:
                dossier, validite, uid = self._refs[ref]
                if dossier != origine:
                    groupes.setdefault((dossier, validite, origine), {})[uid] = ref
        remis = 0
        for (dossier, validite, origine), uids in groupes.items():
            remis += len(self._deplacer_uids(dossier, validite, uids, origine))
        self._lots.remove(lot)
        journal.info("Annulation : %d mail(s) remis en place", remis)
        return {"action_annulee": lot[0], "remis_en_place": remis, "sur": len(lot[1])}

    def marquer(self, refs, lu=True):
        modifies = 0
        for (dossier, validite), uids in self._par_dossier(refs).items():
            self._ouvrir(dossier, validite, ecriture=True)
            presents = list(self._client.fetch(list(uids), ["FLAGS"]))
            if presents:
                (self._client.add_flags if lu else self._client.remove_flags)(presents, [b"\\Seen"], silent=True)
            modifies += len(presents)
        return {"modifies": modifies, "etat": "lu" if lu else "non lu"}

    # ---------- brouillons ----------

    def _enregistrer_brouillon(self, message):
        dossier = self._role("brouillons")
        if not dossier:
            raise ErreurBoite("Aucun dossier de brouillons trouvé dans cette boîte.")
        message["From"] = self.adresse
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=self.adresse.rsplit("@", 1)[-1])
        self._client.append(dossier, message.as_bytes(policy=policy.SMTP), flags=[b"\\Draft", b"\\Seen"])
        return {"resultat": "brouillon enregistré, rien n'a été envoyé", "objet": str(message["Subject"])}

    def brouillon(self, destinataires, objet, texte, copie=None):
        for a in [*destinataires, *(copie or [])]:
            if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", a):
                raise ErreurBoite(f"Adresse invalide : {a}")
        message = EmailMessage()
        message["To"] = ", ".join(destinataires)
        if copie:
            message["Cc"] = ", ".join(copie)
        message["Subject"] = re.sub(r"[\r\n]+", " ", objet)
        message.set_content(texte)
        return self._enregistrer_brouillon(message)

    def brouillon_reponse(self, ref, texte, a_tous=False):
        origine, d = self._charger(ref)
        cibles = self._adresses(origine, "Reply-To") or self._adresses(origine, "From")
        if not cibles:
            raise ErreurBoite("Ce mail n'a pas d'adresse de réponse.")
        deja = {self.adresse.lower(), *(a.lower() for _, a in cibles)}
        copies = []
        if a_tous:
            for nom, a in self._adresses(origine, "To", "Cc"):
                if a.lower() not in deja:
                    deja.add(a.lower())
                    copies.append((nom, a))
        objet = texte_entete(str(origine.get("Subject", "")))
        if not re.match(r"re\s*:", objet, re.I):
            objet = f"RE: {objet}"
        message = EmailMessage()
        message["To"] = ", ".join(formataddr(c) for c in cibles)
        if copies:
            message["Cc"] = ", ".join(formataddr(c) for c in copies)
        message["Subject"] = objet
        identifiant = re.sub(r"\s+", "", str(origine.get("Message-ID", "")))
        if identifiant:
            anciens = re.sub(r"\s+", " ", str(origine.get("References", ""))).strip()
            message["In-Reply-To"] = identifiant
            message["References"] = f"{anciens} {identifiant}".strip()
        date = d[b"INTERNALDATE"].astimezone(self._fuseau).strftime("%d/%m/%Y à %H:%M")
        citation = "\n".join("> " + ligne for ligne in texte_du_mail(origine)[:MAX_TEXTE].splitlines())
        auteur = (self._adresses(origine, "From") or cibles)[0]
        message.set_content(f"{texte}\n\nLe {date}, {auteur[0] or auteur[1]} a écrit :\n{citation}\n")
        return self._enregistrer_brouillon(message)


def creer_boite(adresse_mail, mot_de_passe, serveur, mode=None):
    if (mode or choisir_mode(serveur)) == "exchange":
        return Boite(adresse_mail, mot_de_passe, serveur)
    return BoiteImap(adresse_mail, mot_de_passe, serveur)


def choisir_mode(serveur):
    """Exchange pour les serveurs exN.mail.ovh.net, IMAP pour tout le reste."""
    return "exchange" if re.match(r"ex\d*\.", serveur.lower()) else "imap"
