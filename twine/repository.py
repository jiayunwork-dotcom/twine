# Copyright 2015 Ian Cordasco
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
import logging
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

import requests
import requests_toolbelt
import rich.progress
from rich import print

from twine import exceptions
from twine import package as package_file
from twine import trusted_publishing
from twine.utils import make_requests_session

LEGACY_PYPI = "https://pypi.python.org/"
LEGACY_TEST_PYPI = "https://testpypi.python.org/"
WAREHOUSE = "https://upload.pypi.org/"
OLD_WAREHOUSE = "https://upload.pypi.io/"
TEST_WAREHOUSE = "https://test.pypi.org/"
WAREHOUSE_WEB = "https://pypi.org/"

logger = logging.getLogger(__name__)


class Repository:
    def __init__(
        self,
        repository_url: str,
        username: Optional[str],
        password: Optional[str],
        disable_progress_bar: bool = False,
        trusted_tokens: Optional[trusted_publishing.TokenSource] = None,
    ) -> None:
        self.url = repository_url

        self.session = make_requests_session()
        # requests.Session.auth should be Union[None, Tuple[str, str], ...]
        # But username or password could be None
        # See TODO for utils.RepositoryConfig
        self.session.auth = (
            (username or "", password or "") if username or password else None
        )
        logger.info(f"username: {username if username else '<empty>'}")
        logger.info(f"password: <{'hidden' if password else 'empty'}>")

        # When set, every upload is authenticated with a freshly checked
        # trusted-publishing token instead of the session's static credentials.
        self.trusted_tokens = trusted_tokens

        # Working around https://github.com/python/typing/issues/182
        self._releases_json_data: Dict[str, Dict[str, Any]] = {}
        self.disable_progress_bar = disable_progress_bar

    def close(self) -> None:
        self.session.close()

    @staticmethod
    def _convert_metadata_to_list_of_tuples(
        data: package_file.PackageMetadata,
    ) -> List[Tuple[str, Any]]:
        # This does what ``warehouse.forklift.parse_form_metadata()`` does, in reverse.
        data_to_send: List[Tuple[str, Any]] = []
        for key, value in data.items():
            if key == "gpg_signature":
                assert isinstance(value, tuple)
                data_to_send.append((key, value))
            elif key == "project_urls":
                assert isinstance(value, dict)
                for name, url in value.items():
                    data_to_send.append((key, f"{name}, {url}"))
            elif key == "keywords":
                assert isinstance(value, list)
                data_to_send.append((key, ", ".join(value)))
            elif isinstance(value, (list, tuple)):
                data_to_send.extend((key, item) for item in value)
            else:
                assert isinstance(value, str)
                data_to_send.append((key, value))
        return data_to_send

    def set_certificate_authority(self, cacert: Optional[str]) -> None:
        if cacert:
            self.session.verify = cacert

    def set_client_certificate(self, clientcert: Optional[str]) -> None:
        if clientcert:
            self.session.cert = clientcert

    @contextlib.contextmanager
    def _anonymous(self) -> Iterator[None]:
        """Send the wrapped read-only queries without credentials.

        When trusted-publishing tokens are refreshed, uploads authenticate each
        request with their own token; the queries used to skip or verify
        distributions are sent anonymously instead.
        """
        if self.trusted_tokens is None:
            yield
            return

        auth = self.session.auth
        self.session.auth = None
        try:
            yield
        finally:
            self.session.auth = auth

    def register(self, package: package_file.PackageFile) -> requests.Response:
        print(f"Registering {package.basefilename}")

        metadata = package.metadata_dictionary()
        data_to_send = self._convert_metadata_to_list_of_tuples(metadata)
        data_to_send.append((":action", "submit"))
        data_to_send.append(("protocol_version", "1"))
        encoder = requests_toolbelt.MultipartEncoder(data_to_send)
        resp = self.session.post(
            self.url,
            data=encoder,
            allow_redirects=False,
            headers={"Content-Type": encoder.content_type},
        )
        # Bug 28. Try to silence a ResourceWarning by releasing the socket.
        resp.close()
        return resp

    def _upload(self, package: package_file.PackageFile) -> requests.Response:
        print(f"Uploading {package.basefilename}")

        metadata = package.metadata_dictionary()
        data_to_send = self._convert_metadata_to_list_of_tuples(metadata)
        data_to_send.append((":action", "file_upload"))
        data_to_send.append(("protocol_version", "1"))
        with open(package.filename, "rb") as fp:
            data_to_send.append(
                (
                    "content",
                    (package.basefilename, fp, "application/octet-stream"),
                )
            )
            encoder = requests_toolbelt.MultipartEncoder(data_to_send)

            with rich.progress.Progress(
                "[progress.percentage]{task.percentage:>3.0f}%",
                rich.progress.BarColumn(),
                rich.progress.DownloadColumn(),
                "•",
                rich.progress.TimeRemainingColumn(
                    compact=True,
                    elapsed_when_finished=True,
                ),
                "•",
                rich.progress.TransferSpeedColumn(),
                disable=self.disable_progress_bar,
            ) as progress:
                task_id = progress.add_task("", total=encoder.len)

                monitor = requests_toolbelt.MultipartEncoderMonitor(
                    encoder,
                    lambda monitor: progress.update(
                        task_id,
                        completed=monitor.bytes_read,
                    ),
                )

                if self.trusted_tokens is None:
                    resp = self.session.post(
                        self.url,
                        data=monitor,
                        allow_redirects=False,
                        headers={"Content-Type": monitor.content_type},
                    )
                else:
                    # A fresh generation is checked (and minted if needed)
                    # before every request is handed to the transport, so a
                    # retry never reuses an expired token.
                    generation = self.trusted_tokens.acquire()
                    resp = self.session.post(
                        self.url,
                        data=monitor,
                        allow_redirects=False,
                        headers={"Content-Type": monitor.content_type},
                        auth=("__token__", generation.token),
                    )
                    if resp.status_code == 401:
                        # Only the generation used by this request is revoked;
                        # a concurrent request already using it still finishes,
                        # and a 401 does not trigger a resend here.
                        self.trusted_tokens.invalidate(generation)

        return resp

    def upload(
        self,
        package: package_file.PackageFile,
        max_redirects: int = 5,
        single_attempt: bool = False,
    ) -> requests.Response:
        """Upload a package to the repository.

        :param package:
            The package file to upload.
        :param max_redirects:
            The number of times a 5xx response is retried.
        :param single_attempt:
            If ``True``, issue the upload request exactly once and return its
            response (or raise its exception) without any retry logic.
        """
        if single_attempt:
            return self._upload(package)

        number_of_redirects = 0
        while number_of_redirects < max_redirects:
            resp = self._upload(package)

            if resp.status_code == requests.codes.OK:
                return resp
            if 500 <= resp.status_code < 600:
                number_of_redirects += 1
                logger.warning(
                    f'Received "{resp.status_code}: {resp.reason}"'
                    "\nPackage upload appears to have failed."
                    f" Retry {number_of_redirects} of {max_redirects}."
                )
            else:
                return resp

        return resp

    def package_is_uploaded(
        self, package: package_file.PackageFile, bypass_cache: bool = False
    ) -> bool:
        # NOTE(sigmavirus24): Not all indices are PyPI and pypi.io doesn't
        # have a similar interface for finding the package versions.
        if not self.url.startswith((LEGACY_PYPI, WAREHOUSE, OLD_WAREHOUSE)):
            return False

        safe_name = package.safe_name
        releases = None

        if not bypass_cache:
            releases = self._releases_json_data.get(safe_name)

        if releases is None:
            url = f"{LEGACY_PYPI}pypi/{safe_name}/json"
            headers = {"Accept": "application/json"}
            with self._anonymous():
                response = self.session.get(url, headers=headers)
            if response.status_code == 200:
                releases = response.json()["releases"]
            else:
                releases = {}
            self._releases_json_data[safe_name] = releases

        packages = releases.get(package.version, [])

        for uploaded_package in packages:
            if uploaded_package["filename"] == package.basefilename:
                return True

        return False

    def release_urls(self, packages: List[package_file.PackageFile]) -> Set[str]:
        if self.url.startswith(WAREHOUSE):
            url = WAREHOUSE_WEB
        elif self.url.startswith(TEST_WAREHOUSE):
            url = TEST_WAREHOUSE
        else:
            return set()

        return {
            f"{url}project/{package.safe_name}/{package.version}/"
            for package in packages
        }

    def verify_package_integrity(self, package: package_file.PackageFile) -> bool:
        """Check whether ``package`` is present on the repository intact.

        The project's releases JSON is requested from the index on every call;
        no cached response is reused.  The distribution is identified by its
        version and filename within the release list.

        :param package:
            The package file whose presence and digest are to be checked.

        :return:
            ``True`` if exactly one matching file is listed for the release and
            its ``digests.sha256`` equals the local file's SHA-256 digest,
            ``False`` if the project is not found (404) or the release does not
            list a file with this version and filename.

        :raises twine.exceptions.InvalidDistribution:
            If the repository response cannot be interpreted, if more than one
            file matches, or if the recorded digest differs from the local
            file's digest.
        """
        safe_name = package.safe_name
        url = f"{LEGACY_PYPI}pypi/{safe_name}/json"
        headers = {"Accept": "application/json"}
        with self._anonymous():
            response = self.session.get(url, headers=headers)

        if response.status_code == 404:
            return False
        if response.status_code != 200:
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: the repository "
                f"responded with {response.status_code} {response.reason}"
            )

        try:
            payload = response.json()
        except ValueError as err:
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: invalid JSON from "
                f"the repository ({err})"
            )

        releases = payload.get("releases") if isinstance(payload, dict) else None
        if not isinstance(releases, dict):
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: the repository "
                "response has no releases object"
            )

        files = releases.get(package.version)
        if files is None:
            return False
        if not isinstance(files, list):
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: the release "
                f"{package.version!r} is not a list of files"
            )

        matches: List[Dict[str, Any]] = []
        for entry in files:
            if not isinstance(entry, dict):
                raise exceptions.InvalidDistribution(
                    f"Unable to verify {package.basefilename}: the release "
                    "contains a malformed file record"
                )
            if entry.get("filename") == package.basefilename:
                matches.append(entry)

        if not matches:
            return False
        if len(matches) > 1:
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: the release lists "
                f"the file {len(matches)} times"
            )

        digests = matches[0].get("digests")
        sha256 = digests.get("sha256") if isinstance(digests, dict) else None
        if not isinstance(sha256, str) or not sha256:
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: the release record "
                "has no SHA-256 digest"
            )

        expected = package.sha2_digest
        if not isinstance(expected, str) or sha256.lower() != expected.lower():
            raise exceptions.InvalidDistribution(
                f"Unable to verify {package.basefilename}: the repository "
                f"lists SHA-256 {sha256!r}, but the local file's digest is "
                f"{expected!r}"
            )

        return True
