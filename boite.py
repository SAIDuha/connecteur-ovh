"""Accès à la boîte Exchange d'OVH.

Ce module ne contient volontairement ni envoi de mail, ni suppression définitive :
Claude ne peut donc pas le faire, même si un mail piégé le lui demande.
"""

import hashlib
import logging
import re
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from datetime import datetime, timedelta

from exchangelib import (
    DELEGATE,
    Account,
    Configuration,
    Credentials,
    EWSTimeZone,
    FaultTolerance,
    Folder,
    FolderCollection,
    Message,
    Q,
)
from exchangelib.errors import (
    ErrorFolderExists,
    ErrorItemNotFound,
    EWSError,
    UnauthorizedError,
)

journal = logging.getLogger("connecteur")

MAX_PAR_ACTION = 50
MAX_ANALYSES = 1000
MAX_TEXTE = 12000
PAUSE_APRES_REFUS = 300  # évite de bloquer le compte OVH avec un mauvais mot de passe

CHAMPS_LISTE = ("subject", "sender", "datetime_received", "is_read", "has_attachments")


class Patience(FaultTolerance):
    """Réessaie un peu si OVH est occupé, mais jamais après un refus de mot de passe.

    Par défaut, la librairie insiste plusieurs minutes, ce qui peut faire verrouiller le compte.
    """

    def __init__(self):
        super().__init__()
        self.max_wait = 25  # Claude n'attend pas indéfiniment une réponse

    def raise_response_errors(self, response):
        if response.status_code == 401:
            raise UnauthorizedError("Connexion refusée")
        return super().raise_response_errors(response)


class ErreurBoite(Exception):
    """Erreur prévue, avec un message lisible pour l'utilisateur."""


