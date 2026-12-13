"""Pin one regular file for all passes over a replaceable media artifact."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from shutil import copyfileobj
from stat import S_ISREG
from tempfile import NamedTemporaryFile


@contextmanager
def snapshot(source: Path, directory: Path) -> Iterator[Path]:
    if source.is_symlink() or not source.is_file():
        raise ValueError("Expected regular media.")
    with NamedTemporaryFile(dir=directory, suffix=source.suffix) as private:
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Expected regular media.")
            copyfileobj(stream, private)
        private.flush()
        yield Path(private.name)
