"""Tests for refreshing trusted-publishing tokens during a batch upload."""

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
import threading

import pretend
import pytest

from twine import auth
from twine import exceptions
from twine import package as package_file
from twine import repository
from twine import settings
from twine import trusted_publishing
from twine import utils
from twine.commands import upload

from . import helpers


class Clock:
    """A monotonically increasing stand-in for ``time.monotonic``."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(trusted_publishing.time, "monotonic", clock)
    return clock


class Concentrator:
    """Count token exchanges and let a test decide what each one returns."""

    def __init__(self, tokens=("token-1", "token-2", "token-3")):
        self.tokens = list(tokens)
        self.calls = 0
        self.gate = None
        self.entered = threading.Event()
        self.failures = {}

    def __call__(self):
        self.calls += 1
        call = self.calls
        if self.gate is not None:
            self.entered.set()
            assert self.gate.wait(5), "the test never released the exchange"
        if call in self.failures:
            raise self.failures[call]
        if call <= len(self.tokens):
            return self.tokens[call - 1]
        return f"token-{call}"


@pytest.fixture
def concentrator():
    return Concentrator()


@pytest.fixture
def package(monkeypatch, tmp_path):
    """Build a package whose POST body is sent through a pretend session."""
    path = tmp_path / "fake.whl"
    path.write_text(".")

    def metadata_dictionary():
        return {"name": "fake", "version": "1.0"}

    return pretend.stub(
        safe_name="fake",
        metadata=pretend.stub(version="1.0"),
        basefilename="fake.whl",
        filename=str(path),
        metadata_dictionary=metadata_dictionary,
    )


def repository_with(source, url=utils.DEFAULT_REPOSITORY):
    return repository.Repository(
        url, username="__token__", password=None, trusted_tokens=source
    )


def test_max_age_validation():
    for value in (1, 450, 900):
        assert trusted_publishing.validate_max_age(value) == value

    for value in (0, 901, -1, 1.5, "30", None, True):
        with pytest.raises(exceptions.InvalidConfiguration):
            trusted_publishing.validate_max_age(value)


def test_acquire_shares_one_generation_until_it_expires(clock):
    make_token = Concentrator()
    source = trusted_publishing.TokenSource(make_token, 120)

    first = source.acquire()
    assert first.token == "token-1"
    assert make_token.calls == 1

    # Calls well within the lifetime reuse the generation.
    clock.advance(119)
    assert source.acquire() is first
    assert make_token.calls == 1

    # Reaching the lifetime expires it and triggers exactly one new exchange.
    clock.advance(1)
    second = source.acquire()
    assert second.token == "token-2"
    assert make_token.calls == 2

    clock.advance(120)
    third = source.acquire()
    assert third.token == "token-3"
    assert make_token.calls == 3


def test_expired_generation_is_never_reused(clock):
    make_token = Concentrator(tokens=("same", "same"))
    source = trusted_publishing.TokenSource(make_token, 1)
    first = source.acquire()
    clock.advance(1)
    second = source.acquire()
    # Identical strings are still two generations.
    assert first.token == second.token
    assert first is not second
    assert make_token.calls == 2


def test_identity_comparison_keeps_new_generation(clock):
    make_token = Concentrator(tokens=("same", "same"))
    source = trusted_publishing.TokenSource(make_token, 1)
    first = source.acquire()
    clock.advance(1)
    second = source.acquire()

    # Revoking the stale generation must not touch the newer one even though
    # both carry the same token string.
    source.invalidate(first)
    assert source.acquire() is second
    assert make_token.calls == 2

    # Revoking the current generation forces a new exchange.
    source.invalidate(second)
    third = source.acquire()
    assert make_token.calls == 3
    assert third is not second


def test_invalidate_is_a_no_op_for_a_replaced_generation(clock):
    make_token = Concentrator()
    source = trusted_publishing.TokenSource(make_token, 1)
    first = source.acquire()
    clock.advance(1)
    second = source.acquire()
    source.invalidate(first)
    assert source.acquire() is second
    assert make_token.calls == 2


def test_stale_401_during_refresh_does_not_revoke_the_new_generation(clock):
    """An old request can return its 401 while its replacement is in flight."""
    make_token = Concentrator()
    source = trusted_publishing.TokenSource(make_token, 1)

    stale = source.acquire()  # token-1, now current
    clock.advance(1)  # expire it

    # Start a refresh that blocks inside the exchange.
    make_token.gate = threading.Event()
    refreshed = []
    thread = threading.Thread(target=lambda: refreshed.append(source.acquire()))
    thread.start()
    assert make_token.entered.wait(5)

    # The old request's 401 arrives while the new token is still being fetched.
    source.invalidate(stale)

    make_token.gate.set()
    thread.join(5)
    fresh = refreshed[0]

    assert fresh.token == "token-2"
    assert make_token.calls == 2
    # After the older generation was revoked, new requests use the new one and
    # do not mint again.
    assert source.acquire() is fresh
    assert make_token.calls == 2


def test_failure_is_shared_by_callers_waiting_on_the_round():
    failure = exceptions.TrustedPublishingFailure("the exchange failed")
    make_token = Concentrator()
    make_token.failures = {1: failure}
    make_token.gate = threading.Event()
    source = trusted_publishing.TokenSource(make_token, 60)

    results = []

    def capture():
        try:
            source.acquire()
        except BaseException as err:  # noqa: BLE001 - the failure is the point
            results.append(err)

    first = threading.Thread(target=capture)
    first.start()
    assert make_token.entered.wait(5)

    # Two more callers find the round in flight and wait for it.
    waited = [threading.Thread(target=capture) for _ in range(2)]
    for thread in waited:
        thread.start()

    # Only the first caller performs the exchange.
    assert make_token.calls == 1

    make_token.gate.set()
    for thread in [first, *waited]:
        thread.join(5)

    assert make_token.calls == 1
    assert len(results) == 3
    assert all(isinstance(err, exceptions.TrustedPublishingFailure) for err in results)

    # After the failed round ends, a later call may exchange again.
    make_token.gate = None
    assert source.acquire().token == "token-2"
    assert make_token.calls == 2


def test_no_token_from_the_ci_is_a_trusted_publishing_failure():
    source = trusted_publishing.TokenSource(lambda: None, 60)
    with pytest.raises(exceptions.TrustedPublishingFailure):
        source.acquire()


def test_unexpected_exchange_error_becomes_trusted_publishing_failure():
    def fail():
        raise RuntimeError("boom")

    source = trusted_publishing.TokenSource(fail, 60)
    with pytest.raises(exceptions.TrustedPublishingFailure, match="boom"):
        source.acquire()


def test_concurrent_callers_share_one_exchange():
    make_token = Concentrator(tokens=("shared",))
    make_token.gate = threading.Event()
    source = trusted_publishing.TokenSource(make_token, 60)

    results = []

    def acquire():
        results.append(source.acquire())

    threads = [threading.Thread(target=acquire) for _ in range(5)]
    threads[0].start()
    make_token.entered.wait(5)
    for thread in threads[1:]:
        thread.start()
    make_token.gate.set()
    for thread in threads:
        thread.join(5)

    assert make_token.calls == 1
    assert len(results) == 5
    assert all(result is results[0] for result in results)


def test_upload_acquires_before_every_post(clock, package):
    """Each POST, including 5xx retries, checks the generation first."""
    make_token = Concentrator(tokens=("token-1", "token-2", "token-3"))
    responses = [
        pretend.stub(status_code=500, reason="oops"),
        pretend.stub(status_code=500, reason="again"),
        pretend.stub(status_code=200, reason="OK"),
    ]
    auths = []

    def post(url, data, allow_redirects, headers, **kwargs):
        auths.append(kwargs["auth"][1])
        # Let the current token expire before the next attempt.
        clock.advance(120)
        return responses[len(auths) - 1]

    source = trusted_publishing.TokenSource(make_token, 120)
    repo = repository_with(source)
    repo.disable_progress_bar = True
    repo.session = pretend.stub(post=post)

    repo.upload(package)

    assert auths == ["token-1", "token-2", "token-3"]
    assert make_token.calls == 3


def test_retry_after_expiry_uses_a_new_generation(clock, package, concentrator):
    """A retried POST never reuses a token that expired after the first try."""
    responses = [
        pretend.stub(status_code=503, reason="later"),
        pretend.stub(status_code=200, reason="OK"),
    ]
    auths = []

    def post(url, data, allow_redirects, headers, **kwargs):
        auths.append(kwargs["auth"][1])
        if len(auths) == 1:
            clock.advance(120)
        return responses[len(auths) - 1]

    source = trusted_publishing.TokenSource(concentrator, 120)
    repo = repository_with(source)
    repo.disable_progress_bar = True
    repo.session = pretend.stub(post=post)

    repo.upload(package)

    assert auths == ["token-1", "token-2"]
    assert concentrator.calls == 2


def test_upload_without_refresh_keeps_session_auth(package):
    repo = repository.Repository(utils.DEFAULT_REPOSITORY, "user", "pw")
    repo.disable_progress_bar = True
    captured = {}

    def post(*args, **kwargs):
        captured.update(kwargs)
        return pretend.stub(status_code=200, reason="OK")

    repo.session = pretend.stub(post=post)
    repo.upload(package)

    assert "auth" not in captured


def test_401_revokes_only_the_generation_used(package, clock):
    responses = [
        pretend.stub(status_code=401, reason="no"),
        pretend.stub(status_code=200),
    ]
    auths = []

    def post(url, data, allow_redirects, headers, auth):
        auths.append(auth[1])
        return responses[len(auths) - 1]

    make_token = Concentrator(tokens=("token-1", "token-2"))
    source = trusted_publishing.TokenSource(make_token, 60)
    repo = repository_with(source)
    repo.disable_progress_bar = True
    repo.session = pretend.stub(post=post)

    repo.upload(package, single_attempt=True)
    assert auths == ["token-1"]

    # The 401 revoked token-1, so the next upload mints again.
    repo.upload(package, single_attempt=True)
    assert auths == ["token-1", "token-2"]
    assert make_token.calls == 2


def test_401_without_refresh_does_not_invalidate_anything(package):
    repo = repository.Repository(utils.DEFAULT_REPOSITORY, "user", "pw")
    repo.disable_progress_bar = True
    repo.session = pretend.stub(
        post=lambda url, data, allow_redirects, headers: pretend.stub(
            status_code=401, reason="unauthorized"
        )
    )

    resp = repo.upload(package, single_attempt=True)
    assert resp.status_code == 401


def test_late_401_does_not_revoke_the_new_generation(package, clock):
    """An old request's 401 must not invalidate a newer generation."""
    make_token = Concentrator(tokens=("token-1", "token-2"))
    source = trusted_publishing.TokenSource(make_token, 1)

    stale = source.acquire()
    clock.advance(1)
    fresh = source.acquire()
    assert fresh.token == "token-2"

    source.invalidate(stale)
    assert source.acquire() is fresh
    assert make_token.calls == 2


