from udata import search
from udata.api import API, apiv2
from udata.core.access_type.models import AccessAudience
from udata.core.dataservices.models import Dataservice, HarvestDataserviceMetadata

from .models import dataservice_permissions_fields, dataservice_quality_fields
from .search import DataserviceSearch

apiv2.inherit("DataservicePermissions", dataservice_permissions_fields)
apiv2.inherit("DataserviceQuality", dataservice_quality_fields)
apiv2.inherit("DataservicePage", Dataservice.__page_fields__)
apiv2.inherit("Dataservice (read)", Dataservice.__read_fields__)
apiv2.inherit("DataserviceReference", Dataservice.__ref_fields__)
apiv2.inherit("HarvestDataserviceMetadata (read)", HarvestDataserviceMetadata.__read_fields__)
apiv2.inherit("AccessAudience (read)", AccessAudience.__read_fields__)
apiv2.inherit("DataserviceSearchPage", Dataservice.__search_page_fields__)

ns = apiv2.namespace("dataservices", "Dataservice related operations")

search_parser = DataserviceSearch.as_request_parser(store_missing=False)


@ns.route("/search/", endpoint="dataservice_search")
class DataserviceSearchAPI(API):
    """Dataservices collection search endpoint"""

    @apiv2.doc("search_dataservices")
    @apiv2.expect(search_parser)
    @apiv2.marshal_with(Dataservice.__search_page_fields__)
    def get(self):
        """Search all dataservices"""
        args = search_parser.parse_args()
        return search.query(DataserviceSearch, **args)
