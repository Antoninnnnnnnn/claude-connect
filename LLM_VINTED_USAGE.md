---
name: vinted-api
description: "Consulter les annonces publiques Vinted (FR, DE, IT, ES) en lecture seule. À utiliser pour rechercher un article, ouvrir son lien, obtenir une fourchette de prix affichés ou retrouver les identifiants de marques, catégories et tailles nécessaires aux filtres."
---

# Utilisation de l’API Vinted

Documentation de l’API **2.2.0**, mise à jour le **15 novembre 2026**. La version déployée se lit dans `info.version` de `/openapi.json`.

Si la version déployée diffère de 2.2.0, consulte `/openapi.json` avant d’appeler l’API : son schéma fait foi pour les noms, types et limites des paramètres disponibles.

Pour obtenir une fourchette de prix à partir d’un article, voir l’[enchaînement des appels](#fourchette-de-prix).

## Base URL et authentification

Base URL à utiliser : `https://<hôte-vinted>`.

L’adresse `http://127.0.0.1:8091` fonctionne uniquement si tu tournes sur le VPS qui héberge l’API. Depuis un autre environnement, utilise l’URL publique ci-dessus.

Tous les endpoints de données attendent cet en-tête :

```http
X-API-Key: <API_KEY>
```

La clé doit être envoyée dans l’en-tête `X-API-Key`, pas dans l’URL. Utilise `curl` ou un client HTTP capable d’ajouter cet en-tête ; un outil de lecture de pages web sans prise en charge des en-têtes personnalisés ne suffit pas. Le schéma complet est disponible à `GET /openapi.json`, et la documentation interactive à `GET /docs`.

## Format des réponses

Succès :

```json
{"ok":true,"data":{}}
```

Erreur :

```json
{"ok":false,"error":"Description de l’erreur","code":"invalid_filter"}
```

Les réponses sont compactes. Les champs non disponibles sont omis. `include_photo=true` ajoute les images ; `include_seller=true` ajoute les informations publiques du vendeur sur les fiches. `raw=true`, disponible sur `/search` et `/item/{item_id}`, ajoute les données intermédiaires du parseur.

Les exemples ci-dessous utilisent `curl -G --data-urlencode` pour encoder les paramètres, avec un délai de connexion de 5 s et un délai total de 30 s.

## GET /search

Recherche dans le catalogue public.

| Paramètre | Description | Défaut |
|---|---|---|
| `query` | Texte recherché, 160 caractères maximum. | Aucun |
| `match_terms` | Mots entiers devant tous apparaître dans le titre ou la marque ; accents et casse ignorés. Filtre la page récupérée et ne remplace pas `query`. 100 caractères maximum. | Aucun |
| `exclude_terms` | Mots dont aucun ne doit apparaître dans le titre ou la marque, séparés par espaces ou virgules. Exemple : `style,estilo`. 100 caractères maximum. | Aucun |
| `brand` | Nom ajouté au texte de recherche, ou ID Vinted pour un filtre exact ; plusieurs ID séparés par des virgules. `/brands` retrouve les ID par début du nom. | Aucun |
| `size` | ID de taille Vinted ; plusieurs ID séparés par des virgules. Une taille écrite « M » ou « 42 » n’est pas un ID. | Aucun |
| `size_label` | Taille commune comme `M`, `42,5` ou `EU 42`, avec `catalog` obligatoire. Ne se combine pas avec `size`. | Aucun |
| `condition` | Un ou plusieurs états par nom ou ID, séparés par virgules ; au moins un doit correspondre. Correspondances ci-dessous. | Aucun |
| `price_min` | Prix minimum de l’article, entre 0 et 100 000, avec au plus deux décimales. Filtré localement (voir `price_server`). | Aucun |
| `price_max` | Prix maximum de l’article, mêmes limites. Doit être supérieur ou égal au minimum. | Aucun |
| `catalog` | ID de catégorie Vinted ; plusieurs ID séparés par des virgules. | Aucun |
| `order` | `newest`, `relevance`, `price_low`, `price_high`. | `newest` |
| `domain` | Marché `fr`, `de`, `it`, `es`, ou hôte Vinted correspondant. Ce n’est pas un filtre sur le pays du vendeur. | Marché configuré, `fr` par défaut |
| `per_page` | Nombre maximum d’annonces retournées, de 1 à 96. Demande seulement ce dont tu as besoin (10 à 20). | 20 |
| `price_server` | `true` envoie `price_min` / `price_max` à Vinted au lieu de filtrer en local : à utiliser pour découper une recherche de plus de 960 annonces par tranche de prix. | `false` |
| `fresh` | `true` ignore le cache de 120 s et force une page neuve (variante d’URL neutre). À réserver aux vrais besoins de fraîcheur. | `false` |
| `page` | Page du catalogue Vinted, de 1 à 200. | 1 |
| `include_photo` | Ajoute l’URL de la photo principale. | `false` |
| `include_seller` | Le catalogue ne fournit pas les informations vendeur ; un avertissement indique de consulter la fiche. | `false` |
| `raw` | Ajoute les données intermédiaires des annonces retournées. | `false` |

Les listes acceptent au plus 12 ID par filtre. Les états en français `neuf avec étiquette`, `neuf sans étiquette`, `très bon état`, `bon état` et `satisfaisant` sont aussi acceptés. Les tris `newest_first`, `price_low_to_high` et `price_high_to_low` sont des alias acceptés.

| Valeur de `condition` | ID | État |
|---|---|---|
| `new` ou `new_with_tags` | 6 | Neuf avec étiquette |
| `new_without_tags` | 1 | Neuf sans étiquette |
| `very_good` | 2 | Très bon état |
| `good` | 3 | Bon état |
| `satisfactory` | 4 | Satisfaisant |

`new` est un alias de `new_with_tags` et n’inclut pas le neuf sans étiquette. Pour obtenir les deux états, utilise `condition=new,new_without_tags` ou `condition=6,1`. `condition=very_good,good` sélectionne les deux états en un appel. `/price-stats` calcule alors ses statistiques sur l’échantillon commun, sans avoir à combiner deux médianes. Les alias et les doublons sont normalisés ; une valeur inconnue ou une virgule finale renvoie HTTP 422.

Les paramètres inconnus sont refusés sur `/search` et `/price-stats` avec HTTP 422. Par exemple, `color` et `material` ne sont pas des filtres disponibles. `domain=fr` peut retourner des annonces de vendeurs situés dans d’autres pays du marché connecté.

### Obtenir les ID de marque, catégorie et taille

Utilise `/brands` pour chercher une marque par début du nom et `/catalogs` pour retrouver une catégorie par mots ou rayon parent. `/sizes` liste les tailles communes d’une catégorie. Ces endpoints évitent d’ouvrir une fiche uniquement pour obtenir un ID.

Une fiche `/item` reste une autre source : `brand_id` se réutilise dans `brand`, et un ID de `category_ids` se réutilise dans `catalog`. `category_ids` et `categories` vont du rayon le plus général à la catégorie la plus précise : le dernier ID correspond à la catégorie exacte. Ces champs peuvent être absents si Vinted ne les affiche pas.

Vérifie le nom associé à `brand_id` : Nike (`53`) et Nike Air (`5977`) sont deux marques distinctes dans Vinted. Reprendre l’ID de la fiche limite les résultats à cette marque exacte, pas à toute sa famille commerciale. `brand_id=1` correspond au cas sans marque ; le champ `brand` est omis si le nom est vide.

La fiche et `raw` ne fournissent actuellement pas de `size_id`. Les correspondances ci-dessous ont été vérifiées sur les filtres publics Vinted les 14 et 15 novembre 2026 ; utilise la ligne correspondant au rayon de l’annonce.

| Rayon | Valeurs du paramètre `size` |
|---|---|
| Vêtements homme | XS : `206`, S : `207`, M : `208`, L : `209`, XL : `210`, XXL : `211`, XXXL : `212` |
| Vêtements femme | XS / EU 34 : `2`, S / EU 36 : `3`, M / EU 38 : `4`, L / EU 40 : `5`, XL / EU 42 : `6`, XXL / EU 44 : `7` |
| Chaussures homme | 38 : `776`, 39 : `778`, 40 : `780`, 41 : `782`, 41,5 : `783`, 42 : `784`, 42,5 : `785`, 43 : `786`, 43,5 : `787`, 44 : `788`, 44,5 : `789`, 45 : `790`, 46 : `792`, 47 : `794` |
| Chaussures femme | 35 : `55`, 36 : `56`, 37 : `57`, 38 : `58`, 39 : `59`, 40 : `60`, 41 : `61`, 42 : `62` |

Ces ID ne sont pas interchangeables entre rayons. Par exemple, `size=208` avec le rayon Femmes (`catalog=1904`) est incompatible et renvoie HTTP 422 avec `code: "unconfirmed_filters"`. Hors de ce tableau, l’ID peut se récupérer dans `size_ids[]` de l’URL d’un catalogue filtré sur le site Vinted. Si l’ID n’est pas connu, omets `size` et utilise les libellés de taille retournés dans les annonces.

Marque courante vérifiée : Carhartt correspond à `brand=362`. Pour d’autres marques, utilise `/brands` ou récupère `brand_id` depuis une fiche.

| Catégorie de départ | Valeur de `catalog` |
|---|---|
| Hommes | `5` |
| Vêtements homme | `2050` |
| Manteaux et vestes homme | `1206` |
| Femmes | `1904` |
| Chaussures homme | `1231` |
| Baskets homme | `1242` |
| Chaussures femme | `16` |

Un même modèle peut être classé différemment selon les vendeurs. Si la catégorie exacte est trop restrictive, utilise un ID parent de `category_ids` ou plusieurs ID séparés par des virgules.

Dans l’exemple `/price-stats` ci-dessous, `catalog=1206` cible la catégorie parente « Hommes > Vêtements > Manteaux et vestes », plutôt qu’une seule sous-catégorie de veste.

Exemple :

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/search' \
  --data-urlencode 'query=nike air max' \
  --data-urlencode 'domain=fr' \
  --data-urlencode 'price_max=60' \
  --data-urlencode 'per_page=5'
```

Structure d’une réponse (exemple fictif) :

```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "id": 123456,
        "title": "Nike Air Max",
        "brand": "Nike",
        "size": "42",
        "condition": "Très bon état",
        "price": 45.0,
        "currency": "EUR",
        "total_item_price": 48.5,
        "favorite_count": 7,
        "url": "https://www.vinted.fr/items/123456-nike-air-max"
      }
    ],
    "source": "public_catalog",
    "observed_at": "2026-11-14T10:00:00+00:00",
    "pagination": {
      "page": 1,
      "per_page": 5,
      "count": 1,
      "page_count_observed": 1,
      "has_next_page": false
    }
  }
}
```

`per_page` limite la réponse du connecteur ; Vinted fixe la taille des pages de son catalogue. `page_count_observed` indique le nombre d’annonces lisibles sur la page après filtrage. Pour voir toute la page, utilise `per_page=96`. `has_next_page` indique si Vinted propose une page suivante.

`match_terms` est appliqué après récupération de la seule page demandée, avant la limite `per_page`. Il resserre la recherche Vinted, qui peut inclure des articles seulement partiellement liés au texte saisi. Par exemple, deux résultats avec `match_terms=detroit j97` et `has_next_page=true` signifient deux résultats sur cette page, pas deux résultats dans tout le catalogue. Une page peut même retourner `items: []` avec une page suivante disponible. Pour continuer, incrémente `page` en conservant les mêmes filtres ; `per_page=96` évite de tronquer les résultats retenus de chaque page.

La correspondance porte sur des mots entiers, sans recherche de préfixe ni fusion de mots : `match_terms=airmax` ne retient pas « Air Max », et `match_terms=det` ne retient pas « Detroit ». Utilise respectivement `match_terms=air max` et `match_terms=detroit`.

`exclude_terms` est également appliqué sur cette page avant la limite `per_page` : il retire l’annonce si au moins un des mots figure dans le titre ou la marque. Il ignore la casse et les accents et compare des mots entiers ; `exclude_terms=style,estilo` écarte « Detroit Style » mais pas « Detroit Lifestyle ». Ce sont des mots à exclure, pas une expression : `exclude_terms=detroit style` retirerait aussi tout titre contenant simplement « Detroit ». Il se combine avec `match_terms` et fonctionne aussi dans `/price-stats`.

`size_label` résout une taille commune selon la catégorie : `catalog=1206&size_label=M` donne `size=208`, tandis que `catalog=4&size_label=M` donne `size=4`. Pour les chaussures, les pointures sont européennes. Pour les vêtements femme, les valeurs numériques du tableau sont des tailles EU. `resolved_filters.size` indique l’ID utilisé. Une taille inconnue, un rayon trop général comme `catalog=5`, ou des catégories relevant de systèmes de tailles différents renvoient HTTP 422 (`unresolved_size`) ; le connecteur ne devine pas. Les ID explicites dans `size` restent disponibles pour les autres tailles.

`data.warnings`, lorsqu’il est présent, est une liste de messages expliquant les annonces écartées ou une option indisponible. Par exemple, « 94 annonces écartées : termes du modèle absents du titre ou de la marque. » concerne uniquement la page récupérée.

`observed_at` est l’heure de récupération, conservée quand la réponse vient du cache (120 s par défaut). `favorite_count` est le nombre de favoris affiché par Vinted ; son absence signifie qu’aucun nombre n’a été observé. Une recherche sans résultat confirmé retourne `items: []` avec `ok: true`. Un format de page illisible ou un filtre non confirmé produit une erreur.

Les domaines FR, DE, IT et ES peuvent partager des annonces et afficher des libellés traduits. Changer `domain` ne garantit donc pas un autre échantillon ; il n’est pas nécessaire de relancer systématiquement la même recherche sur chaque domaine. Pour filtrer un état, utilise les valeurs documentées de `condition` plutôt que le libellé localisé d’une annonce.

## Prix, frais et livraison (important)

**Affiche toujours `final_price` a l'utilisateur, pas `price`.** `price` est le prix de l'article fixe par le vendeur : il n'inclut NI la protection acheteur NI la livraison.

| Champ | Ou le trouver | Sens |
|---|---|---|
| `final_price` | `/item` ; `/search` avec `include_delivery=true` | **Prix final a afficher** : `total_item_price + shipping_price` (article + protection acheteur + livraison). Absent tant que la livraison n'est pas connue. |
| `final_price_note` | idem | Present quand le port est un tarif « a partir de » : le prix final peut varier selon le mode de livraison. |
| `total_item_price` | `/search`, `/item` | `price` + protection acheteur. **Hors livraison.** |
| `shipping_price` / `shipping_text` | `/item` ; `/search` avec `include_delivery=true` | Port public de la fiche ; peut etre « a partir de ». |
| `price` | `/search`, `/item` | Prix de l'article. Sert a `price_min` / `price_max` et a `/price-stats`. |

- **Pour afficher des prix finaux depuis une recherche, appelle `/search` avec `include_delivery=true`** : le serveur lit en parallele la fiche des 10 premieres annonces (2 a 5 s au total ; demande `per_page` <= 10, chaque fiche coute environ 250 Ko) et ajoute `shipping_price` et `final_price`. Sans ce parametre, `/search` ne connait pas la livraison et seuls `price` et `total_item_price` sont fournis.
- Exemple : `price: 150`, `total_item_price: 158.2`, `shipping_price: 22.3` -> `final_price: 180.5`.
- Presente la decomposition : `150 EUR article + 8,20 EUR protection + 22,30 EUR livraison = 180,50 EUR`. Si `final_price_note` est present, precise que la livraison est « a partir de ».
- Si la livraison d'une annonce est introuvable, `final_price` est absent et un avertissement est ajoute : n'affiche alors pas `total_item_price` comme prix final, appelle `/item/{id}`.
- `price_min` / `price_max` et `/price-stats` portent sur `price` (prix article), pas sur `final_price`. Si le budget de l'utilisateur est un cout final, filtre toi-meme sur `final_price`.

## GET /brands

Recherche les ID de marques par début du nom dans l’annuaire public Vinted, sans ouvrir d’annonce. `query` est obligatoire (1 à 80 caractères), `limit` va de 1 à 50 (20 par défaut), et `domain` reprend les marchés de `/search`.

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/brands' \
  --data-urlencode 'query=nike' \
  --data-urlencode 'limit=10'
```

