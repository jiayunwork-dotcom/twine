"""Tests for ``twine upload --stable-input``.

The stable-input mode pins every distribution to the archive handle read
during preflight, so the metadata, digests, filename, bytes, and progress
length sent in the POST always describe one archive -- even when a build task
atomically replaces a same-named file in the shared directory.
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
import argparse
import builtins
import hashlib
import os
import re
import shutil
import sys
from email.parser import BytesParser
from email.policy import default
from typing import Any, Callable, Dict, List, Optional

import pytest
import requests

from twine import __main__ as dunder_main
from twine import exceptions
from twine import repository as repository_module
from twine import settings as settings_module
from twine import stable as stable_module
from twine.commands import upload

from . import helpers

WHEEL_FIXTURE = helpers.WHEEL_FIXTURE
NEW_WHEEL_FIXTURE = helpers.NEW_WHEEL_FIXTURE
SDIST_FIXTURE = helpers.SDIST_FIXTURE
NEW_SDIST_FIXTURE = helpers.NEW_SDIST_FIXTURE
WHEEL_BASENAME = os.path.basename(WHEEL_FIXTURE)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_response(
    status_code: int = 200,
    reason: str = "OK",
    content: bytes = b"",
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.reason = reason
    response._content = content
    response.headers = {}
    return response


def parse_multipart(content_type: str, body: bytes) -> Dict[str, Any]:
    """Parse a multipart/form-data body captured from a POST."""
    raw = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    message = BytesParser(policy=default).parsebytes(raw)

    record: Dict[str, Any] = {"fields": {}, "content": b"", "filename": None}
    for part in message.walk():
        if part.is_multipart():
            continue
        name = part.get_param("name", header="content-disposition")
        if name == "content":
            record["content"] = part.get_payload(decode=True) or b""
            record["filename"] = part.get_filename()
        elif name is not None:
            record["fields"][name] = part.get_content()
    return record


class CaptureRepository:
    """A real ``Repository`` with ``session.post`` replaced by a capturer.

    Using the real repository exercises ``Repository._upload`` (multipart
    encoding, progress total, and the 5xx retry loop) while never opening a
    socket.
    """

    def __init__(self, url: str = "https://upload.example/legacy/") -> None:
        self.repo = repository_module.Repository(url, "u", "p", True)
        self.records: List[Dict[str, Any]] = []
        self.post_count = 0
        self.on_post: Optional[Callable[[int, Dict[str, Any]], Any]] = None
        self.repo.session.post = self._post  # type: ignore[method-assign]

    def _post(
        self, url: str, data: Any, allow_redirects: bool, headers: Dict[str, str]
    ):
        self.post_count += 1
        monitor_len = data.len

        chunks: List[bytes] = []
        while True:
            chunk = data.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
        body = b"".join(chunks)

        record = parse_multipart(headers["Content-Type"], body)
        record["body_len"] = len(body)
        record["monitor_len"] = monitor_len
        self.records.append(record)

        if self.on_post is not None:
            response = self.on_post(self.post_count, record)
            if response is not None:
                return response
        return make_response()

    def close(self) -> None:
        self.repo.close()


@pytest.fixture
def stable_settings(make_settings):
    return make_settings(stable_input=True, disable_progress_bar=True)


def plain_output(capsys) -> str:
    text = capsys.readouterr().out
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", text).split())


def test_stable_input_defaults_to_disabled():
    assert settings_module.Settings().stable_input is False


def test_stable_input_can_be_enabled_via_constructor():
    assert settings_module.Settings(stable_input=True).stable_input is True


def test_stable_input_argparse_flag():
    parser = argparse.ArgumentParser()
    settings_module.Settings.register_argparse_arguments(parser)

    assert parser.parse_args([]).stable_input is False
    assert parser.parse_args(["--stable-input"]).stable_input is True


def test_upload_main_parses_stable_input_flag(tmp_path, monkeypatch):
    """The CLI flag reaches Settings and drives the stable upload path."""
    config = tmp_path / ".pypirc"
    config.write_text("[pypi]\nusername: foo\npassword: bar\n")

    capture = CaptureRepository()
    monkeypatch.setattr(
        settings_module.Settings,
        "create_repository",
        lambda self: capture.repo,
    )

    upload.main(["--config-file", str(config), "--stable-input", WHEEL_FIXTURE])

    assert capture.post_count == 1
    record = capture.records[0]
    assert record["filename"] == WHEEL_BASENAME
    digest = sha256_file(WHEEL_FIXTURE)
    assert record["fields"]["sha256_digest"] == digest
    assert hashlib.sha256(record["content"]).hexdigest() == digest


def test_library_call_with_settings_constructor(tmp_path):
    """The documented library entry point works exactly as specified."""
    config = tmp_path / ".pypirc"
    config.write_text("[pypi]\nusername: foo\npassword: bar\n")

    capture = CaptureRepository()
    upload_settings = settings_module.Settings(
        stable_input=True,
        config_file=str(config),
        disable_progress_bar=True,
    )
    upload_settings.create_repository = lambda: capture.repo

    upload.upload(upload_settings, [WHEEL_FIXTURE])

    assert capture.post_count == 1
    assert capture.records[0]["filename"] == WHEEL_BASENAME


@pytest.mark.parametrize(
    "fixture",
    [WHEEL_FIXTURE, NEW_WHEEL_FIXTURE, SDIST_FIXTURE, NEW_SDIST_FIXTURE],
    ids=["wheel-1.5.0", "wheel-1.6.5", "sdist-tgz-1.5.0", "sdist-tgz-1.6.5"],
)
def test_stable_upload_post_matches_preflight(stable_settings, fixture):
    """Metadata, digest, filename, bytes, and total length match preflight."""
    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    upload.upload(stable_settings, [fixture])

    assert capture.post_count == 1
    record = capture.records[0]
    digest = sha256_file(fixture)
    size = os.path.getsize(fixture)

    assert record["filename"] == os.path.basename(fixture)
    assert record["fields"]["sha256_digest"] == digest
    assert hashlib.sha256(record["content"]).hexdigest() == digest
    assert len(record["content"]) == size
    # The progress/encoder total is the full multipart body built from the
    # pinned handle, and the captured body has exactly that length.
    assert record["monitor_len"] == record["body_len"]
    assert len(record["content"]) == size


def test_stable_upload_accepts_built_zip_sdist(stable_settings, tmp_path):
    zip_path = helpers.build_archive(
        tmp_path,
        "example-1.0",
        "zip",
        {
            "example-1.0/PKG-INFO": (
                "Metadata-Version: 2.1\nName: example\nVersion: 1.0\n"
            ),
            "example-1.0/README.rst": "Example package\n",
            "example-1.0/setup.py": "from setuptools import setup\nsetup()\n",
        },
    )

    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    upload.upload(stable_settings, [str(zip_path)])

    assert capture.post_count == 1
    record = capture.records[0]
    assert record["filename"] == "example-1.0.zip"
    assert record["fields"]["name"] == "example"
    assert record["fields"]["version"] == "1.0"
    assert record["fields"]["filetype"] == "sdist"
    assert hashlib.sha256(record["content"]).hexdigest() == sha256_file(str(zip_path))


def test_preflight_reads_metadata_and_digest_from_one_handle():
    stable_package = stable_module.preflight(WHEEL_FIXTURE, None)
    package = stable_package.package

    assert package.basefilename == WHEEL_BASENAME
    assert package.metadata["name"] == "twine"
    assert package.version == "1.5.0"
    assert package.sha2_digest == sha256_file(WHEEL_FIXTURE)
    assert stable_package.identity.size == os.path.getsize(WHEEL_FIXTURE)
    # The preflight handle is closed again; only the identity is retained.
    assert package.stable_handle is None


def test_legacy_mode_still_streams_from_the_path(make_settings):
    """Without --stable-input the original reopen-per-attempt behavior holds."""
    upload_settings = make_settings(disable_progress_bar=True)
    assert upload_settings.stable_input is False

    capture = CaptureRepository()
    upload_settings.create_repository = lambda: capture.repo

    upload.upload(upload_settings, [WHEEL_FIXTURE])

    assert capture.post_count == 1
    assert capture.records[0]["content"] is not None
    assert hashlib.sha256(capture.records[0]["content"]).hexdigest() == sha256_file(
        WHEEL_FIXTURE
    )


def test_stable_skip_existing_skips_before_opening_handle(stable_settings):
    """The skip_existing check runs first and sends no POST for known files."""
    capture = CaptureRepository()
    capture.repo.package_is_uploaded = lambda package: True
    stable_settings.skip_existing = True
    stable_settings.create_repository = lambda: capture.repo

    upload.upload(stable_settings, [WHEEL_FIXTURE])

    assert capture.post_count == 0


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"sign": True}, "--sign"),
        ({"attestations": True}, "--attestations"),
        ({"verified_receipt": "receipt.json"}, "--verified-receipt"),
    ],
)
def test_stable_rejects_incompatible_options(make_settings, kwargs, match):
    upload_settings = make_settings(stable_input=True, **kwargs)
    capture = CaptureRepository()
    upload_settings.create_repository = lambda: capture.repo

    with pytest.raises(exceptions.InvalidConfiguration, match=match):
        upload.upload(upload_settings, [WHEEL_FIXTURE])

    assert capture.post_count == 0


def test_stable_rejects_pre_signed_signature_file(stable_settings):
    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    with pytest.raises(exceptions.InvalidConfiguration, match=r"\.asc"):
        upload.upload(stable_settings, [WHEEL_FIXTURE, WHEEL_FIXTURE + ".asc"])

    assert capture.post_count == 0


def test_stable_rejects_signature_file_alone(stable_settings):
    with pytest.raises(exceptions.InvalidConfiguration, match=r"\.asc"):
        upload.upload(stable_settings, [WHEEL_FIXTURE + ".asc"])


def test_stable_rejects_attestation_file(stable_settings, tmp_path):
    wheel_copy = tmp_path / WHEEL_BASENAME
    shutil.copyfile(WHEEL_FIXTURE, wheel_copy)
    attestation = tmp_path / (WHEEL_BASENAME + ".attestation")
    attestation.write_text('{"attestation": true}\n')

    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    with pytest.raises(exceptions.InvalidConfiguration, match="attestation"):
        upload.upload(stable_settings, [str(wheel_copy), str(attestation)])

    assert capture.post_count == 0


@pytest.mark.parametrize("bad_name", ["notes.txt", "package.egg", "archive.bin"])
def test_stable_rejects_unsupported_extension(stable_settings, tmp_path, bad_name):
    bad = tmp_path / bad_name
    bad.write_text("not an archive")

    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    with pytest.raises(exceptions.InvalidConfiguration, match="only accepts"):
        upload.upload(stable_settings, [str(bad)])

    assert capture.post_count == 0


def test_cli_configuration_error_exits_with_status_one(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["twine", "upload", "--stable-input", "--sign", WHEEL_FIXTURE],
    )

    error = dunder_main.main()

    assert error is True
    output = plain_output(capsys)
    assert "InvalidConfiguration" in output
    assert "--sign" in output


def test_cli_distribution_error_exits_with_status_one(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["twine", "upload", "--stable-input", "/no/such/stable-package.whl"],
    )

    error = dunder_main.main()

    assert error is True
    assert "InvalidDistribution" in plain_output(capsys)


def test_replacement_before_first_post_aborts_batch(
    stable_settings, tmp_path, monkeypatch
):
    """A path swapped after preflight fails before that package is sent."""
    dist = tmp_path / "dist"
    dist.mkdir()
    package_a = dist / "aaa-1.0-py2.py3-none-any.whl"
    package_b = dist / "bbb-1.0-py2.py3-none-any.whl"
    package_c = dist / "ccc-1.0-py2.py3-none-any.whl"
    shutil.copyfile(WHEEL_FIXTURE, package_a)
    shutil.copyfile(WHEEL_FIXTURE, package_b)
    shutil.copyfile(WHEEL_FIXTURE, package_c)

    replacement = tmp_path / "replacement.whl"
    shutil.copyfile(NEW_WHEEL_FIXTURE, replacement)

    target = os.path.abspath(str(package_b))
    real_open = builtins.open
    open_counts: Dict[str, int] = {}
    swapped = {"done": False}

    def racing_open(file, mode="r", *args, **kwargs):
        if isinstance(file, str) and os.path.abspath(file) == target:
            open_counts[file] = open_counts.get(file, 0) + 1
            # Preflight is the first open; the send-time acquire is the
            # second. Replace atomically just before that open resolves.
            if open_counts[file] == 2 and not swapped["done"]:
                swapped["done"] = True
                os.replace(str(replacement), str(package_b))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(stable_module, "open", racing_open, raising=False)

    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    with pytest.raises(exceptions.InvalidDistribution, match="replaced or removed"):
        upload.upload(
            stable_settings,
            [str(package_a), str(package_b), str(package_c)],
        )

    assert swapped["done"] is True
    # Only the earlier package got a POST; B and C sent nothing.
    assert capture.post_count == 1
    assert capture.records[0]["filename"] == package_a.name
    assert capture.records[0]["content"]
    assert hashlib.sha256(capture.records[0]["content"]).hexdigest() == sha256_file(
        str(package_a)
    )
    # The path now holds the replacement archive.
    assert sha256_file(str(package_b)) == sha256_file(NEW_WHEEL_FIXTURE)


@pytest.mark.parametrize("disappear", [False, True], ids=["replaced", "deleted"])
def test_retry_after_path_change_uses_pinned_bytes(
    stable_settings, tmp_path, disappear
):
    """5xx retries resend the first-sent archive even if the path changes."""
    package = tmp_path / "retry-1.0-py2.py3-none-any.whl"
    shutil.copyfile(WHEEL_FIXTURE, package)
    replacement = tmp_path / "replacement.whl"
    shutil.copyfile(NEW_WHEEL_FIXTURE, replacement)
    original_digest = sha256_file(str(package))

    capture = CaptureRepository()

    def on_post(attempt, record):
        if attempt == 1:
            if disappear:
                os.remove(str(package))
            else:
                os.replace(str(replacement), str(package))
            return make_response(500, "Internal Server Error", b"server error")
        if attempt == 2:
            return make_response(503, "Service Unavailable", b"server error")
        return make_response(200)

    capture.on_post = on_post
    stable_settings.create_repository = lambda: capture.repo

    upload.upload(stable_settings, [str(package)])

    assert capture.post_count == 3
    assert [
        hashlib.sha256(record["content"]).hexdigest() for record in capture.records
    ] == [original_digest] * 3
    if disappear:
        assert not package.exists()
    else:
        assert sha256_file(str(package)) == sha256_file(NEW_WHEEL_FIXTURE)


def test_retry_exhaustion_follows_original_rules_and_keeps_pinned_bytes(
    stable_settings, tmp_path
):
    """Five 5xx responses produce the original five attempts, all pinned."""
    package = tmp_path / "exhaust-1.0-py2.py3-none-any.whl"
    shutil.copyfile(WHEEL_FIXTURE, package)
    replacement = tmp_path / "replacement.whl"
    shutil.copyfile(NEW_WHEEL_FIXTURE, replacement)
    original_digest = sha256_file(str(package))

    capture = CaptureRepository()

    def on_post(attempt, record):
        if attempt == 1:
            os.replace(str(replacement), str(package))
        return make_response(500, "Internal Server Error", b"server error")

    capture.on_post = on_post
    stable_settings.create_repository = lambda: capture.repo

    with pytest.raises(requests.HTTPError):
        upload.upload(stable_settings, [str(package)])

    # Repository.upload's existing rule: up to 5 retries => 5 attempts.
    assert capture.post_count == 5
    assert [
        hashlib.sha256(record["content"]).hexdigest() for record in capture.records
    ] == [original_digest] * 5


class _TrackedHandle:
    """File-object proxy counting concurrently open archive handles."""

    def __init__(self, file_object, on_close):
        self._file = file_object
        self._on_close = on_close
        self._closed = False

    def __getattr__(self, name):
        return getattr(self._file, name)

    def close(self):
        if not self._closed:
            self._closed = True
            self._on_close()
            return self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def test_batch_over_eight_keeps_handle_bound_and_streams(
    stable_settings, tmp_path, monkeypatch
):
    """A batch of 12 packages never opens more than 8 archive handles at once."""
    dist = tmp_path / "dist"
    dist.mkdir()
    packages = []
    for index in range(12):
        path = dist / f"handle-{index:02d}-1.0-py2.py3-none-any.whl"
        shutil.copyfile(WHEEL_FIXTURE, path)
        packages.append(str(path))

    counter = {"active": 0, "peak": 0}
    real_open = builtins.open

    def tracked_open(file, mode="r", *args, **kwargs):
        file_object = real_open(file, mode, *args, **kwargs)
        if (
            isinstance(file, str)
            and file.endswith(stable_module.STABLE_EXTENSIONS)
            and "b" in mode
        ):
            counter["active"] += 1
            counter["peak"] = max(counter["peak"], counter["active"])
            return _TrackedHandle(
                file_object,
                lambda: counter.__setitem__("active", counter["active"] - 1),
            )
        return file_object

    monkeypatch.setattr(stable_module, "open", tracked_open, raising=False)

    capture = CaptureRepository()
    stable_settings.create_repository = lambda: capture.repo

    upload.upload(stable_settings, packages)

    assert capture.post_count == 12
    assert counter["peak"] <= stable_module.MAX_OPEN_ARCHIVE_HANDLES == 8
    assert counter["active"] == 0
    for record, path in zip(capture.records, packages):
        assert hashlib.sha256(record["content"]).hexdigest() == sha256_file(path)

    # No archive is copied to another file or left behind in the directory.
    assert sorted(os.listdir(dist)) == [os.path.basename(path) for path in packages]
