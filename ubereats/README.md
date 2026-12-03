# Uber Eats dans Claude

Connecteur en lecture seule pour chercher sur Uber Eats (France par défaut) : magasins autour
d'une adresse, cartes, rayons de supermarché, articles avec prix, options et suppléments,
comparaison d'un plat entre plusieurs magasins. Aucune commande, aucun compte.

Pour l'assistant : [skill complet](../LLM_UBEREATS_USAGE.md) (stratégie, pièges, limites, paramètres). Il a une copie `*.local.md` (ignorée par git) avec l'URL et la clé réelles ; la notice du connecteur MCP est dans `ubereats/CONNECTOR.local.md`.

## Installation

Python 3.11 ou plus récent :

```bash
cd ubereats
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r ../requirements-dev.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8097
```

Dans le `.env` à la racine :

- `UBEREATS_CONNECTOR_KEY` : clé du connecteur MCP (`openssl rand -hex 32`) ; elle ouvre aussi l'API HTTP.
- `UBEREATS_SKILL_KEY` : clé donnée aux assistants dans les fichiers `LLM_UBEREATS_*.md` (API HTTP seulement, jamais le MCP). Révocable seule.
- `UBEREATS_RATE_LIMIT` : appels par minute et par clé (120 par défaut, 0 = illimité) : un client emballé ne peut pas brûler les IP du pool.
- `UBEREATS_PROXY_ALWAYS=true` : tout passe par le pool de proxys (`PROXY_POOL_FILE`, sinon
  `UBEREATS_PROXY`), jamais par l'IP du serveur, même si le pool échoue (erreur `blocked` ou
  `no_proxy`). `false` : direct d'abord, pool pendant `UBEREATS_PROXY_COOLDOWN` s après un blocage.
- `UBEREATS_PUBLIC_URL` : URL HTTPS publique, inscrite dans le schéma OpenAPI.

Service systemd : `ubereats-api.service.example` (même modèle que les autres services), puis
`systemctl --user enable --now ubereats-api`. `/health` donne le trafic depuis le démarrage et
l'état du pool ; les tests live (`scripts/run_tests.sh --service ubereats --live`) vérifient
qu'Uber Eats répond vraiment.

## Claude.ai

**Customize → Connectors → Add → Custom → Web** : URL `https://<hôte-ubereats>/mcp`,
**No sign in**, en-tête `X-API-Key` = `UBEREATS_CONNECTOR_KEY`. Neuf outils `ubereats_*`, tous
en lecture seule. Exemple : « Trouve-moi un ramen bien noté livrable au 10 rue de Rivoli à
Paris, et donne-moi le prix du plat le plus populaire. »

## Comment ça marche

Tout ce que montre ubereats.com vient d'une couche RPC JSON :
`POST https://www.ubereats.com/_p/api/<rpc>?localeCode=fr`, avec l'en-tête `x-csrf-token: x`.
Le point de livraison passe dans le cookie `uev2.loc` (latitude/longitude). Un échec arrive
souvent en HTTP 200 avec `{"status":"failure"}` : le client le convertit en vraie erreur.
Uber Eats refuse (403) les empreintes TLS non navigateur : `curl_cffi` imite Chrome.

| RPC | Endpoint | Réseau mesuré (gzip) |
|---|---|---|
| `mapsSearchV1` + `getDeliveryLocationV1` | adresse | ~1 Ko, caché 7 jours |
| `getSearchFeedV1` | `/search`, `/search/items` | ~0,5 Ko par magasin (`pageSize` respecté) |
| `getFeedV1` | `/stores` | ~33 Ko pour 80 magasins **avec un tri explicite** ; sans tri, 450 Ko de carrousels |
| `getStoreV1` | `/store`, `/store/items`, `/store/item` | 30-90 Ko, caché 30 min, partagé |
| `getCatalogPresentationV2` | rayon de supermarché | ~16-40 Ko par page de 60 produits |
| `getInStoreSearchV1` | `/store/items?query=`, `/search/items` | 5-40 Ko |
| `getMenuItemV1` | `/store/item` | ~5 Ko |
| `getSearchHomeV2`, `getSearchSuggestionsV1` | `/categories`, `/suggestions` | 1-5 Ko |

