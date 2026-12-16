import ast
import hashlib
import inspect
import json

import pytest
from rdflib import (
    BNode,
    Graph,
    Literal,
    URIRef,
)
from rdflib import parser as rdflib_parser
from rdflib.resource import Resource as RdfResource

from udata.core.organization.factories import OrganizationFactory
from udata.core.themes import scheme_label, theme_label
from udata.models import ContactPoint
from udata.mongo.theme_list_field import Theme, ThemeScheme
from udata.rdf import (
    ACCEPTED_MIME_TYPES,
    AGENT_ROLE_TO_RDF_PREDICATE,
    CONTACT_POINT_ENTITY_TO_ROLE,
    DCAT,
    DCT,
    FOAF,
    FORMAT_MAP,
    ORG,
    RDF,
    RDFS,
    SKOS,
    VCARD,
    contact_point_from_foaf,
    contact_point_from_vcard,
    contact_points_from_rdf,
    contact_points_to_rdf,
    guess_format,
    keywords_from_rdf,
    negociate_content,
    serialize_value,
    theme_from_rdf,
    theme_to_rdf,
    themes_from_rdf,
    vocabulary_key,
    want_rdf,
)
from udata.ssrf import BlockedAddressError
from udata.tests import PytestOnlyTestCase, TestCase
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import argvalues


class ContentNegociationTest(TestCase):
    def test_find_format_from_accept_header(self):
        for mime, expected in ACCEPTED_MIME_TYPES.items():
            headers = {"accept": mime}
            with self.app.test_request_context(headers=headers):
                self.assertEqual(negociate_content(), expected)

    def test_default_format_if_no_accept_header(self):
        with self.app.test_request_context():
            self.assertEqual(negociate_content(default="json-ld"), "json-ld")

    def test_default_format_if_unkown_accept_header(self):
        headers = {"accept": "what/ever"}
        with self.app.test_request_context(headers=headers):
            self.assertEqual(negociate_content(default="json-ld"), "json-ld")

    def test_support_accept_header_multiple_form(self):
        headers = {"accept": "application/xml, application/json"}
        with self.app.test_request_context(headers=headers):
            self.assertEqual(negociate_content(), "xml")

    def test_support_accept_header_multiple_form_with_ponderation(self):
        headers = {"accept": "application/xml;q=0.8, application/json;q=0.9"}
        with self.app.test_request_context(headers=headers):
            self.assertEqual(negociate_content(), "json-ld")

    def test_match_known_format_in_accept_header(self):
        headers = {"accept": "what/ever, application/xml"}
        with self.app.test_request_context(headers=headers):
            self.assertEqual(negociate_content(), "xml")

    def test_want_rdf(self):
        for mimetype in "application/xml", "application/json":
            headers = {"accept": mimetype}
            with self.app.test_request_context(headers=headers):
                self.assertTrue(want_rdf())

    def test_want_html(self):
        for mimetype in "text/html", "application/xhtml+xml":
            headers = {"accept": mimetype}
            with self.app.test_request_context(headers=headers):
                self.assertFalse(want_rdf())

        with self.app.test_request_context():
            self.assertFalse(want_rdf())


