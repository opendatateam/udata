import json

from flask import url_for
from flask_restx import schemas

from udata.core.dataset.factories import DatasetFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import assert200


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
        reference = definitions["DatasetReference"]

        child = DatasetFactory(parent=DatasetFactory())
        response = self.get(url_for("apiv2.dataset", dataset=child.id))
        assert200(response)

        assert set(reference.get("required", [])) <= set(response.json["parent"])
        assert set(reference["properties"]) <= set(response.json["parent"])
