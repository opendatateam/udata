from bson import ObjectId
from flask import abort

from udata.api import API, api, base_reference, fields
from udata.auth.access import Access
from udata.auth.grants import Action
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.api_fields import dataset_ref_fields
from udata.core.organization.models import Organization
from udata.core.topic.models import Topic
from udata.models import Dataset, Reuse, User
from udata.utils import id_or_404

from .actions import accept_transfer, refuse_transfer, request_transfer
from .models import TRANSFER_PERSONS, TRANSFER_STATUS, TRANSFERABLE_SUBJECTS, Transfer

RESPONSE_TYPES = ["accept", "refuse"]


transfer_request_fields = api.model(
    "TransferRequest",
    {
        "subject": fields.Nested(
            base_reference, required=True, description="The transfered subject"
        ),
        "recipient": fields.Nested(
            base_reference,
            required=True,
            description=("The transfer recipient, either an user or an organization"),
        ),
        "comment": fields.String(
            description="An explanation about the transfer request", required=True
        ),
    },
)


transfer_response_fields = api.model(
    "TransferResponse",
    {
        "response": fields.String(description="The response", required=True, enum=RESPONSE_TYPES),
        "comment": fields.String(description="An optional comment about the transfer response"),
    },
)

person_mapping = {
    User: User.__ref_fields__,
    Organization: Organization.__ref_fields__,
}

subject_mapping = {
    Dataservice: Dataservice.__ref_fields__,
    Dataset: dataset_ref_fields,
    Reuse: Reuse.__ref_fields__,
    Topic: Topic.__ref_fields__,
}

transfer_fields = api.model(
    "Transfer",
    {
        "id": fields.String(readonly=True, description="The transfer unique identifier"),
        "user": fields.Nested(
            User.__ref_fields__,
            description="The user who requested the transfer",
            readonly=True,
            allow_null=True,
        ),
        "owner": fields.Polymorph(
            person_mapping,
            readonly=True,
            description=("The user or organization currently owning the transfered object"),
        ),
        "recipient": fields.Polymorph(
            person_mapping,
            readonly=True,
            description=("The user or organization receiving the transfered object"),
        ),
        "subject": fields.Polymorph(
            subject_mapping, readonly=True, description="The transfered object"
        ),
        "comment": fields.String(readonly=True, description="A comment about the transfer request"),
        "created": fields.ISODateTime(description="The transfer request date", readonly=True),
        "status": fields.String(
            enum=list(TRANSFER_STATUS), description="The current transfer request status"
        ),
        "responded": fields.ISODateTime(description="The transfer response date", readonly=True),
        "reponse_comment": fields.String(
            readonly=True, description="A comment about the transfer response"
        ),
    },
)


ns = api.namespace("transfer")

requests_parser = api.parser()
requests_parser.add_argument(
    "subject", type=str, help="ID of dataset, dataservice, reuse…", location="args"
)
requests_parser.add_argument(
    "subject_type",
    choices=TRANSFERABLE_SUBJECTS,
    type=str,
    help="Type of the transferred object",
    location="args",
)
requests_parser.add_argument(
    "recipient", type=str, help="ID of user or organization", location="args"
)
requests_parser.add_argument(
    "status",
    type=str,
    choices=list(TRANSFER_STATUS),
    help="Status of the transfer request",
    location="args",
)


@ns.route("/", endpoint="transfers")
class TransferRequestsAPI(API):
    @api.doc("list_transfers")
    @api.expect(requests_parser)
    @api.marshal_list_with(transfer_fields)
    def get(self):
        args = requests_parser.parse_args()

        transfers = Transfer.objects
        if args["subject"]:
            if not ObjectId.is_valid(args["subject"]):
                api.abort(400, "`subject` must be an identifier")
            transfers = transfers.generic_in(subject=args["subject"])
        if args["subject_type"]:
            transfers = transfers.filter(__raw__={"subject._cls": args["subject_type"]})
        if args["recipient"]:
            if not ObjectId.is_valid(args["recipient"]):
                api.abort(400, "`recipient` must be an identifier")
            transfers = transfers.generic_in(recipient=args["recipient"])
        if args["status"]:
            transfers = transfers.filter(status=args["status"])

        if not (args["subject"] or args["recipient"]):
            api.abort(400, "Please provide at least a `subject` or a `recipient`")

        return [
            transfer
            for transfer in transfers
            if Access(transfer.subject, Action.TRANSFER).can()
            or Access(transfer.recipient, Action.RESPOND).can()
        ]

    @api.authenticated_or_scoped
    @api.doc("request_transfer")
    @api.expect(transfer_request_fields)
    @api.marshal_with(transfer_fields)
    def post(self):
        """Initiate transfer request"""
        data = api.json_payload()

        subject = api.resolve_reference(data.get("subject"), "subject", TRANSFERABLE_SUBJECTS)
        recipient = api.resolve_reference(data.get("recipient"), "recipient", TRANSFER_PERSONS)

        comment = data.get("comment")

        transfer = request_transfer(subject, recipient, comment)

        return transfer, 201


@ns.route("/<id>/", endpoint="transfer")
class TransferRequestAPI(API):
    @api.doc("get_transfer")
    @api.marshal_with(transfer_fields)
    def get(self, id):
        """Fetch a transfer request given its identifier"""
        return Transfer.objects.get_or_404(id=id_or_404(id))

    @api.authenticated_or_scoped
    @api.doc("respond_to_transfer")
    @api.expect(transfer_response_fields)
    @api.marshal_with(transfer_fields)
    def post(self, id):
        """Respond to a transfer request"""
        transfer = Transfer.objects.get_or_404(id=id_or_404(id))

        if transfer.status != "pending":
            abort(400, "Cannot update transfer after accepting/refusing")

        data = api.json_payload()
        comment = data.get("comment")

        if data["response"] == "accept":
            return accept_transfer(transfer, comment)
        elif data["response"] == "refuse":
            return refuse_transfer(transfer, comment)
        else:
            raise ValueError()
