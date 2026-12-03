# Claude Connect

APIs FastAPI auto-hebergees pour exposer des services web a des assistants LLM (Claude, etc.) via HTTP JSON compact.

Chaque connecteur tourne en service independant. Une cle API commune protege tous les endpoints.

## Services

| Service | Port | Dossier | Doc LLM |
|---------|------|---------|---------|
| Vinted | 8091 | [`vinted/`](vinted/) | [`LLM_VINTED_USAGE.md`](LLM_VINTED_USAGE.md) |
| Leboncoin | 8092 | [`leboncoin/`](leboncoin/) | [`LLM_LEBONCOIN_USAGE.md`](LLM_LEBONCOIN_USAGE.md) |
| EcoleDirecte | 8093 | [`ecoledirecte/`](ecoledirecte/) | [`LLM_ECOLEDIRECTE_USAGE.md`](LLM_ECOLEDIRECTE_USAGE.md) |
| La Centrale | 8094 | [`lacentrale/`](lacentrale/) | [`LLM_CENTRALE_USAGE.md`](LLM_CENTRALE_USAGE.md) |
| YouTube | 8095 | [`youtube/`](youtube/) | [`LLM_YOUTUBE_USAGE.md`](LLM_YOUTUBE_USAGE.md) |
| GitHub | 8096 | [`github/`](github/) | [`LLM_GITHUB_USAGE.md`](LLM_GITHUB_USAGE.md) |
| Uber Eats | 8097 | [`ubereats/`](ubereats/) | [`LLM_UBEREATS_USAGE.md`](LLM_UBEREATS_USAGE.md) + [`REFERENCE`](LLM_UBEREATS_REFERENCE.md) |

