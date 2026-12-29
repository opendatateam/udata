"""A cheaper merge of the API documentation carried by flask-restx decorators.

Each decorator (`doc`, `marshal_with`, `secure`…) merges its documentation into the one the
function already has. flask-restx deep copies it all to do so, response models and everything
they nest included: thousands of copies and half a second at each startup. The models are
only referenced there, never modified, so they are shared here instead.
"""

from flask_restx import namespace


def merge_docs(first, second):
    """Like `flask_restx.utils.merge`, but without copying what the dicts contain."""
    if not isinstance(second, dict):
        return second
    result = {**first}
    for key, value in second.items():
        # The exact type: a model is a dict too, and must be shared.
        if type(result.get(key)) is dict:
            value = merge_docs(result[key], value)
        result[key] = value
    return result


def install():
    """Must run before any route is decorated."""
    # Only the decorators: elsewhere, flask-restx modifies the copies it makes of the models.
    namespace.merge = merge_docs
