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
import json
import logging
from contextlib import contextmanager

import pretend
import pytest
import requests

from twine import exceptions
from twine import package
from twine import repository
from twine import utils


@pytest.fixture()
def default_repo():
    return repository.Repository(
        repository_url=utils.DEFAULT_REPOSITORY,
        username="username",
        password="password",
    )


def test_gpg_signature_structure_is_preserved():
    """Preserve 'gpg_signature' key when converting metadata."""
    data = {
        "gpg_signature": ("filename.asc", "filecontent"),
    }

    tuples = repository.Repository._convert_metadata_to_list_of_tuples(data)
    assert tuples == [("gpg_signature", ("filename.asc", "filecontent"))]


def test_iterables_are_flattened():
    """Flatten iterable metadata to list of tuples."""
    data = {
        "platform": ["UNKNOWN"],
    }

    tuples = repository.Repository._convert_metadata_to_list_of_tuples(data)
    assert tuples == [("platform", "UNKNOWN")]

    data = {
        "platform": ["UNKNOWN", "ANOTHERPLATFORM"],
    }

    tuples = repository.Repository._convert_metadata_to_list_of_tuples(data)
    assert tuples == [("platform", "UNKNOWN"), ("platform", "ANOTHERPLATFORM")]


def test_all_metadata_fields_are_flattened(monkeypatch):
    """Verify that package metadata fields are correctly flattened."""
    # This file contains all metadata fields known up to metadata version 2.4.
    metadata = open("tests/fixtures/everything.metadata")
    monkeypatch.setattr(package.wheel.Wheel, "read", metadata.read)
    filename = "tests/fixtures/twine-1.5.0-py2.py3-none-any.whl"
    data = package.PackageFile.from_filename(
        filename, comment="comment"
    ).metadata_dictionary()
    tuples = repository.Repository._convert_metadata_to_list_of_tuples(data)
    # Verifies that all metadata fields parsed by ``packaging.metadata`` are
    # correctly flattened into a list of (str, str) tuples. This does not
    # apply to the ``gpg_signature`` field, but this field is not added here
    # as there are specific tests for it.
    for key, value in tuples:
        assert isinstance(key, str)
        assert isinstance(value, str)


def test_set_client_certificate(default_repo):
    """Set client certificate for session."""
    assert default_repo.session.cert is None

    default_repo.set_client_certificate(("/path/to/cert", "/path/to/key"))
    assert default_repo.session.cert == ("/path/to/cert", "/path/to/key")


def test_set_certificate_authority(default_repo):
    """Set certificate authority for session."""
    assert default_repo.session.verify is True

    default_repo.set_certificate_authority("/path/to/cert")
    assert default_repo.session.verify == "/path/to/cert"


def test_make_user_agent_string(default_repo):
    """Add twine to User-Agent session header."""
    assert "twine/" in default_repo.session.headers["User-Agent"]


def response_with(**kwattrs):
    resp = requests.Response()
    for attr, value in kwattrs.items():
        if hasattr(resp, attr):
            setattr(resp, attr, value)

    return resp


def test_package_is_uploaded_404s(default_repo):
    """Return False when the project API response status isn't 200."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: response_with(status_code=404)
    )
    package = pretend.stub(safe_name="fake", version="2.12.0")

    assert default_repo.package_is_uploaded(package) is False


def test_package_is_uploaded_200s_with_no_releases(default_repo):
    """Return False when the list of releases for a project is empty."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: response_with(
            status_code=200, _content=b'{"releases": {}}', _content_consumed=True
        ),
    )
    package = pretend.stub(safe_name="fake", version="2.12.0")

    assert default_repo.package_is_uploaded(package) is False


def test_package_is_uploaded_with_releases_using_cache(default_repo):
    """Return True when the package is in the releases cache."""
    default_repo._releases_json_data = {"fake": {"0.1": [{"filename": "fake.whl"}]}}
    package = pretend.stub(
        safe_name="fake",
        version="0.1",
        basefilename="fake.whl",
    )

    assert default_repo.package_is_uploaded(package) is True


