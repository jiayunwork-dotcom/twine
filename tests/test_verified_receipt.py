"""Tests for resumable uploads with a verified receipt."""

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
import hashlib
import json
import os

import pretend
import pytest
import requests

from twine import exceptions
from twine import package as package_file
from twine import utils
from twine.commands import upload

from . import helpers

WHEEL_BASENAME = os.path.basename(helpers.WHEEL_FIXTURE)
SDIST_BASENAME = os.path.basename(helpers.SDIST_FIXTURE)


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        digest.update(fp.read())
    return digest.hexdigest()


def release_entry(filename, sha256):
    return {
        "filename": filename,
        "digests": {"sha256": sha256},
        "url": f"https://files.example.org/{filename}",
    }


class FakeRepository:
    """A repository double that records calls and serves canned release data."""

    def __init__(self, url=utils.DEFAULT_REPOSITORY):
        self.url = url
        self.uploads = []
        self.verifications = []
        # safe_name -> version -> [release entry]
        self.releases = {}
        self.upload_error = None
        self.before_upload = None
        self.after_upload = None
        self.response = pretend.stub(
            is_redirect=False,
            url=url,
            status_code=200,
            reason="OK",
            text=None,
        )

    def verify_package_integrity(self, package):
        self.verifications.append(package.basefilename)
        for entry in self.releases.get(package.safe_name, {}).get(package.version, []):
            if entry["filename"] == package.basefilename:
                return entry["digests"]["sha256"] == package.sha2_digest
        return False

    def upload(self, package, single_attempt=False):
        self.uploads.append((package.basefilename, single_attempt))
        if self.before_upload is not None:
            self.before_upload(package)
        if self.upload_error is not None:
            raise self.upload_error
        if self.after_upload is not None:
            self.after_upload(package)
        return self.response

    def release_urls(self, packages):
        return set()

    def close(self):
        pass

    def add_release(self, package):
        self.releases.setdefault(package.safe_name, {}).setdefault(
            package.version, []
        ).append(release_entry(package.basefilename, package.sha2_digest))


@pytest.fixture
def receipt_path(tmp_path):
    return str(tmp_path / "receipt.json")


@pytest.fixture
def make_upload_settings(make_settings, receipt_path):
    """Return Settings wired for a receipt test, with option validation by default."""

    def _settings(check_options=False, **kwargs):
        settings = make_settings(**kwargs)
        settings.verified_receipt = receipt_path
        if not check_options:
            settings.check_verified_receipt_options = lambda: None
        return settings

    return _settings


def read_receipt(path):
    with open(path) as fp:
        return json.load(fp)


def write_receipt(path, data):
    with open(path, "w") as fp:
        json.dump(data, fp)


def test_records_verified_without_uploading_when_present(
    make_upload_settings, receipt_path
):
    """A file the repository already has is recorded verified, not uploaded."""
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    package = package_file.PackageFile.from_filename(helpers.WHEEL_FIXTURE, None)
    fake.releases = {
        "twine": {"1.5.0": [release_entry(WHEEL_BASENAME, package.sha2_digest)]}
    }

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    data = read_receipt(receipt_path)
    assert data["repository"] == utils.DEFAULT_REPOSITORY
    entry = data["entries"][WHEEL_BASENAME]
    assert entry == {
        "name": "twine",
        "version": "1.5.0",
        "sha256": package.sha2_digest,
        "state": "verified",
    }
    assert fake.uploads == []


def test_attempt_is_persisted_before_single_upload(make_upload_settings, receipt_path):
    """The attempted state is on disk when the one POST is issued."""
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    observed = {}

    def before_upload(package):
        with open(receipt_path) as fp:
            data = json.load(fp)
        observed["state"] = data["entries"][package.basefilename]["state"]

    fake.before_upload = before_upload
    fake.after_upload = fake.add_release

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert observed["state"] == "attempted"
    assert fake.uploads == [(WHEEL_BASENAME, True)]
    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "verified"