ÉcoleDirecte exige Python 3.14 : voir son [guide d'installation et de diagnostic](ecoledirecte/README.md), notamment la validation d'une nouvelle IP par e-mail et la différence entre `/health` et `/ready`.

## Demarrage rapide

```bash
git clone https://github.com/Antoninnnnnnnn/claude-connect.git
cd claude-connect
cp .env.example .env
# editer .env : definir API_KEY et les variables utiles
```

Lancer un service (exemple Vinted) :

```bash
cd vinted
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
set -a && source ../.env && set +a
uvicorn app.main:app --host 0.0.0.0 --port 8091
```

OpenAPI : `http://127.0.0.1:8091/docs`

## Configuration

Fichier commun a la racine : `.env` (voir `.env.example`).

Chaque service ecoute en loopback (`127.0.0.1`) par defaut : seul le reverse proxy local doit les joindre. Surcharger avec `<SERVICE>_HOST` si besoin.

Authentification sur tous les endpoints proteges :

```http
X-API-Key: <API_KEY>
```

Ne jamais committer `.env`, les cookies de session, ni les reponses QCM EcoleDirecte.

## Exposer a Claude.ai

1. Heberger les APIs sur un VPS (systemd ou process manager).
2. Exposer chaque service en HTTPS, au choix :
   - **Cloudflare Tunnel** (domaine sur Cloudflare) : aucun port ouvert, pas de certificat a gerer, un sous-domaine par service — voir [`deploy/cloudflared.example.yml`](deploy/cloudflared.example.yml).
   - **nginx** avec certificats — voir [`deploy/nginx.example.conf`](deploy/nginx.example.conf).
3. Donner a l'assistant le fichier `LLM_*_USAGE.md` correspondant (instructions curl, parametres, regles de contexte).

Les docs `LLM_*_USAGE.md` du repo sont des modeles generiques (`<API_KEY>`, `127.0.0.1`). Pour un deploiement perso avec domaine et cle reelles, copier vers `*.local.md` (fichiers ignores par git).

## Exemples curl

Vinted :

```bash
curl -H "X-API-Key: $API_KEY" \
  "http://127.0.0.1:8091/search?query=nike&price_max=30&domain=fr&per_page=5"
```

Leboncoin :

```bash
curl -H "X-API-Key: $API_KEY" \
  "http://127.0.0.1:8092/search?text=nike&category=sneakers&price_max=80&sort=newest&limit=5"
```

La Centrale :

```bash
curl -H "X-API-Key: $API_KEY" \
  "http://127.0.0.1:8094/search?make=RENAULT&model=ZOE&price_max=8000&zip=27000&distance_km=5&limit=5"
```

Uber Eats (adresse obligatoire) :

```bash
curl -H "X-API-Key: $API_KEY" -G "http://127.0.0.1:8097/search" \
  --data-urlencode "query=sushi" --data-urlencode "address=10 rue de Rivoli, Paris" --data-urlencode "limit=5"
```

YouTube (sous-titres) :

```bash
curl -H "X-API-Key: $API_KEY" -G "http://127.0.0.1:8095/transcript" \
  --data-urlencode "video=https://www.youtube.com/watch?v=aircAruvnKk" \
  --data-urlencode "lang=fr,en"
```

## Reponses compactes

Par defaut, chaque API renvoie un JSON minimal pour limiter le contexte LLM. Les champs enrichis (images, vendeur, raw upstream) sont opt-in via des query params (`include_photo`, `include_image`, `raw`, etc.) — voir la doc de chaque service.

## Systemd

Exemples de unites utilisateur dans chaque sous-dossier (`*.service.example`). Adapter les chemins absolus avant installation, puis :

```bash
cp vinted/vinted-api.service.example ~/.config/systemd/user/vinted-api.service
systemctl --user daemon-reload
systemctl --user enable --now vinted-api
```

## La Centrale : navigateur pour DataDome

Le HTML de `www.lacentrale.fr` (description, vendeur) exige une clearance DataDome frappee par un vrai navigateur. Elle vit dans un virtualenv separe :

```bash
python3 -m venv .venv-browser
.venv-browser/bin/pip install -r lacentrale/requirements-browser.txt
.venv-browser/bin/python -m camoufox fetch
```

Le telechargement du navigateur demande environ 1,5 Go d'espace disque libre. Sans lui, la recherche et les fiches JSON fonctionnent, mais les descriptions sont indisponibles.

## Tests

Chaque service a ses tests dans son propre virtualenv. Lanceur unique :

```bash
scripts/run_tests.sh
```

Pour un seul connecteur, avec vérification de l'accès réel :

```bash
scripts/run_tests.sh --service ecoledirecte --live
```

Deux niveaux, pour deux modes de panne differents :

- **Tests unitaires** (`<service>/tests/`) : hors reseau, rapides. Ils figent notre
  parsing sur des fixtures et attrapent nos regressions. Notamment le contournement
  `_sanitize_payload` de Leboncoin, les parseurs HTML/JS de La Centrale, le scraping
  de fiche Vinted, et le backoff de login EcoleDirecte.
- **Canaris de contrat** (`tests_live/`) : opt-in, ils interrogent les vrais services.
  Ce sont eux qui detectent un changement de site, cas que les fixtures ne peuvent
  pas voir puisque le parseur continue de renvoyer `None` sans erreur.

```bash
scripts/run_tests.sh --live
```

Les canaris exigent les services demarres et le `.env` reel. Un echec de canari
signale une indisponibilite, une session refusee ou un contrat qui a change :
les erreurs 5xx font echouer les controles au lieu d'etre ignorees. Lire
l'assertion et l'etat du service avant de corriger son parseur.

## Licence

Usage personnel / auto-heberge. Les APIs interrogent des services tiers (Vinted, Leboncoin, La Centrale, EcoleDirecte, YouTube, Uber Eats) : respecter leurs conditions d'utilisation.

## Proxies et consommation

- `PROXY_POOL_FILE` (dans `.env`) pointe vers `proxies.local.txt` : une IP sticky par ligne (`host:port:user:pass` ou `user:pass@host:port`), fichier ignore par git. Uber Eats garde une meme IP (connexion chaude) pendant 40 appels puis passe a la plus reposee : voir [`ubereats/README.md`](ubereats/README.md). Vinted et Leboncoin prennent toujours l'IP la plus reposee, ne reutilisent jamais une IP avant `*_PROXY_LINE_GAP` secondes (20), mettent une IP au repos 5 min apres un 403/429, et jettent ses cookies a la fin de sa session sticky (29 min).
- Chaque requete amont (et chaque reponse servie par le cache) est journalisee dans `logs/traffic-AAAA-MM-JJ.jsonl`.
- Stats : `python3 traffic_stats.py` (24 h), `python3 traffic_stats.py 48h`, `today`, `7d`, `--svc vinted`, `--lines` pour le detail par IP.
- `GET /health` de chaque service donne aussi `traffic` (depuis le dernier redemarrage) et `proxy_pool` (IP utilisees, au repos).

