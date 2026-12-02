"""Support for resumable uploads using a verified receipt.

A receipt is a local JSON document recording which distributions have been
attempted and which ones have been confirmed to exist on the repository.

The file format is::

    {
      "repository": "https://upload.pypi.org/legacy/",
      "entries": {
        "example-1.0-py3-none-any.whl": {
          "name": "example",
          "version": "1.0",
          "sha256": "<64 lowercase hex characters>",
          "state": "attempted" | "verified"
        }
      }
    }

Entries are keyed by the distribution's basename.  The file is validated (and
its repository checked) when the upload command starts, before any network
request is issued.  Each update re-reads the file while holding an advisory
lock and replaces it atomically, so concurrent processes never observe a
partially-written document, and a given distribution can be claimed for upload
by at most one of them.
"""

# Copyright 2026 The Twine contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import contextlib
import json
import os
import re
import tempfile
from typing import Any, Dict, Iterator, List, Optional, cast

from twine import exceptions
from twine import package as package_file

STATE_ATTEMPTED = "attempted"
STATE_VERIFIED = "verified"

STATES = frozenset({STATE_ATTEMPTED, STATE_VERIFIED})

_SHA256 = re.compile(r"[0-9a-f]{64}")

ReceiptData = Dict[str, Any]

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment, unused-ignore]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment, unused-ignore]


def package_sha256(package: package_file.PackageFile) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of a package file."""
    sha256 = package.sha2_digest
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise exceptions.InvalidDistribution(
            f"Cannot determine a valid SHA-256 digest for {package.basefilename}"
        )
    return sha256


def _identity(package: package_file.PackageFile) -> Dict[str, str]:
    return {
        "name": package.safe_name,
        "version": package.version,
        "sha256": package_sha256(package),
    }


class Receipt:
    """A persistent record of upload attempts and confirmed uploads."""

    def __init__(self, path: str, repository_url: str) -> None:
        self.path = path
        self.repository_url = repository_url

        # Validate the receipt (including its recorded repository address)
        # before any network request is made.  A missing file is fine: it is
        # created on the first recorded attempt.
        self.load()

    def _invalid(self, message: str) -> exceptions.InvalidDistribution:
        return exceptions.InvalidDistribution(
            f"Invalid upload receipt {self.path}: {message}"
        )

    def _new_data(self) -> ReceiptData:
        return {"repository": self.repository_url, "entries": {}}

    def _validate_entry(self, filename: str, entry: Any) -> None:
        if not isinstance(entry, dict):
            raise self._invalid(f"entry for {filename!r} is not an object")

        name = entry.get("name")
        version = entry.get("version")
        sha256 = entry.get("sha256")
        state = entry.get("state")

        if not isinstance(name, str) or not name:
            raise self._invalid(f"entry for {filename!r} has no valid name")
        if not isinstance(version, str) or not version:
            raise self._invalid(f"entry for {filename!r} has no valid version")
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise self._invalid(
                f"entry for {filename!r} has no valid sha256 "
                "(expected 64 lowercase hexadecimal characters)"
            )
        if state not in STATES:
            raise self._invalid(f"entry for {filename!r} has no valid state")

    def _validate(self, data: Any) -> ReceiptData:
        if not isinstance(data, dict):
            raise self._invalid("the document is not a JSON object")

        repository = data.get("repository")
        if not isinstance(repository, str) or not repository:
            raise self._invalid("it has no repository")

        if repository != self.repository_url:
            raise self._invalid(
                f"it records repository {repository!r}, but the upload "
                f"repository is {self.repository_url!r}"
            )

        entries = data.get("entries")
        if not isinstance(entries, dict):
            raise self._invalid("it has no entries object")

        for filename, entry in entries.items():
            if not isinstance(filename, str) or os.path.basename(filename) != filename:
                raise self._invalid(f"entry key {filename!r} is not a basename")
            self._validate_entry(filename, entry)

        return cast(ReceiptData, data)

    def _read(self) -> ReceiptData:
        try:
            with open(self.path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except FileNotFoundError:
            return self._new_data()
        except ValueError as err:
            raise self._invalid(f"it is not valid JSON ({err})")
        except OSError as err:
            raise self._invalid(str(err))

        return self._validate(data)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)

        fd = os.open(f"{self.path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            os.close(fd)

    def _write(self, data: ReceiptData) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)

        text = json.dumps(data, indent=2, sort_keys=True) + "\n"
        fd, temporary = tempfile.mkstemp(
            prefix=f"{os.path.basename(self.path)}.",
            suffix=".tmp",
            dir=directory,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(text)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def load(self) -> ReceiptData:
        """Read and validate the receipt, creating a fresh document in memory."""
        with self._locked():
            return self._read()

    def validate_packages(self, packages: List[package_file.PackageFile]) -> None:
        """Reject entries whose recorded identity does not match the upload."""
        with self._locked():
            entries = cast(Dict[str, Any], self._read()["entries"])

        for package in packages:
            entry = entries.get(package.basefilename)
            if entry is not None:
                self._check_identity(package, entry)

    def _check_identity(
        self, package: package_file.PackageFile, entry: Dict[str, Any]
    ) -> None:
        identity = _identity(package)
        for field in ("name", "version", "sha256"):
            if entry[field] != identity[field]:
                raise self._invalid(
                    f"entry for {package.basefilename!r} does not match the "
                    f"distribution ({field} is {entry[field]!r}, expected "
                    f"{identity[field]!r})"
                )

    def state(self, package: package_file.PackageFile) -> Optional[str]:
        """Return the recorded state of ``package``, or ``None`` if absent."""
        with self._locked():
            entry = self._read()["entries"].get(package.basefilename)
        return None if entry is None else cast(str, entry["state"])

    def claim(self, package: package_file.PackageFile) -> bool:
        """Record an attempt for ``package`` unless an entry already exists.

        Returns ``True`` if this process recorded the attempt and may upload the
        package.  Returns ``False`` if another process already recorded it; the
        existing entry, including any ``verified`` state, is left untouched.
        """
        with self._locked():
            data = self._read()
            entry = cast(Dict[str, Any], data["entries"]).get(package.basefilename)
            if entry is not None:
                self._check_identity(package, entry)
                return False

            data["entries"][package.basefilename] = {
                **_identity(package),
                "state": STATE_ATTEMPTED,
            }
            self._write(data)
            return True

    def mark_verified(self, package: package_file.PackageFile) -> None:
        """Record ``package`` as verified, creating its entry if necessary."""
        with self._locked():
            data = self._read()
            entry = cast(Dict[str, Any], data["entries"]).get(package.basefilename)
            if entry is not None:
                self._check_identity(package, entry)
            else:
                data["entries"][package.basefilename] = _identity(package)
            data["entries"][package.basefilename]["state"] = STATE_VERIFIED
            self._write(data)