@pytest.mark.usefixtures("no_ambient_proxy")
class RdflibLocationTest(PytestOnlyTestCase):
    def test_guarded_rdflib_loader_is_the_reviewed_one(self):
        # udata.rdf guards rdflib through two private names: an rdflib upgrade that changes the
        # code around them could reopen the SSRF without any behaviour test noticing.
        # The names are already replaced here: read the originals from the module source.
        module_source = inspect.getsource(rdflib_parser)
        reviewed = {
            "_create_input_source_from_location": "51aba9c10f00e1f48391b1dc0c820abb9435fb3de836430e0c1184076b2583c3",
            "URLInputSource": "bfbb31e44e090c3112d0f1b12b6e3b3d64c4850f7247682193537f945aa7323e",
        }
        found = {
            node.name: ast.get_source_segment(module_source, node)
            for node in ast.parse(module_source).body
            if getattr(node, "name", None) in reviewed
        }
        assert found.keys() == reviewed.keys()
        for name, source in found.items():
            assert hashlib.sha256(source.encode()).hexdigest() == reviewed[name], (
                f"rdflib changed {name}, which udata.rdf relies on to guard its loader: "
                "review its diff, then update this hash"
            )

    def test_parsed_url_is_fetched(self, rmock):
        rmock.get(
            "http://data.test.org/catalog.ttl",
            text=f"<http://data.test.org/catalog> a <{DCAT.Catalog}> .",
            headers={"Content-Type": "text/turtle; charset=utf-8"},
        )

        graph = Graph().parse("http://data.test.org/catalog.ttl")

        assert (URIRef("http://data.test.org/catalog"), RDF.type, DCAT.Catalog) in graph

    def test_parsed_local_path_is_never_read(self, tmp_path):
        catalog = tmp_path / "catalog.ttl"
        catalog.write_text(f"<http://data.test.org/catalog> a <{DCAT.Catalog}> .")

        with pytest.raises(BlockedAddressError, match="scheme ''"):
            Graph().parse(str(catalog), format="turtle")

    def test_remote_context_is_fetched(self, rmock):
        rmock.get("http://data.test.org/context.jsonld", json={"@context": {"@vocab": str(DCAT)}})
        data = json.dumps(
            {
                "@context": "http://data.test.org/context.jsonld",
                "@id": "http://data.test.org/catalog",
                "@type": "Catalog",
            }
        )

        graph = Graph().parse(data=data, format="json-ld")

        assert (URIRef("http://data.test.org/catalog"), RDF.type, DCAT.Catalog) in graph

    def test_remote_context_follows_its_jsonld_alternate(self, rmock):
        rmock.get(
            "http://data.test.org/vocab",
            text="<html></html>",
            headers={
                "Content-Type": "text/html",
                "Link": '</vocab/context.jsonld>; rel="alternate"; type="application/ld+json"',
            },
        )
        rmock.get(
            "http://data.test.org/vocab/context.jsonld", json={"@context": {"@vocab": str(DCAT)}}
        )
        data = json.dumps(
            {
                "@context": "http://data.test.org/vocab",
                "@id": "http://data.test.org/catalog",
                "@type": "Catalog",
            }
        )

        graph = Graph().parse(data=data, format="json-ld")

        assert (URIRef("http://data.test.org/catalog"), RDF.type, DCAT.Catalog) in graph

    def test_remote_context_alternate_goes_through_the_guard(self, rmock):
        rmock.get(
            "http://data.test.org/vocab",
            text="<html></html>",
            headers={
                "Content-Type": "text/html",
                "Link": '<file:///etc/passwd>; rel="alternate"; type="application/ld+json"',
            },
        )
        data = json.dumps({"@context": "http://data.test.org/vocab", "@type": "Catalog"})

        with pytest.raises(BlockedAddressError, match="scheme 'file'"):
            Graph().parse(data=data, format="json-ld")

    @pytest.mark.options(URLS_ALLOW_LOCAL=False)
    def test_remote_context_on_a_loopback_address_is_blocked(self):
        # Deliberately no rmock: requests_mock substitutes the session adapter,
        # which is precisely the guard under test.
        data = json.dumps({"@context": "http://127.0.0.1:9/context.jsonld", "@type": "Catalog"})

        with pytest.raises(BlockedAddressError, match="loopback"):
            Graph().parse(data=data, format="json-ld")

    def test_remote_context_is_never_read_from_a_local_file(self, tmp_path):
        context = tmp_path / "context.jsonld"
        context.write_text(json.dumps({"@context": {"@vocab": str(DCAT)}}))
        data = json.dumps({"@context": context.as_uri(), "@type": "Catalog"})

        with pytest.raises(BlockedAddressError, match="scheme 'file'"):
            Graph().parse(data=data, format="json-ld")


class GuessFormatTest:
    @pytest.mark.parametrize("suffix,expected", FORMAT_MAP.items())
    def test_guess_from_extension(self, suffix, expected):
        assert guess_format(f"resource.{suffix}") == expected

    @pytest.mark.parametrize("mime,expected", ACCEPTED_MIME_TYPES.items())
    def test_guess_from_mime_type(self, mime, expected):
        assert guess_format(mime) == expected

    def test_unkown_extension(self):
        assert guess_format("resource.unknonn") is None

    def test_unkown_mime(self):
        assert guess_format("unknown/mime") is None