def test_package_is_uploaded_with_releases_not_using_cache(default_repo):
    """Return True when the package is in the list of releases for a project."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: response_with(
            status_code=200,
            _content=b'{"releases": {"0.1": [{"filename": "fake.whl"}]}}',
            _content_consumed=True,
        ),
    )
    package = pretend.stub(
        safe_name="fake",
        version="0.1",
        basefilename="fake.whl",
    )

    assert default_repo.package_is_uploaded(package, bypass_cache=True) is True


def test_package_is_uploaded_different_filenames(default_repo):
    """Return False when the package is not in the list of releases for a project."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: response_with(
            status_code=200,
            _content=b'{"releases": {"0.1": [{"filename": "fake.whl"}]}}',
            _content_consumed=True,
        ),
    )
    package = pretend.stub(
        safe_name="fake",
        version="0.1",
        basefilename="foo.whl",
    )

    assert default_repo.package_is_uploaded(package) is False


def test_package_is_registered(default_repo):
    """Return API response from registering a package."""
    package = pretend.stub(
        basefilename="fake.whl", metadata_dictionary=lambda: {"name": "fake"}
    )

    resp = response_with(status_code=200)
    setattr(resp, "raw", pretend.stub())
    setattr(resp.raw, "close", lambda: None)
    default_repo.session = pretend.stub(
        post=lambda url, data, allow_redirects, headers: resp
    )

    assert default_repo.register(package)


def json_response(payload, status_code=200):
    resp = response_with(status_code=status_code)
    resp._content = json.dumps(payload).encode()
    resp._content_consumed = True
    resp.reason = "OK" if status_code == 200 else "Not Found"
    return resp


def release_file(filename, sha256):
    return {"filename": filename, "digests": {"sha256": sha256}}


def verify_package(basefilename="fake.whl", version="0.1", sha256="a" * 64):
    return pretend.stub(
        safe_name="fake",
        version=version,
        basefilename=basefilename,
        sha2_digest=sha256,
    )


def test_verify_package_integrity_matching_digest(default_repo):
    """Return True when the release lists the file with the local digest."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: json_response(
            {"releases": {"0.1": [release_file("fake.whl", "a" * 64)]}}
        )
    )

    assert default_repo.verify_package_integrity(verify_package()) is True


def test_verify_package_integrity_404(default_repo):
    """Return False when the project is not found."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: response_with(status_code=404)
    )

    assert default_repo.verify_package_integrity(verify_package()) is False


def test_verify_package_integrity_file_not_listed(default_repo):
    """Return False when the release lists other files only."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: json_response(
            {"releases": {"0.1": [release_file("other.whl", "a" * 64)]}}
        )
    )

    assert default_repo.verify_package_integrity(verify_package()) is False


def test_verify_package_integrity_version_not_listed(default_repo):
    """Return False when the version is absent from the releases."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: json_response(
            {"releases": {"0.2": [release_file("fake.whl", "a" * 64)]}}
        )
    )

    assert default_repo.verify_package_integrity(verify_package()) is False


def test_verify_package_integrity_digest_differs(default_repo):
    """Raise when the listed digest does not match the local file."""
    default_repo.session = pretend.stub(
        get=lambda url, headers: json_response(
            {"releases": {"0.1": [release_file("fake.whl", "b" * 64)]}}
        )
    )

    with pytest.raises(exceptions.InvalidDistribution):
        default_repo.verify_package_integrity(verify_package())


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(json_response({"releases": None}), id="no_releases"),
        pytest.param(json_response({"releases": {"0.1": "not-a-list"}}), id="bad_list"),
        pytest.param(
            json_response({"releases": {"0.1": ["not-an-object"]}}), id="bad_entry"
        ),
        pytest.param(
            json_response({"releases": {"0.1": [{"filename": "fake.whl"}]}}),
            id="no_digests",
        ),
        pytest.param(
            json_response(
                {"releases": {"0.1": [release_file("fake.whl", "a" * 64)] * 2}}
            ),
            id="ambiguous",
        ),
    ],
)
def test_verify_package_integrity_unusable_response(default_repo, response):
    """Raise when the repository response cannot be interpreted."""
    default_repo.session = pretend.stub(get=lambda url, headers: response)

    with pytest.raises(exceptions.InvalidDistribution):
        default_repo.verify_package_integrity(verify_package())


