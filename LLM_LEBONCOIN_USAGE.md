# Instructions LLM - API Leboncoin

Utilise cette API HTTP pour chercher des annonces Leboncoin publiques, lire une annonce, et estimer des prix.

## Auth

Ajoute toujours ce header :

```http
X-API-Key: <API_KEY>
```

## Base URL

Locale :

```text
http://127.0.0.1:8092
```

Via reverse proxy HTTPS (optionnel) :

```text
https://<your-domain>/leboncoin-api
```

## Regles D'utilisation

- Toutes les reponses sont en JSON.
- Une reponse reussie a toujours `{"ok": true, "data": ...}`.
- Une erreur a toujours `{"ok": false, "error": "..."}`.
- Si `ok` vaut `false`, ne devine pas le resultat : rapporte l'erreur.
- Par defaut, les resultats sont compacts pour economiser le contexte.
- Utilise `curl -sS -G --data-urlencode` pour encoder proprement les recherches avec espaces, accents ou caracteres speciaux.
- Ajoute `--connect-timeout 5 --max-time 60` pour eviter de rester bloque.
- Ne pipe pas la reponse vers `python3 -m json.tool` ou `jq` sauf debug humain.
- N'utilise `raw=true` que si l'utilisateur demande explicitement le JSON brut ou un debug.
- N'utilise les champs optionnels que quand ils servent l'analyse.
- Utilise `/metadata` si tu as besoin de connaitre les categories, alias, sorts ou formats de localisation disponibles.

## Curl Recommande

Forme recommandee pour un LLM :

```bash
curl -sS --connect-timeout 5 --max-time 60 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'http://127.0.0.1:8092/search' \
  --data-urlencode 'text=nike tn' \
  --data-urlencode 'category=sneakers' \
  --data-urlencode 'price_max=80' \
  --data-urlencode 'sort=newest' \
  --data-urlencode 'limit=10'
```

Ne fais pas ceci par defaut :

```bash
curl ... | python3 -m json.tool
```

Le JSON compact est plus facile a reutiliser dans le contexte d'un LLM.

## Format Des Reponses

Toutes les reponses sont du JSON. Succes : `{"ok": true, "data": ...}`. Erreur : `{"ok": false, "error": "..."}` (voir "Erreurs Et Etat Du Service").

| Endpoint | Forme de `data` |
|---|---|
| `/search` | `{"items": [annonce, ...], "pagination": {...}}` (+ `failures`, `source` selon les options) |
| `/ad/{id}` | `{"item": annonce}` : attention, `item` au singulier, pas `items` |
| `/price-stats` | `{"count", "min", "max", "median", "currency", "sample_size", "failures"}` |
| `/metadata` | `{"categories", "category_aliases", "sorts", "location_formats", "enriched_fields"}` |
| `/health` | `{"status", "proxy_configured", "proxy_count", "traffic"}` (sans cle) |

### /search : items et pagination

```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "id": 3320525318,
        "title": "Basquette Nike air force All-Star",
        "brand": "Nike",
        "category_id": "53",
        "category_name": "Chaussures",
        "category_key": "mode_chaussures",
        "category_path": ["Mode", "Chaussures"],
        "ad_type": "offer",
        "status": "active",
        "condition": "Neuf sans étiquette",
        "price": 40.0,
        "currency": "EUR",
        "buyer_fee": 1.99,
        "final_price": 44.48,
        "final_price_note": "Prix + frais de service + livraison mondial_relay (la moins chère) ; hors main propre.",
        "url": "https://www.leboncoin.fr/ad/chaussures/3320525318",
        "image_count": 3,
        "first_publication_date": "2026-11-29 22:48:14",
        "index_date": "2026-11-29 22:48:14",
        "location": {"region_name": "Alsace", "department_name": "Bas-Rhin", "city_label": "Eckbolsheim 67201", "city": "Eckbolsheim", "zipcode": "67201"},
        "seller_rating": {"score": 0.98, "count": 173},
        "shipping": {"shippable": true, "methods": ["mondial_relay", "colissimo"], "fees": [{"method": "mondial_relay", "price": 2.49}, {"method": "colissimo", "price": 7.59}], "parcel_size": "S", "parcel_weight_g": 1000},
        "options": []
      }
    ],
    "pagination": {"page": 1, "limit": 1, "returned": 1, "total": 488458, "max_pages": 3500}
  }
}
```

