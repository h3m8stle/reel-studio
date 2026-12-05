from os import fchmod, fsync
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile


def write_atomically(path: Path, contents: bytes, *, staging: Path | None = None) -> None:
    with NamedTemporaryFile(dir=staging or path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            if path.exists():
                fchmod(stream.fileno(), S_IMODE(path.stat().st_mode))
            stream.write(contents)
            stream.flush()
            fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
