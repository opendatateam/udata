from udata import search
from udata.api import API, apiv2

from .models import Dataservice
from .search import DataserviceSearch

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
