from udata.auth import Permission, UserNeed
from udata.core.organization.permissions import OrganizationAdminNeed
from udata.models import Organization, User


def _party_need(party: User | Organization):
    """The need to act for a user or an organization: only the admins act for the latter."""
    if isinstance(party, Organization):
        return OrganizationAdminNeed(party.id)
    return UserNeed(party.fs_uniquifier)


class TransferPermission(Permission):
    """Permissions to transfer an object assets"""

    def __init__(self, subject):
        # No need at all when nobody owns the subject: purging an organization only deletes
        # the organization, and `Owned.organization` nullifies itself, leaving its datasets
        # behind with neither an owner nor an organization. Such a subject has nobody
        # entitled to give it away, which is what an empty permission means (sysadmins
        # excepted, as everywhere else).
        owner = subject.organization or subject.owner
        needs = [_party_need(owner)] if owner else []
        super().__init__(*needs)


class TransferResponsePermission(Permission):
    """Permissions to accept or refuse a transfer"""

    def __init__(self, transfer):
        super().__init__(_party_need(transfer.recipient))


class TransferReadPermission(Permission):
    """Permissions to read a transfer, for its two parties only"""

    def __init__(self, transfer):
        # `transfer.owner` and not the owner of the subject, who changes once the transfer is
        # accepted: the answer is addressed to the former one, and a later one is not a party.
        super().__init__(_party_need(transfer.owner), _party_need(transfer.recipient))