class RdfUtilsTest(PytestOnlyTestCase):
    @pytest.mark.parametrize(
        "value,expected",
        argvalues(
            [
                (URIRef("http://example.com/foo"), "http://example.com/foo", "uriref"),
                (Literal("foo"), "foo", "literal-str"),
                (Literal(42), 42, "literal-int"),
                (Literal("foo", lang="fr"), "foo", "literal-lang"),
                (BNode(), None, "bnode"),
                (
                    Graph().resource(URIRef("http://example.com/foo")),
                    "http://example.com/foo",
                    "resource-uriref",
                ),
                (Graph().resource(Literal("foo")), "foo", "resource-literal"),
                (Graph().resource(BNode()), None, "resource-bnode"),
            ]
        ),
    )
    def test_serialize_value_types(self, value, expected):
        assert serialize_value(value) == expected

    @pytest.mark.parametrize(
        "unwrap,expected",
        argvalues(
            [
                ([DCT.title], "title", "title"),
                ([RDFS.label], "label", "label"),
                ([SKOS.prefLabel], "http://example.com/foo", "missing"),
                ([SKOS.altLabel], "http://example.com/foo", "empty"),
                ([SKOS.note], "http://example.com/foo", "bnode"),
                ([RDFS.label, DCT.title], "label", "in-order"),
                ([SKOS.prefLabel, DCT.title], "title", "skip-missing"),
                ([SKOS.altLabel, DCT.title], "title", "skip-empty"),
                ([SKOS.note, DCT.title], "title", "skip-bnode"),
                ([], "http://example.com/foo", "no-list"),
                (None, "http://example.com/foo", "none"),
            ]
        ),
    )
    def test_serialize_value_unwrap(self, unwrap, expected):
        graph = Graph()
        node = URIRef("http://example.com/foo")
        graph.add((node, DCT.title, Literal("title")))
        graph.add((node, RDFS.label, Literal("label")))
        graph.add((node, SKOS.altLabel, Literal("")))
        graph.add((node, SKOS.note, BNode()))

        assert serialize_value(graph.resource(node), unwrap=unwrap) == expected

    def test_serialize_value_unwrap_no_match_bnode(self):
        graph = Graph()
        node = BNode()
        graph.add((node, DCT.title, Literal("title")))

        assert serialize_value(graph.resource(node), unwrap=[SKOS.prefLabel]) is None


class ContactToRdfTest:
    def test_contact_points_to_rdf(self):
        contact = ContactPoint(
            name="Organization contact",
            email="hello@its.me",
            contact_form="https://data.support.com",
        )

        contact_rdfs = contact_points_to_rdf([contact], None)

        for contact_point, predicate in contact_rdfs:
            assert contact_point.value(RDF.type).identifier == VCARD.Kind
            assert contact_point.value(VCARD.fn) == Literal("Organization contact")
            assert contact_point.value(VCARD.hasEmail).identifier == URIRef("mailto:hello@its.me")
            assert contact_point.value(VCARD.hasURL).identifier == URIRef(
                "https://data.support.com"
            )
            # Default predicate is "contact"
            assert predicate == DCAT.contactPoint

    @pytest.mark.parametrize("role", ["contact", "creator"], ids=["vcard", "foaf"])
    def test_contact_points_to_rdf_without_a_name(self, role):
        contact = ContactPoint(email="hello@its.me", role=role)

        contact_rdfs = contact_points_to_rdf([contact], None)

        for contact_point, _predicate in contact_rdfs:
            assert contact_point.value(VCARD.fn) is None
            assert contact_point.value(FOAF.name) is None
            assert contact_point.value(VCARD.hasEmail) or contact_point.value(FOAF.mbox)

    @pytest.mark.parametrize("role,predicate", AGENT_ROLE_TO_RDF_PREDICATE.items())
    def test_contact_points_to_rdf_roles(self, role, predicate):
        contact = ContactPoint(
            name="Organization contact",
            email="hello@its.me",
            contact_form="https://data.support.com",
            role=role,
        )

        contact_rdfs = contact_points_to_rdf([contact], None)

        for contact_point, contact_point_predicate in contact_rdfs:
            assert contact_point_predicate == predicate
            if predicate == DCAT.contactPoint:
                assert contact_point.value(RDF.type).identifier == VCARD.Kind
                assert contact_point.value(VCARD.fn) == Literal("Organization contact")
                assert contact_point.value(VCARD.hasEmail).identifier == URIRef(
                    "mailto:hello@its.me"
                )
                assert contact_point.value(VCARD.hasURL).identifier == URIRef(
                    "https://data.support.com"
                )
            else:
                assert contact_point.value(RDF.type).identifier == FOAF.Agent
                assert contact_point.value(FOAF.name) == Literal("Organization contact")
                assert contact_point.value(FOAF.mbox).identifier == URIRef("mailto:hello@its.me")
                assert contact_point.value(FOAF.page).identifier == URIRef(
                    "https://data.support.com"
                )


