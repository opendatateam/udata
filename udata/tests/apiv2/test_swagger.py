import json

from flask import url_for
from flask_restx import schemas

from udata.core.dataset.factories import DatasetFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import assert200


def documented_properties(definitions: dict, name: str) -> set[str]:
    """The properties of a model, including those of the models it inherits from (`allOf`)."""
    properties = set()
    for part in definitions[name].get("allOf", [definitions[name]]):
        if "$ref" in part:
            properties |= documented_properties(definitions, part["$ref"].rsplit("/", 1)[-1])
        else:
            properties |= set(part["properties"])
    return properties


class SwaggerBlueprintTest(PytestOnlyAPITestCase):
    def test_swagger_resource_type(self):
        response = self.get(url_for("apiv2.specs"))
        assert200(response)
        swagger = json.loads(response.data)
        expected = swagger["paths"]["/datasets/{dataset}/resources/"]
        expected = expected["get"]["responses"]["200"]["schema"]["$ref"]
        assert expected == "#/definitions/ResourcePage"

    def test_swagger_specs_validate(self):
        response = self.get(url_for("apiv2.specs"))
        try:
            schemas.validate(response.json)
        except schemas.SchemaValidationError as e:
            print(e.errors)
            raise

    def test_dataset_parent_matches_its_documented_model(self):
        definitions = self.get(url_for("apiv2.specs")).json["definitions"]
        documented = definitions["Dataset"]["properties"]["parent"]
        assert documented["allOf"] == [{"$ref": "#/definitions/DatasetReference"}]
        reference = documented_properties(definitions, "DatasetReference")

        child = DatasetFactory(parent=DatasetFactory())
        response = self.get(url_for("apiv2.dataset", dataset=child.id))
        assert200(response)

        assert reference == set(response.json["parent"])

    def test_references_document_their_id_and_class(self):
        definitions = self.get(url_for("apiv2.specs")).json["definitions"]
        for name in (
            "DatasetReference",
            "GeoZoneReference",
            "OrganizationReference",
            "ReuseReference",
            "UserReference",
            "UserReferenceWithEmail",
        ):
            assert {"id", "class"} <= documented_properties(definitions, name), name
