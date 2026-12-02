# ÉcoleDirecte

API REST de lecture des devoirs, de l'emploi du temps, des notes et de la messagerie d'un compte élève. Authentification par `X-API-Key`, réponses compactes pour les assistants LLM. Voir [les instructions d'utilisation](../LLM_ECOLEDIRECTE_USAGE.md).

L'API 1.3.0 ajoute les devoirs par date (`GET /homework?date=YYYY-MM-DD`, y compris dans le passé), l'emploi du temps compact (`GET /schedule?compact=true`) et le corps d'un message (`GET /messages/{id}`). L'ouverture d'un message peut le marquer comme lu ; la liste des en-têtes ne les ouvre pas. Les paramètres inconnus sont refusés avec HTTP 422.

Les notes conservent leurs codes matière/sous-matière, matière parente, période et indicateur de note non significative. Depuis la version 1.3.1, les moyennes de période ne sont exposées que si les paramètres ÉcoleDirecte autorisent explicitement leur publication et que la période remplit les conditions de clôture/délai. Un champ brut numérique peut être une valeur de remplissage quand `parametrage.moyenneGenerale` est faux : le connecteur renvoie alors `null` pour les moyennes élève et classe. Les noms de matière vides deviennent `null` ou sont récupérés dans les correspondances de la même année ; aucun nom n'est inventé à partir d'un code. Les libellés qui se ressemblent ou ne diffèrent que par la casse ne sont pas fusionnés.

Les créneaux DS de l'emploi du temps portent `is_test: true`, également en mode compact. Ils peuvent être absents des devoirs et ne précisent pas nécessairement la matière du contrôle.

La version 1.3.2 expose `is_annual` sur les périodes, pour distinguer la période courante d'une période annuelle. Le filtre de moyenne estimée accepte un `period` vide pour inclure toutes les périodes de l'année scolaire ; filtrer sur une période annuelle sans notes ne les agrège pas implicitement.

## Skill pour Claude

Pour reconstruire le paquet personnel depuis la racine du dépôt :

```bash
ecoledirecte/venv/bin/python scripts/build_ecoledirecte_skill.py --personal
```

La commande conserve l'URL et l'en-tête configurés dans `LLM_ECOLEDIRECTE_USAGE.local.md`, actualise ses instructions depuis le guide maintenu, puis génère `ecoledirecte-skill.local/ecoledirecte.zip`. Ces fichiers privés sont ignorés par Git. Importer le ZIP complet dans Claude.ai : `SKILL.md` contient les consignes courantes, `references/` les détails à consulter au besoin et `scripts/estimated_average.jq` le calcul autonome. Le guide personnel complet reste disponible.

Le nom et la description sont déclarés dans l'en-tête YAML ; la description reste sous la limite de 200 caractères de [Claude.ai](https://support.claude.com/en/articles/12512198-how-to-create-custom-skills). Sans `--personal`, la commande produit un modèle sans lire la configuration privée.

## Installation

Le client `ecoledirecte==0.4.2` exige Python **3.14 ou supérieur**. Depuis la racine du dépôt :

```bash
uv python install 3.14
uv venv --python 3.14 ecoledirecte/venv
uv pip install --python ecoledirecte/venv/bin/python -r ecoledirecte/requirements.txt -r ecoledirecte/requirements-dev.txt
```

Copier `.env.example` vers `.env` si nécessaire, puis renseigner `API_KEY`, `ED_USERNAME`, `ED_PASSWORD` et `ED_QCM_FILE`. Les chemins QCM relatifs sont résolus depuis la racine du dépôt, quel que soit le répertoire de lancement. Les espaces d'un mot de passe sont conservés.

```bash
ecoledirecte/run.sh
```

Le service écoute sur `127.0.0.1:8093` par défaut. `ED_HOST` et `ED_PORT` s'appliquent aussi au script de lancement. Pour systemd, adapter et installer `ecoledirecte.service.example` sous le nom `ecoledirecte-api.service`.

## Vérifier le fonctionnement

Les tests du filtre de moyenne nécessitent `jq` dans le PATH (par exemple `sudo apt-get install jq` sous Debian/Ubuntu). Le filtre réutilisable est dans `estimated_average.jq` et sa version autonome est incluse dans le guide LLM ; il n'est pas utilisé par le serveur pour fabriquer des moyennes publiées.

- `GET /health` est public et vérifie uniquement que le processus répond.
- `GET /status` est protégé et consulte la session sans déclencher de connexion.
- `GET /ready` est protégé et effectue une vraie lecture légère chez ÉcoleDirecte. Il peut déclencher le login ou signaler un QCM.

Le diagnostic utilise le service existant, ses réponses QCM et sa protection contre les tentatives répétées. Il ne lance pas de connexion indépendante et n'affiche aucune donnée scolaire :

```bash
ecoledirecte/venv/bin/python ecoledirecte/test_login.py
ecoledirecte/venv/bin/python ecoledirecte/test_login.py --base-url https://ecoledirecte-api.your-domain.example
scripts/run_tests.sh --service ecoledirecte
scripts/run_tests.sh --service ecoledirecte --live
```

Les canaris réels échouent sur les erreurs 5xx. Un contrôle de disponibilité commun initialise la session une seule fois pour la suite, afin qu'une panne de connexion ne provoque pas une tentative par test.

## Connexion refusée et QCM

Un code `LOGIN_REFUSED` ne prouve pas à lui seul que le mot de passe a changé. ÉcoleDirecte peut afficher « Mot de passe invalide » tant qu'une **nouvelle IP n'a pas été validée par e-mail**. Vérifier les e-mails et la connexion sur le site officiel avant de modifier les identifiants. Après validation, respecter `Retry-After` avant de réessayer. Après trois refus, corriger la cause puis redémarrer le service :

```bash
systemctl --user restart ecoledirecte-api
```

Un `MFA_REQUIRED` expose la question et les choix. Soumettre uniquement une réponse connue via `POST /mfa`, jamais une supposition. Les réponses sont enregistrées atomiquement en mode `0600`. Le temps de réponse au QCM est distinct du délai réseau ; un QCM abandonné expire et peut être redemandé.

## Délais et réponses partielles

| Variable | Défaut | Rôle |
| --- | --- | --- |
| `ED_LOGIN_TIMEOUT` | 20 s | Budget réseau du login et attente d'un appelant |
| `ED_REQUEST_TIMEOUT` | 30 s | Budget total d'une lecture, attente et reconnexion incluses ; aussi budget d'enrichissement des devoirs |
| `ED_MFA_TIMEOUT` | 300 s | Temps accordé à une réponse QCM |
| `ED_LOGIN_BACKOFF_BASE` | 30 s | Délai du premier échec de login |
| `ED_LOGIN_BACKOFF_MAX` | 1800 s | Plafond du délai exponentiel |
| `ED_MAX_CREDENTIAL_FAILURES` | 3 | Nombre de refus avant arrêt des tentatives |

Les accès au jeton partagé sont sérialisés. Une session expirée n'entraîne qu'une reconnexion et une répétition de la lecture ; les erreurs réseau ne déclenchent aucune boucle de login.

Si certains textes de devoirs sont indisponibles, la liste reste lisible et la réponse contient `warnings` avec le code `HOMEWORK_CONTENT_UNAVAILABLE` et les dates concernées. Les erreurs d'authentification restent des erreurs HTTP explicites. `with_content=false` récupère seulement l'index, en un appel.

## HTTPS et Cloudflare

Le Browser Integrity Check peut refuser un client HTTP légitime avec HTTP 403 / code 1010, même lorsque `curl` fonctionne. Le [modèle de règle](../deploy/cloudflare-ecoledirecte.example.json) désactive ce contrôle uniquement pour le nom d'hôte de cette API. Adapter le domaine et ajouter la règle à la phase `http_config_settings` existante ; ne pas remplacer les autres règles d'une zone. L'authentification par clé API et les autres protections Cloudflare restent actives.

Documentation officielle : [configuration des règles](https://developers.cloudflare.com/rules/configuration-rules/create-api/), [erreur 1010](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1010/).