@pytest.mark.parametrize(
    "status_code, payload",
    [
        (500, {}),
        (200, None),
    ],
)
def test_verify_package_integrity_other_errors(default_repo, status_code, payload):
    """Raise when the request fails or returns unparsable data."""
    if payload is None:
        resp = response_with(status_code=200)
        resp._content = b"not json"
        resp._content_consumed = True
    else:
        resp = response_with(status_code=status_code)
        resp._content = b"{}"
        resp._content_consumed = True

    default_repo.session = pretend.stub(get=lambda url, headers: resp)

    with pytest.raises(exceptions.InvalidDistribution):
        default_repo.verify_package_integrity(verify_package())


def test_verify_package_integrity_does_not_use_cache(default_repo):
    """Each call requests the releases JSON afresh."""
    default_repo._releases_json_data = {
        "fake": {"0.1": [release_file("fake.whl", "a" * 64)]}
    }
    calls = []

    def get(url, headers):
        calls.append(url)
        return json_response({"releases": {"0.1": []}})

    default_repo.session = pretend.stub(get=get)

    assert default_repo.verify_package_integrity(verify_package()) is False
    assert calls == ["https://pypi.python.org/pypi/fake/json"]


@pytest.mark.parametrize("single_attempt", [False, True])
def test_upload_error_status_is_returned(tmp_path, default_repo, single_attempt):
    """A non-OK, non-5xx response is returned as-is."""
    default_repo.session = pretend.stub(
        post=lambda url, data, allow_redirects, headers: response_with(status_code=400)
    )
    default_repo.disable_progress_bar = True

    fakefile = tmp_path / "fake.whl"
    fakefile.write_text(".")
    package = pretend.stub(
        safe_name="fake",
        metadata=pretend.stub(version="2.12.0"),
        basefilename="fake.whl",
        filename=str(fakefile),
        metadata_dictionary=lambda: {"name": "fake"},
    )

    resp = default_repo.upload(package, single_attempt=single_attempt)

    assert resp.status_code == 400


def test_upload_single_attempt_sends_one_request(tmp_path, default_repo):
    """With single_attempt=True, a 5xx is not retried."""
    calls = []

    def post(url, data, allow_redirects, headers):
        calls.append(url)
        return response_with(status_code=500, reason="Internal server error")

    default_repo.session = pretend.stub(post=post)
    default_repo.disable_progress_bar = True

    fakefile = tmp_path / "fake.whl"
    fakefile.write_text(".")
    package = pretend.stub(
        safe_name="fake",
        metadata=pretend.stub(version="2.12.0"),
        basefilename="fake.whl",
        filename=str(fakefile),
        metadata_dictionary=lambda: {"name": "fake"},
    )

    resp = default_repo.upload(package, single_attempt=True)

    assert len(calls) == 1
    assert resp.status_code == 500


@pytest.mark.parametrize("disable_progress_bar", [True, False])
def test_disable_progress_bar_is_forwarded_to_rich(
    monkeypatch, tmpdir, disable_progress_bar, default_repo
):
    """Toggle display of upload progress bar."""

    @contextmanager
    def ProgressStub(*args, **kwargs):
        assert "disable" in kwargs
        assert kwargs["disable"] == disable_progress_bar
        yield pretend.stub(
            add_task=lambda description, total: None,
            update=lambda task_id, completed: None,
        )

    monkeypatch.setattr(repository.rich.progress, "Progress", ProgressStub)
    default_repo.disable_progress_bar = disable_progress_bar

    default_repo.session = pretend.stub(
        post=lambda url, data, allow_redirects, headers: response_with(status_code=200)
    )

    fakefile = tmpdir.join("fake.whl")
    fakefile.write(".")

    def dictfunc():
        return {"name": "fake"}

    package = pretend.stub(
        safe_name="fake",
        metadata=pretend.stub(version="2.12.0"),
        basefilename="fake.whl",
        filename=str(fakefile),
        metadata_dictionary=dictfunc,
    )

    default_repo.upload(package)


