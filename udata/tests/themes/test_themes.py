"""Unit tests for the bundled theme vocabulary helpers (`udata/core/themes`)."""

import pytest
from faker import Faker
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, SKOS

from udata.core.dataset.factories import DatasetFactory
from udata.core.themes import (
    HVD_SCHEME_URI,
    INSPIRE_GEMET_SCHEME_URI,
    INSPIRE_THEME_NAMESPACE,
    inspire_no_themes_query,
    inspire_themes_query,
    is_known_scheme,
    is_known_theme,
    resolve_label,
    scheme_label,
    theme,
    theme_label,
    theme_scheme_uri,
)
from udata.core.themes import (
    _data as themes_data,
)
from udata.core.themes.commands import parse_hvd, parse_inspire
from udata.models import Dataset
from udata.mongo.errors import FieldValidationError
from udata.mongo.theme_list_field import Theme, ThemeListField, ThemeScheme
from udata.tests import PytestOnlyTestCase
from udata.tests.api import PytestOnlyDBTestCase

faker = Faker()

LU_URI = "http://inspire.ec.europa.eu/theme/lu"
UNKNOWN_URI = "http://example.org/theme/unknown"
HVD_CATEGORY_URI = "http://data.europa.eu/bna/c_dd313021"


class VocabulariesTest(PytestOnlyDBTestCase):
    @pytest.fixture(autouse=True)
    def _app_context(self):
        with self.app.app_context():
            yield

    def test_label_resolution_order(self):
        assert resolve_label({"fr": "Usage des sols", "en": "Land use"}, "fr") == "Usage des sols"
        assert resolve_label({"fr": "Usage des sols", "en": "Land use"}, "de") == "Land use"
        assert resolve_label({"de": "Bodenbedeckung"}, "fr") == "Bodenbedeckung"
        assert resolve_label({}, "fr") is None
        assert resolve_label(None, "fr") is None

    def test_theme_label_default_language(self):
        assert theme_label(LU_URI) == "Usage des sols"

    def test_theme_label_language_override(self):
        assert theme_label(LU_URI, "en") == "Land use"
        assert theme_label(LU_URI, "xx") == "Land use"

    def test_theme_label_unknown_uri(self):
        assert theme_label(UNKNOWN_URI) is None

    def test_scheme_label(self):
        assert scheme_label(INSPIRE_THEME_NAMESPACE) == "Registre de thème INSPIRE"
        assert scheme_label(INSPIRE_THEME_NAMESPACE, "en") == "INSPIRE theme register"
        assert scheme_label(INSPIRE_GEMET_SCHEME_URI) == "Registre de thème INSPIRE"
        assert scheme_label(UNKNOWN_URI) is None

    def test_theme_enriched_object(self):
        assert theme(LU_URI) == {
            "uri": LU_URI,
            "label": "Usage des sols",
            "scheme": {"uri": INSPIRE_THEME_NAMESPACE, "label": "Registre de thème INSPIRE"},
        }

    def test_theme_enriched_object_language_override(self):
        assert theme(LU_URI, "en")["label"] == "Land use"

    def test_theme_unknown_uri(self):
        assert theme(UNKNOWN_URI) is None

    def test_scheme_classification(self):
        assert is_known_scheme(INSPIRE_THEME_NAMESPACE)
        assert is_known_scheme(INSPIRE_GEMET_SCHEME_URI)
        assert is_known_scheme(HVD_SCHEME_URI)
        assert not is_known_scheme(UNKNOWN_URI)

    def test_known_theme(self):
        assert is_known_theme(LU_URI)
        assert is_known_theme(HVD_CATEGORY_URI)
        assert not is_known_theme(UNKNOWN_URI)

    def test_hvd_theme_label_and_enrichment(self):
        assert theme_label(HVD_CATEGORY_URI) == "Observation de la terre et environnement"
        assert theme_label(HVD_CATEGORY_URI, "en") == "Earth observation and environment"
        assert theme(HVD_CATEGORY_URI) == {
            "uri": HVD_CATEGORY_URI,
            "label": "Observation de la terre et environnement",
            "scheme": {"uri": HVD_SCHEME_URI, "label": "High-value dataset categories"},
        }

    def test_concept_scheme_resolution(self):
        assert theme_scheme_uri(LU_URI) == INSPIRE_THEME_NAMESPACE
        assert theme_scheme_uri(INSPIRE_THEME_NAMESPACE + "/") is None
        assert theme_scheme_uri(HVD_CATEGORY_URI) == HVD_SCHEME_URI
        assert theme_scheme_uri(UNKNOWN_URI) is None

    def test_inspire_queries_match_theme(self):
        dataset = DatasetFactory(
            themes=[{"uri": LU_URI, "scheme": {"uri": INSPIRE_THEME_NAMESPACE}}]
        )
        assert dataset in Dataset.objects(inspire_themes_query())
        assert dataset not in Dataset.objects(inspire_no_themes_query())

    def test_inspire_queries_ignore_tags(self):
        dataset = DatasetFactory(tags=["inspire"])
        assert dataset not in Dataset.objects(inspire_themes_query())
        assert dataset in Dataset.objects(inspire_no_themes_query())

    def test_inspire_no_themes_query_matches_document_without_themes(self):
        dataset = DatasetFactory(tags=["unrelated"])
        assert dataset not in Dataset.objects(inspire_themes_query())
        assert dataset in Dataset.objects(inspire_no_themes_query())

    def test_queries_are_logical_duals(self):
        with_theme = DatasetFactory(
            themes=[{"uri": LU_URI, "scheme": {"uri": INSPIRE_THEME_NAMESPACE}}]
        )
        with_tag = DatasetFactory(tags=["inspire"])
        without = DatasetFactory(tags=["unrelated"])

        add = set(Dataset.objects(inspire_themes_query()).values_list("id"))
        remove = set(Dataset.objects(inspire_no_themes_query()).values_list("id"))

        assert {d.id for d in (with_theme, with_tag, without)} == add | remove
        assert add & remove == set()
        assert with_theme.id in add
        assert with_tag.id in remove and without.id in remove

    def test_bundled_data_concept_counts(self):
        counts = {}
        for scheme in themes_data()["schemes"].values():
            counts[scheme["uri"]] = len(scheme["concepts"])
        assert counts == {
            INSPIRE_THEME_NAMESPACE: 35,
            HVD_SCHEME_URI: 96,
        }


