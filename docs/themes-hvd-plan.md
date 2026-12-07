# Plan — métadonnée `themes`, référentiel et conformité HVD

## 1. Principes directeurs

- Ajouter un champ structuré **`themes`** sur les datasets et dataservices, distinct de `tags` et de `topics`.
- `themes` ne contient que des **concepts URI** ; les thèmes littéraux restent dans `tags`.
- Le référentiel de thèmes est **optionnel et cache-first** : fetch d'un catalogue JSON, cache court + cache long, fallback embarqué.
- Le mapping HVD ↔ INSPIRE est un **référentiel interne séparé**, jamais exposé en `skos:closeMatch`.
- `hvd` reste une **déclaration explicite**. INSPIRE sert seulement à dériver le `hvdCategory` le plus précis pour un objet déjà HVD.
- Pas de backfill : les objets existants restent vides jusqu'au prochain moissonnage ou à une édition manuelle.
- Pas d'UI cdata dans ce chantier ; uniquement backend/API/RDF/search.

## 2. Architecture cible

```text
dcat:theme / saisie API
        ↓
   Theme {uri, label, scheme, source}
        ↓
dataset.themes / dataservice.themes
        ↓
   ┌────┴────────────────────┐
   ↓                         ↓
export dcat:theme      si objet HVD
   ↓                         ↓
URIRef du concept      mapping INSPIRE → HVD enfant
                             ↓
                    dcatap:hvdCategory
```

### Modèle `Theme`

Nouveau module recommandé : `udata/core/themes/`.

```python
class Theme(EmbeddedDocument):
    uri = StringField(required=True)
    label = StringField()
    scheme = StringField()
    source = StringField(choices=("harvest", "manual"), default="manual")
```

Champs sur `Dataset` et `Dataservice` :

```python
themes = field(ListField(EmbeddedDocumentField(Theme)))
```

Règles :

- URI obligatoire et unique dans la liste.
- URI connue du référentiel → `label` et `scheme` normalisés depuis le référentiel.
- URI inconnue en API → `label` obligatoire.
- URI inconnue en harvest → acceptée même sans label, avec fallback d'affichage sur l'URI.
- Un thème sans URI est refusé dans `themes` ; il doit rester dans `tags`.
- Pas de fusion automatique avec `tags`.

### Référentiel de thèmes

Créer un `ThemeCatalog` sur le modèle de `ResourceSchema` :

- `THEME_CATALOG_URL` dans `settings.py`, optionnel.
- `THEME_CACHE_DURATION`, cache court via `@cache.memoize`.
- Cache long avec clé `theme-catalog-objects`.
- Si l'URL est absente ou le fetch échoue :
  1. cache long ;
  2. sinon fallback embarqué `udata/core/themes/data/themes.json`.
- Le fallback doit être généré hors runtime depuis les vocabulaires officiels, avec version/source dans le JSON.
- Le catalogue ne doit jamais bloquer une écriture API : une URI inconnue reste acceptable avec label.

Format indicatif :

```json
{
  "version": "2026-...",
  "themes": [
    {
      "uri": "http://inspire.ec.europa.eu/theme/ge",
      "label": {"fr": "Géologie", "en": "Geology"},
      "scheme": "http://inspire.ec.europa.eu/theme",
      "scheme_label": "INSPIRE"
    }
  ]
}
```

### Référentiel HVD ↔ INSPIRE

Fichier séparé : `udata/core/themes/data/alignments/inspire-hvd.json`.

- 25 couples **thème INSPIRE → concept HVD enfant**.
- URI HVD issues du RDF officiel, pas du CSV tiers.
- Relations internes uniquement ; aucun `skos:closeMatch` dans le RDF exposé.
- Prévoir des alias de labels FR/EN pour les thèmes GEMET/Geonetwork qui n'utilisent pas directement `http://inspire.ec.europa.eu/theme/<code>`.
- Chargement statique en mémoire, pas de fetch réseau au runtime.

## 3. Lots de mise en œuvre

### Lot 1 — Socle `Theme` et référentiel

- Créer `udata/core/themes/` :
  - `models.py` : `Theme`, `ThemeCatalog`.
  - `constants.py` : namespaces INSPIRE/HVD, durées de cache, schémas connus.
  - `data/themes.json` : fallback.
  - `data/alignments/inspire-hvd.json` : mapping HVD.
  - `helpers.py` : normalisation, résolution, déduplication, alias GEMET.
  - `tests/`.
- Ajouter `THEME_CATALOG_URL`, `THEME_CACHE_DURATION` dans `settings.py`.
- Ajouter les tests de fetch/cache/fallback et de normalisation.

### Lot 2 — Persistance et API

- Ajouter `themes` à `Dataset` et `Dataservice`.
- Ajouter les champs API v1/v2 en lecture.
- Ajouter le parsing/validation en écriture :

  ```json
  "themes": [
    {"uri": "http://inspire.ec.europa.eu/theme/ge", "label": "Géologie"}
  ]
  ```

- URI connue : label/scheme recalculés.
- URI inconnue : label requis.
- Thème littéral en API : refusé.
- Ajouter un champ de formulaire backend pour l'édition manuelle.
- Optionnel : ajout CSV, mais pas prioritaire.
- Pas de migration de données ; champ optionnel.

