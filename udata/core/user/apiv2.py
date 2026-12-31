from udata.api import API, apiv2
from udata.auth import current_user
from udata.core.topic.apiv2 import topic_page_fields
from udata.models import Topic

me = apiv2.namespace("me", "Connected user related operations (v2)")


@me.route("/org_topics/", endpoint="my_org_topics")
class MyOrgTopicsAPI(API):
    @apiv2.secure
    @apiv2.doc("my_org_topics")
    @apiv2.expect(Topic.__index_parser__)
    @apiv2.marshal_list_with(topic_page_fields)
    def get(self):
        """List all topics related to me and my organizations."""
        user = current_user()
        owners = list(user.organizations) + [user.id]
        topics = Topic.objects.owned_by(*owners).order_by("-last-modified")
        return Topic.apply_pagination(Topic.apply_sort_filters(topics))
