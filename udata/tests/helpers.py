import os
import traceback
from collections.abc import Callable, Iterable
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import pytest
from _pytest.mark import ParameterSet
from flask import current_app, json
from flask_security.babel import FsDomain
from mongoengine.base import get_document
from mongoengine.connection import get_db
from PIL import Image

from udata.core.spatial.factories import GeoZoneFactory
from udata.core.visualizations.factories import ChartFactory
from udata.mail import mail_sent

requires_search_service = pytest.mark.skipif(
    not os.environ.get("UDATA_TEST_SEARCH_INTEGRATION"),
    reason="Set UDATA_TEST_SEARCH_INTEGRATION=1 to run search integration tests",
)

requires_s3_service = pytest.mark.skipif(
    not os.environ.get("UDATA_TEST_S3_INTEGRATION"),
    reason="Set UDATA_TEST_S3_INTEGRATION=1 to run S3 storage integration tests",
)


def assert_equal_dates(datetime1, datetime2, limit=1):  # Seconds.
    """Lax date comparison, avoid comparing milliseconds and seconds."""
    __tracebackhide__ = True
    # Normalize both datetimes to naive (MongoEngine returns naive datetimes)
    if isinstance(datetime1, datetime) and datetime1.tzinfo is not None:
        datetime1 = datetime1.replace(tzinfo=None)
    if isinstance(datetime2, datetime) and datetime2.tzinfo is not None:
        datetime2 = datetime2.replace(tzinfo=None)
    delta = datetime1 - datetime2
    assert timedelta(seconds=-limit) <= delta <= timedelta(seconds=limit)


def assert_starts_with(haystack, needle):
    __tracebackhide__ = True
    msg = f"{haystack} does not start with {needle}"
    assert haystack.startswith(needle), msg


def assert_json_equal(first, second):
    """Ensure two dict produce the same JSON"""
    __tracebackhide__ = True
    json1 = json.loads(json.dumps(first))
    json2 = json.loads(json.dumps(second))
    assert json1 == json2


@contextmanager
def mock_signals(*signals):
    __tracebackhide__ = True

    callbacks_by_signal = {}
    calls_kwargs_by_signal = {}

    for requestSignal in signals:
        # We capture requestSignal with a default argument
        def callback(*args, requestSignal=requestSignal, **kwargs):
            calls_kwargs_by_signal.setdefault(requestSignal, [])
            calls_kwargs_by_signal[requestSignal].append(kwargs)

        callbacks_by_signal[requestSignal] = callback
        requestSignal.connect(callback, weak=False)

    yield calls_kwargs_by_signal

    for sig in signals:
        sig.disconnect(callbacks_by_signal[sig])


@contextmanager
def assert_emit(*signals, assertions_callback=None):
    __tracebackhide__ = True

    with mock_signals(*signals) as calls_kwargs_by_signal:
        yield

    for signal in signals:
        assert signal in calls_kwargs_by_signal, f'Signal "{signal}" should have been emitted'
        if assertions_callback is not None:
            for kwargs in calls_kwargs_by_signal[signal]:
                assertions_callback(kwargs)


@contextmanager
def assert_not_emit(*signals):
    __tracebackhide__ = True
    with mock_signals(*signals) as calls_args_by_signal:
        yield

    for signal in signals:
        assert signal not in calls_args_by_signal, f'Signal "{signal}" should not have been emitted'


@contextmanager
def capture_mails():
    mails = []

    def on_mail_sent(mail):
        mails.append(mail)

    mail_sent.connect(on_mail_sent)

    yield mails

    mail_sent.disconnect(on_mail_sent)


REDIRECT_CODES = (301, 302, 303, 305, 307, 308)
REDIRECT_MSG = "HTTP Status {} expected but got {{}}".format(
    ", ".join(str(code) for code in REDIRECT_CODES)
)


def assert_redirects(response, location, message=None):
    """
    Checks if response is an HTTP redirect to the
    given location.
    :param response: Flask response
    :param location: relative URL path to SERVER_NAME or an absolute URL
    :param message: an optional failure message
    """
    __tracebackhide__ = True

    not_redirect = REDIRECT_MSG.format(response.status_code)
    assert response.status_code in REDIRECT_CODES, message or not_redirect
    assert response.location == location, message


def assert_status(response, status_code, message=None):
    """
    Helper method to check matching response status.

    Extracted from parent class to improve output in case of JSON.

    :param response: Flask response
    :param status_code: response status code (e.g. 200)
    :param message: Message to display on test failure
    """
    __tracebackhide__ = True

    message = message or f"HTTP Status {status_code} expected but got {response.status_code}"
    if response.mimetype == "application/json":
        with suppress(Exception):
            second_line = f"Response content is {response.json}"
            message = f"{message}\n{second_line}"
    assert response.status_code == status_code, message


