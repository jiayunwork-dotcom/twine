from typing import IO


class Distribution:
    def read(self) -> bytes:
        raise NotImplementedError

    def read_from(self, fp: IO[bytes]) -> bytes:
        """Read the distribution metadata from an already-open archive handle.

        Implementations may override this to read from ``fp`` instead of
        reopening the distribution path; the handle must not be closed by the
        implementation when it was supplied by the caller.
        """
        raise NotImplementedError

    @property
    def py_version(self) -> str:
        return "any"