- `pagination.total` est le nombre total d'annonces correspondant a la recherche ; `returned` est le nombre d'items de cette reponse. Pour la page suivante, incremente `page`.
- Certains champs peuvent etre absents quand Leboncoin ne les fournit pas (ex: `brand`, `old_price`). Ne suppose pas leur presence.
- `price` est un nombre en euros ; `first_publication_date` et `index_date` sont au format `YYYY-MM-DD HH:MM:SS`.
- `/ad/{id}` renvoie la meme annonce dans `data.item`, avec en plus `body` (la description, incluse par defaut sur `/ad`).

### Prix, frais et livraison (important)

**Affiche toujours `final_price` a l'utilisateur, pas `price`.** `price` est le prix fixe par le vendeur : il n'inclut NI la livraison NI les frais de service.

| Champ | Sens |
|---|---|
| `final_price` | **Prix final a afficher**, en euros : `price + buyer_fee + livraison la moins chere` si l'annonce est expediable ; `price` seul si l'annonce est en main propre uniquement. Absent si les frais ne sont pas connus (dans ce cas, affiche `price` en precisant que la livraison n'est pas incluse). |
| `final_price_note` | Explique ce que contient `final_price` (mode de livraison retenu, ou main propre). A reprendre dans l'affichage. |
| `price` | Prix du vendeur, hors livraison et hors frais. Sert aux filtres `price_min` / `price_max` et a `/price-stats`. |
| `buyer_fee` | Frais de service / protection acheteur en euros (ex: `1.99`). |
| `shipping.fees` | Prix de livraison par mode : `[{"method": "mondial_relay", "price": 3.99}, {"method": "colissimo", "price": 9.29}]`. Absent si non expediable. |

- Exemple : `price: 100`, `buyer_fee: 1.99`, mondial_relay `3.99` -> `final_price: 105.98` (point relais). En Colissimo : 100 + 1.99 + 9.29 = **111,28 EUR** (additionne toi-meme depuis `shipping.fees` si l'acheteur prefere ce mode). En main propre : `price` seul.
- Presente la decomposition : `100 EUR + 3,99 EUR livraison + 1,99 EUR frais = 105,98 EUR (point relais Mondial Relay)`.
- Les filtres `price_min` / `price_max` et `/price-stats` portent sur `price` (prix vendeur), pas sur `final_price` : une annonce a 100 EUR peut couter 112 EUR livree. Si le budget de l'utilisateur est un cout final, filtre toi-meme sur `final_price` apres la recherche.
- Les prix de livraison viennent de `/search` ; **`/ad/{id}` ne les renvoie pas** : garde-les depuis le resultat de `/search` (meme `id`).

### Pagination et rayon

- Avec `limit` > 35, une page de l'API regroupe plusieurs pages Leboncoin de 35 annonces (`limit=105` = 3 pages). `page=2` renvoie donc les annonces 106 a 210, sans chevauchement avec `page=1`. Garde la meme valeur de `limit` pour toutes les pages d'une meme recherche, et incremente simplement `page` (1, 2, 3...). `pagination.max_pages` est exprime dans cette unite (nombre de pages de `limit` annonces).
- `lat` / `lng` / `radius` : le rayon est **approximatif**. Leboncoin renvoie des annonces jusqu'a environ 1,5 a 2 fois le rayon demande (mesure : `radius=5000` -> annonces jusqu'a 9 km, `20000` -> 40 km, `60000` -> 119 km), car les coordonnees des annonces sont approximees et que Leboncoin elargit la zone. Pour une zone stricte, ajoute `include_coordinates=true` et filtre toi-meme par distance, ou demande un rayon plus petit que celui voulu.

### failures : echec partiel

Quand `limit` couvre plusieurs pages et que l'une d'elles echoue apres les tentatives internes alors que d'autres reussissent, la reponse reste `ok: true` avec les annonces obtenues et une liste `failures` :

```json
{"ok": true, "data": {"items": [], "pagination": {"page": 1, "limit": 70, "returned": 35}, "failures": ["page 2: Leboncoin request failed after retries: blocked: HTTP 403"]}}
```

Si **aucune** page ne reussit, c'est une erreur 502 (pas de `failures`). Si `failures` est present, presente les resultats comme partiels. Sur `/price-stats`, `failures` est toujours present (liste vide si tout s'est bien passe) et `sample_size` indique le nombre d'annonces reellement utilisees.

