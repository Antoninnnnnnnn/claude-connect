# Référence de l'API Uber Eats

Paramètres, champs et exemples. La stratégie et les pièges sont dans `LLM_UBEREATS_USAGE.md` : lis-le d'abord. Le schéma exact est à `GET /openapi.json` et fait foi en cas d'écart.

Colle ceci une fois au début de la session ; `ue` encode les paramètres (`nom=valeur`) et envoie la clé :

```bash
K='<clé>'; H='https://<hôte-ubereats>'
ue() { local p=$1; shift; local a=(); for kv in "$@"; do a+=(--data-urlencode "$kv"); done
  curl -sS --connect-timeout 5 --max-time 60 -G -H "X-API-Key: $K" "${a[@]}" "$H$p"; }
# ue /search query=sushi 'address=10 rue de Rivoli, Paris' limit=5 | jq -c '.data.stores[] | {name, eta_min, rating}'
```

Les exemples détaillés ci-dessous restent en `curl` complet ; avec `ue` ils s'écrivent en une ligne.

Succès : `{"ok":true,"data":{...}}`. Erreur : `{"ok":false,"error":"…","code":"…","retry_after":60,"candidates":[…]}` (`retry_after` et `candidates` seulement si utiles). Les champs absents ou inconnus sont omis.

## GET /search

Recherche globale autour d'une adresse : plat, cuisine, enseigne ou produit.

| Paramètre | Description | Défaut |
|---|---|---|
| `query` | Texte recherché (100 caractères max). | obligatoire |
| `address` | Adresse de livraison avec commune ou code postal : texte, `lat,lng` ou `place:<place_id>`. France seulement (les homonymes étrangers sont écartés) ; un nom de commune seul (« Lisieux ») est reconnu. | obligatoire |
| `vertical` | `all`, `restaurants`, `grocery` (courses), `alcohol`. Avec `grocery`/`alcohol`, chaque magasin liste aussi les produits trouvés (`items`, avec prix). | `all` |
| `sort` | `recommended`, `rating`, `eta` (livré au plus tôt). | `recommended` |
| `min_rating` | Note minimale : `3`, `3.5`, `4`, `4.5`, `5`. | aucune |
| `price_level` | Gamme : `1` à `4` ou `€` à `€€€€`, plusieurs séparées par des virgules. | aucune |
| `offers` | `true` : seulement les magasins avec une offre en cours. | `false` |
| `top_rated` | `true` : sélection « Les mieux notés » d'Uber Eats. | `false` |
| `mode` | `delivery` ou `pickup` (à emporter). | `delivery` |
| `open_only` | `true` écarte les magasins fermés. Filtre appliqué par le serveur sur la liste lue : une page peut compter moins de résultats que `limit` ; suis `next_offset`. | `false` |
| `max_delivery_fee` | `0`, `2` ou `3` : seulement les magasins dont les frais de livraison sont ≤ ce montant (filtre Uber Eats). | aucun |
| `include_fees` | Ajoute `delivery_fee` quand Uber l'annonce, et `fees_note`. **Rare** : voir « Limites » dans le skill. | `false` |
| `include_related` | Garde les produits que Uber renvoie sans rapport (`match: related`) ; sinon écartés. | `false` |
| `limit` | Magasins renvoyés, 1 à 80. Demande seulement ce qu'il faut. | 20 |
| `offset` | Valeur `next_offset` de la réponse précédente, à reprendre telle quelle. | 0 |
| `include_items` | Produits trouvés dans chaque magasin quand Uber Eats les fournit. | `true` |
| `include_image`, `include_coordinates` | Image du magasin ; latitude/longitude. | `false` |

Une recherche d'enseigne (« burger king ») renvoie aussi les autres établissements de la chaîne. Uber Eats peut inclure des magasins éloignés ou fermés : `distance_km`, `is_open`, `too_far` et `status` permettent de trier.

```bash
curl -sS --connect-timeout 5 --max-time 60 -H "X-API-Key: $K" \
  -G "$H/search" \
  --data-urlencode 'query=sushi' \
  --data-urlencode 'address=10 rue de Rivoli, Paris' \
  --data-urlencode 'limit=2'
```

