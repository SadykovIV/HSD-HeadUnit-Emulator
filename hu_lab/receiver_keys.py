"""Per-installation receiver identity. Never persist private material in session reports."""
import os
from pathlib import Path
import tempfile


def private_file(directory: Path, name, create):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / name
    if not path.exists():
        data = create()
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            output.write(data)
        try:
            os.link(output.name, path)
        except FileExistsError:
            pass  # Another window completed the same identity first.
        finally:
            Path(output.name).unlink(missing_ok=True)
    return path