### debug=true

`debug=true` ajoute des diagnostics a `/search` et `/ad/{id}` :

```json
{"pagination": {"page": 1, "limit": 1, "returned": 1, "total": 488458, "max_pages": 3500, "source_pages": [1], "total_all": 488458, "total_private": 486001, "total_pro": 2457, "total_shippable": 0}, "source": "finder_api"}
```

`source_pages` liste les pages reellement lues, `total_private` / `total_pro` repartissent le total entre particuliers et professionnels, et `source` indique d'ou viennent les donnees. A n'utiliser que pour diagnostiquer.

### /metadata

```json
{
  "ok": true,
  "data": {
    "categories": [{"id": "0", "key": "toutes_categories", "name": "Toutes Categories", "path": ["Toutes Categories"]}, {"id": "71", "key": "emploi", "name": "Emploi", "path": ["Emploi"]}],
    "category_aliases": {"mode": "72", "fashion": "72", "vetements": "22"},
    "sorts": ["newest", "oldest", "price_asc", "price_desc", "price_high", "price_low", "recent", "relevance", "time_asc", "time_desc"],
    "location_formats": ["dept:75", "region:11", "paris"],
    "enriched_fields": ["condition", "brand", "old_price", "image_count", "shipping", "seller_rating", "options", "category_key", "category_path", "attributes_map when include_attributes=true"]
  }
}
```

Les listes sont tronquees ici : `categories` contient environ 115 entrees, `category_aliases` 18. Utilise `categories[].id` ou un alias dans le parametre `category`.

### Exemples d'erreurs completes

```json
// 404 : annonce introuvable ou retiree (/ad/1)
{"ok": false, "error": "Leboncoin resource not found"}

// 401 : cle absente ou invalide
{"ok": false, "error": "Invalid API key"}

// 422 : categorie inconnue
{"ok": false, "error": "Unknown category: zzz"}

// 502 : Leboncoin bloque ou ne repond pas apres les nouvelles tentatives
{"ok": false, "error": "Leboncoin request failed after retries: blocked: HTTP 403"}
```

## Endpoint: Search

Chercher des annonces.

```http
GET /search
```

Parametres utiles :

```text
text       texte recherche, ex: nike tn, iphone 13, carhartt jacket
category   ID categorie Leboncoin ou alias: sneakers, chaussures, mode, telephone, velos
location   dept:75, region:11, paris, ile_de_france, d_75, r_11, ou lat,lng,radius
lat         latitude si recherche geographique
lng         longitude si recherche geographique
radius      rayon en metres si lat/lng, entre 1000 et 200000
price_min   prix minimum
price_max   prix maximum
sort        newest, oldest, relevance, price_low, price_high
page        page, commence a 1
limit       1 a 105, recommande 5 a 20
url         URL de recherche Leboncoin; remplace les autres filtres. Seules les adresses https://www.leboncoin.fr/recherche?text=...&category=...&price=10-60 sont acceptees (parametres reels de Leboncoin : text, category, locations, price=min-max, sort, order). Une adresse /cl/... ou /c/... est refusee en 422
include_image        true/false, image principale seulement
include_images       true/false, toutes les images, verbeux
include_body         true/false, description, verbeux sur search
include_owner        true/false, vendeur compact
include_attributes   true/false, attributs Leboncoin, verbeux
include_coordinates  true/false, lat/lng dans location
debug                true/false, diagnostics source/failures
raw                  true/false, payload brut, tres verbeux
```

Exemple compact :