def test_unconfirmed_upload_keeps_attempted_and_exits_nonzero(
    make_upload_settings, receipt_path
):
    """A failed upload that cannot be confirmed stays attempted and fails."""
    settings = make_upload_settings()
    fake = FakeRepository()
    fake.upload_error = requests.HTTPError("boom")
    settings.create_repository = lambda: fake

    with pytest.raises(exceptions.InvalidDistribution, match="did not confirm"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    entry = read_receipt(receipt_path)["entries"][WHEEL_BASENAME]
    assert entry["state"] == "attempted"
    assert fake.uploads == [(WHEEL_BASENAME, True)]


def test_exception_then_confirmation_marks_verified(make_upload_settings, receipt_path):
    """The post-upload check runs even when the request raises."""
    settings = make_upload_settings()
    fake = FakeRepository()
    fake.upload_error = requests.HTTPError("boom")

    def before_upload(package):
        # Simulate the server storing the file before the connection broke.
        fake.add_release(package)

    fake.before_upload = before_upload
    settings.create_repository = lambda: fake

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "verified"


def test_error_response_then_confirmation_marks_verified(
    make_upload_settings, receipt_path
):
    """A 400 response is followed by a confirming check, which wins."""
    settings = make_upload_settings()
    fake = FakeRepository()
    fake.response = pretend.stub(
        is_redirect=False,
        url=fake.url,
        status_code=400,
        reason="Bad Request",
        text="error",
    )
    fake.after_upload = fake.add_release
    settings.create_repository = lambda: fake

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "verified"


def test_error_response_without_confirmation_fails(make_upload_settings, receipt_path):
    settings = make_upload_settings()
    fake = FakeRepository()
    fake.response = pretend.stub(
        is_redirect=False,
        url=fake.url,
        status_code=400,
        reason="Bad Request",
        text="error",
    )
    settings.create_repository = lambda: fake

    with pytest.raises(exceptions.InvalidDistribution):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "attempted"


def test_attempted_entry_is_never_resent(make_upload_settings, receipt_path):
    """An existing attempted record is checked but never uploaded again."""
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    sha = sha256_of(helpers.WHEEL_FIXTURE)
    write_receipt(
        receipt_path,
        {
            "repository": utils.DEFAULT_REPOSITORY,
            "entries": {
                WHEEL_BASENAME: {
                    "name": "twine",
                    "version": "1.5.0",
                    "sha256": sha,
                    "state": "attempted",
                }
            },
        },
    )

    with pytest.raises(exceptions.InvalidDistribution):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []

    # Once the repository confirms it, the same record is promoted.
    fake.releases = {"twine": {"1.5.0": [release_entry(WHEEL_BASENAME, sha)]}}
    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []
    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "verified"


def test_verified_entry_is_not_downgraded(make_upload_settings, receipt_path):
    """A verified record with no repository match fails, keeping verified."""
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    sha = sha256_of(helpers.WHEEL_FIXTURE)
    write_receipt(
        receipt_path,
        {
            "repository": utils.DEFAULT_REPOSITORY,
            "entries": {
                WHEEL_BASENAME: {
                    "name": "twine",
                    "version": "1.5.0",
                    "sha256": sha,
                    "state": "verified",
                }
            },
        },
    )

    with pytest.raises(exceptions.InvalidDistribution):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []
    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "verified"


def test_verified_entry_confirmed_is_skipped(make_upload_settings, receipt_path):
    settings = make_upload_settings()
    fake = FakeRepository()

    sha = sha256_of(helpers.WHEEL_FIXTURE)
    fake.releases = {"twine": {"1.5.0": [release_entry(WHEEL_BASENAME, sha)]}}
    settings.create_repository = lambda: fake

    write_receipt(
        receipt_path,
        {
            "repository": utils.DEFAULT_REPOSITORY,
            "entries": {
                WHEEL_BASENAME: {
                    "name": "twine",
                    "version": "1.5.0",
                    "sha256": sha,
                    "state": "verified",
                }
            },
        },
    )

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []


def test_receipt_appends_new_packages(make_upload_settings, receipt_path):
    """Uploading a second package keeps the first entry."""
    settings = make_upload_settings()
    fake = FakeRepository()
    fake.after_upload = fake.add_release
    settings.create_repository = lambda: fake

    upload.upload(settings, [helpers.WHEEL_FIXTURE])
    upload.upload(settings, [helpers.SDIST_FIXTURE])

    entries = read_receipt(receipt_path)["entries"]
    assert set(entries) == {WHEEL_BASENAME, SDIST_BASENAME}
    assert all(entry["state"] == "verified" for entry in entries.values())


def test_receipt_rejects_duplicate_basename(
    make_upload_settings, receipt_path, tmp_path
):
    """Two same-named inputs are rejected before any network activity."""
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    copy = tmp_path / WHEEL_BASENAME
    copy.write_bytes(open(helpers.WHEEL_FIXTURE, "rb").read())

    with pytest.raises(exceptions.InvalidDistribution, match="duplicate"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE, str(copy)])

    assert fake.uploads == []
    assert fake.verifications == []


