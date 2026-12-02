# Vinted dans Claude et ChatGPT

Connecteur en lecture seule pour chercher des annonces publiques, ouvrir une fiche
et comparer les prix affichés. Il n’a besoin ni d’un compte Vinted ni des données
du bot. Aucun achat, message ou ajout aux favoris.

## Installation

Depuis ce dossier, avec Python 3.11 ou plus récent :

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8091
```

Dans le `.env` à la racine du dépôt, configure une clé **réservée à Vinted** :
`VINTED_CONNECTOR_KEY` (génère-la par exemple avec `openssl rand -hex 32`).
Le service MCP utilise uniquement cette clé. L’API HTTP accepte également
l’ancienne `API_KEY` pour préserver les intégrations existantes. Renseigne les
secrets dans les réglages de connexion, pas dans les instructions du chat.

Le service systemd existant utilise ce même fichier et le port 8091. Après la
mise à jour des dépendances et de la configuration : `systemctl --user restart
vinted-api.service`. Ouvre `/health` pour vérifier le processus, puis fais une
vraie recherche pour vérifier Vinted : la santé locale ne garantit pas que le site
répond. `last_success_at` et `last_error` indiquent la dernière observation.

## Claude.ai

1. Utilise le sous-domaine HTTPS du tunnel qui pointe déjà vers Vinted.
2. Dans **Customize → Connectors → Add → Custom → Web**, entre
   `https://<hôte-vinted>/mcp`. Avec le proxy nginx à préfixe, utilise
   `https://<hôte>/vinted-api/mcp`.
3. Choisis **No sign in**, puis ajoute le champ **Request headers** :
   `X-API-Key` = valeur de `VINTED_CONNECTOR_KEY`.
4. Dans une conversation, active le connecteur et demande :
   « Cherche des Carhartt Detroit J97 sur Vinted France. Donne-moi le prix,
   les favoris affichés et les liens de cinq annonces comparables. »

Voir [les connecteurs web Claude](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities).

## ChatGPT.com

**Plugin MCP privé**, si ton espace affiche **Plugins → + → Add custom MCP
server** : sélectionne **Tunnel** et utilise un
[Secure MCP Tunnel OpenAI](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).
Dans son profil client, fais pointer le canal sur le service HTTP local et
injecte la clé côté machine. ChatGPT n’a pas à recevoir la clé.

```yaml
# Bloc mcp du profil tunnel-client. La variable vient de l’environnement du client.
mcp:
  server_urls:
    - channel: main
      url: http://127.0.0.1:8091/mcp
  extra_headers:
    X-API-Key: env:VINTED_CONNECTOR_KEY
```

Après avoir créé et associé le tunnel à ton espace, importe ce profil dans
`tunnel-client`. Le modèle `sample_mcp_remote_no_auth` permet de générer un
profil, auquel tu ajoutes `mcp.extra_headers` :

```bash
tunnel-client init --sample sample_mcp_remote_no_auth --profile vinted \
  --tunnel-id <id-du-tunnel> --mcp-server-url http://127.0.0.1:8091/mcp
tunnel-client doctor --profile vinted --explain
tunnel-client run --profile vinted
```

Dans ChatGPT, sélectionne ce tunnel avec **No authentication** : le tunnel
identifie l’espace autorisé et son client ajoute la clé au dernier saut. Le
serveur continue d’exiger une clé sur son endpoint HTTP. Le tunnel Cloudflare
utilisé pour Claude est distinct du tunnel OpenAI. Voir le
[format de configuration du client](https://github.com/openai/tunnel-client/blob/master/docs/configuration.md)
et la [configuration ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).

**GPT Action existante** : tant que ton GPT reste utilisable et modifiable,
importe `https://<hôte-vinted>/openapi.json` (ou avec le préfixe `/vinted-api`).
Renseigne `VINTED_PUBLIC_URL` dans le `.env` pour que le schéma inclue
l’adresse publique. Tu peux aussi ajouter à la racine du schéma :

```yaml
servers:
  - url: https://<hôte-vinted>
```

Choisis **API Key → Custom** avec l’en-tête `X-API-Key` et la clé dédiée.
Teste dans l’aperçu. Une Action existante reste une solution transitoire : voir
[la disponibilité des GPTs](https://help.openai.com/en/articles/8554397-creating-and-editing-gpts)
et [la migration vers les plugins](https://help.openai.com/en/articles/20001519-custom-gpt-retirement-and-migration-faq).

## API et comportement

| HTTP | Utilité |
|---|---|
| `GET /search` | Catalogue : titre, marque, taille, état, prix, lien et favoris visibles. |
| `GET /brands?query=…` | ID des marques dont le nom commence par le texte saisi, depuis l’annuaire public. |
| `GET /catalogs` | ID et chemins des catégories, avec recherche par mots et filtre de rayon parent. |
| `GET /sizes?catalog=…` | Tailles communes vérifiées pour la catégorie ; recherche exacte avec `query`. |
| `GET /item?url=…` | Ouvre le lien collé dans le chat, avec le marché du lien. |
| `GET /item/{id}` | Même fiche à partir d’un ID, avec `domain=fr` par défaut. |
| `GET /price-stats` | Médiane et quartiles sur 1 à 3 pages (`pages`), avec jusqu’à 5 comparables si `include_comparables=true`. |
| `GET /health` | État local et dernière observation Vinted. |
| `POST /mcp` | Outils MCP ; même catalogue, mêmes fiches et même cache. |

`per_page` limite le **nombre renvoyé par le connecteur**. Vinted découpe lui-même
le catalogue en pages. Si `page_count_observed` est supérieur à `per_page`,
augmente `per_page` pour voir la suite de la même page avant de passer à la suivante.
Le site peut élargir une recherche : `match_terms` ne garde que les titres ou
marques contenant tous les mots donnés. Applique-le à une référence distinctive
comme `Detroit J97`. Une annonce dont le titre omet ces mots sera écartée.

Cache en mémoire de 20 s pour les annonces, partagé par recherches, statistiques et appels identiques simultanés. L’annuaire des marques et la hiérarchie des catégories restent en cache une heure (`VINTED_REFERENCE_CACHE_TTL`). `VINTED_CACHE_TTL=0` désactive tous les caches.
`VINTED_DEADLINE` (12 s par défaut) borne l’attente totale ;
`VINTED_MIN_INTERVAL` espace les appels à Vinted. Le service démarre sans appel
réseau. Il utilise les pages publiques ; les anciens réglages de cookies, de
proxy résidentiel et du nombre de relances ne servent plus.

Endpoints, paramètres et exemples d’appels : [documentation de l’API](../LLM_VINTED_USAGE.md).
