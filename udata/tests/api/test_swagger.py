import json
import re
from urllib.parse import unquote

import pytest
from flask import url_for
from flask_restx import Api, Model, schemas
from flask_restx import fields as restx_fields
from flask_restx.mask import Mask

from udata.api import UDataApi, UDataSwagger
from udata.api_fields import GenericField
from udata.core.edito_blocs.base import ACCORDION_BLOCS, COLUMN_BLOCS, SECTION_BLOCS
from udata.core.edito_blocs.models import (
    DATASERVICE_CARD_MASK,
    DATASET_CARD_MASK,
    REUSE_CARD_MASK,
)
from udata.tests import PytestOnlyTestCase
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
        assert blocs["x-oneOf"] == [{"$ref": "#/definitions/SectionBloc (read)"}]
        assert "SectionBloc (read)" in definitions

    def test_swagger_documents_only_the_blocs_each_level_accepts(self):
        definitions = self.get(url_for("api.specs")).json["definitions"]

        def classes(model, prop):
            return definitions[model]["properties"][prop]["items"]["properties"]["class"]["enum"]

        assert classes("Post (write)", "blocs") == ["SectionBloc"]
        assert classes("Organization (write)", "presentation_blocs") == ["SectionBloc"]
        assert classes("Site (write)", "datasets_blocs") == ["SectionBloc"]
        assert classes("SectionBloc (write)", "blocs") == sorted(SECTION_BLOCS)
        assert classes("ColumnBloc (write)", "blocs") == sorted(COLUMN_BLOCS)
        assert classes("AccordionItemBloc (write)", "content") == sorted(ACCORDION_BLOCS)

    def test_swagger_documents_only_the_fields_a_bloc_card_returns(self):
        definitions = self.get(url_for("api.specs")).json["definitions"]
        for model, mask in (
            ("Dataset (card)", DATASET_CARD_MASK),
            ("Reuse (card)", REUSE_CARD_MASK),
            ("Dataservice (card)", DATASERVICE_CARD_MASK),
        ):
            assert definitions[model]["properties"].keys() == Mask(mask).keys()

    def test_swagger_documents_a_single_dataset_reference(self):
        """Assignments, notifications and harvest items all return the same reference."""
        definitions = self.get(url_for("api.specs")).json["definitions"]
        own = definitions["DatasetReference"]["allOf"][1]["properties"]
        assert own.keys() == {"title", "acronym", "uri", "page"}


class UDataSwaggerTest(PytestOnlyTestCase):
    def test_generic_choices_missing_from_the_api_are_added_with_what_they_nest(self):
        target = Api()
        nested = Model("Point", {"x": restx_fields.Float()})
        choice = Model("Circle", {"center": restx_fields.Nested(nested)})

        UDataSwagger(target).register_field(GenericField({"Circle": choice}))

        assert target.models == {"Circle": choice, "Point": nested}

    def test_generic_choice_copied_with_inherit_is_the_same_model(self):
        target = Api()
        choice = Model("Circle", {"radius": restx_fields.Float()})
        target.inherit("Circle", choice)

        UDataSwagger(target).register_field(GenericField({"Circle": choice}))

    def test_generic_choice_named_like_another_model_of_the_api_fails(self):
        target = Api()
        target.model("Point", {"x": restx_fields.Float()})
        nested = Model("Point", {"latitude": restx_fields.Float()})
        choice = Model("Circle", {"center": restx_fields.Nested(nested)})

        with pytest.raises(ValueError, match="Two different models are named 'Point'"):
            UDataSwagger(target).register_field(GenericField({"Circle": choice}))

    def test_a_model_never_declared_outside_generic_choices_still_fails(self):
        target = Api()
        model = Model("Circle", {"center": restx_fields.Nested(Model("Point", {}))})
        target.add_model("Circle", model)

        with pytest.raises(ValueError, match="Model Point not registered"):
            UDataSwagger(target).register_model(model)

    def test_specs_failing_to_build_are_answered_with_an_error(self, mocker, caplog):
        mocker.patch.object(UDataSwagger, "as_dict", side_effect=ValueError("broken"))

        assert UDataApi().__schema__ == {"error": "Unable to render schema"}
        assert "Unable to render schema" in caplog.text