class ContactFromRdfTest(PytestOnlyDBTestCase):
    cases = [  # (user_info, org_info, id)
        (
            ("me", "me@example.com", "http://example.com/me"),
            None,
            "individual-full",
        ),
        (
            None,
            ("org", "org@example.com", "http://example.com/org"),
            "organization-full",
        ),
        (
            ("me", "me@example.com", "http://example.com/me"),
            ("org", "org@example.com", "http://example.com/org"),
            "both-full",
        ),
        (
            (None, "me@example.com", "http://example.com/me"),
            None,
            "individual-noname",
        ),
        (
            ("me", None, "http://example.com/me"),
            None,
            "individual-noemail",
        ),
        (
            ("me", "me@example.com", None),
            None,
            "individual-noform",
        ),
        (
            (None, None, None),
            None,
            "individual-nothing",
        ),
        (
            None,
            (None, "org@example.com", "http://example.com/org"),
            "organization-noname",
        ),
        (
            None,
            ("org", None, "http://example.com/org"),
            "organization-noemail",
        ),
        (
            None,
            ("org", "org@example.com", None),
            "organization-noform",
        ),
        (
            None,
            (None, None, None),
            "organization-nothing",
        ),
        (
            ("me", "me@example.com", "http://example.com/me"),
            (None, "org@example.com", "http://example.com/org"),
            "both-noorgname",
        ),
        (
            ("me", "me@example.com", "http://example.com/me"),
            ("org", None, "http://example.com/org"),
            "both-noorgemail",
        ),
        # (
        #     "both-noorgform" => currently not supported in either VCARD or FOAF
        # ),
        (
            (None, "me@example.com", "http://example.com/me"),
            ("org", "org@example.com", "http://example.com/org"),
            "both-nousername",
        ),
        (
            ("me", None, "http://example.com/me"),
            ("org", "org@example.com", "http://example.com/org"),
            "both-nouseremail",
        ),
        (
            (None, "me@example.com", "http://example.com/me"),
            (None, "org@example.com", "http://example.com/org"),
            "both-noname",
        ),
        (
            ("me", None, "http://example.com/me"),
            ("org", None, "http://example.com/org"),
            "both-noemail",
        ),
    ]

    @pytest.mark.parametrize("user_info, org_info", argvalues(cases))
    @pytest.mark.parametrize("typed", [True, False], ids=["typed", "untyped"])
    @pytest.mark.parametrize(
        "predicate", [DCAT.contactPoint, DCT.creator], ids=["compliant", "lenient"]
    )
    def test_contact_points_from_rdf_vcard(self, user_info, org_info, typed, predicate):
        def _vcard(g: Graph, node_type, name, email, form, typed):
            node = BNode()
            if typed:
                g.add((node, RDF.type, node_type))
            if name:
                g.add((node, VCARD.fn, Literal(name)))
            if email:
                g.add((node, VCARD.hasEmail, Literal("mailto:" + email)))
            if form:
                g.add((node, VCARD.hasURL, Literal(form)))
            return node

        user_name, user_email, user_form = user_info or (None, None, None)
        org_name, org_email, org_form = org_info or (None, None, None)
        role = CONTACT_POINT_ENTITY_TO_ROLE[predicate]

        g = Graph()
        if user_info and org_info:
            contact = _vcard(g, VCARD.Individual, user_name, user_email, user_form, typed)
            # only the org name can appear on an individual VCARD
            if org_name:
                g.add((contact, VCARD["organization-name"], Literal(org_name)))
        elif user_info:
            contact = _vcard(g, VCARD.Individual, user_name, user_email, user_form, typed)
        elif org_info:
            contact = _vcard(g, VCARD.Organization, org_name, org_email, org_form, typed)
        else:
            assert False, f"invalid test case: {user_info=} {org_info=}"
        root = BNode()
        g.add((root, predicate, contact))

        contact_points = list(
            contact_points_from_rdf(
                RdfResource(g, root), predicate, role, OrganizationFactory(name="foo")
            )
        )

        # Expected name can be a mix of user and org info...
        expected_name = (
            f"{user_name} ({org_name})" if user_name and org_name else user_name or org_name
        )
        # ...but other info can't be mixed, so it's either all user or all org
        if user_info:
            expected_email = user_email
            expected_form = user_form
        else:
            expected_email = org_email
            expected_form = org_form

        if not any([expected_name, expected_email, expected_form]):
            # Empty contact
            assert len(contact_points) == 0
        elif role == "contact" and not (expected_email or expected_form):
            # ContactPoint.validate() rule
            assert len(contact_points) == 0
        else:
            assert len(contact_points) == 1
            assert contact_points[0].role == role
            assert contact_points[0].name == expected_name
            assert contact_points[0].email == expected_email
            assert contact_points[0].contact_form == expected_form

    @pytest.mark.parametrize("user_info, org_info", argvalues(cases))
    @pytest.mark.parametrize("primary", ["org", "user"])
    @pytest.mark.parametrize("typed", [True, False], ids=["typed", "untyped"])
    @pytest.mark.parametrize(
        "predicate", [DCT.creator, DCAT.contactPoint], ids=["compliant", "lenient"]
    )
    def test_contact_points_from_rdf_foaf(self, user_info, org_info, primary, typed, predicate):
        def _foaf(g: Graph, node_type, name, email, typed):
            node = BNode()
            if typed:
                g.add((node, RDF.type, node_type))
            if name:
                g.add((node, FOAF.name, Literal(name)))
            if email:
                g.add((node, FOAF.mbox, Literal("mailto:" + email)))
            return node

        # No support for contact_form in FOAF
        user_name, user_email, _ = user_info or (None, None, None)
        org_name, org_email, _ = org_info or (None, None, None)
        role = CONTACT_POINT_ENTITY_TO_ROLE[predicate]

        g = Graph()
        if user_info and org_info:
            if primary == "org":
                contact = _foaf(g, FOAF.Organization, org_name, org_email, typed)
                user = _foaf(g, FOAF.Person, user_name, user_email, typed)
                g.add((contact, FOAF.member, user))
            elif primary == "user":
                contact = _foaf(g, FOAF.Person, user_name, user_email, typed)
                org = _foaf(g, FOAF.Organization, org_name, org_email, typed)
                g.add((contact, ORG.memberOf, org))
            else:
                assert False, f"invalid test case: {primary=}"
        elif user_info:
            contact = _foaf(g, FOAF.Person, user_name, user_email, typed)
        elif org_info:
            contact = _foaf(g, FOAF.Organization, org_name, org_email, typed)
        else:
            assert False, f"invalid test case: {user_info=} {org_info=}"
        root = BNode()
        g.add((root, predicate, contact))

        contact_points = list(
            contact_points_from_rdf(
                RdfResource(g, root), predicate, role, OrganizationFactory(name="foo")
            )
        )

        # All expected info can come from either user or org, via member/memberOf
        expected_name = (
            f"{user_name} ({org_name})" if user_name and org_name else user_name or org_name
        )
        expected_email = user_email or org_email

        if not any([expected_name, expected_email]):
            # Empty contact
            assert len(contact_points) == 0
        elif role == "contact" and not expected_email:
            # ContactPoint.validate() rule
            assert len(contact_points) == 0
        else:
            assert len(contact_points) == 1
            assert contact_points[0].role == role
            assert contact_points[0].name == expected_name
            assert contact_points[0].email == expected_email
            assert contact_points[0].contact_form is None

    @pytest.mark.parametrize(
        "predicate", [DCAT.contactPoint, DCT.creator], ids=["contact", "creator"]
    )
    def test_contact_points_from_rdf_literal(self, predicate):
        role = CONTACT_POINT_ENTITY_TO_ROLE[predicate]

        expected_name = "foo"
        g = Graph()
        root = BNode()
        g.add((root, predicate, Literal(expected_name)))

        contact_points = list(
            contact_points_from_rdf(
                RdfResource(g, root), predicate, role, OrganizationFactory(name="foo")
            )
        )

        if role == "contact":
            # ContactPoint.validate() rule
            assert len(contact_points) == 0
        else:
            assert len(contact_points) == 1
            assert contact_points[0].role == role
            assert contact_points[0].name == expected_name
            assert contact_points[0].email is None
            assert contact_points[0].contact_form is None

    @pytest.mark.parametrize(
        "property",
        [VCARD.fn, VCARD["organization-name"]],
        ids=lambda u: vocabulary_key(u, VCARD),
    )
    def test_contact_point_from_vcard_name(self, property):
        expected_name = "foo"
        g = Graph()
        contact = BNode()
        g.add((contact, property, Literal(expected_name)))

        name, _, _ = contact_point_from_vcard(RdfResource(g, contact))

        assert name == expected_name

    @pytest.mark.parametrize(
        "property",
        [VCARD["organization-name"], VCARD["organisation-name"]],
        ids=lambda u: vocabulary_key(u, VCARD),
    )
    def test_contact_point_from_vcard_name_deprecated(self, property):
        expected_name = "foo"
        g = Graph()
        org = BNode()
        g.add((org, property, Literal(expected_name)))
        contact = BNode()
        g.add((contact, RDF.type, VCARD.Organization))
        g.add((contact, VCARD.org, org))  # deprecated vcard:org spec

        name, _, _ = contact_point_from_vcard(RdfResource(g, contact))

        assert name == expected_name

    def test_contact_point_from_vcard_org_missing(self):
        expected_name = "foo"
        g = Graph()
        org = BNode()  # anonymous org node with no relevant org info
        contact = BNode()
        g.add((contact, RDF.type, VCARD.Organization))
        g.add((contact, VCARD.fn, Literal(expected_name)))
        g.add((contact, VCARD.org, org))  # deprecated vcard:org spec

        name, _, _ = contact_point_from_vcard(RdfResource(g, contact))

        assert name == expected_name

    @pytest.mark.parametrize("namespaced", [True, False], ids=["namespaced", "plain"])
    @pytest.mark.parametrize(
        "property",
        [VCARD.hasEmail, VCARD.email],
        ids=lambda u: vocabulary_key(u, VCARD),
    )
    def test_contact_point_from_vcard_email(self, namespaced, property):
        expected_email = "foo@example.com"
        g = Graph()
        contact = BNode()
        g.add((contact, property, Literal(("mailto:" if namespaced else "") + expected_email)))

        _, email, _ = contact_point_from_vcard(RdfResource(g, contact))

        assert email == expected_email

    @pytest.mark.parametrize(
        "property",
        [VCARD.hasEmail, VCARD.email],
        ids=lambda u: vocabulary_key(u, VCARD),
    )
    def test_contact_point_from_vcard_email_announced_but_missing(self, property):
        g = Graph()
        contact = BNode()
        g.add((contact, property, Literal("mailto:")))

        _, email, _ = contact_point_from_vcard(RdfResource(g, contact))

        assert email is None

    @pytest.mark.parametrize(
        "property",
        [VCARD.hasURL, VCARD.url, VCARD.hasUrl],
        ids=lambda u: vocabulary_key(u, VCARD),
    )
    def test_contact_point_from_vcard_url(self, property):
        expected_form = "http://example.com/foo"
        g = Graph()
        contact = BNode()
        g.add((contact, property, Literal(expected_form)))

        _, _, form = contact_point_from_vcard(RdfResource(g, contact))

        assert form == expected_form

    @pytest.mark.parametrize(
        "property",
        [FOAF.name, SKOS.prefLabel],
        ids=["foaf:name", "skos:prefLabel"],
    )
    def test_contact_point_from_foaf_name(self, property):
        expected_name = "foo"
        g = Graph()
        contact = BNode()
        g.add((contact, property, Literal(expected_name)))

        name, _, _ = contact_point_from_foaf(RdfResource(g, contact))

        assert name == expected_name

    def test_contact_point_from_foaf_name_memberOf(self):
        expected_name = "foo"
        g = Graph()
        org = BNode()
        g.add((org, FOAF.name, Literal(expected_name)))
        contact = BNode()
        g.add((contact, ORG.memberOf, org))

        name, _, _ = contact_point_from_foaf(RdfResource(g, contact))

        assert name == expected_name

    @pytest.mark.parametrize("namespaced", [True, False], ids=["namespaced", "plain"])
    def test_contact_point_from_foaf_email(self, namespaced):
        expected_email = "foo@example.com"
        g = Graph()
        contact = BNode()
        g.add((contact, FOAF.mbox, Literal(("mailto:" if namespaced else "") + expected_email)))

        _, email, _ = contact_point_from_foaf(RdfResource(g, contact))

        assert email == expected_email

    @pytest.mark.parametrize("namespaced", [True, False], ids=["namespaced", "plain"])
    def test_contact_point_from_foaf_email_memberOf(self, namespaced):
        expected_email = "foo@example.com"
        g = Graph()
        org = BNode()
        g.add((org, FOAF.mbox, Literal(("mailto:" if namespaced else "") + expected_email)))
        contact = BNode()
        g.add((contact, ORG.memberOf, org))

        _, email, _ = contact_point_from_foaf(RdfResource(g, contact))

        assert email == expected_email

    def test_contact_point_from_foaf_email_announced_but_missing(self):
        g = Graph()
        contact = BNode()
        g.add((contact, FOAF.name, Literal("foo")))
        g.add((contact, FOAF.mbox, Literal("mailto:")))

        name, email, _ = contact_point_from_foaf(RdfResource(g, contact))

        assert name == "foo"
        assert email is None

    def test_contact_point_from_foaf_org_missing(self):
        expected_name = "foo"
        g = Graph()
        org = BNode()  # anonymous org node with no relevant org info
        contact = BNode()
        g.add((contact, FOAF.name, Literal(expected_name)))
        g.add((contact, ORG.memberOf, org))

        name, _, _ = contact_point_from_foaf(RdfResource(g, contact))

        assert name == expected_name


