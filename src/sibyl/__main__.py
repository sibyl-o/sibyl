"""Entry point for ``python -m sibyl …``.

Makes the Sibyl CLI invocable as a module, which is useful when the
installed ``sibyl`` console-script entry point is unavailable (e.g. inside
a dashboard subprocess that only knows ``sys.executable``).

    python -m sibyl --help
    python -m sibyl festina weights
"""

from sibyl.cli import app

if __name__ == "__main__":
    app()