def test_401_response_is_returned_without_retry(package):
    make_token = Concentrator(tokens=("token-1",))
    source = trusted_publishing.TokenSource(make_token, 60)
    repo = repository_with(source)
    repo.disable_progress_bar = True

    responses = [pretend.stub(status_code=401, reason="unauthorized")]
    posts = []

    def post(url, data, allow_redirects, headers, auth):
        posts.append(auth)
        return responses[0]

    repo.session = pretend.stub(post=post)

    resp = repo.upload(package)
    assert resp.status_code == 401
    # No resend is triggered by the 401 itself.
    assert len(posts) == 1
    assert posts[0] == ("__token__", "token-1")


def test_create_repository_does_not_resolve_password(monkeypatch):
    resolver = pretend.stub(
        input=auth.CredentialInput(),
        username=pretend.stub(__call__=lambda: "__token__"),
        password=pretend.raiser(AssertionError("password must not be resolved")),
        make_trusted_publishing_token=lambda: "token",
    )
    s = settings.Settings(
        repository_url=utils.DEFAULT_REPOSITORY,
        trusted_token_max_age=60,
    )
    s.auth = resolver

    repo = s.create_repository()
    assert repo.session.auth is None
    assert repo.trusted_tokens is s._trusted_tokens


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"trusted_token_max_age": 0}, "between"),
        ({"trusted_token_max_age": 901}, "between"),
        ({"trusted_token_max_age": "60"}, "integer"),
        (
            {
                "repository_url": "https://example.org/legacy/",
                "trusted_token_max_age": 60,
            },
            "default PyPI and TestPyPI",
        ),
        (
            {
                "repository_url": utils.TEST_REPOSITORY,
                "username": "someone",
                "trusted_token_max_age": 60,
            },
            "empty username",
        ),
        (
            {
                "repository_url": utils.DEFAULT_REPOSITORY,
                "password": "secret",
                "trusted_token_max_age": 60,
            },
            "password is configured",
        ),
    ],
)
def test_invalid_configuration_raised_before_any_request(monkeypatch, kwargs, match):
    def fail(*args, **kwargs):
        raise AssertionError("no request should be made")

    monkeypatch.setattr(utils, "make_requests_session", fail)

    with pytest.raises(exceptions.InvalidConfiguration, match=match):
        settings.Settings(**kwargs)


