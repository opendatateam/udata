from bson import ObjectId
from flask import abort

from udata.api import API, api, base_reference, fields
from udata.auth.access import Access
from udata.auth.grants import Action
from udata.utils import id_or_404

from .actions import accept_transfer, refuse_transfer, request_transfer
from .models import TRANSFER_PERSONS, TRANSFER_STATUS, TRANSFERABLE_SUBJECTS, Transfer

RESPONSE_TYPES = ["accept", "refuse"]


transfer_request_fields = api.model(
    "TransferRequest",
    {
        "subject": fields.Nested(
            base_reference, required=True, description="The transferred subject"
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


def _can_read_transfer(transfer: Transfer) -> bool:
    # A later owner of the subject is not a party to the original transfer.
    return (
        Access(transfer.owner, Action.TRANSFER).can()
        or Access(transfer.recipient, Action.RESPOND).can()
    )


@ns.route("/", endpoint="transfers")
class TransferRequestsAPI(API):
    @api.doc("list_transfers")
    @api.expect(requests_parser)
    @api.marshal_list_with(Transfer.__read_fields__)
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

        return [transfer for transfer in transfers if _can_read_transfer(transfer)]

    @api.secure
    @api.doc("request_transfer")
    @api.expect(transfer_request_fields)
    @api.marshal_with(Transfer.__read_fields__)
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
    @api.secure
    @api.doc("get_transfer")
    @api.response(403, "Not Authorized")
    @api.marshal_with(Transfer.__read_fields__)
    def get(self, id):
        """Fetch a transfer request given its identifier"""
        transfer = Transfer.objects.get_or_404(id=id_or_404(id))
        if not _can_read_transfer(transfer):
            abort(403)
        return transfer

    @api.secure
    @api.doc("respond_to_transfer")
    @api.expect(transfer_response_fields)
    @api.marshal_with(Transfer.__read_fields__)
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