@pytest.mark.parametrize("bad", ["sha256", "state", "name", "version"])
def test_receipt_rejects_malformed_entry(make_upload_settings, receipt_path, bad):
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    entry = {
        "name": "twine",
        "version": "1.5.0",
        "sha256": sha256_of(helpers.WHEEL_FIXTURE),
        "state": "verified",
    }
    entry[bad] = "nope" if bad != "sha256" else "A" * 64
    write_receipt(
        receipt_path,
        {"repository": utils.DEFAULT_REPOSITORY, "entries": {WHEEL_BASENAME: entry}},
    )

    with pytest.raises(exceptions.InvalidDistribution, match="Invalid upload receipt"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []
    assert fake.verifications == []


def test_receipt_rejects_other_repository(make_upload_settings, receipt_path):
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    write_receipt(receipt_path, {"repository": utils.TEST_REPOSITORY, "entries": {}})

    with pytest.raises(exceptions.InvalidDistribution, match="records repository"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])
    assert fake.uploads == []


def test_receipt_rejects_invalid_json(make_upload_settings, receipt_path):
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    with open(receipt_path, "w") as fp:
        fp.write("{not json")

    with pytest.raises(exceptions.InvalidDistribution, match="not valid JSON"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])
    assert fake.uploads == []


def test_receipt_rejects_mismatched_sha256(make_upload_settings, receipt_path):
    """An entry for the same filename but a different digest is rejected."""
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    write_receipt(
        receipt_path,
        {
            "repository": utils.DEFAULT_REPOSITORY,
            "entries": {
                WHEEL_BASENAME: {
                    "name": "twine",
                    "version": "1.5.0",
                    "sha256": "0" * 64,
                    "state": "attempted",
                }
            },
        },
    )

    with pytest.raises(exceptions.InvalidDistribution, match="does not match"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])
    assert fake.uploads == []


@pytest.mark.parametrize("option", ["skip_existing", "sign", "attestations"])
def test_verified_receipt_incompatible_options(make_settings, receipt_path, option):
    settings = make_settings()
    settings.verified_receipt = receipt_path
    setattr(settings, option, True)
    with pytest.raises(exceptions.InvalidDistribution, match="cannot be combined"):
        settings.check_verified_receipt_options()


def test_verified_receipt_rejects_signature_files(make_upload_settings):
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    with pytest.raises(
        exceptions.InvalidDistribution, match="signature or attestation"
    ):
        upload.upload(settings, [helpers.WHEEL_FIXTURE, helpers.WHEEL_FIXTURE + ".asc"])

    assert fake.uploads == []


def test_verified_receipt_rejects_non_default_repository(make_settings, receipt_path):
    settings = make_settings("""
        [pypi]
        repository: https://example.org/legacy/
        username:foo
        password:bar
        """)
    settings.verified_receipt = receipt_path
    with pytest.raises(exceptions.InvalidDistribution, match="default PyPI"):
        settings.check_verified_receipt_options()


def test_argparse_flag_is_parsed():
    import argparse

    from twine import settings as settings_module

    parser = argparse.ArgumentParser()
    settings_module.Settings.register_argparse_arguments(parser)
    args = parser.parse_args(["--verified-receipt", "/tmp/r.json"])
    assert args.verified_receipt == "/tmp/r.json"


def test_receipt_promotes_only_after_confirmation(make_upload_settings, receipt_path):
    """The repository, not the HTTP status, decides verified."""
    settings = make_upload_settings()
    fake = FakeRepository()

    # The upload response is a success, but the repository does not list the
    # file: the receipt must not record it as verified.
    settings.create_repository = lambda: fake

    with pytest.raises(exceptions.InvalidDistribution):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == [(WHEEL_BASENAME, True)]
    entry = read_receipt(receipt_path)["entries"][WHEEL_BASENAME]
    assert entry["state"] == "attempted"

    # A later run sees the repository confirming it and promotes the entry.
    package = package_file.PackageFile.from_filename(helpers.WHEEL_FIXTURE, None)
    fake.releases = {
        "twine": {"1.5.0": [release_entry(WHEEL_BASENAME, package.sha2_digest)]}
    }
    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == [(WHEEL_BASENAME, True)]
    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "verified"