def test_password_from_config_file_is_rejected(write_config_file):
    config = write_config_file("""
        [pypi]
        username: __token__
        password: secret
        """)
    with pytest.raises(exceptions.InvalidConfiguration, match="password"):
        settings.Settings(config_file=config, trusted_token_max_age=60)


def test_token_only_username_from_config_file_is_accepted(write_config_file):
    config = write_config_file("""
        [pypi]
        username: __token__
        """)
    s = settings.Settings(config_file=config, trusted_token_max_age=60)
    assert s.trusted_token_max_age == 60


def test_setting_none_leaves_behaviour_unchanged(write_config_file):
    config = write_config_file(
        "[distutils]\nindex-servers = example\n"
        "[example]\nrepository: https://example.org/legacy/\n"
        "username:user\npassword:pw\n"
    )
    s = settings.Settings(config_file=config, repository_name="example")
    assert s.trusted_token_max_age is None
    assert s._trusted_tokens is None
    repo = s.create_repository()
    assert repo.trusted_tokens is None
    assert repo.session.auth == ("user", "pw")


def test_argparse_option_is_parsed():
    parser = argparse.ArgumentParser()
    settings.Settings.register_argparse_arguments(parser)
    args = parser.parse_args(["--trusted-token-max-age", "300"])
    assert args.trusted_token_max_age == 300


