"""A cheaper merge of the API documentation carried by flask-restx decorators.

Each decorator (`doc`, `marshal_with`, `secure`…) merges its documentation into the one the
function already has. flask-restx deep copies it all to do so, response models and everything
they nest included: thousands of copies and half a second at each startup. The models are
only referenced there, never modified, so they are shared here instead.
"""

from flask_restx import namespace


def _copy_containers(value):
    # The exact types: a model is a dict too, and must be shared.
    if type(value) is dict:
        return {key: _copy_containers(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return type(value)(_copy_containers(item) for item in value)
    return value


def merge_docs(first, second):
    """`flask_restx.utils.merge`, which copies its arguments, but sharing what they contain."""
    if not isinstance(second, dict):
        return second
    result = _copy_containers(first)
    for key, value in second.items():
        if type(result.get(key)) is dict:
            result[key] = merge_docs(result[key], value)
        else:
            result[key] = _copy_containers(value)
    return result


def install():
    """Must run before any route is decorated."""
    # Only the decorators: elsewhere, flask-restx modifies the copies it makes of the models.
    namespace.merge = merge_docs
