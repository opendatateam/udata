import subprocess
import sys


def test_the_assistant_dependencies_are_not_loaded_at_startup():
    # In its own process: the tests of the assistant load them in this one.
    script = (
        "import sys\n"
        "from udata import settings\n"
        "from udata.app import create_app, standalone\n"
        "standalone(create_app(settings.Defaults, override=settings.Testing))\n"
        "print([name for name in ('pydantic_ai', 'openai') if name in sys.modules])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], check=False, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"