def test_queries_are_anonymous_when_refreshing(monkeypatch):
    source = trusted_publishing.TokenSource(lambda: "token", 60)
    repo = repository.Repository(
        utils.DEFAULT_REPOSITORY, "__token__", "static", trusted_tokens=source
    )
    seen = []

    def get(url, headers):
        seen.append(repo.session.auth)
        return pretend.stub(status_code=404)

    repo.session = pretend.stub(get=get, auth=("__token__", "static"))

    result = repo.package_is_uploaded(
        package_file.PackageFile.from_filename(helpers.WHEEL_FIXTURE, None)
    )

    assert result is False
    assert seen == [None]
    # The configured credentials are restored afterwards for uploads.
    assert repo.session.auth == ("__token__", "static")


def test_verification_is_anonymous_when_refreshing(monkeypatch):
    source = trusted_publishing.TokenSource(lambda: "token", 60)
    repo = repository.Repository(
        utils.DEFAULT_REPOSITORY, "__token__", "static", trusted_tokens=source
    )
    seen = []

    def get(url, headers):
        seen.append(repo.session.auth)
        return pretend.stub(status_code=404)

    repo.session = pretend.stub(get=get, auth=("__token__", "static"))

    package = pretend.stub(
        safe_name="fake",
        version="1.0",
        basefilename="fake.whl",
        sha2_digest="a" * 64,
    )
    assert repo.verify_package_integrity(package) is False
    assert seen == [None]
    assert repo.session.auth == ("__token__", "static")


def test_queries_keep_auth_when_not_refreshing():
    repo = repository.Repository(utils.DEFAULT_REPOSITORY, "user", "pw")
    seen = []

    def get(url, headers):
        seen.append(repo.session.auth)
        return pretend.stub(status_code=404)

    repo.session.get = get
    repo.session.auth = ("user", "pw")

    repo.package_is_uploaded(
        package_file.PackageFile.from_filename(helpers.WHEEL_FIXTURE, None)
    )

    assert seen == [("user", "pw")]