```json
{"ok":true,"data":{"query":"sushi","location":{"address":"10 Rue de Rivoli, 75004 Paris, France","latitude":48.8555278,"longitude":2.3603791},"count":2,"next_offset":3,"stores":[{"id":"91d15830-3692-4bcc-b096-cf9d379efe08","name":"Sushi Maydo","url":"https://www.ubereats.com/fr/store/sushi-maydo/kdFYMDaSS8ywls-dN57-CA","rating":4.7,"review_count":2000,"eta_min":16,"eta_max":33,"is_open":true,"distance_km":2.07,"offers":["1 acheté = 1 offert"]},{"id":"1ecef578-a5e2-4d8f-8993-692144975a3f","name":"Sushiplus","url":"https://www.ubereats.com/fr/store/sushiplus/Hs71eKXiTY-Jk2khRJdaPw","rating":4.5,"review_count":15,"eta_min":19,"eta_max":40,"is_open":true,"distance_km":1.45,"offers":["1 acheté = 1 offert"],"tags":["Bon rapport qualité-prix"]}]}}
```

Champs d'un magasin : `id`, `name`, `url`, `rating`, `review_count` (arrondi par Uber : « 2 000+ » → 2000), `eta_min`/`eta_max` (minutes, absents si fermé), `is_open`, `status` (« Fermé · Ouvre à 10:40 »), `too_far`, `distance_km` (à vol d'oiseau), `delivery_fee` (rare), `is_new`, `offers` (« 1 acheté = 1 offert », « -15 % dès 40 € »), `tags` (« Bon rapport qualité-prix », `exclusive` = uniquement sur Uber Eats), `items` (produits trouvés).

**Pagination** : le serveur garde la liste complète d'une recherche 3 min et la sert par tranches : pas de doublon ni de trou d'une page à l'autre. Repasse `next_offset` tel quel (un repère, pas un compteur) ; son absence signale la dernière page. Si plus de 3 min séparent deux pages, la liste est relue et son ordre peut changer : pour les listes longues, demande une grande page d'emblée (`limit` 40 à 80). `fetched_at` donne l'heure de lecture.

Sur `vertical=grocery` ou `alcohol`, chaque produit trouvé porte `match` (`exact` : c'est le produit ; `name` : le nom contient les mots mais c'est un autre produit, « riz au lait » pour « lait » ; `partial` : mots répartis entre nom et catégorie ; `related` : sans rapport, écarté sauf `include_related`) et `unit_price` + `unit` quand la taille est dans le nom.

## GET /stores

Magasins qui livrent l'adresse (ou à emporter), comme la page d'accueil du site. Une adresse valide sans aucun magasin renvoie `note: "zone non couverte"`. Mêmes paramètres que `/search` sans `query`, `vertical`, `include_items` ni `include_related` ; `limit` de 1 à 80, 30 par défaut.

```bash
curl -sS --connect-timeout 5 --max-time 60 -H "X-API-Key: $K" \
  -G "$H/stores" \
  --data-urlencode 'address=10 rue de Rivoli, Paris' \
  --data-urlencode 'sort=rating' --data-urlencode 'min_rating=4.5' \
  --data-urlencode 'open_only=true' --data-urlencode 'limit=10'
```

## GET /categories

Cuisines mises en avant à l'adresse (`categories`, chaque `query` se passe tel quel à `/search`) et recherches fréquentes par rayon (`frequent_searches.grocery`, `.alcohol`). Paramètre : `address`.

## GET /suggestions

Complétions de la barre de recherche : `query` (début de mot) et `address`. Renvoie des recherches (`type: "query"`) et des magasins (`type: "store"`, avec `store_id` et `url`).

## GET /address

Adresses proposées par Uber Eats pour un texte : `query`, `limit` (1-10, 5 par défaut). Ne garde que les rues et communes (pas les commerces ni les personnes). Utile quand une adresse est ambiguë : repasse ensuite `place_id` du bon candidat sous la forme `address=place:<place_id>`, sans refaire de géocodage.

## GET /store

Fiche d'un magasin. Paramètres : `store` (obligatoire), `address` (optionnelle, ajoute `distance_km`), `open_at` (heure de Paris : `23:00` ou `samedi 23:00` ; ajoute `open_at_check: {day, time, is_open}` calculé depuis les horaires), `include_hours` (`true`), `include_image` (`false`), `include_fees` (`false`, voir « Limites »), `fresh` (`true` recharge la carte au lieu du cache de 30 min).

Champs : `name`, `url`, `type` (`restaurant`, `grocery`…), `chain`, `cuisines`, `price_level` (€…€€€€), `rating`, `review_count`, `is_open`, `status` (« Ouvert jusqu'à 3:30 »), `notice` (« Ferme dans 3 min… »), `address`, `postal_code`, `city`, `phone`, `promotion`, `latitude`, `longitude`, `hours` (par jour, plages fusionnées, ex. `"11:00-04:15"`), `menus` (si plusieurs cartes, avec leurs `hours`), `timezone` (`Europe/Paris` : fuseau des horaires), `item_count`, `fetched_at` (heure de lecture : `is_open`, `status` et `notice` datent d'autant, cache de 30 min), `catalog_note` (supermarché).