`data.brands` contient des objets `id`, `name`, `url`. Les correspondances exactes arrivent en premier, puis les noms sont triés alphabétiquement ; Nike et Nike Air conservent leurs ID distincts. La recherche ignore la casse et les accents, mais porte sur le début du nom (`match: "prefix"`) : pour Ralph Lauren, utilise `query=ralph`, pas seulement `lauren`.

`count` indique le nombre de résultats retournés, `has_more` signale que `limit` a tronqué la liste, `source` vaut `public_brand_directory` et `observed_at` date la lecture de l’annuaire. Celui-ci présente les marques répertoriées publiquement, pas nécessairement tous les noms saisis par les vendeurs. Une liste vide signifie aucune correspondance dans cette source ; une page illisible renvoie une erreur.

## GET /catalogs

Recherche les catégories publiques et leur hiérarchie. `query` accepte des mots dans le nom ou le chemin (80 caractères maximum), `parent_id` limite aux descendants d’une catégorie, `limit` va de 1 à 50 (20 par défaut), et `domain` est facultatif. Sans `query` ni `parent_id`, la réponse contient les rayons racines.

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/catalogs' \
  --data-urlencode 'query=vestes' \
  --data-urlencode 'parent_id=5'
```

`data.catalogs` contient `id`, `name`, `parent_id` et `path` (liste des libellés du rayon à la catégorie). L’ID se réutilise dans `catalog` pour `/search` et `/price-stats`. La réponse contient aussi `count`, `has_more`, `source: "public_catalog_tree"` et `observed_at`. Une catégorie parente inconnue renvoie HTTP 422.

## GET /sizes

Liste ou résout les tailles communes vérifiées d’une catégorie. `catalog` est obligatoire et accepte un seul ID de catégorie de vêtements ou chaussures homme ou femme. `query`, facultatif, est une taille exacte comme `M`, `42,5` ou `EU 42` ; sans `query`, toutes les tailles communes prises en charge pour ce rayon sont retournées. `domain` est facultatif.

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/sizes' \
  --data-urlencode 'catalog=1206' \
  --data-urlencode 'query=M'
```

