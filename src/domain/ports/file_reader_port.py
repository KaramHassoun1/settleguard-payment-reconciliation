"""Reading a file line by line."""

from collections.abc import Iterator
from typing import Protocol


class FileReaderPort(Protocol):
    def list_file_lines(self, name: str) -> Iterator[bytes]:
        """The lines of the file without the newline, read as they are asked for.

        Only a newline ends a line, and the last line needs none.
        """
        ...