La fiche ne dit pas si le magasin livre l'adresse de l'utilisateur : pour ça, utilise `too_far`, `eta_min` et `distance_km` renvoyés par `/search` ou `/stores` avec son adresse.

- **Restaurant** : `categories` = sections de la carte (`id`, `name`, `item_count`, `menu` si plusieurs cartes).
- **Supermarché** (`type: "grocery"`) : `aisles` = tous les rayons (`id`, `name`) ; `storefront` = rayons mis en avant déjà chargés. Le catalogue complet se parcourt rayon par rayon avec `/store/items`.

```json
{"ok":true,"data":{"id":"dbb50c24-dcc5-4b02-956b-902c5b001f79","name":"Burger King - Paris Bastille","url":"https://www.ubereats.com/fr/store/burger-king-paris-bastille/27UMJNzFSwKVa5AsWwAfeQ","type":"restaurant","chain":"fr_bk","cuisines":["Burgers","Fast food","Américaine"],"price_level":"€","rating":4.0,"review_count":15000,"is_open":true,"status":"Ouvert jusqu'à 4:15","address":"20 Rue De La Roquette, France 75011","postal_code":"75011","city":"Paris","phone":"+33182732409","hours":[{"days":"Tous les jours","hours":["11:00-04:15"]}],"item_count":129,"categories":[{"id":"871687d7-086e-5442-81f1-9c41eb5d99aa","name":"Nouveautés🔥","item_count":7},{"id":"74e22408-7736-54ec-88fb-f4d1ca2c70ae","name":"À partager 🤝","item_count":7}]}}
```

## GET /store/items

Articles d'un magasin, avec prix.