`data.sizes` contient `id` et `label` ; `catalog`, `path` et `group_id` indiquent le contexte de résolution. `coverage: "common_sizes"` et `source: "verified_reference"` précisent que cette table n’est pas l’intégralité des tailles Vinted. `reference_checked_at` date la vérification de ces correspondances, et `taxonomy_observed_at` date la lecture de la hiérarchie de catégories. Une taille hors table renvoie `sizes: []` ; un rayon ambigu ou non pris en charge renvoie HTTP 422 (`unresolved_size`).

Pour éviter cet appel séparé, `/search` et `/price-stats` acceptent directement `size_label=M` avec la catégorie appropriée. Les références de marques et catégories sont mises en cache une heure par défaut ; les résultats d’annonces conservent leur cache court de 20 secondes.

## GET /item et GET /item/{item_id}

Deux moyens d’obtenir une fiche :

- `GET /item?url=<lien>` : lien HTTPS d’une annonce sur Vinted FR, DE, IT ou ES. Le marché est déduit du lien.
- `GET /item/{item_id}` : ID numérique de l’annonce, avec `domain` facultatif.

### Autres liens Vinted

Le paramètre `url` de `/item` accepte uniquement les liens d’annonces sur les domaines FR, DE, IT et ES. Pour un lien d’annonce sur un autre domaine comme `vinted.be` ou `vinted.com`, extrais l’ID numérique de `/items/{id}-…` et essaie `/item/{id}?domain=fr`. Cela fonctionne seulement si l’annonce est accessible sur ce marché ; un ID issu d’un marché distinct peut rester introuvable. Le domaine d’origine n’est pas ajouté aux domaines pris en charge.