class ThemesFromRdfTest(PytestOnlyTestCase):
    @pytest.fixture(autouse=True)
    def _app_context(self):
        with self.app.app_context():
            yield

    def test_keywords_from_rdf_keeps_theme_tags(self):
        node = URIRef("http://example.org/dataset")
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.keyword, Literal("foo")))
        theme = URIRef("http://inspire.ec.europa.eu/theme/lu")
        g.add((node, DCAT.theme, theme))
        g.add((theme, SKOS.prefLabel, Literal("Land use")))
        g.add((node, DCAT.keyword, URIRef("http://example.org/keyword/ignored")))

        record = RdfResource(g, node)

        # Theme labels are kept as tags (with the `inspire` marker) for
        # continuity with the tag-based INSPIRE/HVD badge and export flows.
        assert keywords_from_rdf(record) == ["foo", "inspire", "land-use"]

    def test_theme_from_rdf_known_scheme_is_enriched(self):
        uri = "http://inspire.ec.europa.eu/theme/lu"
        node = URIRef(uri)
        g = Graph()
        g.add((node, RDF.type, SKOS.Concept))
        g.add((node, SKOS.inScheme, URIRef("http://inspire.ec.europa.eu/theme")))
        g.add((node, SKOS.prefLabel, Literal("outdated label")))

        theme = theme_from_rdf(RdfResource(g, node))

        assert theme == {
            "uri": uri,
            "label": theme_label(uri),
            "scheme": {
                "uri": "http://inspire.ec.europa.eu/theme",
                "label": scheme_label("http://inspire.ec.europa.eu/theme"),
            },
        }

    def test_theme_from_rdf_unknown_scheme_keeps_rdf_values(self):
        uri = "http://www.eionet.europa.eu/gemet/concept/834"
        scheme_uri = "http://example.org/scheme/themes"
        node = URIRef(uri)
        scheme_node = URIRef(scheme_uri)
        g = Graph()
        g.add((node, RDF.type, SKOS.Concept))
        g.add((node, SKOS.prefLabel, Literal("Environmental management")))
        g.add((node, SKOS.inScheme, scheme_node))
        g.add((scheme_node, DCT.title, Literal("Custom themes")))

        theme = theme_from_rdf(RdfResource(g, node))

        assert theme == {
            "uri": uri,
            "label": "Environmental management",
            "scheme": {"uri": scheme_uri, "label": "Custom themes"},
        }

    def test_theme_from_rdf_blank_node_scheme_keeps_label_without_uri(self):
        node = URIRef("http://example.org/theme/t1")
        scheme_bnode = BNode()
        g = Graph()
        g.add((node, RDF.type, SKOS.Concept))
        g.add((node, SKOS.prefLabel, Literal("Custom")))
        g.add((node, SKOS.inScheme, scheme_bnode))
        g.add((scheme_bnode, DCT.title, Literal("Anonymous scheme")))

        theme = theme_from_rdf(RdfResource(g, node))

        # A scheme without a URI has no URI, but its label must not be lost.
        assert theme == {
            "uri": "http://example.org/theme/t1",
            "label": "Custom",
            "scheme": {"uri": None, "label": "Anonymous scheme"},
        }

    def test_themes_from_rdf_mixed_schemes(self):
        node = URIRef("http://example.org/dataset")
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        inspire = URIRef("http://inspire.ec.europa.eu/theme/lu")
        g.add((node, DCAT.theme, inspire))
        gemet_uri = "http://www.eionet.europa.eu/gemet/concept/834"
        gemet = URIRef(gemet_uri)
        g.add((node, DCAT.theme, gemet))
        g.add((gemet, SKOS.prefLabel, Literal("Environmental management")))

        themes = themes_from_rdf(RdfResource(g, node))

        assert [t["uri"] for t in themes] == [
            "http://inspire.ec.europa.eu/theme/lu",
            gemet_uri,
        ]
        assert themes[0]["scheme"]["uri"] == "http://inspire.ec.europa.eu/theme"
        assert themes[1]["scheme"] is None
        assert themes[1]["label"] == "Environmental management"

    def test_themes_from_rdf_discards_literals_and_blank_nodes(self):
        node = URIRef("http://example.org/dataset")
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.theme, Literal("Usage des sols")))
        bnode = BNode()
        g.add((bnode, SKOS.prefLabel, Literal("Usage des sols")))
        g.add((node, DCAT.theme, bnode))

        assert themes_from_rdf(RdfResource(g, node)) == []

    def test_themes_from_rdf_keyword_only_record_has_no_themes(self):
        node = URIRef("http://example.org/dataset")
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.keyword, Literal("usage des sols")))
        g.add((node, DCAT.keyword, Literal("unrelated-tag")))

        assert themes_from_rdf(RdfResource(g, node)) == []

    def test_theme_to_rdf_known_concept_is_described(self):
        uri = "http://inspire.ec.europa.eu/theme/lu"
        g = Graph()
        node = theme_to_rdf(Theme(uri=uri), g)

        assert (node.identifier, RDF.type, SKOS.Concept) in g
        assert theme_from_rdf(node) == {
            "uri": uri,
            "label": theme_label(uri),
            "scheme": {
                "uri": "http://inspire.ec.europa.eu/theme",
                "label": scheme_label("http://inspire.ec.europa.eu/theme"),
            },
        }

    def test_theme_to_rdf_unknown_concept_is_bare_uri(self):
        uri = "http://www.eionet.europa.eu/gemet/concept/834"
        g = Graph()
        node = theme_to_rdf(
            Theme(
                uri=uri,
                label="Environmental management",
                scheme=ThemeScheme(uri="http://example.org/scheme/themes", label="Custom themes"),
            ),
            g,
        )

        # Unknown concepts are emitted as a bare `dcat:theme` reference:
        # describing them in-line would clobber the graph with unrelated triples.
        assert node.identifier.toPython() == uri
        assert list(g.triples((node.identifier, None, None))) == []
        assert theme_from_rdf(node) == {"uri": uri, "label": None, "scheme": None}

    def test_theme_to_rdf_known_concept_keeps_scheme_label_without_uri(self):
        # A known concept is still enriched with its bundled scheme when its
        # stored value carries only a label.
        uri = "http://inspire.ec.europa.eu/theme/lu"
        g = Graph()
        node = theme_to_rdf(Theme(uri=uri, label="Usage des sols"), g)

        assert (node.identifier, RDF.type, SKOS.Concept) in g
        assert (node.identifier, SKOS.prefLabel, Literal("Usage des sols")) in g
        assert theme_from_rdf(node) == {
            "uri": uri,
            "label": "Usage des sols",
            "scheme": {
                "uri": "http://inspire.ec.europa.eu/theme",
                "label": scheme_label("http://inspire.ec.europa.eu/theme"),
            },
        }

    def test_theme_from_rdf_unknown_uri_other_scheme_keeps_rdf_values(self):
        # Unknown concepts under a scheme that is not INSPIRE keep their RDF values.
        uri = "http://example.org/voc/theme/hy"
        statement = URIRef(uri)
        g = Graph()
        g.add((statement, RDF.type, SKOS.Concept))
        g.add((statement, SKOS.prefLabel, Literal("Unknown vocabulary concept")))
        g.add((statement, SKOS.inScheme, URIRef("https://example.org/voc/theme")))

        theme = theme_from_rdf(RdfResource(g, statement))

        assert theme == {
            "uri": uri,
            "label": "Unknown vocabulary concept",
            "scheme": {"uri": "https://example.org/voc/theme", "label": None},
        }

    def test_themes_from_rdf_skips_invalid_theme_uris(self):
        node = URIRef("http://example.org/dataset")
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        bad = URIRef("javascript:alert(1)")
        g.add((bad, SKOS.prefLabel, Literal("bad")))
        g.add((node, DCAT.theme, bad))
        good = URIRef("http://example.org/theme/good")
        g.add((good, SKOS.prefLabel, Literal("good")))
        g.add((node, DCAT.theme, good))

        themes = themes_from_rdf(RdfResource(g, node))

        assert [t["uri"] for t in themes] == ["http://example.org/theme/good"]
