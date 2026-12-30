"""The filters of the dataset listings that are not a plain comparison with a dataset field.

The models are imported in the functions: all of them depend on `Dataset`, which declares
these filters.
"""

from collections.abc import Callable

from flask import abort

from udata.auth import current_user_or_none


def require_account() -> None:
    if current_user_or_none() is None:
        abort(401)


def filter_by_private(datasets, is_private: bool):
    require_account()
    return datasets.filter(private=is_private)


def filter_by_presence(column: str) -> Callable:
    """Filter on whether the date in `column` is set."""

    def query(datasets, is_set: bool):
        require_account()
        return datasets.filter(**({f"{column}__exists": True} if is_set else {column: None}))

    return query


def filter_by_temporal_coverage(datasets, value: str):
    return datasets.filter(
        temporal_coverage__start__gte=value[:9],
        temporal_coverage__start__lte=value[11:],
    )


def filter_by_follower(datasets, user_id: str):
    from udata.core.followers.models import Follow

    follows = Follow.objects(follower=user_id).filter(__raw__={"following._cls": "Dataset"})
    return datasets.filter(id__in=[follow.following.id for follow in follows])


def filter_by_topic(datasets, topic_id: str):
    from udata.core.topic.models import Topic

    topic = Topic.objects(id=topic_id).first()
    if topic is None:
        return datasets
    return datasets.filter(id__in=topic.get_nested_elements_ids("Dataset"))


def filter_by_dataservice(datasets, dataservice_id: str):
    from udata.core.dataservices.models import Dataservice

    return filter_by_container(datasets, Dataservice.objects(id=dataservice_id))


def filter_by_reuse(datasets, reuse_id: str):
    from udata.core.reuse.models import Reuse

    return filter_by_container(datasets, Reuse.objects(id=reuse_id))


def filter_by_container(datasets, containers):
    # no_dereference: we only need the referenced ObjectIds, not the full Dataset documents
    # (dereferencing would load their embedded resources, which can be megabytes for a
    # dataset with thousands of resources).
    container = containers.only("datasets").no_dereference().first()
    if container is None:
        return datasets
    return datasets.filter(id__in=[ref.id for ref in container.datasets])


STANDALONE_FILTERS = [
    # Not declared on the `license` field: a generated reference filter wants an ObjectId.
    {"key": "license", "column": "license", "type": str},
    {"key": "geozone", "column": "spatial__zones", "type": str},
    {"key": "granularity", "column": "spatial__granularity", "type": str},
    {"key": "temporal_coverage", "query": filter_by_temporal_coverage, "type": str},
    {
        "key": "followed_by",
        "constraints": ["objectid"],
        "query": filter_by_follower,
        "type": str,
        "help": "(beta, subject to change/be removed)",
    },
    {"key": "format", "column": "resources__format", "type": str},
    {"key": "schema", "column": "resources__schema__name", "type": str},
    {"key": "schema_version", "column": "resources__schema__version", "type": str},
    {"key": "topic", "constraints": ["objectid"], "query": filter_by_topic, "type": str},
    {"key": "parent", "constraints": ["objectid"], "column": "parent", "type": str},
    {
        "key": "dataservice",
        "constraints": ["objectid"],
        "query": filter_by_dataservice,
        "type": str,
    },
    {"key": "reuse", "constraints": ["objectid"], "query": filter_by_reuse, "type": str},
]
