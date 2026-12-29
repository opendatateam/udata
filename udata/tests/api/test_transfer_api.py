from datetime import UTC, datetime

from bson import ObjectId
from flask import url_for
from flask_restx import marshal

from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory, LicenseFactory
from udata.core.dataset.models import Dataset
from udata.core.dataset.tasks import purge_datasets
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Organization
from udata.core.organization.tasks import purge_organizations
from udata.core.owned import Owned
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.user.models import User
from udata.features.notifications.models import Notification
from udata.features.transfer.factories import TransferFactory
from udata.features.transfer.models import TRANSFERABLE_SUBJECTS, Transfer
from udata.utils import faker

from . import APITestCase


class TransferAPITest(APITestCase):
    def test_answered_transfer_json(self):
        recipient = self.login()
        organization = OrganizationFactory()
        dataset = DatasetFactory(organization=organization)
        requester = UserFactory()
        transfer = TransferFactory(
            user=requester,
            owner=organization,
            recipient=recipient,
            subject=dataset,
            comment="Yours",
        )

        response = self.post(
            url_for("api.transfer", id=transfer.id), {"response": "refuse", "comment": "No thanks"}
        )

        self.assert200(response)

        response = self.get(url_for("api.transfer", id=transfer.id))
        self.assert200(response)
        transfer.reload()
        assert response.json == {
            "id": str(transfer.id),
            "user": marshal(requester, User.__ref_fields__),
            "owner": marshal(organization, Organization.__ref_fields__),
            "recipient": marshal(recipient, User.__ref_fields__),
            "subject": marshal(dataset, Dataset.__ref_fields__),
            "comment": "Yours",
            "created": f"{transfer.created.isoformat()}+00:00",
            "status": "refused",
            "responded": f"{transfer.responded.isoformat()}+00:00",
            "response_comment": "No thanks",
        }

    def test_transfer_without_requester(self):
        """Old transfers did not record who requested them."""
        recipient = self.login()
        owner = UserFactory()
        transfer = TransferFactory(
            owner=owner, recipient=recipient, subject=DatasetFactory(owner=owner)
        )

        response = self.get(url_for("api.transfer", id=transfer.id))

        self.assert200(response)
        assert response.json["user"] is None

    def test_request_dataset_transfer(self):
        user = self.login()
        recipient_user = UserFactory()
        recipient_org = OrganizationFactory()
        dataset = DatasetFactory(owner=user)
        other_dataset = DatasetFactory(owner=user)
        comment = faker.sentence()

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {
                    "class": "Dataset",
                    "id": str(dataset.id),
                },
                "recipient": {
                    "class": "Organization",
                    "id": str(recipient_org.id),
                },
                "comment": comment,
            },
        )
        self.assert201(response)

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {
                    "class": "Dataset",
                    "id": str(other_dataset.id),
                },
                "recipient": {
                    "class": "User",
                    "id": str(recipient_user.id),
                },
                "comment": comment,
            },
        )

        self.assert201(response)

        data = response.json

        self.assertEqual(data["user"]["id"], str(user.id))

        self.assertEqual(data["recipient"]["id"], str(recipient_user.id))
        self.assertEqual(data["recipient"]["class"], "User")

        self.assertEqual(data["subject"]["id"], str(other_dataset.id))
        self.assertEqual(data["subject"]["class"], "Dataset")

        self.assertEqual(data["owner"]["id"], str(user.id))
        self.assertEqual(data["owner"]["class"], "User")

        self.assertEqual(data["comment"], comment)
        self.assertEqual(data["status"], "pending")

        response = self.get(
            url_for(
                "api.transfers",
                subject=str(dataset.id),
            ),
        )
        self.assert200(response)

        data = response.json
        self.assertEqual(len(data), 1)

        self.assertEqual(data[0]["recipient"]["id"], str(recipient_org.id))
        self.assertEqual(data[0]["recipient"]["class"], "Organization")

        self.assertEqual(data[0]["subject"]["id"], str(dataset.id))
        self.assertEqual(data[0]["subject"]["class"], "Dataset")

        self.assertEqual(data[0]["owner"]["id"], str(user.id))
        self.assertEqual(data[0]["owner"]["class"], "User")

        self.assertEqual(data[0]["comment"], comment)
        self.assertEqual(data[0]["status"], "pending")

        response = self.get(
            url_for(
                "api.transfers",
                subject_type="Reuse",
                recipient=str(recipient_user.id),
            ),
        )
        self.assert200(response)

        data = response.json
        self.assertEqual(len(data), 0)

        response = self.get(
            url_for(
                "api.transfers",
                subject_type="Dataset",
                recipient=str(recipient_user.id),
            ),
        )
        self.assert200(response)

        data = response.json
        self.assertEqual(len(data), 1)

        response = self.get(
            url_for(
                "api.transfers",
                recipient=str(recipient_user.id),
            ),
        )
        self.assert200(response)

        data = response.json
        self.assertEqual(len(data), 1)

        self.login(recipient_user)

        response = self.get(
            url_for("api.transfers", recipient=recipient_user.id),
        )
        self.assert200(response)

        data = response.json
        self.assertEqual(len(data), 1)

        # New login
        self.login()

        response = self.get(
            url_for("api.transfers", recipient=recipient_user.id),
        )
        self.assert200(response)

        data = response.json
        self.assertEqual(len(data), 0)

    def test_400_on_malformed_subject_filter(self):
        self.login()

        response = self.get(url_for("api.transfers", subject="not-an-object-id"))

        self.assert400(response)
        self.assertIn("`subject`", response.json["message"])

    def test_400_on_malformed_recipient_filter(self):
        self.login()

        response = self.get(url_for("api.transfers", recipient="not-an-object-id"))

        self.assert400(response)
        self.assertIn("`recipient`", response.json["message"])

    def test_400_on_bad_subject(self):
        self.login()
        recipient = UserFactory()
        comment = faker.sentence()

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {
                    "class": "Dataset",
                    "id": str(ObjectId()),
                },
                "recipient": {
                    "class": "User",
                    "id": str(recipient.id),
                },
                "comment": comment,
            },
        )

        self.assert400(response)

        data = response.json

        self.assertIn("subject", data["errors"])

    def test_400_on_bad_recipient(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        comment = faker.sentence()

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {
                    "class": "Dataset",
                    "id": str(dataset.id),
                },
                "recipient": {
                    "class": "User",
                    "id": str(ObjectId()),
                },
                "comment": comment,
            },
        )

        self.assert400(response)

        data = response.json

        self.assertIn("recipient", data["errors"])

    def test_400_on_subject_class_outside_transferable_types(self):
        """`db.resolve_model` resolves any registered document, a `License` included."""
        self.login()
        recipient = UserFactory()
        LicenseFactory(id="other-at")
        LicenseFactory(id="other-open")

        response = self.post(
            url_for("api.transfers"),
            {
                # A `StringField` primary key lets the operators through untouched, so
                # this used to query the licenses and blow up on the second match.
                "subject": {"class": "License", "id": {"$regex": "^other-"}},
                "recipient": {"class": "User", "id": str(recipient.id)},
                "comment": faker.sentence(),
            },
        )

        self.assert400(response)
        self.assertIn("subject", response.json["errors"])

    def test_400_on_subject_class_that_resolves_to_a_single_document(self):
        """Same hole as above, one step further: the lookup succeeds and the crash moves.

        With an id matching exactly one licence, `objects.get()` returns it and the
        request reaches `TransferPermission`, which reads `subject.organization` — an
        attribute a `License` simply does not have. Rejecting the class is the only thing
        that covers this: a licence is not an `Owned`, so no amount of care inside the
        permission would help.
        """
        self.login()
        recipient = UserFactory()
        license = LicenseFactory()

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {"class": "License", "id": license.id},
                "recipient": {"class": "User", "id": str(recipient.id)},
                "comment": faker.sentence(),
            },
        )

        self.assert400(response)
        self.assertIn("subject", response.json["errors"])

    def test_403_on_a_subject_nobody_owns(self):
        """Purging an organization leaves its datasets behind with no owner at all.

        Such a dataset is a perfectly regular `Dataset`, so it goes through the class and
        id checks untouched and reaches the permission, which finds nobody entitled to
        give it away. That has to be a refusal, not a crash.
        """
        self.login()
        orphan = DatasetFactory()
        self.assertIsNone(orphan.owner)
        self.assertIsNone(orphan.organization)

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {"class": "Dataset", "id": str(orphan.id)},
                "recipient": {"class": "User", "id": str(UserFactory().id)},
                "comment": faker.sentence(),
            },
        )

        self.assert403(response)

    def test_request_topic_transfer(self):
        """Topics are owned like datasets, and transferring one is supported."""
        user = self.login()
        recipient_org = OrganizationFactory()
        topic = TopicFactory(owner=user)

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {"class": "Topic", "id": str(topic.id)},
                "recipient": {"class": "Organization", "id": str(recipient_org.id)},
                "comment": faker.sentence(),
            },
        )
        self.assert201(response)
        self.assertEqual(response.json["subject"]["class"], "Topic")
        self.assertEqual(response.json["subject"]["id"], str(topic.id))

        # The listing marshals the subject with a `GenericField`, which raises on a class
        # missing from its `choices`, so reading the transfer back is a distinct guarantee.
        response = self.get(url_for("api.transfers", subject=str(topic.id)))
        self.assert200(response)
        self.assertEqual(len(response.json), 1)
        self.assertEqual(response.json[0]["subject"]["name"], topic.name)
        self.assertEqual(response.json[0]["subject"]["page"], topic.self_web_url())

    def test_deleting_a_topic_drops_its_transfers(self):
        """A transfer left on a deleted topic made every transfer of its recipient unreadable."""
        user = self.login()
        topic = TopicFactory(owner=user)
        recipient_org, recipient_admin = self.request_transfer_to_an_organization(topic)

        response = self.delete(url_for("apiv2.topic", topic=topic))
        self.assertStatus(response, 204)

        self.login(recipient_admin)
        response = self.get(url_for("api.transfers", recipient=str(recipient_org.id)))
        self.assert200(response)
        self.assertEqual(response.json, [])

        response = self.get(url_for("api.notifications"))
        self.assert200(response)
        self.assertEqual(response.json["total"], 0)

    def request_transfer_to_an_organization(self, subject):
        recipient_admin = UserFactory()
        recipient_org = OrganizationFactory(admins=[recipient_admin])
        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {"class": subject.__class__.__name__, "id": str(subject.id)},
                "recipient": {"class": "Organization", "id": str(recipient_org.id)},
                "comment": faker.sentence(),
            },
        )
        self.assert201(response)
        return recipient_org, recipient_admin

    def test_purging_a_dataset_drops_the_notifications_of_its_transfers(self):
        """A notification left on a purged dataset made the notifications of its recipient
        unreadable."""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        _, recipient_admin = self.request_transfer_to_an_organization(dataset)
        dataset.deleted = datetime.now(UTC)
        dataset.save()

        purge_datasets()

        self.login(recipient_admin)
        response = self.get(url_for("api.notifications"))
        self.assert200(response)
        self.assertEqual(response.json["total"], 0)

    def test_purging_the_recipient_organization_drops_the_notifications_of_its_transfers(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        recipient_org, recipient_admin = self.request_transfer_to_an_organization(dataset)
        recipient_org.deleted = datetime.now(UTC)
        recipient_org.save()

        purge_organizations()

        self.login(recipient_admin)
        response = self.get(url_for("api.notifications"))
        self.assert200(response)
        self.assertEqual(response.json["total"], 0)

    def test_400_on_recipient_class_outside_persons(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {"class": "Dataset", "id": str(dataset.id)},
                "recipient": {"class": "Dataset", "id": str(dataset.id)},
                "comment": faker.sentence(),
            },
        )

        self.assert400(response)
        self.assertIn("recipient", response.json["errors"])

    def test_400_on_mongo_operators_as_subject_id(self):
        user = self.login()
        DatasetFactory(owner=user)
        recipient = UserFactory()

        response = self.post(
            url_for("api.transfers"),
            {
                "subject": {"class": "Dataset", "id": {"$ne": None}},
                "recipient": {"class": "User", "id": str(recipient.id)},
                "comment": faker.sentence(),
            },
        )

        self.assert400(response)
        self.assertIn("subject", response.json["errors"])

    def test_400_on_malformed_subject_reference(self):
        self.login()
        recipient = UserFactory()

        for subject in ("Dataset", {"class": "Dataset"}, {"class": "Dataset", "id": "not-an-id"}):
            response = self.post(
                url_for("api.transfers"),
                {
                    "subject": subject,
                    "recipient": {"class": "User", "id": str(recipient.id)},
                    "comment": faker.sentence(),
                },
            )

            self.assert400(response)
            self.assertIn("subject", response.json["errors"])

    def test_cannot_accept_or_refuse_transfer_after_accepting_or_refusing(self):
        user = self.login()
        new_user = UserFactory()
        dataset = DatasetFactory(owner=user)

        response = self._create_transfer(dataset, new_user)
        self.assert201(response)

        transfer = response.json

        self.login(new_user)
        response = self.post(url_for("api.transfer", id=transfer["id"]), {"response": "accept"})
        self.assert200(response)

        response = self.post(url_for("api.transfer", id=transfer["id"]), {"response": "accept"})
        self.assert400(response)

        response = self.post(url_for("api.transfer", id=transfer["id"]), {"response": "refuse"})
        self.assert400(response)

    def test_cannot_accept_a_transfer_requested_by_a_former_owner(self):
        attacker = UserFactory()
        attacker_org = OrganizationFactory(admins=[attacker])
        factories = {
            "Dataset": DatasetFactory,
            "Reuse": ReuseFactory,
            "Dataservice": DataserviceFactory,
            "Topic": TopicFactory,
        }
        self.assertEqual(sorted(factories), sorted(TRANSFERABLE_SUBJECTS))

        for class_name, factory in factories.items():
            accomplice = UserFactory()
            victim = UserFactory()
            subject = factory(organization=attacker_org)

            self.login(attacker)
            to_victim = self._create_transfer(subject, victim).json
            self.assert400(self._create_transfer(subject, accomplice))
            # As the API used to allow: a second pending transfer of the same object.
            stale = TransferFactory(owner=attacker_org, recipient=accomplice, subject=subject)

            self.login(victim)
            self.assert200(
                self.post(url_for("api.transfer", id=to_victim["id"]), {"response": "accept"})
            )

            self.login(accomplice)
            response = self.post(url_for("api.transfer", id=stale.id), {"response": "accept"})

            self.assertEqual(response.status_code, 404, f"stale {class_name} transfer accepted")
            subject.reload()
            self.assertEqual(subject.owner, victim, class_name)
            self.assertIsNone(subject.organization, class_name)

    def test_moving_a_subject_drops_its_pending_transfers(self):
        owner = UserFactory()
        recipient_admin = UserFactory()
        dataset = DatasetFactory(owner=owner)
        transfer = TransferFactory(
            owner=owner,
            recipient=OrganizationFactory(admins=[recipient_admin]),
            subject=dataset,
        )
        unmoved_transfer = TransferFactory(
            owner=owner, recipient=UserFactory(), subject=DatasetFactory(owner=owner)
        )
        self.assertEqual(Notification.objects(user=recipient_admin).count(), 1)

        self.login(AdminFactory())
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"organization": str(OrganizationFactory().id)}
        )

        self.assert200(response)
        self.assertEqual(Transfer.objects(id=transfer.id).count(), 0)
        self.assertEqual(Notification.objects(user=recipient_admin).count(), 0)
        self.assertEqual(Transfer.objects(id=unmoved_transfer.id).count(), 1)

    def test_editing_a_subject_keeps_its_pending_transfers(self):
        owner = self.login()
        dataset = DatasetFactory(owner=owner)
        transfer = TransferFactory(owner=owner, recipient=UserFactory(), subject=dataset)

        data = dataset.to_dict()
        data["title"] = "New title"
        response = self.put(url_for("api.dataset", dataset=dataset), data)

        self.assert200(response)
        self.assertEqual(Transfer.objects(id=transfer.id).count(), 1)

    def test_request_and_respond_to_transfer_with_non_object_body(self):
        user = self.login()
        new_user = UserFactory()
        dataset = DatasetFactory(owner=user)

        for body in ([1, 2, 3], 1, "subject"):
            response = self.post(url_for("api.transfers"), body)
            self.assert400(response)
            self.assertEqual(response.json["errors"], {"request": "expecting a JSON object"})

        response = self._create_transfer(dataset, new_user)
        self.assert201(response)
        transfer = response.json

        self.login(new_user)
        for body in ([1, 2, 3], 1, "response"):
            response = self.post(url_for("api.transfer", id=transfer["id"]), body)
            self.assert400(response)
            self.assertEqual(response.json["errors"], {"request": "expecting a JSON object"})

        response = self.get(url_for("api.transfer", id=transfer["id"]))
        self.assertEqual(response.json["status"], "pending")

    def test_only_the_parties_read_a_transfer(self):
        admin, editor = UserFactory(), UserFactory()
        recipient_admin, recipient_editor = UserFactory(), UserFactory()
        organization = OrganizationFactory(admins=[admin], editors=[editor])
        recipient = OrganizationFactory(admins=[recipient_admin], editors=[recipient_editor])
        dataset = DatasetFactory(organization=organization)

        self.login(admin)
        response = self._create_transfer(dataset, recipient)
        self.assert201(response)
        transfer_id = response.json["id"]

        def assert_only_the_parties_read_it():
            self.logout()
            self.assert401(self.get(url_for("api.transfer", id=transfer_id)))
            response = self.get(url_for("api.transfers", subject=str(dataset.id)))
            self.assertEqual(response.json, [])
            for stranger in (UserFactory(), editor, recipient_editor):
                self.login(stranger)
                self._assert_cannot_read(transfer_id, dataset)
            for reader in (admin, recipient_admin, AdminFactory()):
                self.login(reader)
                self._assert_can_read(transfer_id, dataset)

        assert_only_the_parties_read_it()

        # The dataset now belongs to the recipient, but the answer is addressed to the
        # organization which gave it.
        self.login(recipient_admin)
        self.assert200(self.post(url_for("api.transfer", id=transfer_id), {"response": "accept"}))

        assert_only_the_parties_read_it()

    def test_a_later_owner_does_not_read_the_previous_transfers(self):
        owner, first_recipient, later_owner = UserFactory(), UserFactory(), UserFactory()
        dataset = DatasetFactory(owner=owner)

        self.login(owner)
        response = self._create_transfer(dataset, first_recipient)
        self.assert201(response)
        transfer_id = response.json["id"]
        self.login(first_recipient)
        self.assert200(self.post(url_for("api.transfer", id=transfer_id), {"response": "refuse"}))

        dataset.reload()
        dataset.owner = later_owner
        dataset.save()

        self.login(later_owner)
        self._assert_cannot_read(transfer_id, dataset)

    def test_only_the_recipient_answers_a_transfer(self):
        owner = UserFactory()
        dataset = DatasetFactory(owner=owner)
        transfer = TransferFactory(owner=owner, recipient=UserFactory(), subject=dataset)

        for user in (owner, UserFactory()):
            self.login(user)
            for answer in ("accept", "refuse"):
                self.assert403(
                    self.post(url_for("api.transfer", id=transfer.id), {"response": answer})
                )

        transfer.reload()
        self.assertEqual(transfer.status, "pending")
        dataset.reload()
        self.assertEqual(dataset.owner, owner)

    def _assert_can_read(self, transfer_id: str, subject: Owned):
        self.assert200(self.get(url_for("api.transfer", id=transfer_id)))
        response = self.get(url_for("api.transfers", subject=str(subject.id)))
        self.assertEqual([transfer["id"] for transfer in response.json], [transfer_id])

    def _assert_cannot_read(self, transfer_id: str, subject: Owned):
        self.assert403(self.get(url_for("api.transfer", id=transfer_id)))
        response = self.get(url_for("api.transfers", subject=str(subject.id)))
        self.assertEqual(response.json, [])

    def _create_transfer(self, source: Owned, destination: User | Organization):
        return self.post(
            url_for("api.transfers"),
            {
                "subject": {
                    "class": source.__class__.__name__,
                    "id": str(source.id),
                },
                "recipient": {
                    "class": destination.__class__.__name__,
                    "id": str(destination.id),
                },
                "comment": "Some comment",
            },
        )