Un lien de catalogue sert à construire un appel `/search`, selon la correspondance suivante. Décode ses paramètres d’URL et regroupe les valeurs répétées en listes séparées par des virgules.

| Paramètre de l’URL Vinted | Paramètre de `/search` |
|---|---|
| `search_text` | `query` |
| `brand_ids[]` | `brand` |
| `catalog[]` | `catalog` |
| `size_ids[]` | `size` |
| `status_ids[]` | `condition` |
| `price_from`, `price_to` | `price_min`, `price_max` |
| `order`, `page` | `order`, `page` ; les tris Vinted comme `newest_first` sont acceptés |

Si la catégorie est dans le chemin `/catalog/1231-…`, son ID est `1231`. Sélectionne `domain` d’après le domaine FR, DE, IT ou ES du lien, et n’envoie pas les paramètres de suivi comme filtres. Un lien de profil `/member/…` ne correspond à aucun endpoint de cette API : son ID n’est pas un ID d’annonce.

### Options et exemples de fiche

Les deux endpoints acceptent `include_photo` et `include_seller` (`false` par défaut). La variante par ID accepte aussi `raw` (`false` par défaut).

Les paramètres inconnus sont aussi refusés sur les deux endpoints de fiche : `raw=true` sur `/item?url=…` renvoie HTTP 422. Pour le diagnostic brut, utilise `/item/{item_id}?raw=true`.