### Lot 3 — Harvest

- Séparer clairement :
  - `themes_from_rdf()` → objets `Theme` avec URI/label/scheme ;
  - `tags_from_rdf()` → `dcat:keyword` + thèmes littéraux + tags `hvd`/`inspire`.
- `dcat:theme` URI → `dataset.themes`.
- `dcat:theme` littéral → `dataset.tags` uniquement.
- HVD root URI → tag `hvd` + tag de catégorie racine, comme aujourd'hui.
- INSPIRE URI/scheme → tag `inspire` + `Theme`.
- Lire aussi `dcatap:hvdCategory` à l'import pour préserver les catégories explicites :
  - stockage recommandé dans `extras["dcat"]["hvdCategory"]` ou champ dédié ;
  - sinon au minimum mapping vers tags de catégories connues.
- Conserver la logique d'écrasement au harvest : `themes` est remplacé comme `tags`.

### Lot 4 — Exposition RDF et conformité HVD

- Exporter les `themes` en `dcat:theme` avec des `URIRef`.
- Continuer à exporter les `tags` en `dcat:keyword`.
- Ne pas exporter les thèmes littéraux en `dcat:theme`.
- Créer un helper unique `hvd_categories_for(obj)` :
  1. catégories HVD explicites issues des tags/extras ;
  2. si aucune catégorie explicite, dérivation depuis `themes` INSPIRE ;
  3. déduplication.
- Utiliser ce helper dans :
  - `dataset_to_rdf()` ;
  - `ogc_service_to_rdf()` ;
  - `dataservice_to_rdf()`.
- Utiliser les concepts HVD **enfants** quand disponibles.
- Ajouter `dcatap:hvdCategory` sur Dataset et DataService/accessService.
- Ne pas ajouter `hvdCategory` sur Distribution : le profil HVD ne l'exige pas.
- Conserver `applicableLegislation` sur Dataset, Distribution, DataService/accessService.
- Aucun `closeMatch` dans le RDF.
- Si un objet est HVD mais n'a ni catégorie explicite ni thème INSPIRE mappable : log warning, pas de catégorie inventée.
- Optionnel : commande d'audit listant les HVD sans `hvdCategory`.

### Lot 5 — Recherche et API v2

- Ajouter `themes` au document indexé :
  - `themes.uri` en keyword ;
  - `themes.label` en texte ;
  - éventuellement `themes.scheme`.
- Ajouter un filtre par URI de thème, sans casser `topics`.
- Mettre à jour `udata_search_service` si les mappings externes sont concernés.
- Mettre à jour les masques API v2.
- Pas de nouvelle UI ; uniquement les données nécessaires à cdata plus tard.

### Lot 6 — Déploiement

- Déployer modèle + référentiel + API.
- Déployer harvest + export RDF.
- Activer l'inférence HVD uniquement sous `HVD_SUPPORT`.
- Reindex search si le mapping a changé.
- Surveiller les warnings « HVD sans catégorie ».
- Aucun backfill de `themes`.

## 4. Tests et recette

- `Theme` : URI connue, URI inconnue, label manquant, littéral refusé, déduplication.
- Catalogue : fetch OK, 404, timeout, cache long, fallback embarqué, URL absente.
- API : lecture/écriture datasets et dataservices, URI connue/inconnue, label obligatoire.
- Harvest : `dcat:theme` URI, littéral, GEMET, INSPIRE, HVD root, `dcatap:hvdCategory`.
- RDF : `dcat:theme` exporté en URI, tags en keyword, pas de closeMatch.
- HVD : dataset HVD + INSPIRE Géologie → `c_e3f55603` ; multiple thèmes → multiple catégories ; catégorie explicite prioritaire ; non-HVD → aucune catégorie ; thème non mappé → warning.
- Dataservice : catégories propres + catégories des datasets servis.
- Search : indexation et filtre par thème.
- Régression : `tags`, `topics`, HVD root actuel, export DCAT existant.

## 5. Points à confirmer

1. **Garde-fou HVD** : conserver le badge HVD comme condition d'exposition, ou considérer le simple tag `hvd` comme suffisant ?
   - Recommandation : conserver le badge, plus sûr juridiquement.
2. **Priorité catégorie** : catégorie HVD explicite prioritaire, inférence seulement en fallback ?
   - Recommandation : oui.
3. **Source des thèmes INSPIRE** : URI précises déjà disponibles, ou uniquement des labels/tags textuels ?
   - Recommandation : URI si possible ; sinon alias labels FR/EN pour GEMET.
4. **Recherche** : filtre/facette `themes` dès la V1, ou seulement stockage/indexation ?
   - Recommandation : indexation V1, filtre simple ; facette plus tard.

Le plan recommandé est donc : **`themes` URI-first, référentiel fetch+cache+fallback, API validée, harvest qui préserve les URI, export `dcat:theme`, et `hvdCategory` dérivé des thèmes INSPIRE uniquement pour les objets déjà HVD, sans exposer de `closeMatch`.**
