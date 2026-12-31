import shutil
import unittest
from copy import deepcopy

import pytest
from werkzeug import Response

from udata import settings
from udata.app import UDataApp, create_app
from udata.core import storages

from . import helpers


class TestCaseMixin:
    app: UDataApp

    @classmethod
    def build_app(cls) -> UDataApp:
        """The app shared by the tests of the class: creating one for each test is slow.

        Only its config is restored between two tests, and the stored files are deleted. What
        a class adds to the app, like routes, is added here, once. An extension that a test
        configures again, like the cache, stays so for the next tests of the class: the test
        has to restore it.
        """
        # A local `udata.cfg` is loaded too, and can make a test fail on one computer only.
        # We may want to prevent it: tests should only depend on the default settings.
        return create_app(settings.Defaults, override=settings.Testing)

    @pytest.fixture(scope="class")
    @classmethod
    def _class_app(cls, tmp_path_factory):
        app = cls.build_app()
        storages.init_app(app)
        # Whatever a local `udata.cfg` says, the files are stored in a directory of the class:
        # `_app` applies this config to the storages and empties the directory before each test.
        app.config["FS_ROOT"] = str(tmp_path_factory.mktemp("fs"))
        for name in app.extensions["fs"]:
            app.config[f"{name.upper()}_FS_BACKEND"] = "local"
            app.config.pop(f"{name.upper()}_FS_ROOT", None)
        return app, dict(app.config)

    @pytest.fixture(autouse=True, name="app")
    def _app(self, _class_app):
        self.app, config = _class_app
        self.app.config.clear()
        # A deep copy, because a test can also change a list or a dict of the config in place.
        self.app.config.update(deepcopy(config))
        shutil.rmtree(self.app.config["FS_ROOT"], ignore_errors=True)
        helpers.configure_storages(self.app)
        return self.app

    def assertEqualDates(self, datetime1, datetime2, limit=1):  # Seconds.
        """Lax date comparison, avoid comparing milliseconds and seconds."""
        __tracebackhide__ = True
        helpers.assert_equal_dates(datetime1, datetime2, limit=1)

    def assertStreamEqual(self, response1: Response, response2: Response):
        __tracebackhide__ = True
        stream1 = list(response1.iter_encoded())
        stream2 = list(response2.iter_encoded())
        assert stream1 == stream2

    def cli(self, *args, **kwargs):
        """
        Execute a CLI command.

        Usage:
            self.cli("command", "arg1", "arg2")
            self.cli("command arg1 arg2")  # Auto-split on spaces

        Args:
            *args: Command and arguments (can be a single string with spaces or multiple args)
            expect_error: Return the result of a failing command instead of raising
            **kwargs: Additional arguments for the CLI runner

        Returns:
            The CLI result object
        """
        import shlex

        from udata.commands import cli as cli_cmd

        expect_error = kwargs.pop("expect_error", False)

        if len(args) == 1 and " " in args[0]:
            args = shlex.split(args[0])

        result = self.app.test_cli_runner().invoke(cli_cmd, args, **kwargs)
        if result.exit_code != 0 and not expect_error:
            helpers.assert_command_ok(result)
        return result


class TestCase(TestCaseMixin, unittest.TestCase):
    pass


class PytestOnlyTestCase(TestCaseMixin):
    pass