`raw=true` est réservé au diagnostic : il ajoute toutes les données intermédiaires de la fiche, y compris les photos et le vendeur lorsqu’ils sont présents, même si `include_photo` et `include_seller` sont à `false`. Ces données recoupent les champs normalisés et alourdissent la réponse.

Exemple avec un lien :

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/item' \
  --data-urlencode 'url=https://www.vinted.fr/items/123456-nike-air-max' \
  --data-urlencode 'include_photo=true' \
  --data-urlencode 'include_seller=true'
```

Exemple avec un ID :

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/item/123456' \
  --data-urlencode 'domain=fr'
```

`data` contient `item`, `source: "item_page"`, `details_available: true` et `observed_at`.

Champs de `item`, selon leur disponibilité :

```text
id, title, brand, brand_id, size, condition, description,
category, category_leaf, categories, category_ids, color,
price, currency, total_item_price, shipping_price, shipping_text,
favorite_count, upload_date, availability, status_schema,
service_fee_included, url
```

`include_photo=true` ajoute `photo` et jusqu’à 12 URL dans `photos`. `include_seller=true` peut ajouter :

```text
seller.id, seller.login, seller.profile_url, seller.business,
seller.location, seller.last_seen, seller.rating
```

`price` est le prix de l’article. `total_item_price` est le montant affiché avec protection, hors livraison. `shipping_price` et `shipping_text` reprennent le port public, qui peut être un tarif « à partir de ». `upload_date` reprend le libellé de date affiché par Vinted. Une fiche introuvable ou retirée retourne HTTP 404 (`item_not_found`).