def assert200(response):
    __tracebackhide__ = True
    assert_status(response, 200)


def assert201(response):
    __tracebackhide__ = True
    assert_status(response, 201)


def assert204(response):
    __tracebackhide__ = True
    assert_status(response, 204)


def assert400(response):
    __tracebackhide__ = True
    assert_status(response, 400)


def assert401(response):
    __tracebackhide__ = True
    assert_status(response, 401)


def assert403(response):
    __tracebackhide__ = True
    assert_status(response, 403)


def assert404(response):
    __tracebackhide__ = True
    assert_status(response, 404)


def assert410(response):
    __tracebackhide__ = True
    assert_status(response, 410)


def assert500(response):
    __tracebackhide__ = True
    assert_status(response, 500)


def assert_command_ok(result):
    __tracebackhide__ = True
    msg = f"Command failed with exit code {result.exit_code} and output:\n{result.output}"
    if result.exception:
        msg += "\n" + "".join(traceback.format_exception(result.exception))
    assert result.exit_code == 0, msg


def assert_urls_equal(url1, url2):
    __tracebackhide__ = True
    p1 = urlparse(url1)
    p2 = urlparse(url2)
    assert p1.scheme == p2.scheme, "Scheme does not match"
    assert p1.netloc == p2.netloc, "Network location does not match"
    assert p1.path == p2.path, "Path does not match"
    q1 = parse_qs(p1.query)
    q2 = parse_qs(p2.query)
    assert q1 == q2, "Query does not match"
    assert p1.fragment == p2.fragment, "Fragment does not match"


def assert_cors(response):
    """CORS headers presence assertion"""
    __tracebackhide__ = True
    assert "Access-Control-Allow-Origin" in response.headers


def create_test_image():
    file = BytesIO()
    image = Image.new("RGBA", size=(50, 50), color=(155, 0, 0))
    image.save(file, "png")
    file.name = "test.png"
    file.seek(0)
    return file


def create_geozones_fixtures():
    paca = GeoZoneFactory(
        id="fr:region:93", level="fr:region", name="Provence Alpes Côtes dAzur", code="93"
    )
    bdr = GeoZoneFactory(
        id="fr:departement:13", level="fr:departement", name="Bouches-du-Rhône", code="13"
    )
    arles = GeoZoneFactory(id="fr:commune:13004", level="fr:commune", name="Arles", code="13004")
    return paca, bdr, arles


def security_gettext(string):
    return FsDomain(current_app).gettext(string)


def argvalues(
    *argvalues: tuple | Iterable[tuple], ids: Callable[[tuple], str] | None = None
) -> list[ParameterSet]:
    """
    `pytest.mark.parametrize` helper with nicer support for parameter-set ids.

    :param argvalues: parameter-set tuples, each one ending with its `id` when `ids` is None.
       A single iterable of such tuples is also accepted, so that parameter sets can be built
       by a comprehension: `argvalues((foo(x), x) for x in values)`.

    :param ids: build each parameter-set `id` from its whole values tuple. Unlike the `ids`
       callable of `pytest.mark.parametrize`, which is called on each value separately.

    Examples::
      @pytest.mark.parametrize("a, b", argvalues((1, 2, "x"), (3, 4, "y")))
      => @pytest.mark.parametrize("a, b", [(1, 2), (3, 4)], ids=["x", "y"])

      @pytest.mark.parametrize("a, b", argvalues((1, 2), (3, 4), ids=lambda v: f"sum-{sum(v)}"))
      => @pytest.mark.parametrize("a, b", [(1, 2), (3, 4)], ids=["sum-3", "sum-7"])
    """
    if len(argvalues) == 1 and not isinstance(argvalues[0], tuple):
        argvalues = tuple(argvalues[0])

    if ids is None:
        return [pytest.param(*values, id=param_id) for *values, param_id in argvalues]

    return [pytest.param(*values, id=ids(values)) for values in argvalues]


def insert_raw_chart(collection="chart", **kwargs):
    """Store a chart the way it was before it became a Visualization: no `_cls`, in `collection`."""
    raw = ChartFactory.build(**kwargs).to_mongo().to_dict()
    raw.pop("_cls")
    raw.pop("_id", None)
    return get_db()[collection].insert_one(raw).inserted_id


def undecorated_subclasses(root: type) -> list[type]:
    """The concrete subclasses of the polymorphic `root` that cannot be served: not decorated."""
    subclasses = (get_document(name) for name in root._subclasses)
    return [
        cls
        for cls in subclasses
        if cls not in root.__polymorphic_mapping__ and not cls._meta.get("abstract")
    ]