class ThemesRefreshCommandTest(PytestOnlyTestCase):
    def test_parse_inspire_collects_concepts_and_labels(self):
        scheme = URIRef(INSPIRE_THEME_NAMESPACE)
        lu = URIRef(LU_URI)
        g = Graph()
        g.add((scheme, RDF.type, SKOS.ConceptScheme))
        g.add((scheme, SKOS.prefLabel, Literal("INSPIRE theme register", lang="en")))
        g.add((lu, RDF.type, SKOS.Concept))
        g.add((lu, SKOS.prefLabel, Literal("Land use", lang="en")))
        g.add((lu, SKOS.prefLabel, Literal("Usage des sols", lang="fr")))
        g.add(
            (
                URIRef("http://example.org/not-inspire"),
                SKOS.prefLabel,
                Literal("Unrelated"),
            )
        )

        scheme_data = parse_inspire(g)

        assert scheme_data["uri"] == INSPIRE_THEME_NAMESPACE
        assert scheme_data["label"] == {"en": "INSPIRE theme register"}
        assert scheme_data["concepts"] == {
            LU_URI: {"en": "Land use", "fr": "Usage des sols"},
        }

    def test_parse_hvd_collects_all_categories(self):
        main = URIRef("http://data.europa.eu/bna/c_dd313021")
        sub = URIRef("http://data.europa.eu/bna/c_subcategory")
        g = Graph()
        g.add((URIRef(HVD_SCHEME_URI), RDF.type, SKOS.ConceptScheme))
        g.add(
            (
                URIRef(HVD_SCHEME_URI),
                SKOS.prefLabel,
                Literal("High-value dataset categories", lang="en"),
            )
        )
        g.add((main, RDF.type, SKOS.Concept))
        g.add((main, SKOS.prefLabel, Literal("Geospatiales", lang="fr")))
        g.add((sub, RDF.type, SKOS.Concept))
        g.add((sub, SKOS.prefLabel, Literal("Sous-catégorie", lang="fr")))
        g.add((sub, SKOS.broader, main))

        scheme_data = parse_hvd(g)

        assert scheme_data["uri"] == HVD_SCHEME_URI
        assert scheme_data["concepts"] == {
            "http://data.europa.eu/bna/c_dd313021": {"fr": "Geospatiales"},
            "http://data.europa.eu/bna/c_subcategory": {"fr": "Sous-catégorie"},
        }

    def test_refresh_raises_when_a_dump_has_no_concepts(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from click.testing import CliRunner

        from udata.core.themes.commands import refresh

        with (
            mock.patch("udata.core.themes.commands._load_graph", return_value=Graph()),
            mock.patch(
                "udata.core.themes.commands.parse_inspire",
                return_value={"uri": INSPIRE_THEME_NAMESPACE, "label": {}, "concepts": {}},
            ),
            mock.patch(
                "udata.core.themes.commands.parse_hvd",
                return_value={
                    "uri": HVD_SCHEME_URI,
                    "label": {},
                    "concepts": {HVD_CATEGORY_URI: {"fr": "Geospatiales"}},
                },
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            out = Path(tmp) / "themes.json"
            result = CliRunner().invoke(refresh, ["inspire.rdf", "hvd.rdf", "--out", str(out)])
            assert isinstance(result.exception, ValueError)
            assert "No concepts found in the INSPIRE dump" in str(result.exception)
            assert not Path(out).exists()

    def test_refresh_writes_bundle_when_both_dumps_have_concepts(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from click.testing import CliRunner

        from udata.core.themes.commands import refresh

        with (
            mock.patch("udata.core.themes.commands._load_graph", return_value=Graph()),
            mock.patch(
                "udata.core.themes.commands.parse_inspire",
                return_value={
                    "uri": INSPIRE_THEME_NAMESPACE,
                    "label": {"en": "INSPIRE theme register"},
                    "concepts": {LU_URI: {"fr": "Usage des sols", "en": "Land use"}},
                },
            ),
            mock.patch(
                "udata.core.themes.commands.parse_hvd",
                return_value={
                    "uri": HVD_SCHEME_URI,
                    "label": {"en": "High-value dataset categories"},
                    "concepts": {HVD_CATEGORY_URI: {"fr": "Geospatiales"}},
                },
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            out = Path(tmp) / "themes.json"
            result = CliRunner().invoke(refresh, ["inspire.rdf", "hvd.rdf", "--out", str(out)])
            assert result.exit_code == 0, result.output
            written = json.loads(out.read_text(encoding="utf-8"))
            assert written["schemes"][INSPIRE_THEME_NAMESPACE]["concepts"][LU_URI] == {
                "fr": "Usage des sols",
                "en": "Land use",
            }
            assert written["schemes"][HVD_SCHEME_URI]["concepts"][HVD_CATEGORY_URI] == {
                "fr": "Geospatiales"
            }


class ThemeListFieldTest(PytestOnlyTestCase):
    def test_from_input_known_scheme_is_enriched(self):
        themes = ThemeListField.from_input([{"uri": LU_URI}])
        assert len(themes) == 1
        theme = themes[0]
        assert theme.to_mongo().to_dict() == {
            "uri": LU_URI,
            "label": "Usage des sols",
            "scheme": {
                "uri": INSPIRE_THEME_NAMESPACE,
                "label": "Registre de thème INSPIRE",
            },
        }

    def test_from_input_unknown_scheme_keeps_full_object(self):
        theme = ThemeListField.from_input(
            [
                {
                    "uri": "http://example.org/theme/t1",
                    "label": "Custom",
                    "scheme": {"uri": "http://example.org/s", "label": "Custom scheme"},
                }
            ]
        )[0]
        assert theme.to_mongo().to_dict() == {
            "uri": "http://example.org/theme/t1",
            "label": "Custom",
            "scheme": {"uri": "http://example.org/s", "label": "Custom scheme"},
        }

    def test_from_input_unknown_scheme_bare_uri_has_no_scheme(self):
        theme = ThemeListField.from_input([{"uri": "http://example.org/theme/t1"}])[0]
        assert theme.uri == "http://example.org/theme/t1"
        assert theme.scheme is None

    def test_from_input_rejects_malformed_uri(self):
        for bad in ("", "   ", 123, {"nested": "uri"}):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([{"uri": bad}])

    def test_from_input_rejects_unsafe_uri_schemes(self):
        for bad in ("javascript:alert(1)", "data:text/plain;base64,SGVsbG8="):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([{"uri": bad}])

    def test_from_input_rejects_non_uri_string(self):
        for bad in ("not-a-uri", "http://", "usage des sols"):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([{"uri": bad}])

    def test_from_input_rejects_uri_with_inner_whitespace(self):
        for bad in (
            "http://example.org/theme with space",
            "http://example.org\t/theme",
            "h\tttp://example.org",
        ):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([{"uri": bad}])

    def test_from_input_rejects_malformed_scheme(self):
        for bad in ("http://example.org/s", ["x"], 42, {"uri": 123}):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([{"uri": "http://example.org/theme/t1", "scheme": bad}])

    def test_from_input_rejects_blank_scheme_uri(self):
        with pytest.raises(FieldValidationError):
            ThemeListField.from_input(
                [{"uri": "http://example.org/theme/t1", "scheme": {"uri": "   "}}]
            )
        with pytest.raises(FieldValidationError):
            ThemeListField.from_input(
                [{"uri": "http://example.org/theme/t1", "scheme": {"uri": "not-a-uri"}}]
            )

    def test_from_input_rejects_non_string_labels(self):
        for payload in (
            {"uri": "http://example.org/theme/t1", "label": 123},
            {"uri": "http://example.org/theme/t1", "label": ["Custom"]},
            {
                "uri": "http://example.org/theme/t1",
                "scheme": {"uri": "http://example.org/s", "label": 42},
            },
            {"uri": "http://example.org/theme/t1", "scheme": {"label": True}},
        ):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([payload])

    def test_from_input_scheme_with_label_only_is_kept(self):
        theme = ThemeListField.from_input(
            [{"uri": "http://example.org/theme/t1", "scheme": {"label": "Custom"}}]
        )[0]
        assert theme.scheme.uri is None
        assert theme.scheme.label == "Custom"

    def test_from_input_rejects_theme_instance_without_valid_uri(self):
        for item in (Theme(), Theme(uri="not-a-uri"), Theme(uri="")):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input([item])

    def test_from_input_concept_outside_bundle_stored_as_is(self):
        themes = ThemeListField.from_input([{"uri": INSPIRE_THEME_NAMESPACE + "/not-a-concept"}])
        assert len(themes) == 1
        theme = themes[0]
        assert theme.uri == INSPIRE_THEME_NAMESPACE + "/not-a-concept"
        assert theme.label is None
        assert theme.scheme is None

    def test_from_input_accepts_none_and_empty(self):
        assert ThemeListField.from_input(None) == []
        assert ThemeListField.from_input([]) == []

    def test_from_input_rejects_non_list_payload(self):
        for bad in ({"uri": LU_URI}, [None]):
            with pytest.raises(FieldValidationError):
                ThemeListField.from_input(bad)

    def test_from_input_accepts_theme_instances(self):
        theme = Theme(
            uri="http://example.org/theme/t1",
            scheme=ThemeScheme(uri="http://example.org/s"),
        )
        assert ThemeListField.from_input([theme]) == [theme]

    def test_form_field_process_formdata_rejects_nested_list_value(self):
        from wtforms import Form as WTForm
        from wtforms.validators import ValidationError

        from udata.forms.fields import ThemeListField as FormThemeListField

        field = FormThemeListField(_form=WTForm(), name="themes")
        # The list-of-lists unwrapping was removed: `valuelist` is passed
        # straight to `from_input`, so a single list-wrapped value is invalid.
        with pytest.raises(ValidationError):
            field.process_formdata([[{"uri": UNKNOWN_URI, "scheme": {"label": "Custom"}}]])

    def test_form_field_process_formdata_multi_value(self):
        from wtforms import Form as WTForm

        from udata.forms.fields import ThemeListField as FormThemeListField

        field = FormThemeListField(_form=WTForm(), name="themes")
        field.process_formdata([{"uri": LU_URI}, {"uri": UNKNOWN_URI}])
        assert [theme.uri for theme in field.data] == [LU_URI, UNKNOWN_URI]

    def test_form_field_process_formdata_empty_clears(self):
        from wtforms import Form as WTForm

        from udata.forms.fields import ThemeListField as FormThemeListField

        field = FormThemeListField(_form=WTForm(), name="themes")
        field.process_formdata([])
        assert field.data == []

    def test_form_field_process_formdata_invalid_raises_validation_error(self):
        from wtforms import Form as WTForm
        from wtforms.validators import ValidationError

        from udata.forms.fields import ThemeListField as FormThemeListField

        field = FormThemeListField(_form=WTForm(), name="themes")
        with pytest.raises(ValidationError):
            field.process_formdata([[{"uri": "not-a-uri"}]])
