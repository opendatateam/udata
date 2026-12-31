from udata.api import API, apiv2
from udata.api.deprecation import DUPLICATED_LISTINGS_DEPRECATED_SINCE
from udata.auth import current_user
from udata.core.topic.apiv2 import topic_page_fields
from udata.core.topic.parsers import TopicApiParser
from udata.models import Topic

me = apiv2.namespace("me", "Connected user related operations (v2)")

topic_parser = TopicApiParser()


@me.route("/org_topics/", endpoint="my_org_topics")
class MyOrgTopicsAPI(API):
    @apiv2.secure
    @apiv2.doc("my_org_topics")
    @apiv2.deprecated_route(
        replacement="`/api/2/topics/?owner=<your id>`, and `?organization=<id>` for each organization",
        since=DUPLICATED_LISTINGS_DEPRECATED_SINCE,
    )
    @apiv2.expect(topic_parser.parser)
    @apiv2.marshal_list_with(topic_page_fields)
    def get(self):
        """List all topics related to me and my organizations."""
        args = topic_parser.parse()
        user = current_user()
        owners = list(user.organizations) + [user.id]
        topics = Topic.objects.owned_by(*owners)
        topics = topic_parser.parse_filters(topics, args)
        sort = args["sort"] or ("$text_score" if args["q"] else None) or "-last-modified"
        return topics.order_by(sort).paginate(args["page"], args["page_size"])
