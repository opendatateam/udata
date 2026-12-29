from udata.api import api, fields


def test_api_decorators_share_the_models_they_document():
    """flask-restx copies them at each decorator, half a second over the whole API."""
    model = api.model("DocMergeTest", {"name": fields.String()})
    try:

        @api.doc("doc_merge_test", responses={404: "Not found"})
        @api.marshal_with(model)
        def view():
            pass

        documentation = view.__apidoc__
        assert documentation["id"] == "doc_merge_test"
        assert set(documentation["responses"]) == {"200", 404}
        assert documentation["responses"]["200"][1] is model
    finally:
        del api.models["DocMergeTest"]


def test_documenting_a_subclass_leaves_its_parent_unchanged():
    @api.doc(responses={404: "Not found"})
    class Parent:
        pass

    @api.doc(responses={400: "Invalid"})
    class Child(Parent):
        pass

    assert Parent.__apidoc__ == {"responses": {404: "Not found"}}
    assert Child.__apidoc__ == {"responses": {404: "Not found", 400: "Invalid"}}
