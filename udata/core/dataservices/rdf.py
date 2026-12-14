from flask import current_app
from rdflib import RDF, BNode, Graph, Literal, Node, URIRef

from udata.core.constants import HVD
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.models import Dataset, License
from udata.core.dataset.rdf import (
    add_legal_info_to_rdf,
    dataset_to_graph_id,
    sanitize_html,
)
from udata.mongo.theme_list_field import Theme
from udata.rdf import (
    CONTACT_POINT_ENTITY_TO_ROLE,
    DCAT,
    DCATAP,
    DCT,
    FOAF,
    HVD_LEGISLATION,
    TAG_TO_EU_HVD_CATEGORIES,
    contact_points_from_rdf,
    contact_points_to_rdf,
    default_lang_value,
    keywords_from_rdf,
    namespace_manager,
    rdf_value,
    record_id_from_rdf,
    remote_url_from_rdf,
    set_harvested_date,
    theme_to_rdf,
    themes_from_rdf,
    url_from_rdf,
)


def dataservice_from_rdf(
    graph: Graph,
    dataservice: Dataservice,
    node: Node | None,
    all_datasets: list[Dataset],
    remote_url_prefix: str | None = None,
    dryrun: bool = False,
) -> Dataservice:
    """
    Create or update a dataservice from a RDF/DCAT graph
    """
    if node is None:  # Assume first match is the only match
        node = graph.value(predicate=RDF.type, object=DCAT.DataService)
        if node is None:
            raise RuntimeError("graph contains no service")

    d = graph.resource(node)

    dataservice.title = rdf_value(d, DCT.title)
    dataservice.description = sanitize_html(
        default_lang_value(d, DCT.description) or default_lang_value(d, DCT.abstract)
    )

    dataservice.base_api_url = url_from_rdf(d, DCAT.endpointURL)

    # TODO detect if it's human-readable or not?
    dataservice.machine_documentation_url = url_from_rdf(d, DCAT.endpointDescription)

    # TODO also load FOAF.page in technical or machine documentation URL once
    # we have real-world examples to map.

    owner = dataservice.organization or dataservice.owner
    roles = [  # Imbricated list of contact points for each role
        contact_points_from_rdf(d, rdf_entity, role, owner, dryrun=dryrun)
        for rdf_entity, role in CONTACT_POINT_ENTITY_TO_ROLE.items()
    ]
    dataservice.contact_points = [  # Flattened list of contact points
        contact_point for role in roles for contact_point in role
    ] or dataservice.contact_points

    harvested_datasets = [dataset for dataset in all_datasets if dataset is not None]

    for dataset_node in d.objects(DCAT.servesDataset):
        # This node references a dataset, it does not define it: the definition lives in
        # another graph — always so for CSW, where each record is parsed as its own graph —
        # and sometimes in another catalog entirely, in which case nothing can be attached.
        # GeoDCAT-AP writes the reference either as a `DCT.identifier` or, when the source
        # identifier is a URL, as the node URI alone.
        id = dataset_node.value(DCT.identifier)
        uri = (
            dataset_node.identifier.toPython()
            if isinstance(dataset_node.identifier, URIRef)
            else None
        )

        dataset = next(
            (
                dataset
                for dataset in harvested_datasets
                if (id is not None and dataset.harvest.remote_id == id)
                or (uri is not None and dataset.harvest.uri == uri)
            ),
            None,
        )

        if dataset is None and id is not None:
            # We try with `endswith` because Europe XSLT have problems with IDs. Sometimes they are prefixed with the domain of the catalog, sometimes not.
            dataset = next(
                (
                    dataset
                    for dataset in harvested_datasets
                    if dataset.harvest.remote_id.endswith(id)
                ),
                None,
            )

        # We append the dataset to the list of the current attached ones if not already attached
        if dataset is not None and dataset not in dataservice.datasets:
            dataservice.datasets.append(dataset)

    # Legal info is export-only (for now): only `dct:license` is read back.
    # `dct:accessRights` and `dct:rights` (URL-less license, INSPIRE limitation)
    # are ignored for now. We can implement when we encounter real life examples
    # we want to support (datasets read such rights back into extras instead).
    license = rdf_value(d, DCT.license)
    if license is not None:
        dataservice.license = License.guess(license)

    dataservice.set_harvested()
    dataservice.harvest.record_id = record_id_from_rdf(d)
    dataservice.harvest.uri = d.identifier.toPython() if isinstance(d.identifier, URIRef) else None
    dataservice.harvest.remote_url = remote_url_from_rdf(d, remote_url_prefix=remote_url_prefix)
    dataservice.harvest.created_at = rdf_value(d, DCT.created)
    dataservice.harvest.issued_at = rdf_value(d, DCT.issued)
    dataservice.harvest.modified_at = rdf_value(d, DCT.modified)

    dataservice.metadata_modified_at = dataservice.harvest.modified_at

    dataservice.tags = keywords_from_rdf(d)

    themes = [Theme(**theme) for theme in themes_from_rdf(d)]
    # Keep manually-set themes when the remote record carries none.
    if themes:
        dataservice.themes = themes

    return dataservice


