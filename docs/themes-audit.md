# Audit — Métadonnée `themes`/HVD par rapport au plan et aux conventions udata

Référence : `docs/themes-hvd-plan.md`. Portée audit : lecture seule, état du code au
03/12/2026 (Lots 1‑2 implémentés, Lots 3‑5 du plan non encore réalisés).

## Synthèse

La base du Lot 1 (module `udata/core/themes/`, catalogue, alignement) et du Lot 2
(persistance, API lecture/écriture v1/v2, formulaire backend) est **conforme** au plan
et aux conventions udata, avec une qualité de test bonne (41 tests green). Les écarts
se concentrent sur :

1. l'alignement INSPIRE→HVD utilise les **catégories racines** de `EU_HVD_CATEGORIES`
   (pas les concepts enfants demandés par le plan §4/§L4) — le test d'acceptation du
   plan (`c_e3f55603`) n'est pas satisfait par les données actuelles ;
2. **Lots 3‑5 non réalisés** (harvest `themes`/`tags_from_rdf`, export `dcat:theme`,
   helper `hvd_categories_for()`, indexation recherche) — le code actuel garde
   l'ancien comportement « tout dans `tags` » ;
3. plusieurs risques de consistance/dérive à corriger avant/durant le Lot 3‑4.

## Constats numérotés

### Critical

Aucun constat « Critique » sur l'implémentation des Lots 1‑2 : les règles du plan sont
respectées et couvertes par des tests green (URI obligatoire, normalisation des URIs
connues, label obligatoire pour les URIs inconnues, rejet des littéraux, déduplication).

### Major

**M1 — L'alignement INSPIRE→HVD pointe vers les catégories racines, pas les concepts enfants**
- `udata/core/themes/data/alignments/inspire-hvd.json` : 31 alignements vers **4 URIs racines**
  (`c_ac64a52d`, `c_b79e35eb`, `c_dd313021`, `c_e1da4e07`), cf. note du fichier
  (« HVD root categories currently identified… finer-grained child-concept URIs can be
  substituted »).
- **Le plan exige des concepts enfants** : §2 lignes 91‑92 (« 25 couples thème INSPIRE →
  concept HVD enfant », « URI HVD issues du RDF officiel »), §4 ligne 192 (test
  « dataset HVD + INSPIRE Géologie → `c_e3f55603` »), §5 point 3, §L4 ligne 157.
- **Conséquence** : le test d'acceptation du plan `c_e3f55603` n'est **pas** vérifiable par
  les données actuelles (grep : aucun `c_e3f55603` dans le dépôt). Le test existant
  (`test_inspire_hvd_alignment.py:18`) vérifie `ge → c_dd313021`, qui est la **racine**
  « Observation de la terre et environnement », pas le concept enfant attendu par le plan.
- **Risque** : L4 expose un `hvdCategory` moins précis que le profil européen (catégories
  racines acceptables, mais le plan demande mieux). À arbitrer : soit compléter les données
  avec les URIs enfants du RDF officiel, soit annoter explicitement la dérogation.
- **Recommandation** : reprendre le mapping depuis le RDF officiel `data.europa.eu` pour
  produire les URIs enfants avant L4 ; vérifier qu'aucun `closeMatch` n'apparaît dans le RDF.