def test_upload_retry(tmpdir, default_repo, caplog):
    """Print retry messages when the upload response indicates a server error."""
    default_repo.disable_progress_bar = True

    default_repo.session = pretend.stub(
        post=lambda url, data, allow_redirects, headers: response_with(
            status_code=500, reason="Internal server error"
        )
    )

    fakefile = tmpdir.join("fake.whl")
    fakefile.write(".")

    package = pretend.stub(
        safe_name="fake",
        metadata=pretend.stub(version="2.12.0"),
        basefilename="fake.whl",
        filename=str(fakefile),
        metadata_dictionary=lambda: {"name": "fake"},
    )

    # Upload with default max_redirects of 5
    default_repo.upload(package)

    assert caplog.messages == [
        (
            'Received "500: Internal server error"\n'
            f"Package upload appears to have failed. Retry {i} of 5."
        )
        for i in range(1, 6)
    ]

    caplog.clear()

    # Upload with custom max_redirects of 3
    default_repo.upload(package, 3)

    assert caplog.messages == [
        (
            'Received "500: Internal server error"\n'
            f"Package upload appears to have failed. Retry {i} of 3."
        )
        for i in range(1, 4)
    ]


@pytest.mark.parametrize(
    "package_meta,repository_url,release_urls",
    [
        # Single package
        (
            [("fake", "2.12.0")],
            utils.DEFAULT_REPOSITORY,
            {"https://pypi.org/project/fake/2.12.0/"},
        ),
        # Single package to testpypi
        (
            [("fake", "2.12.0")],
            utils.TEST_REPOSITORY,
            {"https://test.pypi.org/project/fake/2.12.0/"},
        ),
        # Multiple packages (faking a wheel and an sdist)
        (
            [("fake", "2.12.0"), ("fake", "2.12.0")],
            utils.DEFAULT_REPOSITORY,
            {"https://pypi.org/project/fake/2.12.0/"},
        ),
        # Multiple releases
        (
            [("fake", "2.12.0"), ("fake", "2.12.1")],
            utils.DEFAULT_REPOSITORY,
            {
                "https://pypi.org/project/fake/2.12.0/",
                "https://pypi.org/project/fake/2.12.1/",
            },
        ),
        # Not pypi
        ([("fake", "2.12.0")], "http://devpi.example.com", set()),
        # No packages
        ([], utils.DEFAULT_REPOSITORY, set()),
    ],
)
def test_release_urls(package_meta, repository_url, release_urls):
    """Generate a set of PyPI release URLs for a list of packages."""
    packages = [
        pretend.stub(safe_name=name, version=version) for name, version in package_meta
    ]

    repo = repository.Repository(
        repository_url=repository_url,
        username="username",
        password="password",
    )

    assert repo.release_urls(packages) == release_urls


def test_package_is_uploaded_incorrect_repo_url():
    """Return False when using an incorrect repository URL."""
    repo = repository.Repository(
        repository_url="https://bad.repo.com/legacy",
        username="username",
        password="password",
    )

    repo.url = "https://bad.repo.com/legacy"

    assert repo.package_is_uploaded(None) is False


@pytest.mark.parametrize(
    "username, password, messages",
    [
        (None, None, ["username: <empty>", "password: <empty>"]),
        ("", "", ["username: <empty>", "password: <empty>"]),
        ("username", "password", ["username: username", "password: <hidden>"]),
    ],
)
def test_logs_username_and_password(username, password, messages, caplog):
    caplog.set_level(logging.INFO, "twine")

    repository.Repository(
        repository_url=utils.DEFAULT_REPOSITORY,
        username=username,
        password=password,
    )

    assert caplog.messages == messages
