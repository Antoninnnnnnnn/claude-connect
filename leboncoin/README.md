# Self-hosted Leboncoin Search API

Mini-API FastAPI qui expose la recherche publique Leboncoin en JSON.

La strategie principale interroge l'API JSON officielle de l'app mobile :
`POST https://api.leboncoin.fr/finder/search` pour la recherche et
`GET https://api.leboncoin.fr/api/adfinder/v1/classified/{id}` pour une annonce.
Le scraping de `__NEXT_DATA__` sur les pages HTML a ete abandonne (une page pesait ~400 KB
pour le meme resultat).

Repli sur le site web (depuis le 3 decembre 2026) : DataDome a commence a repondre par un captcha a **toutes** les requetes `api.leboncoin.fr` de type application (quelles que soient l'IP et l'empreinte TLS, y compris depuis le serveur), alors que les pages du site restent accessibles. Quand l'API est refusee, le client lit `__NEXT_DATA__` de la page de recherche (`/recherche?...`, 35 annonces, ~1,2 Mo) ou de la page d'annonce (`/ad/collection/<id>`, ~0,7 Mo), qui portent les memes objets, puis n'essaie plus l'API pendant 10 minutes. `GET /health` indique `source: "api"` ou `"web_fallback"`. Cout reseau ~100 fois plus eleve par recherche tant que l'API est refusee.

Points importants :

- **Empreinte mobile obligatoire** : DataDome renvoie 403 aux profils TLS desktop. `LBC_IMPERSONATES` doit rester sur des profils mobiles (`safari_ios`, `chrome_android`, `firefox`).
- **Cookie DataDome retire avant chaque recherche** : chaque reponse pose un cookie DataDome, et reutiliser la session telle quelle faisait echouer (403) toutes les recherches apres la premiere. Le client le retire avant chaque recherche ; seule la fiche annonce le garde.
- **Cookie DataDome** : l'endpoint recherche refuse (403) une session porteuse d'un cookie DataDome, l'endpoint annonce l'exige. Le client ne prime donc la session que pour `/ad/{id}`, via un POST `finder/search` a 1 resultat (~8 KB) au lieu de la page d'accueil (~400 KB).
- **Direct d'abord, proxy apres un 403** : les requetes partent depuis l'IP du serveur ; au premier 403 le client bascule sur le pool residentiel pendant `LBC_PROXY_COOLDOWN` secondes (600 par defaut), puis retente en direct. Sans proxy configure, il reste en direct et reessaie avec une nouvelle session.
- **Sessions bridees retirees** : une reponse plus lente que `LBC_SLOW_SESSION_SECONDS` retire la session, sinon toute sa duree de vie resterait collee a une IP lente.
- **Sessions chaudes** : la session curl_cffi et son cookie sont reutilises pendant `LBC_SESSION_TTL` secondes, ce qui amortit le priming a ~0.

## Configuration

Le fichier sensible commun reste a la racine du depot :

```bash
../.env
```

Variables utiles :

- `API_KEY` : cle attendue dans le header `X-API-Key`.
- `LBC_PORT` : port d'ecoute, defaut `8092`.
- `LBC_PROXY` : proxy HTTP(S) residentiel unique (recommande ; utilise seulement apres un 403 en direct).
- `LBC_PROXY_COOLDOWN` : duree en secondes du mode proxy apres un 403 (defaut 600).
- `LBC_PROXIES` : plusieurs proxys separes par virgule ou point-virgule.
- `DECODO_PROXY`, `DATAIMPULSE_PROXY`, `EVOMI_PROXY` : proxys dedies possibles.
- `VINTED_PROXY` : fallback si aucun proxy Leboncoin dedie n'est defini.
- `LBC_IMPERSONATES` : empreintes TLS, defaut `safari_ios,chrome_android,firefox` (garder du mobile). Depuis une IP de datacenter, seul `chrome_android` passait lors des tests : `LBC_IMPERSONATES=chrome_android`.
- `LBC_SESSION_TTL` : duree de reutilisation d'une session chaude, defaut `600` secondes.
- `LBC_MIN_INTERVAL` : delai minimal entre deux appels Leboncoin, defaut `1.5`.
- `LBC_MAX_RETRIES` : retries par page, defaut `6` (absorbe les IP de sortie brulees).
- `LBC_TIMEOUT` : timeout par appel, defaut `12` (court expres, voir plus haut).
- `LBC_SLOW_SESSION_SECONDS` : au-dela, la session est retiree, defaut `4`.
- `LBC_CACHE_TTL` : cache court du JSON Leboncoin par URL, defaut `20` secondes.
- `LBC_CACHE_MAX_ENTRIES` : taille max du cache court, defaut `256`.

Doc LLM operationnelle : [`LLM_LEBONCOIN_USAGE.md`](../LLM_LEBONCOIN_USAGE.md)

## Endpoints

Toutes les reponses suivent `{"ok": true, "data": ...}` ou `{"ok": false, "error": "..."}`.

- `GET /search`
- `GET /ad/{id}`
- `GET /price-stats`
- `GET /metadata`
- `GET /docs`

## Exemples

```bash
curl -H "X-API-Key: $API_KEY" \
"http://127.0.0.1:8092/search?text=nike&category=sneakers&price_max=80&sort=newest&limit=5"
```

Reponse compacte par defaut : pas d'image URL, pas de description, pas de vendeur complet, pas d'attributs bruts, pas de raw. Les champs enrichis compacts sont inclus quand disponibles : `brand`, `condition`, `old_price`, `image_count`, `shipping`, `seller_rating`, `options`, `category_key`, `category_path`.

Options opt-in utiles :

- `include_image=true` : ajoute seulement l'image principale.
- `include_images=true` : ajoute toutes les images.
- `include_body=true` : ajoute la description.
- `include_owner=true` : ajoute le vendeur compact.
- `include_attributes=true` : ajoute les attributs Leboncoin.
- `include_attributes=true` ajoute aussi `attributes_map` pour acceder directement aux cles Leboncoin.
- `include_coordinates=true` : ajoute `lat/lng` dans la localisation.
- `debug=true` : ajoute source/failures de diagnostic.
- `raw=true` : ajoute le payload brut, tres verbeux.

```bash
curl -H "X-API-Key: $API_KEY" \
"http://127.0.0.1:8092/search?text=iphone&category=telephone&location=dept:75&price_max=300&limit=10"
```

```bash
curl -H "X-API-Key: $API_KEY" \
"http://127.0.0.1:8092/ad/2883384910"
```

```bash
curl -H "X-API-Key: $API_KEY" \
"http://127.0.0.1:8092/price-stats?text=nike&category=sneakers&price_max=80&limit=70"
```

## Test de resistance

```bash
python scripts_stress_test.py --count 10 --delay 2 --text nike --category sneakers --limit 5
```