def test_claim_by_another_process_is_not_uploaded(make_upload_settings, receipt_path):
    """A package claimed between the read and the claim is left to the claimer."""
    settings = make_upload_settings()
    sha = sha256_of(helpers.WHEEL_FIXTURE)

    class RacingRepository(FakeRepository):
        def verify_package_integrity(self, package):
            # The first check says the file is missing; meanwhile another
            # process claims it.
            if not self.verifications:
                self.verifications.append(package.basefilename)
                write_receipt(
                    receipt_path,
                    {
                        "repository": utils.DEFAULT_REPOSITORY,
                        "entries": {
                            WHEEL_BASENAME: {
                                "name": "twine",
                                "version": "1.5.0",
                                "sha256": sha,
                                "state": "attempted",
                            }
                        },
                    },
                )
                return False
            return super().verify_package_integrity(package)

    fake = RacingRepository()
    settings.create_repository = lambda: fake

    with pytest.raises(exceptions.InvalidDistribution):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []
    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "attempted"


def test_redirect_confirms_before_aborting(make_upload_settings, receipt_path):
    """A redirect response is checked, then raised before other packages."""
    settings = make_upload_settings()
    fake = FakeRepository()
    fake.response = pretend.stub(
        is_redirect=True,
        url=fake.url,
        status_code=301,
        reason="Moved",
        text="",
        headers={"location": "https://elsewhere.example.org/"},
    )
    fake.after_upload = fake.add_release
    settings.create_repository = lambda: fake

    with pytest.raises(exceptions.RedirectDetected):
        upload.upload(settings, [helpers.WHEEL_FIXTURE, helpers.SDIST_FIXTURE])

    # The first package was confirmed and marked verified; the second was
    # never sent.
    data = read_receipt(receipt_path)
    assert data["entries"][WHEEL_BASENAME]["state"] == "verified"
    assert SDIST_BASENAME not in data["entries"]
    assert fake.uploads == [(WHEEL_BASENAME, True)]


def test_verification_error_after_attempt_keeps_attempted(
    make_upload_settings, receipt_path
):
    """A package that was sent but cannot be checked stays attempted."""

    class BrokenAfterUpload(FakeRepository):
        def __init__(self):
            super().__init__()
            self.broken = False

        def verify_package_integrity(self, package):
            if self.broken:
                raise exceptions.InvalidDistribution("unusable response")
            return False

        def upload(self, package, single_attempt=False):
            self.broken = True
            return super().upload(package, single_attempt=single_attempt)

    settings = make_upload_settings()
    fake = BrokenAfterUpload()
    settings.create_repository = lambda: fake

    with pytest.raises(exceptions.InvalidDistribution):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == [(WHEEL_BASENAME, True)]
    assert read_receipt(receipt_path)["entries"][WHEEL_BASENAME]["state"] == "attempted"


