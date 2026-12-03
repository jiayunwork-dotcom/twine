"""Stable-input upload support for ``twine upload --stable-input``.

When a build task and the uploader share a directory, the build may
atomically replace a distribution with the same name (for example via
``os.replace``) between the moment Twine reads the package metadata and
digests and the moment the upload POST streams the archive bytes. The
ordinary upload path reopens the path for the POST, so the form can carry
metadata and a SHA-256 from the old archive together with bytes from the
new one.

Stable-input mode removes that window:

* Every package in the batch is preflighted *before* the first upload POST.
  Metadata and digests are read from a single open archive handle, so they
  always describe the same archive.
* The preflight records the archive's ``(device, inode, size)`` identity and
  then closes the handle. At send time the path is opened again and the opened
  inode is compared with the preflight identity. A replacement or deletion
  means the matching archive can no longer be obtained and
  :class:`twine.exceptions.InvalidDistribution` is raised before that
  package (or any later package) is sent.
* Once a package starts sending, the pinned handle backs every POST attempt;
  it is rewound between retries, so the original bytes are resent even when
  the path has since been replaced or removed.

Only one archive handle is open per phase, so a batch larger than eight
packages never exceeds the bound of eight simultaneously open archive
handles. Archives are always streamed in chunks; they are never read fully
into memory or copied to another file.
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
import logging
import os
from typing import IO, NamedTuple, Optional

from twine import exceptions
from twine import package as package_file

logger = logging.getLogger(__name__)

#: Archive extensions accepted in stable-input mode. These are exactly the
#: distribution formats Twine can read (wheel, sdist tarball, sdist zip).
STABLE_EXTENSIONS = (".whl", ".tar.gz", ".zip")

#: Upper bound on archive file handles open at the same time. Preflight and
#: sending each process archives one at a time and close their handles, so the
#: implementation stays at one or two handles even for batches far larger than
#: this bound.
MAX_OPEN_ARCHIVE_HANDLES = 8


class ArchiveIdentity(NamedTuple):
    """Identity of the exact archive inode observed during preflight."""

    device: int
    inode: int
    size: int


def format_size(size: int) -> str:
    """Format a byte count the way :func:`twine.utils.get_file_size` does."""
    size_kb = size / 1024
    if size_kb > 1024:
        return f"{size_kb / 1024:.1f} MB"
    return f"{size_kb:.1f} KB"


def stable_filetype(path: str) -> str:
    """Return the ``PackageFile`` filetype for a stable-input path.

    :raises twine.exceptions.InvalidConfiguration:
        The path does not use an accepted archive extension.
    """
    for extension, filetype in package_file.DIST_EXTENSIONS.items():
        if path.endswith(extension):
            return filetype

    raise exceptions.InvalidConfiguration(
        "--stable-input only accepts wheel (.whl), source tarballs (.tar.gz) "
        f"and zip archives (.zip); unsupported input: {os.path.basename(path)!r} "
        f"(accepted extensions: {', '.join(STABLE_EXTENSIONS)})"
    )


class StablePackage:
    """A preflighted distribution pinned to one archive inode.

    The package's metadata and digests were produced from the preflight
    handle. :meth:`acquire` reopens the path at send time and verifies that
    it still resolves to the preflighted inode; the resulting handle is
    attached to :attr:`package` as ``stable_handle`` for the repository layer
    to stream and rewind. :meth:`release` closes it once the package's upload
    (including retries) has finished.
    """

    def __init__(
        self,
        package: package_file.PackageFile,
        path: str,
        identity: ArchiveIdentity,
    ) -> None:
        self.package = package
        self.path = path
        self.identity = identity
        self._handle: Optional[IO[bytes]] = None

    @property
    def basefilename(self) -> str:
        return self.package.basefilename

    def acquire(self) -> package_file.PackageFile:
        """Open the current path and verify it is the preflighted archive.

        :raises twine.exceptions.InvalidDistribution:
            The path cannot be opened, or it now points at a different
            archive (it was atomically replaced or deleted).
        """
        try:
            handle = open(self.path, "rb")
        except OSError as exc:
            raise exceptions.InvalidDistribution(
                "Stable input archive "
                f"{self.package.basefilename!r} cannot be opened before the "
                f"upload: {exc}"
            ) from exc

        try:
            stat_result = os.fstat(handle.fileno())
        except OSError as exc:
            handle.close()
            raise exceptions.InvalidDistribution(
                "Stable input archive "
                f"{self.package.basefilename!r} could not be identified: {exc}"
            ) from exc

        current = ArchiveIdentity(
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
        )
        if current != self.identity:
            handle.close()
            raise exceptions.InvalidDistribution(
                f"The archive {self.package.basefilename!r} was replaced or "
                "removed after stable-input preflight; refusing to send the "
                "preflighted metadata and digests together with bytes from a "
                "different archive"
            )

        self._handle = handle
        self.package.stable_handle = handle
        return self.package

    def release(self) -> None:
        """Close the send-time pinned handle, if any."""
        handle = self._handle
        self._handle = None
        self.package.stable_handle = None
        if handle is not None:
            handle.close()


def preflight(path: str, comment: Optional[str]) -> StablePackage:
    """Preflight one archive from a single open handle.

    The metadata is extracted from ``handle`` and the MD5/SHA-256/BLAKE2
    digests are computed by streaming the same handle, so the recorded
    metadata and digests unquestionably describe one archive. The handle is
    closed before this function returns; the inode identity is retained for
    the send-time check.

    :raises twine.exceptions.InvalidConfiguration:
        The path has an unsupported extension.
    :raises twine.exceptions.InvalidDistribution:
        The archive cannot be opened or its metadata is missing/invalid.
    """
    filetype = stable_filetype(path)

    try:
        handle = open(path, "rb")
    except OSError as exc:
        raise exceptions.InvalidDistribution(
            f"Cannot open distribution {os.path.basename(path)!r}: {exc}"
        ) from exc

    try:
        stat_result = os.fstat(handle.fileno())
        identity = ArchiveIdentity(
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
        )

        # Read the metadata through the same open archive handle...
        reader = package_file.DIST_TYPES[filetype](path)
        metadata_bytes = reader.read_from(handle)
        python_version = reader.py_version

        # ...then stream that very same handle for the digests.
        hasher = package_file.HashManager(path)
        digests = hasher.hash_fileobj(handle)

        meta = package_file.PackageFile.parse_metadata(metadata_bytes, path)
        package = package_file.PackageFile.from_preflight(
            path,
            comment,
            meta,
            python_version,
            filetype,
            digests,
        )
    finally:
        handle.close()

    logger.info(f"{path} ({format_size(identity.size)})")

    return StablePackage(package, path, identity)