```bash
curl -sS --connect-timeout 5 --max-time 60 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'http://127.0.0.1:8092/search' \
  --data-urlencode 'text=nike tn' \
  --data-urlencode 'category=sneakers' \
  --data-urlencode 'price_max=80' \
  --data-urlencode 'sort=newest' \
  --data-urlencode 'limit=10'
```

Exemple avec localisation :

```bash
curl -sS --connect-timeout 5 --max-time 60 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'http://127.0.0.1:8092/search' \
  --data-urlencode 'text=iphone 13' \
  --data-urlencode 'category=telephone' \
  --data-urlencode 'location=dept:75' \
  --data-urlencode 'price_max=350' \
  --data-urlencode 'limit=10'
```

Champs retour par defaut :

```json
{
  "id": 2883384910,
  "title": "Baskets Nike Sportwear Valiant Unisex",
  "brand": "Nike",
  "category_id": "53",
  "category_name": "Chaussures",
  "category_key": "mode_chaussures",
  "category_path": ["Mode", "Chaussures"],
  "ad_type": "offer",
  "status": "active",
  "condition": "Tres bon etat",
  "price": 35.0,
  "old_price": 75.0,
  "currency": "EUR",
  "url": "https://www.leboncoin.fr/ad/chaussures/2883384910",
  "image_count": 5,
  "first_publication_date": "2024-11-15 12:05:18",
  "index_date": "2026-06-02 23:59:38",
  "location": {
    "region_name": "Ile-de-France",
    "department_name": "Paris",
    "city_label": "Paris 75010 10e Arrondissement",
    "city": "Paris",
    "zipcode": "75010"
  },
  "seller_rating": {"score": 1.0, "count": 111},
  "shipping": {
    "shippable": true,
    "methods": ["mondial_relay", "shop2shop", "colissimo", "face_to_face"],
    "parcel_size": "S",
    "parcel_weight_g": 100,
    "bundleable": true,
    "purchase_available": true,
    "negotiation_available": true
  },
  "options": {"gallery": true, "is_boosted": true}
}
```

Si tu as besoin de tous les attributs Leboncoin exploitables sans le payload brut, ajoute `include_attributes=true`. Utilise alors `attributes_map` pour lire directement une cle comme `condition`, `shoe_size`, `shoe_brand`, `shipping_type`, `rating_score`, etc.

## Endpoint: Metadata

Lister les categories, alias et formats disponibles.

```http
GET /metadata
```

Exemple :

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  'http://127.0.0.1:8092/metadata'
```

## Endpoint: Ad

Obtenir les infos d'une annonce precise.

```http
GET /ad/{id}
```

Parametres utiles :

```text
include_image        true/false
include_images       true/false
include_body         true/false, active par defaut sur /ad
include_owner        true/false
include_attributes   true/false
include_coordinates  true/false
debug                true/false
raw                  true/false
```

Utilisation recommandee :

1. Appelle d'abord `/search`.
2. Recupere un `id`.
3. Appelle `/ad/{id}` seulement si tu as besoin de la description, d'images, du vendeur ou d'attributs.

Exemple :

```bash
curl -sS --connect-timeout 5 --max-time 60 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'http://127.0.0.1:8092/ad/2883384910' \
  --data-urlencode 'include_image=true' \
  --data-urlencode 'include_owner=true'
```

## Endpoint: Price Stats

Calculer une statistique de prix sur les annonces actuellement visibles.

```http
GET /price-stats
```

Parametres : memes filtres principaux que `/search`.

Retour :

```json
{
  "count": 35,
  "min": 1.0,
  "max": 80.0,
  "median": 45.0,
  "currency": "EUR",
  "sample_size": 35,
  "failures": []
}
```

Exemple :

```bash
curl -sS --connect-timeout 5 --max-time 60 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'http://127.0.0.1:8092/price-stats' \
  --data-urlencode 'text=nike tn' \
  --data-urlencode 'category=sneakers' \
  --data-urlencode 'price_max=120' \
  --data-urlencode 'limit=70'
