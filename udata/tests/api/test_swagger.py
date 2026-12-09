import json
import re
from urllib.parse import unquote

from flask import url_for
from flask_restx import schemas

from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import assert200


class SwaggerBlueprintTest(PytestOnlyAPITestCase):
    def test_swagger_resource_type(self):
        response = self.get(url_for("api.specs"))
        assert200(response)
        swagger = json.loads(response.data)
        expected = swagger["paths"]["/datasets/{dataset}/resources/"]
        expected = expected["put"]["responses"]["200"]["schema"]["type"]
        assert expected == "array"

    def test_swagger_specs_validate(self):
        response = self.get(url_for("api.specs"))
        try:
            schemas.validate(response.json)
        except schemas.SchemaValidationError as e:
            print(e.errors)
            raise

    def test_swagger_declares_https_scheme(self):
        response = self.get(url_for("api.specs"))
        assert200(response)
        assert response.json["schemes"] == ["https"]

    def test_swagger_documents_filtering_arguments(self):
        """Endpoints filtering or paginating their results declare the arguments they read."""
        response = self.get(url_for("api.specs"))
        paths = response.json["paths"]
        expectations = {
            "/organizations/{org}/catalog": {"page", "page_size"},
            "/organizations/{org}/contacts/": {"page", "page_size"},
            "/users/{user}/contacts/": {"page", "page_size"},
            "/transfer/": {"subject", "subject_type", "recipient", "status"},
        }
        for path, expected in expectations.items():
            documented = {param["name"] for param in paths[path]["get"]["parameters"]}
            assert expected <= documented, f"{path} misses {expected - documented}"

    def test_swagger_defines_every_referenced_model(self):
        response = self.get(url_for("api.specs"))
        definitions = response.json["definitions"]
        references = {
            unquote(name)
            for name in re.findall(r'"#/definitions/([^"]+)"', json.dumps(response.json))
        }
        assert references - definitions.keys() == set()

    def test_swagger_documents_the_choices_of_generic_fields(self):
        """A generic field names its concrete class under a key, so the specs list the
        accepted class names and the model of each one."""
        response = self.get(url_for("api.specs"))
        definitions = response.json["definitions"]
        filters = definitions["DataSeries (read)"]["properties"]["filters"]
        blocs = definitions["Post (read)"]["properties"]["blocs"]["items"]

        assert filters["required"] == ["_cls"]
        assert filters["properties"]["_cls"]["enum"] == ["AndFilters", "Filter", "OrFilters"]
        assert filters["x-oneOf"] == [
            {"$ref": "#/definitions/AndFilters (read)"},
            {"$ref": "#/definitions/Filter (read)"},
            {"$ref": "#/definitions/OrFilters (read)"},
        ]
        assert blocs["required"] == ["class"]
        assert "DatasetBloc" in blocs["properties"]["class"]["enum"]
        assert {"$ref": "#/definitions/DatasetBloc (read)"} in blocs["x-oneOf"]
        assert "DatasetBloc (read)" in definitions
