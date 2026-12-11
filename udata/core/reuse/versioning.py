from flask_restx.marshalling import marshal

from udata.api.versioning import version_transform
from udata.core.dataset.api_fields import dataset_fields
from udata.core.reuse.models import Reuse


@version_transform(
    Reuse.__read_fields__,
    before="16.3.0",
    description="The datasets field returns an href link instead of the full inline list.",
)
def reuse_datasets_to_inline(data, reuse, context):
    # In lists, a dataset can hold thousands of resources: only marshal the fields kept.
    mask = "{id,title,uri,page}" if context == "page" else None
    data["datasets"] = marshal(list(reuse.datasets), dataset_fields, mask=mask)