`availability` reprend la valeur publiée par Vinted, par exemple `InStock` ou son URL Schema.org. L’API n’en déduit pas un statut « vendu » ou « réservé » si Vinted ne le publie pas ; un 404 ne prouve pas une vente. `service_fee_included` indique si la mention de protection incluse est affichée sur la fiche, pas si la livraison est incluse. `seller.rating`, si présent, est une note sur 5. La date de mise en ligne n’est pas disponible dans `/search` ; `observed_at` est la date de lecture par le connecteur, pas la date de publication.

## GET /price-stats

Statistiques sur les prix affichés des annonces du catalogue.

Par défaut, l’échantillon provient de la première page du catalogue : au plus les 96 annonces les plus récentes (`order=newest`), et moins si certains filtres, `match_terms` ou `exclude_terms` en écartent. `pages=2` ou `pages=3` réunit les pages suivantes, jusqu’à la limite demandée ou la fin du catalogue. Un autre tri modifie cet échantillon.

Accepte les filtres de `/search` de `query` à `domain`, avec :

| Paramètre | Description | Défaut |
|---|---|---|
| `per_page` | Nombre maximum d’annonces retenues par page, de 1 à 96. | 96 |
| `pages` | Nombre maximal de pages à réunir, de 1 à 3, avec dédoublonnage par ID. | 1 |
| `include_comparables` | Ajoute jusqu’à cinq annonces de l’échantillon. | `false` |

Cet endpoint ne prend pas `page`, `include_photo`, `include_seller` ou `raw`.

```bash
curl -sS --connect-timeout 5 --max-time 30 \
  -H 'Accept: application/json' \
  -H 'X-API-Key: <API_KEY>' \
  -G 'https://<hôte-vinted>/price-stats' \
  --data-urlencode 'query=detroit' \
  --data-urlencode 'brand=362' \
  --data-urlencode 'catalog=1206' \
  --data-urlencode 'match_terms=detroit' \
  --data-urlencode 'exclude_terms=style,estilo' \
  --data-urlencode 'condition=very_good,good' \
  --data-urlencode 'domain=fr' \
  --data-urlencode 'per_page=96' \
  --data-urlencode 'include_comparables=true'
```

Champs de `data` :

```text
count, min, max, median, q1, q3, currency, sample_size,
price_basis, observed_at, observed_until, pages_requested,
pages_fetched, order, comparables, warnings, resolved_filters
```

`count` compte les prix utilisables ; `sample_size` compte les annonces. `q1` et `q3` sont les quartiles, disponibles à partir de quatre prix. `price_basis: "active_asking_prices"` indique des prix demandés sur des annonces actives, hors protection et port, pas des ventes conclues. `comparables` est vide si l’option n’est pas activée. `warnings` précise les limites de l’échantillon, notamment les filtres de prix et le tri appliqués.

Avec plusieurs pages, les statistiques sont recalculées sur toutes les annonces distinctes réunies, jusqu’à 288 avec `pages=3&per_page=96`. Un doublon garde la première occurrence rencontrée. Une page vide après filtrage n’arrête pas la collecte si Vinted propose une page suivante. `pages_requested` indique la limite demandée et `pages_fetched` le nombre de pages effectivement récupérées. `observed_at` est la date de lecture la plus ancienne ; `observed_until`, présent quand plusieurs pages ont été récupérées, est la plus récente. Ces dates peuvent provenir du cache.