def simplifier(texte):
    """Minuscules, sans accents ni espaces en trop, pour comparer des noms."""
    texte = unicodedata.normalize("NFD", texte or "")
    texte = "".join(c for c in texte if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", texte).strip().lower()


class Boite:
    # Noms acceptés pour les dossiers de base -> attribut du compte
    DOSSIERS_DE_BASE = {
        "boite de reception": "inbox",
        "reception": "inbox",
        "inbox": "inbox",
        "corbeille": "trash",
        "elements supprimes": "trash",
        "brouillons": "drafts",
        "elements envoyes": "sent",
        "envoyes": "sent",
        "courrier indesirable": "junk",
        "indesirables": "junk",
        "spam": "junk",
    }

    def __init__(self, adresse, mot_de_passe, serveur, url_ews=None, fuseau="Europe/Paris"):
        self.adresse = adresse
        self._mot_de_passe = mot_de_passe
        self._url = url_ews or f"https://{serveur}/EWS/Exchange.asmx"
        self._fuseau = EWSTimeZone(fuseau)
        self._compte = None
        self._refus = 0.0
        self._dossiers = None
        self._dossiers_date = 0.0
        self._verrou = threading.RLock()
        # Les identifiants Exchange sont très longs : Claude reçoit une référence courte.
        self._refs = OrderedDict()
        self._lots = deque(maxlen=20)

    # ---------- connexion ----------

    @property
    def compte(self):
        with self._verrou:
            if time.time() - self._refus < PAUSE_APRES_REFUS:
                raise ErreurBoite(
                    "OVH a refusé le mot de passe il y a peu. Nouvel essai possible dans "
                    "quelques minutes, après vérification du mot de passe sur le serveur."
                )
            if self._compte is None:
                config = Configuration(
                    service_endpoint=self._url,
                    credentials=Credentials(self.adresse, self._mot_de_passe),
                    retry_policy=Patience(),
                    max_connections=2,
                )
                self._compte = Account(
                    self.adresse,
                    config=config,
                    autodiscover=False,
                    access_type=DELEGATE,
                    default_timezone=self._fuseau,
                )
            return self._compte

    def executer(self, action, *args, **kwargs):
        """Lance une action et traduit les erreurs d'Exchange en français."""
        try:
            return action(*args, **kwargs)
        except ErreurBoite:
            raise
        except UnauthorizedError:
            with self._verrou:
                self._refus = time.time()
                self._compte = None
            raise ErreurBoite(
                "OVH refuse la connexion : l'adresse ou le mot de passe est faux."
            ) from None
        except ErrorItemNotFound:
            raise ErreurBoite("Ce mail n'existe plus à cet endroit. Refais une recherche.") from None
        except EWSError as e:
            journal.warning("Erreur Exchange : %s", type(e).__name__)
            raise ErreurBoite(
                f"Le serveur OVH a répondu par une erreur ({type(e).__name__}). Réessaie dans un instant."
            ) from None

    # ---------- références courtes ----------

    def _ref(self, item):
        ref = "m" + hashlib.sha256(item.id.encode()).hexdigest()[:10]
        with self._verrou:
            self._refs[ref] = (item.id, item.changekey)
            self._refs.move_to_end(ref)
            while len(self._refs) > 20000:
                self._refs.popitem(last=False)
        return ref

    def _ids(self, refs):
        refs = list(dict.fromkeys(refs))
        if not refs:
            raise ErreurBoite("Aucun mail indiqué.")
        if len(refs) > MAX_PAR_ACTION:
            raise ErreurBoite(f"{len(refs)} mails demandés : le maximum est {MAX_PAR_ACTION} par action.")
        with self._verrou:
            inconnues = [r for r in refs if r not in self._refs]
            if inconnues:
                raise ErreurBoite(
                    f"Références inconnues ou expirées : {', '.join(inconnues[:5])}. Refais une recherche."
                )
            return refs, [self._refs[r] for r in refs]

    # ---------- dossiers ----------

    def _liste_dossiers(self, forcer=False):
        """Liste de (chemin, dossier) pour les dossiers de mails."""
        with self._verrou:
            if not forcer and self._dossiers and time.time() - self._dossiers_date < 300:
                return self._dossiers
            racine = self.compte.msg_folder_root
            if forcer:
                self.compte.root.clear_cache()
                racine = self.compte.msg_folder_root
            tous = [f for f in racine.walk() if (f.folder_class or "IPF.Note").startswith("IPF.Note")]
            par_id = {f.id: f for f in tous}
            resultat = []
            for f in tous:
                noms, courant = [f.name], f
                while courant.parent_folder_id and courant.parent_folder_id.id in par_id:
                    courant = par_id[courant.parent_folder_id.id]
                    noms.insert(0, courant.name)
                resultat.append(("/".join(noms), f))
            self._dossiers = resultat
            self._dossiers_date = time.time()
            return resultat

    def _dossier(self, nom):
        cle = simplifier(nom)
        if cle in self.DOSSIERS_DE_BASE:
            return getattr(self.compte, self.DOSSIERS_DE_BASE[cle])
        for forcer in (False, True):
            liste = self._liste_dossiers(forcer)
            exacts = [f for chemin, f in liste if simplifier(chemin) == cle]
            if exacts:
                return exacts[0]
            memes_noms = [(chemin, f) for chemin, f in liste if simplifier(f.name) == cle]
            if len(memes_noms) == 1:
                return memes_noms[0][1]
            if memes_noms:
                raise ErreurBoite(
                    "Plusieurs dossiers portent ce nom, précise le chemin : "
                    + ", ".join(chemin for chemin, _ in memes_noms)
                )
        raise ErreurBoite(f"Le dossier « {nom} » n'existe pas. Il faut d'abord le créer.")

    def lister_dossiers(self):
        return [
            {"dossier": chemin, "mails": f.total_count or 0, "non_lus": f.unread_count or 0}
            for chemin, f in self._liste_dossiers(forcer=True)
        ]

    def creer_dossier(self, nom, parent=None):
        nom = (nom or "").strip()
        if not nom or "/" in nom or len(nom) > 80:
            raise ErreurBoite("Nom de dossier invalide (80 caractères maximum, sans « / »).")
        parent_f = self._dossier(parent) if parent else self.compte.msg_folder_root
        try:
            Folder(parent=parent_f, name=nom, folder_class="IPF.Note").save()
        except ErrorFolderExists:
            return {"dossier": nom, "resultat": "existait déjà"}
        self._dossiers = None
        journal.info("Dossier créé")
        return {"dossier": nom, "resultat": "créé"}

    # ---------- recherche et lecture ----------

    def _requete(self, dossier, texte, dans_contenu, non_lus, depuis_jours, avant_jours, pieces_jointes):
        if simplifier(dossier) in ("tous", "tout", "partout"):
            exclus = {self.compte.trash.id, self.compte.drafts.id, self.compte.junk.id}
            source = FolderCollection(
                account=self.compte,
                folders=[f for _, f in self._liste_dossiers() if f.id not in exclus],
            )
        else:
            source = self._dossier(dossier)
        q = Q()
        if texte:
            q_texte = Q(subject__icontains=texte)
            if dans_contenu:
                q_texte = q_texte | Q(body__icontains=texte)
            q &= q_texte
        if non_lus:
            q &= Q(is_read=False)
        if pieces_jointes:
            q &= Q(has_attachments=True)
        maintenant = datetime.now(tz=self._fuseau)
        if depuis_jours:
            q &= Q(datetime_received__gte=maintenant - timedelta(days=depuis_jours))
        if avant_jours:
            q &= Q(datetime_received__lt=maintenant - timedelta(days=avant_jours))
        return source.filter(q).only(*CHAMPS_LISTE).order_by("-datetime_received")

    def _date(self, valeur):
        return valeur.astimezone(self._fuseau).strftime("%Y-%m-%d %H:%M") if valeur else None

    @staticmethod
    def _expediteur(item):
        s = getattr(item, "sender", None)
        return (s.name or "", s.email_address or "") if s else ("", "")

    def chercher(self, dossier="Boîte de réception", texte=None, dans_contenu=False, expediteur=None,
                 non_lus=False, depuis_jours=None, avant_jours=None, pieces_jointes=False,
                 limite=30, debut=0):
        limite = max(1, min(limite, MAX_PAR_ACTION))
        debut = max(0, debut)
        requete = self._requete(dossier, texte, dans_contenu, non_lus, depuis_jours, avant_jours, pieces_jointes)
        recherche_limitee = False
        if expediteur:
            # Exchange filtre mal sur l'expéditeur : on parcourt les plus récents et on trie ici.
            cle = simplifier(expediteur)
            trouves, vus = [], 0
            for item in requete[:MAX_ANALYSES]:
                vus += 1
                if isinstance(item, Exception):
                    continue
                if cle in simplifier(" ".join(self._expediteur(item))):
                    trouves.append(item)
                    if len(trouves) > debut + limite:
                        break
            recherche_limitee = vus >= MAX_ANALYSES
            items = trouves[debut:debut + limite + 1]
        else:
            items = [i for i in requete[debut:debut + limite + 1] if not isinstance(i, Exception)]
        suite = len(items) > limite
        mails = []
        for item in items[:limite]:
            nom, email = self._expediteur(item)
            mails.append({
                "ref": self._ref(item),
                "date": self._date(item.datetime_received),
                "de": f"{nom} <{email}>" if nom else email,
                "objet": item.subject or "(sans objet)",
                "lu": bool(item.is_read),
                "pieces_jointes": bool(item.has_attachments),
            })
        reponse = {"mails": mails, "nombre": len(mails), "il_en_reste": suite}
        if suite:
            reponse["debut_suivant"] = debut + limite
        if recherche_limitee:
            reponse["attention"] = f"Seuls les {MAX_ANALYSES} mails les plus récents ont été parcourus."
        return reponse

    def compter_expediteurs(self, dossier="Boîte de réception", depuis_jours=30, non_lus=False):
        requete = self._requete(dossier, None, False, non_lus, depuis_jours, None, False)
        groupes, total = {}, 0
        for item in requete[:MAX_ANALYSES]:
            if isinstance(item, Exception):
                continue
            total += 1
            nom, email = self._expediteur(item)
            g = groupes.setdefault(email.lower(), {"de": nom or email, "adresse": email, "mails": 0,
                                                   "non_lus": 0, "exemples": []})
            g["mails"] += 1
            g["non_lus"] += 0 if item.is_read else 1
            if len(g["exemples"]) < 2:
                g["exemples"].append(item.subject or "(sans objet)")
        classes = sorted(groupes.values(), key=lambda g: -g["mails"])
        return {
            "mails_analyses": total,
            "analyse_complete": total < MAX_ANALYSES,
            "expediteurs": classes[:60],
            "autres_expediteurs": max(0, len(classes) - 60),
        }

    def _charger(self, ids, champs):
        return list(self.compte.fetch(ids=ids, only_fields=champs))

    def _charger_un(self, ref, champs):
        _, ids = self._ids([ref])
        item = self._charger(ids, champs)[0]
        if isinstance(item, Exception):
            raise item
        return item

    def lire(self, ref):
        item = self._charger_un(ref, [
            "subject", "sender", "to_recipients", "cc_recipients", "datetime_received", "text_body", "attachments",
        ])
        texte = (item.text_body or "").strip()
        nom, email = self._expediteur(item)
        return {
            "ref": ref,
            "date": self._date(item.datetime_received),
            "de": f"{nom} <{email}>" if nom else email,
            "a": [m.email_address for m in item.to_recipients or []],
            "copie": [m.email_address for m in item.cc_recipients or []],
            "objet": item.subject or "(sans objet)",
            "pieces_jointes": [a.name for a in item.attachments or [] if not getattr(a, "is_inline", False)],
            "contenu_non_fiable": texte[:MAX_TEXTE],
            "coupe": len(texte) > MAX_TEXTE,
        }

    # ---------- rangement ----------

    def _deplacer_ids(self, refs, ids, dossier):
        """Déplace les mails. Les références restent valables après le déplacement."""
        resultats = self.compte.bulk_move(ids=ids, to_folder=dossier)
        reussis, echecs = [], []
        with self._verrou:
            for ref, res in zip(refs, resultats):
                if isinstance(res, Exception):
                    echecs.append(ref)
                    continue
                reussis.append(ref)
                if res:
                    self._refs[ref] = (res[0], res[1])
                else:
                    self._refs.pop(ref, None)
        return reussis, echecs

    def deplacer(self, refs, dossier):
        refs, ids = self._ids(refs)
        cible = self._dossier(dossier)
        origines = {}
        for ref, item in zip(refs, self._charger(ids, ["parent_folder_id"])):
            if not isinstance(item, Exception) and item.parent_folder_id:
                origines[ref] = item.parent_folder_id.id
        reussis, echecs = self._deplacer_ids(refs, ids, cible)
        lot = None
        if reussis:
            lot = f"L{int(time.time() * 1000) % 10**9}"
            self._lots.append((lot, {r: origines[r] for r in reussis if r in origines}))
        journal.info("%d mail(s) déplacé(s) vers %s, %d échec(s)", len(reussis), cible.name, len(echecs))
        reponse = {"deplaces": len(reussis), "vers": cible.name, "action": lot}
        if echecs:
            reponse["echecs"] = echecs
        return reponse

    def corbeille(self, refs):
        return self.deplacer(refs, "corbeille")

    def annuler(self, action=None):
        with self._verrou:
            candidats = [l for l in self._lots if action is None or l[0] == action]
            if not candidats:
                raise ErreurBoite(
                    "Aucune action à annuler (l'historique s'efface quand le serveur redémarre). "
                    "Les mails restent dans leur dossier ou dans la corbeille : cherche-les là-bas."
                )
            lot = candidats[-1]
        par_id = {f.id: f for _, f in self._liste_dossiers()}
        groupes = {}
        for ref, id_dossier in lot[1].items():
            if id_dossier in par_id:
                groupes.setdefault(id_dossier, []).append(ref)
        remis = 0
        for id_dossier, refs in groupes.items():
            refs, ids = self._ids(refs)
            remis += len(self._deplacer_ids(refs, ids, par_id[id_dossier])[0])
        with self._verrou:
            self._lots.remove(lot)
        journal.info("Annulation : %d mail(s) remis en place", remis)
        return {"action_annulee": lot[0], "remis_en_place": remis, "sur": len(lot[1])}

    def marquer(self, refs, lu=True):
        refs, ids = self._ids(refs)
        items = [i for i in self._charger(ids, ["is_read"]) if not isinstance(i, Exception)]
        for item in items:
            item.is_read = lu
        if items:
            self.compte.bulk_update(items=[(i, ["is_read"]) for i in items], suppress_read_receipts=True)
        return {"modifies": len(items), "etat": "lu" if lu else "non lu"}

    # ---------- brouillons ----------

    def brouillon(self, destinataires, objet, texte, copie=None):
        for adresse in [*destinataires, *(copie or [])]:
            if not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", adresse):
                raise ErreurBoite(f"Adresse invalide : {adresse}")
        Message(
            account=self.compte, folder=self.compte.drafts, subject=objet, body=texte,
            to_recipients=destinataires, cc_recipients=copie or None,
        ).save()
        journal.info("Brouillon créé")
        return {"resultat": "brouillon enregistré, rien n'a été envoyé", "objet": objet}

    def brouillon_reponse(self, ref, texte, a_tous=False):
        item = self._charger_un(ref, ["subject", "sender", "author", "to_recipients", "cc_recipients"])
        objet = item.subject or ""
        if not re.match(r"\s*re\s*:", objet, re.I):
            objet = f"RE: {objet}"
        if a_tous:
            reponse = item.create_reply_all(subject=objet, body=texte)
        else:
            reponse = item.create_reply(subject=objet, body=texte)
        reponse.save(self.compte.drafts)
        journal.info("Brouillon de réponse créé")
        return {"resultat": "brouillon enregistré, rien n'a été envoyé", "objet": objet}