@pytest.mark.parametrize(
    "document",
    [
        pytest.param([], id="not-an-object"),
        pytest.param({"entries": {}}, id="no-repository"),
        pytest.param({"repository": utils.DEFAULT_REPOSITORY}, id="no-entries"),
        pytest.param(
            {"repository": utils.DEFAULT_REPOSITORY, "entries": []}, id="bad-entries"
        ),
        pytest.param(
            {
                "repository": utils.DEFAULT_REPOSITORY,
                "entries": {"/abs/path.whl": {}},
            },
            id="not-a-basename",
        ),
        pytest.param(
            {"repository": utils.DEFAULT_REPOSITORY, "entries": {"x.whl": "nope"}},
            id="entry-not-object",
        ),
    ],
)
def test_receipt_rejects_malformed_documents(
    make_upload_settings, receipt_path, document
):
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    write_receipt(receipt_path, document)

    with pytest.raises(exceptions.InvalidDistribution, match="Invalid upload receipt"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert fake.uploads == []
    assert fake.verifications == []


def test_receipt_creates_parent_directories(make_upload_settings, tmp_path):
    settings = make_upload_settings()
    nested = tmp_path / "deep" / "nested"
    settings.verified_receipt = str(nested / "receipt.json")
    fake = FakeRepository()
    fake.after_upload = fake.add_release
    settings.create_repository = lambda: fake

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert (nested / "receipt.json").exists()


def test_receipt_release_urls_are_printed(
    make_upload_settings, receipt_path, monkeypatch
):
    """Confirmed packages contribute release URLs to the final output."""

    class UrlRepository(FakeRepository):
        def release_urls(self, packages):
            return {"https://pypi.org/project/twine/1.5.0/"}

    settings = make_upload_settings()
    fake = UrlRepository()
    fake.after_upload = fake.add_release
    settings.create_repository = lambda: fake

    printed = []
    monkeypatch.setattr(upload, "print", lambda *args, **kwargs: printed.append(args))

    upload.upload(settings, [helpers.WHEEL_FIXTURE])

    assert printed[-2:] == [
        ("\n[green]View at:",),
        ("https://pypi.org/project/twine/1.5.0/",),
    ]


@pytest.mark.parametrize(
    "field, value", [("name", ""), ("version", ""), ("sha256", "A" * 64)]
)
def test_receipt_rejects_empty_identity_fields(
    make_upload_settings, receipt_path, field, value
):
    settings = make_upload_settings()
    fake = FakeRepository()
    settings.create_repository = lambda: fake

    entry = {
        "name": "twine",
        "version": "1.5.0",
        "sha256": sha256_of(helpers.WHEEL_FIXTURE),
        "state": "verified",
    }
    entry[field] = value
    write_receipt(
        receipt_path,
        {"repository": utils.DEFAULT_REPOSITORY, "entries": {WHEEL_BASENAME: entry}},
    )

    with pytest.raises(exceptions.InvalidDistribution, match="Invalid upload receipt"):
        upload.upload(settings, [helpers.WHEEL_FIXTURE])
    assert fake.uploads == []


def test_receipt_missing_sha256_digest(tmp_path):
    """A package without a SHA-256 digest cannot be recorded."""
    from twine import receipt as receipt_module

    path = str(tmp_path / "receipt.json")
    package = pretend.stub(
        basefilename="fake.whl", safe_name="fake", version="1.0", sha2_digest=None
    )
    receipt_file = receipt_module.Receipt(path, utils.DEFAULT_REPOSITORY)

    with pytest.raises(exceptions.InvalidDistribution, match="SHA-256"):
        receipt_file.mark_verified(package)
    assert not os.path.exists(path)


def test_receipt_unreadable_path_is_rejected(tmp_path):
    """An unexpected OS error while reading the receipt is reported cleanly."""
    from twine import receipt as receipt_module

    path = tmp_path / "receipt.json"
    path.mkdir()

    with pytest.raises(exceptions.InvalidDistribution, match="Invalid upload receipt"):
        receipt_module.Receipt(str(path), utils.DEFAULT_REPOSITORY)


def test_receipt_write_failure_leaves_no_temporary_file(tmp_path, monkeypatch):
    """A failed write does not leave a partial document behind."""
    from twine import receipt as receipt_module

    path = str(tmp_path / "receipt.json")
    receipt_file = receipt_module.Receipt(path, utils.DEFAULT_REPOSITORY)
    package = pretend.stub(
        basefilename="fake.whl",
        safe_name="fake",
        version="1.0",
        sha2_digest="a" * 64,
    )

    original = receipt_module.tempfile.mkstemp
    created = []

    def mkstemp(*args, **kwargs):
        fd, name = original(*args, **kwargs)
        created.append(name)
        return fd, name

    def failing_fsync(fd):
        raise OSError("disk full")

    monkeypatch.setattr(receipt_module.tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(receipt_module.os, "fsync", failing_fsync)

    with pytest.raises(OSError):
        receipt_file.claim(package)

    assert created and not os.path.exists(created[0])


def test_receipt_end_to_end_with_argv(tmp_path, monkeypatch):
    """Run through ``upload.main`` as the CLI would, using a real receipt file."""
    receipt = tmp_path / "receipt.json"

    class Repo(FakeRepository):
        pass

    fake = Repo()
    fake.after_upload = fake.add_release

    from twine import settings as settings_module

    def fake_create_repository(self):
        return fake

    monkeypatch.setattr(
        settings_module.Settings, "create_repository", fake_create_repository
    )

    config = tmp_path / "pypirc"
    config.write_text("[pypi]\nusername: __token__\npassword: token\n")

    upload.main(
        [
            "--config-file",
            str(config),
            "--verified-receipt",
            str(receipt),
            helpers.WHEEL_FIXTURE,
        ]
    )

    assert receipt.exists()
    entry = read_receipt(str(receipt))["entries"][WHEEL_BASENAME]
    assert entry["state"] == "verified"
    assert entry["name"] == "twine"
    assert entry["version"] == "1.5.0"
    assert entry["sha256"] == sha256_of(helpers.WHEEL_FIXTURE)