Si l’échantillon est trop petit, conserve `query` et les filtres, puis réessaie avec `pages=2` ou `pages=3`. Au-delà, parcours `/search` avec `page` et déduplique par `id` avant de recalculer les statistiques ; il ne faut pas moyenner les médianes de plusieurs échantillons. Le délai maximal est partagé par toute la collecte : une erreur ou un dépassement de délai renvoie une erreur, pas des statistiques partielles présentées comme complètes.

`comparables` est une sélection déterministe d’annonces triées par prix : première annonce, positions proches de 25 %, 50 % et 75 %, puis dernière annonce, sans doublon de position. Les prix extrêmes sont donc inclus ; les autres prix ne sont pas forcément égaux à `q1`, `median` et `q3`, qui peuvent être calculés par interpolation entre deux annonces.

### Fourchette de prix

1. Si un lien d’annonce est fourni, ouvre `/item` pour récupérer ses caractéristiques et ses ID. Sinon, `/brands` et `/catalogs` permettent de trouver les ID directement.
2. Si une vérification d’annonces est utile, appelle `/search` avec le texte du modèle et ces ID. Pour une catégorie issue de `category_ids`, le dernier ID cible la catégorie exacte ; utilise un parent si le modèle peut être rangé dans plusieurs sous-catégories.
3. Appelle `/price-stats` en conservant `query` avec le nom du modèle, en ajoutant les ID dans `brand` et `catalog`, puis `match_terms` pour écarter les titres hors sujet, et éventuellement `condition`. Ajoute `include_comparables=true` pour obtenir les annonces illustrant la distribution.

`query` cherche les annonces en amont ; `match_terms` ne remplace pas cette recherche. Sans `query`, les ID de marque et catégorie récupèrent leurs annonces les plus récentes, et `match_terms` peut écarter la majeure partie de cette page avant le calcul des statistiques.

Un simple `query` peut correspondre à des mots-clés dans les descriptions, même si le titre est hors sujet. Trier ces résultats par `price_low` peut donc placer des articles sans rapport en premier. Les ID de marque et catégorie resserrent la recherche ; `match_terms` filtre ensuite les titres et marques sur la page récupérée. Un échantillon vide après ce filtrage ne signifie pas que l’article n’existe pas sur les pages suivantes.

## Limites de Vinted à connaître