def dataservice_to_rdf(dataservice: Dataservice, graph=None):
    """
    Map a dataservice domain model to a DCAT/RDF graph
    """
    # Use the unlocalized permalink to the dataset as URI when available
    # unless there is already an upstream URI
    if dataservice.harvest and dataservice.harvest.uri:
        id = URIRef(dataservice.harvest.uri)
    elif dataservice.id:
        id = URIRef(dataservice.url_for(_useId=True))
    else:
        # Should not happen in production. Some test only
        # `build()` a dataset without saving it to the DB.
        id = BNode()

    # Expose upstream identifier if present
    if dataservice.harvest and dataservice.harvest.remote_id:
        identifier = dataservice.harvest.remote_id
    else:
        identifier = dataservice.id
    graph = graph or Graph(namespace_manager=namespace_manager)

    d = graph.resource(id)
    d.set(RDF.type, DCAT.DataService)
    d.set(DCT.identifier, Literal(identifier))
    d.set(DCT.title, Literal(dataservice.title))
    d.set(DCT.description, Literal(dataservice.description))

    # created
    set_harvested_date(dataservice, d, DCT.created, "created_at", fallback=dataservice.created_at)
    # issued
    set_harvested_date(dataservice, d, DCT.issued, "issued_at", fallback=dataservice.created_at)
    # modified
    # uses internal attr instead of harvested one, mapping of metadata_modified_at from harvested is clean enough
    d.set(DCT.modified, Literal(dataservice.metadata_modified_at))

    if dataservice.base_api_url:
        d.set(DCAT.endpointURL, URIRef(dataservice.base_api_url))

    if dataservice.harvest and dataservice.harvest.remote_url:
        d.set(DCAT.landingPage, URIRef(dataservice.harvest.remote_url))
    elif dataservice.id:
        d.set(
            DCAT.landingPage,
            URIRef(dataservice.url_for()),
        )

    if dataservice.machine_documentation_url:
        d.set(DCAT.endpointDescription, URIRef(dataservice.machine_documentation_url))

    for documentation_url in {
        dataservice.technical_documentation_url,
        dataservice.business_documentation_url,
    }:
        if documentation_url:
            d.add(FOAF.page, URIRef(documentation_url))

    # The dataservice's own terms of use (a URL-less license is exposed as dct:rights).
    # Export-only for now: see `dataservice_from_rdf`.
    add_legal_info_to_rdf(d, dataservice, graph, with_access_rights=True)

    # Add DCAT-AP HVD properties if the dataservice is tagged hvd.
    # See https://semiceu.github.io/DCAT-AP/releases/2.2.0-hvd/
    is_hvd = current_app.config["HVD_SUPPORT"] and any(b.kind == HVD for b in dataservice.badges)
    if is_hvd:
        d.add(DCATAP.applicableLegislation, URIRef(HVD_LEGISLATION))

    hvd_category_tags = set()
    for tag in dataservice.tags:
        d.add(DCAT.keyword, Literal(tag))
        # Add HVD category if this dataservice is tagged HVD
        if is_hvd and tag in TAG_TO_EU_HVD_CATEGORIES:
            hvd_category_tags.add(tag)

    dataset_ids = [dataset.id for dataset in dataservice.datasets]
    if is_hvd:
        # We also want to automatically add any HVD category tags of the dataservice's datasets.
        hvd_datasets_tags = Dataset.objects(id__in=dataset_ids, tags="hvd").distinct("tags")
        hvd_category_tags.update(
            tag for tag in hvd_datasets_tags if tag in TAG_TO_EU_HVD_CATEGORIES
        )
    for tag in hvd_category_tags:
        d.add(DCATAP.hvdCategory, URIRef(TAG_TO_EU_HVD_CATEGORIES[tag]))

    for theme in dataservice.themes:
        d.add(DCAT.theme, theme_to_rdf(theme, graph))

    # `dataset_to_graph_id(dataset)` URIRef may not exist in the current page
    # but should exists in the catalog somewhere. Maybe we should create a Node
    # with some basic information about this dataset (but this will return a page
    # with more datasets than the page size… and could be problematic when processing the
    # correct Node with all the information in a future page)
    if str(dataservice.id) == current_app.config["TABULAR_API_DATASERVICE_ID"]:
        # TODO: remove this condition on TABULAR_API_DATASERVICE_ID.
        # It is made to prevent having the graph explode due to too many datasets being served.
        pass
    else:
        # Only the fields read by `dataset_to_graph_id` are loaded: a dataservice can
        # serve thousands of datasets, and full documents (with all their resources)
        # exhaust the memory when building a catalog page.
        served_datasets = Dataset.objects(id__in=dataset_ids).only("id", "harvest.uri")
        for dataset in served_datasets:
            d.add(DCAT.servesDataset, dataset_to_graph_id(dataset))

    for contact_point, predicate in contact_points_to_rdf(dataservice.contact_points, graph):
        d.set(predicate, contact_point)

    return d


def dataservice_as_distribution_to_rdf(
    dataservice: Dataservice,
    graph: Graph | None = None,
    is_hvd: bool = True,
    dataset: Dataset | None = None,
):
    """
    Create a blank distribution pointing towards a dataservice with DCAT.accessService property.

    The distribution is an access route to the dataset, so it carries the dataset legal
    information (license + rights), like any other distribution. The dataservice own
    terms of use are exposed on the DataService node itself instead, to avoid
    conflicting licenses.
    """
    graph = graph or Graph(namespace_manager=namespace_manager)
    id = BNode()
    distribution = graph.resource(id)
    distribution.set(RDF.type, DCAT.Distribution)
    distribution.add(DCT.title, Literal(dataservice.title))
    distribution.add(DCAT.accessURL, URIRef(dataservice.base_api_url))

    if is_hvd:
        # DCAT-AP HVD applicable legislation is also expected at the distribution level
        distribution.add(DCATAP.applicableLegislation, URIRef(HVD_LEGISLATION))

    if dataset:
        # Legal information is exposed on the distribution using the dataset info,
        # like any other distribution (see `add_legal_info_to_rdf`).
        add_legal_info_to_rdf(distribution, dataset, graph)

    distribution.add(DCAT.accessService, dataservice_to_rdf(dataservice, graph))

    return distribution