Économies réseau :

- **Proxy collant** : une IP du pool sert jusqu'à 40 appels sur une connexion TLS gardée
  ouverte (pas de CONNECT ni de poignée de main à chaque appel), puis le pool passe à l'IP la
  plus reposée. Changement immédiat après un refus (403, 429, page HTML, reCAPTCHA : IP mise
  au repos 2 min, puis x3) ou une erreur réseau, et à la fin de la session sticky (29 min).
- **DNS du proxy en cache** (15 min) : le résolveur local met parfois plus de 5 s.
- **Une seule fiche magasin** sert la fiche, la carte, les catégories et la recherche
  d'article (chemins section/sous-section mémorisés) : `/store` puis `/store/items` puis
  `/store/item` = un seul `getStoreV1`.
- **Coordonnées mémorisées** : la recherche dans un magasin ou un rayon réutilise la position
  vue dans un résultat, sans recharger la fiche.
- **Listes stables** : une recherche ou une liste de magasins est lue par morceaux d'au moins 20 et gardée 3 min ; les pages suivantes la prolongent au lieu de redemander à Uber, dont le classement change d'un appel à l'autre (doublons et trous).
- **Parallélisme** : adresse et fiche magasin en parallèle ; une comparaison lance toutes ses recherches en magasin en même temps (jusqu'à `UBEREATS_MAX_CONCURRENCY`, 8) sur la même connexion chaude ; 10 magasins en ~1,5 s.
- **Plusieurs IP en parallèle** : des appels simultanés se répartissent sur jusqu'à 4 IP du pool (2 par IP) au lieu de tous passer par la même, qu'Uber refuse en cas de rafale ; en séquence, une seule IP reste chaude. Timeouts courts (4 s connexion, 9 s lecture) et **doublon de secours** : un appel encore en attente après 3,5 s repart sur une autre IP, la première réponse gagne (`UBEREATS_HEDGE_AFTER`, 0 = désactivé).
- **Plafond de comparaisons** : au plus 3 `/search/items` simultanés ; la suivante reçoit un JSON `busy` (503, `retry_after` 10) au lieu de s'empiler. Un « error code: 502 » en texte brut vient de Cloudflare (le tunnel a coupé la connexion), pas du service : le skill dit de réessayer une fois.
- **Préchauffage** : la connexion TLS vers Uber est ouverte au démarrage (`UBEREATS_WARM_ON_START`).
- Caches avec fusion des appels identiques simultanés ; réponses gzip/brotli.
- Pas de cookie conservé (`discard_cookies`) : chaque appel envoie seulement ses filtres.

Latences mesurées (proxy résidentiel) : en cache 3-10 ms ; recherche 1 s ; fiche magasin à froid 0,8 s ; première requête d'une adresse neuve 1,5-3 s (géocodage en deux appels + liste).

Chaque requête vers Uber Eats et chaque réponse servie par le cache est journalisée dans
`logs/traffic-*.jsonl` (`svc=ubereats`) : `python3 traffic_stats.py --svc ubereats`.

## Tests

```bash
scripts/run_tests.sh --service ubereats          # hors réseau, réponses réelles allégées
scripts/run_tests.sh --service ubereats --live   # canaris contre Uber Eats
```

Les fixtures (`tests/fixtures/`) sont de vraies réponses françaises du 2 décembre 2026,
allégées des champs inutilisés.

## Crédits

La cartographie de la couche RPC (noms des appels, corps, identifiants des filtres, format des
liens) vient de [omkarcloud/uber-eats-scraper](https://github.com/omkarcloud/uber-eats-scraper)
(licence MIT). Le code de ce service est une réécriture, vérifiée sur les réponses françaises.