- **Plafond de 10 pages par recherche (960 annonces)** : Vinted ne sert jamais au-delà de la page 10 d'une même recherche, quel que soit `per_page`. `page=11` renvoie une erreur `page_limit` (422), et sur la page 10 `has_next_page` vaut `false` avec un avertissement « Plafond Vinted atteint », même s'il existe d'autres annonces. Pour les atteindre, **découpe la recherche** : par marque (`brand`, IDs via `/brands`), par catégorie (`catalog`, sous-catégories via `/catalogs`), par taille ou par état (`condition`).
- **Budget et plafond** : par défaut `price_min` / `price_max` sont filtrés localement sur la page lue (la page de 96 annonces est lue entière, puis filtrée) : une page peut donc contenir moins de `per_page` annonces, et le plafond de 960 s'applique avant le filtre de prix. Pour qu'une tranche de prix étroite ne soit pas coupée par le plafond, ajoute `price_server=true` : le budget est alors envoyé à Vinted (ce qui change la clé de cache), et tu peux découper une grosse recherche **par tranche de prix** (ex. 15-30, 30-45, 45-60).
- **`seller.location` est toujours absent** pour les particuliers : Vinted ne publie pas la localisation d'un particulier sur la page publique. Ne compte pas dessus pour distinguer France et étranger ; la langue de l'annonce, la devise et la grille de livraison (`shipping_price`) donnent des indices.
- **`shipping_price` absent n'est pas une erreur** : Vinted n'affiche aucun port pour cette annonce (livraison non proposée vers le pays du site consulté, gabarit hors des transporteurs couverts, annonce d'un autre pays). Dans ce cas `final_price` est absent aussi : ne présente pas l'annonce comme livrable. Avec `include_delivery=true`, un avertissement compte ces annonces.
- **Le port dépend du site consulté** (`domain`) : sur `domain=fr`, le port affiché suit la grille française (ex. 10,49 € / 22,30 €) ou européenne (ex. 16,09 € à 30,39 €) ; sur `domain=de`, `it` ou `es` il s'agit du port affiché sur ce site, pas forcément celui d'une livraison vers la France. Pour le coût de livraison en France, lis la fiche avec `domain=fr`.

## Cache, fraîcheur et économie de bande passante

- **Filtre de prix local** : `price_min` / `price_max` ne sont pas envoyés à Vinted. Le serveur lit la page du catalogue (jusqu’à 96 annonces) puis filtre le prix lui-même. Changer de budget sur la même recherche ne coûte donc aucune nouvelle requête. Si le filtre retire beaucoup d’annonces, l’avertissement `Annonces hors budget retirées.` apparaît ; pour en voir plus, demande `page=2`, seulement si la page 1 ne suffit pas.
- **Cache de 120 s** : Vinted garde lui-même une recherche environ 120 s, quelle que soit l’IP. Le serveur sert donc la même recherche depuis son cache pendant 120 s (`observed_at` reste l’heure de récupération). Ne relance pas la même recherche pour « rafraîchir » : tu obtiendrais la même page. Si tu as vraiment besoin d’annonces plus récentes dans ces 2 minutes, ajoute `fresh=true` (une seule fois, pas en boucle).
- **Fiches** : `/item` n’est téléchargé que si tu l’appelles (ou avec `include_delivery=true`), puis gardé en cache 15 min par identifiant. Une annonce en 404 est mémorisée comme disparue : les appels suivants répondent 404 tout de suite, sans requête à Vinted.
- **Coût** : une page de recherche pèse environ 550 Ko et une fiche environ 340 Ko (HTML compressé). Évite les appels inutiles, surtout `include_delivery=true` sur beaucoup d’annonces.

## Erreurs et état du service

| HTTP | Codes possibles | Signification |
|---|---|---|
| 401 | `invalid_api_key` | Clé manquante ou invalide. |
| 404 | `item_not_found` | Annonce introuvable ou retirée. |
| 422 | `page_limit`, `invalid_parameter`, `invalid_filter`, `invalid_domain`, `invalid_item_url`, `unconfirmed_filters`, `unresolved_size` | Paramètres non acceptés, taille commune inconnue ou ambiguë, ou filtres non confirmés par Vinted. |
| 502 | `upstream_format` | Réponse Vinted illisible. |
| 503 | `rate_limited`, `upstream_access`, `upstream_unavailable`, `busy`, `unavailable` | Accès Vinted ou service temporairement indisponible. |
| 504 | `upstream_timeout` | Délai de réponse dépassé. |
| 500 | `internal_error` | Erreur interne. |

Quand `retry_after` est présent, il indique le délai en secondes avant un nouvel essai ; la réponse HTTP fournit aussi `Retry-After`.

Les erreurs produites par l’API suivent le format JSON ci-dessus. Le proxy ou le tunnel HTTPS peut toutefois remplacer une réponse 5xx par du texte ou du HTML, par exemple `error code: 502`. Dans ce cas, relève le statut HTTP sans tenter de lire ce corps comme du JSON ni d’en déduire le code d’erreur applicatif. `/health` fournit un diagnostic global du service, mais son `last_error` peut provenir d’un autre appel et n’est pas un identifiant de cette requête.

Si Vinted répond 401/403 à l’IP du serveur, celui-ci bascule automatiquement sur le proxy résidentiel pendant `VINTED_PROXY_COOLDOWN` secondes (600 par défaut), puis retente en direct ; l’appelant n’a rien à faire.

**Appels en parallèle autorisés** : le serveur répartit les requêtes sur 50 IP résidentielles et règle lui-même le rythme de chaque IP. Tu n'as aucun délai à respecter entre deux appels, mais **le serveur ne télécharge que 10 pages Vinted à la fois** (le débit total est d'environ 2 Mo/s, soit 3 à 4 pages de 550 Ko par seconde) : au-delà de 10 appels simultanés, les suivants font la queue. Lance donc **10 appels simultanés au maximum** ; 40 appels d'un coup prennent environ 10 à 14 s, mais aucun n'échoue. Les fiches sont plus légères et passent plus vite que les recherches. Un appel prend en général 1 à 3 s ; deux appels identiques simultanés ne coûtent qu'une requête à Vinted, et la réponse est ensuite servie par le cache. Si `rate_limited` est renvoyé, suspends les appels pendant `retry_after` secondes avant de réessayer.

`GET /health` est accessible sans clé et retourne l’état local du processus, avec `started`, `last_success_at`, `last_error` et `traffic` (requêtes envoyées à Vinted, octets reçus, réponses non compressées, changements de ligne proxy). Il ne déclenche pas d’appel à Vinted.
