"""Reading files."""

from collections.abc import Iterator
from typing import Protocol


class FileStore(Protocol):
    def lines(self, name: str) -> Iterator[bytes]:
        """The lines of the file without the newline, read as they are asked for.

        Only a newline ends a line, and the last line needs none.
        """
        ...