```

## Erreurs et etat du service

Toute erreur de l'API suit le format `{"ok": false, "error": "<message>"}` (pas de champ `code` sur Leboncoin : lis le statut HTTP).

| HTTP | `error` (exemple) | Signification |
|---|---|---|
| 401 | `Invalid API key` | Header `X-API-Key` absent ou invalide. |
| 404 | `Leboncoin resource not found` | Annonce introuvable ou retiree (`/ad/{id}`). Ne pas reessayer. |
| 422 | texte decrivant le champ invalide (ex: `[{'type': 'less_than_equal', 'loc': ('query', 'limit'), ...}]`, `Unknown category: zzz`, `Unknown location: atlantis`, `Invalid location: dept:abc`, `URL non prise en charge : ...`) | Parametre refuse : `limit` > 105, `radius` hors 1000-200000, `/ad/{id}` non numerique, categorie ou localisation inconnue/mal formee. `error` est une chaine de texte, pas un tableau JSON. Corrige la requete, ne reessaie pas. |
| 502 | `Leboncoin request failed after retries: ...` | Seul cas a reessayer : un 502 isole est transitoire (une IP du proxy en panne), relance la meme requete une fois, elle part sur une autre IP. Leboncoin a aussi pu etre bloque : Leboncoin a bloque (403 DataDome), limite (429) ou n'a pas repondu apres les nouvelles tentatives internes. Reessaie plus tard. |
| 500 | `Internal server error` | Erreur interne. |

Le reverse proxy ou le tunnel HTTPS peut remplacer une reponse 5xx par du texte ou du HTML (ex: `error code: 502`). Dans ce cas, releve le statut HTTP sans lire le corps comme du JSON.

Delais et blocages :

- Leboncoin bloque parfois une IP. Le serveur reessaie tout seul (jusqu'a 4 tentatives, delai de 8 s par tentative ; un 403 ou 429 met la ligne proxy au repos et ouvre une nouvelle connexion, donc une nouvelle IP) : une reponse prend en general 1 a 5 s. Garde `--max-time 60`.
- Apres un 403 en direct, le serveur bascule automatiquement sur le proxy residentiel pendant `LBC_PROXY_COOLDOWN` secondes (600 par defaut), puis retente en direct. Cela ne change rien pour toi, sauf une latence un peu plus stable.
- **Appels en parallele autorises** : le serveur repartit les requetes sur 50 IP residentielles et regle lui-meme le rythme de chaque IP. Aucun delai a respecter entre deux appels : lance jusqu'a 20 appels simultanes (les recherches Leboncoin sont legeres, environ 15 Ko). Une rafale de 100 appels d'un coup passe sans erreur, mais les plus lents attendent 10 a 17 s. Un appel prend en general 0,5 a 3 s. Le serveur garde une recherche identique en cache 120 s. Ne relance pas la meme recherche pour la rafraichir dans ces 2 minutes.
- `/ad/{id}` n'appelle Leboncoin que si tu le demandes, puis garde l'annonce en cache 15 min par identifiant. Une annonce en 404 est memorisee comme disparue : les appels suivants repondent 404 tout de suite, sans requete.
- Demande seulement ce dont tu as besoin : `limit` 10 a 20 par defaut, pas de `page=2` tant que la page 1 suffit. Le filtre de prix reste envoye a Leboncoin (son API filtre et compte elle-meme ; filtrer en local obligerait a telecharger beaucoup plus d'annonces).
- Le parametre de recherche s'appelle `text` (pas `query`). Un parametre inconnu est ignore silencieusement : une recherche sans `text` renvoie les annonces les plus recentes, tous sujets confondus.
- `/search` et `/price-stats` lisent jusqu'a 3 pages de 35 annonces ; `limit` max 105.

`GET /health` est accessible sans cle. Il retourne `{"ok": true, "data": {"status": "up", "proxy_configured": true, "proxy_count": 1, "traffic": {"requests": 12, "wire_bytes": 61234, "uncompressed": 0, "line_switches": 0}}}` (`traffic` = requetes envoyees a Leboncoin, octets recus, reponses non compressees, changements de ligne proxy) et ne declenche aucun appel a Leboncoin : il confirme seulement que le processus tourne.
