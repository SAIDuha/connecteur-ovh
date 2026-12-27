# Connecteur OVH pour Claude

Relie une boîte mail hébergée chez OVH à Claude. On parle à Claude normalement :
« résume mes mails d'aujourd'hui », « mets les pubs à la corbeille », « prépare une réponse à ce client ».

## Ce que Claude peut faire

| Action | Oui / Non |
|---|---|
| Chercher, lire, compter par expéditeur | Oui |
| Créer un dossier, ranger, marquer comme lu | Oui, 50 mails par action |
| Mettre à la corbeille | Oui, 50 mails par action, récupérables |
| Annuler un rangement | Oui, jusqu'au prochain redémarrage du serveur |
| Préparer un mail ou une réponse | Oui, en brouillon |
| Envoyer un mail | Non |
| Supprimer définitivement | Non |
| Ouvrir une pièce jointe | Non, il voit seulement son nom |

## Offres OVH compatibles

| Offre | Serveur (`OVH_SERVEUR`) | Mode choisi tout seul |
|---|---|---|
| MX Plan (« Emails ») ou Zimbra | `imap.mail.ovh.net` | IMAP |
| Exchange | `exN.mail.ovh.net`, voir l'espace client | Exchange |
| Email Pro | `proN.mail.ovh.net`, voir l'espace client | IMAP |

Si le diagnostic demande un autre mode, ajoute le réglage `OVH_MODE` avec `imap` ou `exchange`.

## 1. Tester la connexion (5 minutes)

Sur l'ordinateur du propriétaire de la boîte, avec Python 3.11 ou plus :

    pip install -r requirements.txt
    python diagnostic.py

Il tape son mot de passe lui-même. Le script lit seulement, il ne modifie rien.
Si ça échoue, inutile d'aller plus loin : il faut d'abord régler l'accès.

## 2. Mettre en ligne sur Render

1. Mets ce dossier dans un dépôt GitHub **privé**.
2. Sur Render : New > Blueprint, puis choisis le dépôt.
3. Render demande quatre valeurs :
   - `OVH_SERVEUR` : celui affiché par le diagnostic
   - `OVH_ADRESSE` : l'adresse mail complète
   - `OVH_MOT_DE_PASSE` : tapé par le propriétaire de la boîte
   - `CODE_ACCES` : un code inventé de 16 caractères minimum, différent du mot de passe
4. Quand c'est en ligne, ouvre l'adresse du service : tu dois lire « Le connecteur fonctionne. »

Toute personne qui a accès au compte Render peut voir le mot de passe de la boîte.
Le mieux est d'utiliser un compte Render appartenant au propriétaire.

L'offre gratuite de Render met le serveur en veille quand il ne sert pas. La première demande
peut alors échouer : on attend une minute et on recommence. Pour un usage quotidien, prends
une offre payante, sans mise en veille.

## 3. Ajouter à Claude

Depuis le compte Claude du propriétaire, sur claude.ai :

1. Ouvre https://claude.ai/customize/connectors
2. Ajoute un connecteur personnalisé (« Add custom connector »).
3. Nom : `Boîte mail`. Adresse : `https://NOM-DU-SERVICE.onrender.com/mcp` (ne pas oublier `/mcp`).
4. Garde les réglages de connexion détectés par Claude (OAuth), puis valide.
5. Clique sur « Connecter » et entre le `CODE_ACCES`.
6. Dans les réglages du connecteur, choisis de demander l'accord pour « Ranger des mails »
   et « Mettre à la corbeille ».

## 4. Premier essai

Dans une nouvelle conversation, dans cet ordre :

1. « Liste les dossiers de ma boîte mail »
2. « Qui m'a envoyé le plus de mails ces 30 derniers jours ? »
3. « Mets ce mail à la corbeille », avec un seul mail sans importance
4. « Annule »

Si les quatre marchent, il peut s'en servir normalement.

## En cas de problème

| Message | Quoi faire |
|---|---|
| OVH refuse la connexion | Vérifier `OVH_MOT_DE_PASSE` sur Render, puis attendre 5 minutes |
| Références inconnues ou expirées | Le serveur a redémarré : redemander la recherche |
| Trop d'essais | Attendre 15 minutes avant de retaper le code |
| Claude ne joint pas le serveur | Ouvrir l'adresse du service pour le réveiller, puis réessayer |

**Couper l'accès tout de suite** : changer `SECRET_JETONS` sur Render (toutes les connexions tombent),
ou arrêter le service. En cas de doute, changer aussi le mot de passe de la boîte.

## Données

- Les mails que Claude lit passent par Render, puis par Anthropic, le temps de répondre.
- Le serveur n'enregistre aucun mail. Ses journaux notent le nombre de mails déplacés, pas leur contenu.
- Un mail peut contenir des consignes cachées pour l'IA. C'est pour ça que l'envoi et la suppression
  définitive n'existent pas dans le code.

## Tests

    pip install -r requirements-tests.txt
    python -m pytest tests

Les tests utilisent un faux serveur Exchange et, s'il est installé, un serveur Dovecot local.
Ils ne touchent jamais une vraie boîte.