class FakeRepository:
    """A repository double that records uploads and minted tokens."""

    def __init__(self, url, source, make_token):
        self.url = url
        self.trusted_tokens = source
        self.make_token = make_token
        self.uploads = []

    def upload(self, package, single_attempt=False):
        # Mimic Repository: take a generation right before the POST.
        self.uploads.append(self.trusted_tokens.acquire().token)
        return pretend.stub(
            is_redirect=False,
            url=self.url,
            status_code=200,
            reason="OK",
            text=None,
            raise_for_status=lambda: None,
        )

    def verify_package_integrity(self, package):
        return False

    def package_is_uploaded(self, package):
        return False

    def release_urls(self, packages):
        return set()

    def close(self):
        pass


def test_upload_batch_refreshes_between_posts(clock, monkeypatch):
    make_token = Concentrator(tokens=("token-1", "token-2"))
    upload_settings = settings.Settings(
        repository_url=utils.DEFAULT_REPOSITORY,
        trusted_token_max_age=120,
    )
    source = upload_settings._trusted_tokens
    assert source is not None
    # Steer the exchanges through the clock-aware recorder.
    source._make_token = make_token
    fake = FakeRepository(
        str(upload_settings.repository_config["repository"]), source, make_token
    )
    monkeypatch.setattr(upload_settings, "create_repository", lambda: fake)

    original = fake.upload

    def upload_one(package, single_attempt=False):
        response = original(package, single_attempt)
        clock.advance(120)
        return response

    fake.upload = upload_one

    upload.upload(
        upload_settings,
        [helpers.WHEEL_FIXTURE, helpers.NEW_WHEEL_FIXTURE],
    )

    assert fake.uploads == ["token-1", "token-2"]
    assert make_token.calls == 2


def test_one_settings_one_token_source(clock):
    """Every repository made from one Settings shares the same exchanges."""
    make_token = Concentrator()
    upload_settings = settings.Settings(
        repository_url=utils.DEFAULT_REPOSITORY,
        trusted_token_max_age=120,
    )
    source = upload_settings._trusted_tokens
    assert source is not None
    source._make_token = make_token

    first = upload_settings.create_repository()
    second = upload_settings.create_repository()

    assert first.trusted_tokens is source
    assert second.trusted_tokens is source
    assert first.trusted_tokens.acquire() is second.trusted_tokens.acquire()
    assert make_token.calls == 1


def test_separate_settings_do_not_share_exchanges(clock):
    make_a = Concentrator(tokens=("a",))
    make_b = Concentrator(tokens=("b",))
    settings_a = settings.Settings(
        repository_url=utils.DEFAULT_REPOSITORY, trusted_token_max_age=120
    )
    settings_b = settings.Settings(
        repository_url=utils.DEFAULT_REPOSITORY, trusted_token_max_age=120
    )
    settings_a._trusted_tokens._make_token = make_a
    settings_b._trusted_tokens._make_token = make_b

    repo_a = settings_a.create_repository()
    repo_b = settings_b.create_repository()

    assert repo_a.trusted_tokens is not repo_b.trusted_tokens
    assert repo_a.trusted_tokens.acquire().token == "a"
    assert repo_b.trusted_tokens.acquire().token == "b"
    assert (make_a.calls, make_b.calls) == (1, 1)


def test_upload_single_settings_does_not_need_password_prompt(monkeypatch):
    """Enabling refresh must not prompt or query keyring at repository creation."""
    s = settings.Settings(
        repository_url=utils.DEFAULT_REPOSITORY,
        trusted_token_max_age=60,
    )

    monkeypatch.setattr(
        auth, "keyring", pretend.stub(get_credential=pretend.raiser(AssertionError))
    )
    monkeypatch.setattr(
        auth.Resolver, "prompt", pretend.raiser(AssertionError("prompted"))
    )

    repo = s.create_repository()
    assert repo.session.auth is None
    assert repo.trusted_tokens is s._trusted_tokens