| Paramètre | Description | Défaut |
|---|---|---|
| `store` | Magasin. | obligatoire |
| `category` | Section de la carte ou rayon de supermarché : `id` ou nom. Le nom tolère accents, casse, pluriel et mots partiels (« menu enfant » → « Menus Enfant 🎈 »). | toute la carte |
| `subcategory` | Sous-rayon d'un supermarché, avec `category` (liste dans `subcategories` de la réponse). | aucun |
| `query` | Recherche dans tout le magasin (toute la carte ou tout le catalogue). Chaque article porte `match` (fautes et pluriels tolérés) : `exact` (c'est le produit : le nom commence par la requête ou en est au moins la moitié), `name` (le nom contient les mots mais c'est un autre produit : « Sauce pour les frites »), `partial` (mots répartis entre nom et catégorie : « Margherita » dans « Pizzas »), `related` (renvoyé par Uber sans rapport : écarté sauf `include_related`). Sans résultat, `hint` suggère quoi essayer. | aucune |
| `address` | Optionnelle avec `query` : sert de point de livraison. | — |
| `price_min`, `price_max` | Bornes de prix en euros. | aucune |
| `available_only` | `true` écarte les articles épuisés. | `false` |
| `sort` | `menu` (ordre de la carte ; avec `query`, meilleures correspondances d'abord), `price_asc`, `price_desc`, `unit_price_asc` (prix au kg/l, courses). Avec `query`, un tri par prix s'applique dans chaque niveau `match` (exact d'abord) ; `unit_price_asc` groupe par unité et met les prix suspects en dernier. | `menu` |
| `limit` | 1 à 200. | 30 |
| `offset` | Valeur `next_offset` de la réponse précédente. | 0 |
| `include_description` | Ajoute la description de chaque article (alourdit beaucoup : la carte entière d'un McDo fait ~60 Ko sans, bien plus avec). | `false` |
| `unit` | `kg`, `l` ou `piece` : garde les articles dont le prix unitaire est dans cette unité. | aucun |
| `fields` | Champs à garder, séparés par des virgules (`id` toujours gardé), ex. `name,price,unit_price,match`. | tous |
| `include_image` | URL de la photo. | `false` |
| `include_related` | Avec `query` : garde les articles sans rapport. | `false` |

Champs d'un article : `id`, `name`, `price` (euros), `kind` (`menu` = formule composée ; **un même nom peut exister à l'unité et en menu à des prix différents** : compare à `kind` égal), `unit_price` + `unit` (`kg`, `l` ou `piece`, calculés depuis la taille écrite dans le nom : « (825g) », « 1l », « 6 x 33cl », « (6) » pour des œufs ; à utiliser pour comparer des courses), `unit_price_suspect` (`true` : prix unitaire très inférieur à la médiane de son unité, probable erreur d'étiquetage : ne pas recommander, signaler), `match` (avec `query`), `category`, `description`, `labels` (« Populaire », « Le nº 1 le plus aimé »), `promotion` (« 1 acheté(s), 1 offert(s) »), `has_options` (`true` : choix de taille, menu, boisson, suppléments → voir `/store/item`), `sold_out`, `calories`.

Sans `category` ni `query`, un restaurant renvoie toute sa carte (un article n'apparaît qu'une fois par id ; un même nom peut revenir avec des prix différents), un supermarché seulement ses rayons mis en avant. Dans un rayon de supermarché, `total` est absent tant que le rayon a des pages non chargées : suis `next_offset`. Une catégorie inconnue renvoie `category_not_found` avec la liste des noms valides dans `error`.

```bash
curl -sS --connect-timeout 5 --max-time 60 -H "X-API-Key: $K" \
  -G "$H/store/items" \
  --data-urlencode 'store=https://www.ubereats.com/fr/store/carrefour-paris-vellefaux/jPIslMgDX_mNPp6bWBWiyw' \
  --data-urlencode 'category=laitage' --data-urlencode 'subcategory=beurre' \
  --data-urlencode 'sort=price_asc' --data-urlencode 'include_description=false' --data-urlencode 'limit=5'
```

## GET /store/item

Détail d'un article : `item` (son `id` ou son lien), `store` (obligatoire si `item` est un id), `include_image`.

Ajoute `category` et `kind` (comme `/store/items`, depuis la carte déjà chargée ; un menu est reconnu par sa catégorie ou parce qu'il porte le même nom et le même prix qu'un menu connu), `url`, `description` complète, `dietary`, `unavailable_reason`, `disclaimer` (allergènes), et `options` : groupes de choix (`name`, `required`, `min`, `max`) avec leurs `choices` (`name`, `extra_price` en euros, absent si gratuit, `sold_out`) ; un choix peut ouvrir ses propres `options` (ex. menu → accompagnement → boisson).

Prix d'un menu composé = `price` de l'article + les `extra_price` des choix retenus.

```json
{"ok":true,"data":{"store":{"id":"e0bceab7-e5a7-48b6-bcf9-53702515a82b","name":"McDonald's® (Lisieux)","url":"https://www.ubereats.com/fr/store/mcdonalds-lisieux/4Lzqt-WnSLa8-VNwJRWoKw"},"item":{"id":"2c1f7145-3a99-541d-941b-dab52564b1a9","name":"BIG MAC™","price":12.1,"kind":"menu","category":"NOS MENUS BURGERS","has_options":true,"options":[{"name":"BIG MAC™","required":true,"min":1,"max":1,"choices":[{"name":"BEST OF™ BIG MAC™","options":[{"name":"ACCOMPAGNEMENT","required":true,"min":1,"max":1,"choices":[{"name":"FRITE"},{"name":"McFLAVOR® FRIES FAÇON TARTIFLETTE","extra_price":2.82}]},{"name":"BOISSON","required":true,"min":1,"max":1,"choices":[{"name":"NATURE - 40CL"},{"name":"PÉTILLANTE - 40CL"}]}]},{"name":"MAXI BEST OF™ BIG MAC™","extra_price":1.5}]}]}}}
```

## GET /search/items

Cherche un plat ou un produit dans les premiers magasins de la recherche Uber Eats et liste leurs prix : la réponse à « où est-ce le moins cher ? ».

| Paramètre | Description | Défaut |
|---|---|---|
| `query`, `address` | Plat/produit et adresse. | obligatoires |
| `vertical` | `all`, `restaurants`, `grocery`, `alcohol`. | `all` |
| `stores` | Magasins interrogés, 1 à 10, dans l'ordre de la recherche (ignoré avec `store_ids`). Un défaut de 10 coûte ~70 Ko et ~1,5 s. | 10 |
| `per_store` | Articles gardés par magasin, 1 à 10. | 3 |
| `sort` | `relevance`, `price_asc`, `price_desc` ou `unit_price_asc`. Prix : un seul ordre continu sur tous les magasins. | `relevance` |
| `price_min`, `price_max` | Bornes de prix. | aucune |
| `include_related` | Garde les articles sans rapport. | `false` |
| `unit`, `fields` | Comme dans `/store/items`. | aucun |
| `open_only` | Ignore les magasins fermés (`true` ici, contrairement à `/search` : un prix dans un magasin fermé ne se commande pas). | `true` |
| `mode` | `delivery` ou `pickup`. | `delivery` |
| `store_query` | Choisit les magasins par cette recherche (nom d'enseigne) au lieu de `query`. **Indispensable pour un produit propre à une enseigne** : la recherche Uber du mot « big mac » ne remonte pas McDonald's. | `query` |
| `store_ids` | Jusqu'à 20 magasins précis (ids ou liens, séparés par virgules) ; remplace la recherche de magasins, `stores` est alors ignoré. | aucun |
| `include_image` | Image des articles. | `false` |

Chaque article porte son `store` (`id`, `name`, `url`, `rating`, `eta_min`, `eta_max`, `distance_km`) et `match`. Seuls les articles `exact` et `partial` sont renvoyés ; un magasin sans correspondance n'apparaît pas (`stores_with_match` compte ceux qui en ont, `failed_stores` ceux qui n'ont pas répondu). Chaque article garde sa `category` quand elle est connue (pas pour les produits remontés directement par une recherche de courses). Zéro résultat signifie « introuvable dans ces magasins », pas « n'existe pas » : `hint` propose `store_query` ou `store_ids`.

## Erreurs

| HTTP | `code` | Signification |
|---|---|---|
| 401 | `invalid_api_key` | Clé absente ou fausse. |
| 422 | `address_ambiguous` | Plusieurs communes correspondent (ou aucune ne contient celle donnée, ou le nom seul n'est pas une commune) : `candidates` liste `name`, `address`, `place_id`. Redemande avec la commune ou `place:<place_id>`. |
| 429 | `rate_limited` | Trop d'appels avec cette clé (120 par minute) : attendre `retry_after` secondes. |
| 404 | `address_not_found` | Adresse inconnue : reformule ou passe par `/address`. |
| 404 | `store_not_found`, `item_not_found`, `category_not_found` | Identifiant ou nom inconnu (`candidates` liste les noms valides pour les catégories et rayons). |
| 422 | `invalid_parameter`, `invalid_store`, `invalid_item`, `invalid_address` | Paramètre mal formé ; `error` le nomme. |
| 422 | `upstream_rejected` | Uber Eats a refusé la requête. |
| 502 | `upstream_unavailable`, `upstream_error`, `upstream_changed` | Uber Eats ne répond pas ou a changé. Réessaie une fois plus tard. |
| 503 | `blocked` | Anti-robot Uber Eats sur les IP utilisées : attendre `retry_after` secondes. |
| 503 | `busy`, `no_proxy` | Service saturé ou mal configuré. |
| 504 | `upstream_timeout` | Délai dépassé. |

## Fraîcheur

Résultats de recherche gardés 3 min, carte d'un magasin 30 min (`fresh=true` sur `/store` pour forcer), détail d'un article 1 h, adresses 7 jours. `fetched_at` (UTC) donne l'heure de lecture : ouvertures, délais et `notice` (« Ferme dans 3 min ») peuvent dater d'autant. Pour une décision sensible à l'heure, croise avec `hours`.

## Réduire la taille des réponses avec curl

Garde seulement ce qui sert avec `jq` (installé dans la plupart des environnements) et `fields=` côté serveur :

```bash
# Prix des articles d'une carte : nom, prix, kind
curl -sS -G -H "X-API-Key: $K" "$H/store/items" --data-urlencode "store=$STORE" --data-urlencode 'limit=100' \
  | jq -c '.data.items[] | {name, price, kind}'

# Comparaison : un article par ligne, avec son magasin
curl -sS -G -H "X-API-Key: $K" "$H/search/items" --data-urlencode 'query=big mac' --data-urlencode "store_query=mcdonald's" \
  --data-urlencode 'address=14100 Lisieux' --data-urlencode 'sort=price_asc' \
  | jq -c '.data.items[] | {name, price, kind, magasin: .store.name, eta: .store.eta_min}'

# Courses : prix au litre, sans les prix suspects
curl -sS -G -H "X-API-Key: $K" "$H/search/items" --data-urlencode 'query=lait' --data-urlencode 'vertical=grocery' \
  --data-urlencode 'address=14100 Lisieux' --data-urlencode 'sort=unit_price_asc' --data-urlencode 'unit=l' \
  | jq -c '.data.items[] | select(.unit_price_suspect | not) | {name, price, unit_price, magasin: .store.name}'
```

Les descriptions (`include_description`) sont désactivées par défaut : ne les demande que pour un plat précis.
