from flask import abort

from udata.api import API, api, base_reference, fields
from udata.features.transfer.permissions import TransferReadPermission
from udata.utils import id_or_404

from .actions import accept_transfer, refuse_transfer, request_transfer
from .models import TRANSFER_PERSONS, TRANSFERABLE_SUBJECTS, Transfer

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


@ns.route("/", endpoint="transfers")
class TransferRequestsAPI(API):
    @api.doc("list_transfers")
    @api.expect(Transfer.__index_parser__)
    @api.marshal_list_with(Transfer.__read_fields__)
    def get(self):
        args = Transfer.__index_parser__.parse_args()
        if not (args["subject"] or args["recipient"]):
            api.abort(400, "Please provide at least a `subject` or a `recipient`")

        transfers = Transfer.apply_filters(Transfer.objects, args)
        return [transfer for transfer in transfers if TransferReadPermission(transfer).can()]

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
        TransferReadPermission(transfer).test()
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