**M2 — Lot 3 non réalisé : le harvest écrase toujours les `tags`, `themes` jamais peuplé**
- `udata/core/dataset/rdf.py:1032` : `dataset.tags = themes_from_rdf(d)` (ancienne fonction
  d'agrégation), aucune affectation de `dataset.themes`.
- `udata/core/dataservices/rdf.py:119` : idem.
- `udata/rdf.py:438-447` : `themes_from_rdf()` reste **l'ancienne** fonction qui renvoie une
  liste de **tags** (literal keywords + labels + `hvd`/`inspire`) — sous le **même nom** que
  la fonction cible du plan §3 (qui doit renvoyer des objets `Theme`). Conflit de nommage à
  régler obligatoirement avant tout travail.
- **Conséquence** : les objets moissonnés avec des `dcat:theme` URI restent sans `themes`
  structuré ; `dcatap:hvdCategory` n'est pas lu à l'import.
- **Recommandation (Lot 3)** : introduire `tags_from_rdf()` (keyword + littéraux + tags
  hvd/inspire), rebaptiser/transformer `themes_from_rdf()` en `→ list[Theme]` et le
  brancher sur `dataset.themes`/`dataservice.themes` ; lire `dcatap:hvdCategory` dans
  `extras["dcat"]["hvdCategory"]` ; conserver l'écrasement comme `tags`.

**M3 — Lot 4 non réalisé : pas d'export `dcat:theme`, pas de helper `hvd_categories_for()`**
- `udata/core/dataset/rdf.py:405-413` (`dataset_to_rdf`) : émet `applicableLegislation` et
  dérive `hvdCategory` depuis **les tags** (`TAG_TO_EU_HVD_CATEGORIES`), jamais depuis
  `dataset.themes` ; aucun `dcat:theme`/`DCAT.theme` n'est émis pour les URIs structurées.
- `udata/core/dataservices/rdf.py` (`dataservice_to_rdf`) : n'émet pas non plus `dcat:theme`.
- `hvd_aligned_category_uri()` (`udata/core/themes/helpers.py:161-169`) existe mais n'est
  **utilisée nulle part** hors de son test dédié — future brique de L4 prête mais isolée.
- **Recommandation (Lot 4)** : créer `hvd_categories_for(obj)` (tags explicit → inference
  INSPIRE → dedup), l'utiliser dans `dataset_to_rdf`, `ogc_service_to_rdf`,
  `dataservice_to_rdf` ; exporter `themes` en `dcat:theme` URIRef ; garder tags→keyword ;
  warning si HVD sans catégorie.

**M4 — Lot 5 non réalisé : recherche sans `themes`**
- `udata/core/dataset/search.py:133-189` (`serialize()`): le document indexé ne contient pas
  `themes` (seulement `topics`, `tags`, `extras`).
- `udata/core/dataset/search.py:48-72` et `udata/core/dataservices/search.py:80-90` :
  aucun filtre `themes` ; `parse_dataservice_filters` (`:40-69`) non plus.
- `udata_search_service/`: `entities.py` (Dataset : champs `topics`, pas `themes`),
  `services.py` (`filter_renames` ; pas de clé `themes`), `search_clients.py` (mapping
  `SearchableDataset` sans champ themes).
- **Recommandation (Lot 5)** : ajouter `themes.uri` (keyword) + `themes.label` (text) au
  document et au mapping externe ; ajouter un filtre `themes` (type `ModelTermsFilter`-like
  sur `Theme`) dans les 2 adapters (`dataset/search.py`, `dataservices/search.py`) sans
  toucher à `topics` ; mettre à jour les masques API v2 (les masques actuels **incluent déjà**
  `themes` : `dataset/api_fields.py:346` et `dataset/apiv2.py:57`).

### Minor

**m1 — Duplication de constantes INSPIRE (`rdf.py` vs `themes/constants.py`)**
- `udata/rdf.py:194-198` (`INSPIRE_GEMET_THEME_NAMESPACE`, `INSPIRE_GEMET_SCHEME_URIS`) vs
  `udata/core/themes/constants.py:12-17` (mêmes valeurs) avec un commentaire assumant la
  duplication pour éviter l'import circulaire.
- **Risque de dérive** : si un côté est modifié (ex. ajout d'une URI GEMET), l'autre
  restera silencieusement différent. À surveiller/commenter explicitement lors du Lot 3.

**m2 — `source` dupliqué côté modèle API (dérive entre `theme_fields` manuel et modèles générés)**
- `udata/core/dataset/api_fields.py:160-171` définit un modèle API « Theme » manuel
  (`theme_fields`) utilisé dans `dataset_fields` v1 et v2.
- En parallèle, `@generate_fields()` sur `Theme` (`models.py:28`) produit
  `Theme.__read_fields__`/`__write_fields__` qui, via la génération, découpe aussi
  `uri/label/scheme/source`.
- Deux représentations parallèles du même objet → risque de divergence (ex. ajout d'un
  champ par génération sans MAJ du modèle manuel, ou inversement).
- Vérifié : la conversion `EmbeddedDocument → Nested(Theme.*)` dans `api_fields.py`
  (branche `ListField` d'un `EmbeddedDocumentField`) fonctionne (tests dataservice green).

**m3 — `THEME_CATALOG_URL` : `None` par défaut ne prévs pas un warning clair si mal configuré**
- `udata/settings.py:603,799` : `THEME_CATALOG_URL = None` (défaut). `models.py:88-90` :
  si `None` → fallback embarqué sans log. Comportement voulu (cache-first, total function),
  mais en production un misconfig (URL absente alors qu'un catalogue est attendu) serait
  silencieux. **Nit** tant que le plan prévoit un référentiel optionnel.

**m4 — Fallback `themes.json` : pas de `scheme_label` normalisé stocké, label dict**
- `themes.json` : `label` et `scheme_label` sont des dict `{fr, en}` (conforme au format
  indicatif du plan §2), mais `Theme.label`/`Theme.scheme` sont stockés normalisés en
  string (via `get_theme_label`, `process_uri`), **la dénormalisation de `scheme_label`
  n'est pas stockée dans Theme** (modèle n'a que `uri,label,scheme,source`, conforme §2).
  Pas une violation, mais l'information `scheme_label` du catalogue est perdue à la
  normalisation, ce qui peut limiter un futur affichage UI (hors périmètre backend).

**m5 — `get_by_label` / alias GEMET : promesse du plan §2 (ligne 94) à activer**
- `ThemeCatalog.get_by_label()` (`models.py:121-132`) ne traite que `label` dict ; il
  ignore la clé `aliases` de `inspire-hvd.json` (non lue). Les GEMET/GeoNetwork qui
  n'utilisent pas directement `http://inspire.ec.europa.eu/theme/<code>` ne seront donc pas
  résolus par label. À brancher pendant le Lot 3 (avec alias FR/EN).

### Nit

**N1 — Ligne 38 `helpers.is_inspire_uri` exige `len(uri) > len(prefix)`, sans support du schéma GEMET**
- `udata/core/themes/helpers.py:36-38` : `is_inspire_uri` retourne False pour l'URI
  exacte `http://inspire.ec.europa.eu/theme` (bare namespace) alors que
  `ThemeCatalog.is_inspire` (`models.py:135-137`) l'admet. Incohérence mineure interne.

**N2 — `hvd_categories` racines « en dur » dans le JSON de mapping**
- `inspire-hvd.json` : la clé `hvd_categories` duplique le contenu de
  `udata/rdf.py:183-190` (`EU_HVD_CATEGORIES`). Deux sources de vérité pour les même URIs
  → risque de dérive silencieuse (cf. M1). Mutualiser lors du Lot 4.

**N3 — `test_theme_catalog.py`, `test_inspire_hvd_alignment.py` utilisent `PytestOnlyTestCase` sans isolation DB**
- Ces tests sont passés (16 + 5 + 5 green) mais reposent sur le fallback embarqué et le
  cache flasque ; en environnement CI avec cache réel, les tests `test_fetch_success_caches`
  etc. sont susceptibles d'interférer (dépendance d'état du cache). Réviser si flaky.

**N4 — `Site.themes = DictField()` (collision de nom)**
- `udata/core/site/models.py:43` : `themes` est déjà utilisé comme `DictField` pour le site
  — collision de nommage avec `Dataset.themes`/`Dataservice.themes`
  (`dataset/models.py:625`, `dataservices/models.py:282`), sans lien ni doc commune.
  Ajouter un commentaire croisé ou renommer pour écarter toute confusion lors d'un globale grep.

## Conformité globale (Lots 1‑2)

- Module, `Theme`, `ThemeCatalog` conforme (URI-first, cache court + long + fallback).
- `THEME_CATALOG_URL`/`THEME_CACHE_DURATION` présents (`settings.py:603,605,799,800`).
- Cache long key `theme-catalog-objects` (`constants.py:7`, `models.py:101,105`).
- Fallback embarqué daté (`themes.json` version 2026-11-inspire-gemet).
- Alignements 31 couples (plan : 25) — plus complet, à garder en phase avec M1.
- API : `theme_fields` (`api_fields.py:160`), `themes` dans `dataset_fields` v1 (:427),
  `DEFAULT_MASK` (:346), apiv2 `dataset_fields` (:133) et `DEFAULT_MASK_APIV2` (:57).
- Écriture : v1 dataset via `DatasetForm` (`dataset/api.py:350`, `forms.py:234` +
  `fields/fields.py:305-324` `ThemeField` → `themes_from_input`) ; dataservices via
  `Dataservice.__write_fields__` + `patch()` (`dataservices/api.py:161`,
  `udata/api_fields.py:1086-1090` `from_input` hook) — **les deux chemins vérifiés par tests**.

## Tests exécutés

```
uv run pytest udata/core/themes/tests/ -q            -> 16 + 14 (= 30)   green
uv run pytest "udata/tests/api/test_dataservices_api.py::DataserviceThemesAPITest" -q -p no:randomly
                                                     -> 5 passed
uv run pytest "udata/tests/api/test_datasets_api.py" -q -k theme -p no:randomly
                                                     -> 6 passed
(soit 41 tests green ; fuite d'isolation observée une fois — `email_1` duplicate key
user0@example.com — elle disparaît avec `-p no:randomly` ; à surveiller.)
```

## Plan d'action priorisé

1. **Lot 3 (harvest)** — commencer par **rebaptiser** `themes_from_rdf` en `tags_from_rdf`
   (`rdf.py:438`) puis introduire la nouvelle `themes_from_rdf() → list[Theme]` ; brancher
   `dataset.themes` (`dataset/rdf.py:1032`) et `dataservice.themes` (`dataservices/rdf.py:119`) ;
   lire `dcatap:hvdCategory` dans `extras`.
2. **Lot 4 (RDF)** — compléter `inspire-hvd.json` avec les URIs enfants (M1/N2) ; implémenter
   `hvd_categories_for()` et l'utiliser partout ; exporter `dcat:theme` ; brancher
   `hvd_aligned_category_uri` actuellement orpheline.
3. **Lot 5 (search)** — `serialize()` dataset/dataservice + mapping externe + filtre `themes`.
4. **Hygiène** — mutualiser constantes INSPIRE (m1/N2), unifier les modèles API Theme (m2),
   activer l'alias GEMET (m5), corriger l'incohérence `is_inspire_uri` (N1).
