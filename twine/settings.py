"""Module containing logic for handling settings."""

# Copyright 2018 Ian Stapleton Cordasco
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
import contextlib
import logging
from typing import Any, Optional, cast

from twine import auth
from twine import exceptions
from twine import repository
from twine import trusted_publishing
from twine import utils


def _trusted_token_max_age_argument(value: str) -> int:
    """Parse a command-line token lifetime, raising a Twine error on failure.

    argparse would turn a ``ValueError`` into ``SystemExit``; raising
    :class:`~twine.exceptions.InvalidConfiguration` instead lets the command
    line report a configuration error and exit with status 1.
    """
    try:
        return int(value)
    except ValueError:
        raise exceptions.InvalidConfiguration(
            f"--trusted-token-max-age must be an integer number of seconds, "
            f"not {value!r}"
        )


class Settings:
    """Object that manages the configuration for Twine.

    This object can only be instantiated with keyword arguments.

    For example,

    .. code-block:: python

        Settings(True, username='fakeusername')

    Will raise a :class:`TypeError`. Instead, you would want

    .. code-block:: python

        Settings(sign=True, username='fakeusername')
    """

    def __init__(
        self,
        *,
        attestations: bool = False,
        sign: bool = False,
        sign_with: str = "gpg",
        identity: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        non_interactive: bool = False,
        comment: Optional[str] = None,
        config_file: str = utils.DEFAULT_CONFIG_FILE,
        skip_existing: bool = False,
        verified_receipt: Optional[str] = None,
        trusted_token_max_age: Optional[int] = None,
        cacert: Optional[str] = None,
        client_cert: Optional[str] = None,
        repository_name: str = "pypi",
        repository_url: Optional[str] = None,
        verbose: bool = False,
        disable_progress_bar: bool = False,
        **ignored_kwargs: Any,
    ) -> None:
        """Initialize our settings instance.

        :param attestations:
            Whether the package file should be uploaded with attestations.
        :param sign:
            Configure whether the package file should be signed.
        :param sign_with:
            The name of the executable used to sign the package with.
        :param identity:
            The GPG identity that should be used to sign the package file.
        :param username:
            The username used to authenticate to the repository (package
            index).
        :param password:
            The password used to authenticate to the repository (package
            index).
        :param non_interactive:
            Do not interactively prompt for username/password if the required
            credentials are missing.
        :param comment:
            The comment to include with each distribution file.
        :param config_file:
            The path to the configuration file to use.
        :param skip_existing:
            Specify whether twine should continue uploading files if one
            of them already exists. This primarily supports PyPI. Other
            package indexes may not be supported.
        :param verified_receipt:
            The path to a local JSON receipt used to make uploads resumable.
            Only supported when uploading to the default PyPI URL.
        :param trusted_token_max_age:
            Exchange a new trusted-publishing token for every upload once the
            current one is this many seconds old (1 to 900).  Only supported
            for the default PyPI and TestPyPI upload URLs, with no password
            configured.  ``None`` disables refreshing.
        :param cacert:
            The path to the bundle of certificates used to verify the TLS
            connection to the package index.
        :param client_cert:
            The path to the client certificate used to perform authentication to the
            index. This must be a single file that contains both the private key and
            the PEM-encoded certificate.
        :param repository_name:
            The name of the repository (package index) to interact with. This
            should correspond to a section in the config file.
        :param repository_url:
            The URL of the repository (package index) to interact with. This
            will override the settings inferred from ``repository_name``.
        :param verbose:
            Show verbose output.
        :param disable_progress_bar:
            Disable the progress bar.
        """
        self.config_file = config_file
        self.comment = comment
        self.verbose = verbose
        self.disable_progress_bar = disable_progress_bar
        self.skip_existing = skip_existing
        self.verified_receipt = verified_receipt
        self._handle_repository_options(
            repository_name=repository_name,
            repository_url=repository_url,
        )
        self.attestations = attestations
        self._handle_package_signing(
            sign=sign,
            sign_with=sign_with,
            identity=identity,
        )
        # _handle_certificates relies on the parsed repository config
        self._handle_certificates(cacert, client_cert)
        self.auth = auth.Resolver.choose(not non_interactive)(
            self.repository_config,
            auth.CredentialInput(username, password),
        )
        # Validate the refresh option and build its token source last: doing so
        # only inspects the configured credentials, without consulting keyring
        # or prompting.
        self.trusted_token_max_age = self._handle_trusted_token_refresh(
            trusted_token_max_age
        )
        self._trusted_tokens = (
            None
            if self.trusted_token_max_age is None
            else trusted_publishing.TokenSource(
                self.auth.make_trusted_publishing_token,
                self.trusted_token_max_age,
            )
        )

    @property
    def username(self) -> Optional[str]:
        return self.auth.username

    @property
    def password(self) -> Optional[str]:
        with self._allow_noninteractive():
            return self.auth.password

    def _allow_noninteractive(self) -> "contextlib.AbstractContextManager[None]":
        """Bypass NonInteractive error when client cert is present."""
        suppressed = (exceptions.NonInteractive,) if self.client_cert else ()
        return contextlib.suppress(*suppressed)

    @property
    def verbose(self) -> bool:
        return self._verbose

    @verbose.setter
    def verbose(self, verbose: bool) -> None:
        """Initialize a logger based on the --verbose option."""
        self._verbose = verbose
        twine_logger = logging.getLogger("twine")
        twine_logger.setLevel(logging.INFO if verbose else logging.WARNING)

    @staticmethod
    def register_argparse_arguments(parser: argparse.ArgumentParser) -> None:
        """Register the arguments for argparse."""
        parser.add_argument(
            "-r",
            "--repository",
            action=utils.EnvironmentDefault,
            env="TWINE_REPOSITORY",
            default="pypi",
            help="The repository (package index) to upload the package to. "
            "Should be a section in the config file [default: "
            "%(default)s]. (Can also be set via %(env)s environment "
            "variable.)",
        )
        parser.add_argument(
            "--repository-url",
            action=utils.EnvironmentDefault,
            env="TWINE_REPOSITORY_URL",
            default=None,
            required=False,
            help="The repository (package index) URL to upload the package to."
            " This overrides --repository. "
            "(Can also be set via %(env)s environment variable.)",
        )
        parser.add_argument(
            "--attestations",
            action="store_true",
            default=False,
            help="Upload each file's associated attestations.",
        )
        parser.add_argument(
            "-s",
            "--sign",
            action="store_true",
            default=False,
            help="Sign files to upload using GPG.",
        )
        parser.add_argument(
            "--sign-with",
            default="gpg",
            help="GPG program used to sign uploads [default: %(default)s].",
        )
        parser.add_argument(
            "-i",
            "--identity",
            help="GPG identity used to sign files.",
        )
        parser.add_argument(
            "-u",
            "--username",
            action=utils.EnvironmentDefault,
            env="TWINE_USERNAME",
            required=False,
            help="The username to authenticate to the repository "
            "(package index) as. Has no effect on PyPI or TestPyPI. "
            "(Can also be set via %(env)s environment variable.)",
        )
        parser.add_argument(
            "-p",
            "--password",
            action=utils.EnvironmentDefault,
            env="TWINE_PASSWORD",
            required=False,
            help="The password to authenticate to the repository "
            "(package index) with. (Can also be set via "
            "%(env)s environment variable.)",
        )
        parser.add_argument(
            "--non-interactive",
            action=utils.EnvironmentFlag,
            env="TWINE_NON_INTERACTIVE",
            help="Do not interactively prompt for username/password if the "
            "required credentials are missing. (Can also be set via "
            "%(env)s environment variable.)",
        )
        parser.add_argument(
            "-c",
            "--comment",
            help="The comment to include with the distribution file.",
        )
        parser.add_argument(
            "--config-file",
            default=utils.DEFAULT_CONFIG_FILE,
            help="The .pypirc config file to use.",
        )
        parser.add_argument(
            "--skip-existing",
            default=False,
            action="store_true",
            help="Continue uploading files if one already exists. (Only valid "
            "when uploading to PyPI. Other implementations may not "
            "support this.)",
        )
        parser.add_argument(
            "--verified-receipt",
            metavar="PATH",
            default=None,
            help="Path to a local JSON receipt used to make uploads to the "
            "default PyPI URL resumable. Distributions are skipped only once "
            "the repository confirms them. Incompatible with --skip-existing, "
            "--sign, and --attestations.",
        )
        parser.add_argument(
            "--trusted-token-max-age",
            metavar="SECONDS",
            type=_trusted_token_max_age_argument,
            default=None,
            help="Exchange a new trusted publishing token before each upload "
            "once the current one is SECONDS old (1-900). Only supported for "
            "the default PyPI and TestPyPI upload URLs, with no password "
            "configured.",
        )
        parser.add_argument(
            "--cert",
            action=utils.EnvironmentDefault,
            env="TWINE_CERT",
            default=None,
            required=False,
            metavar="path",
            help="Path to alternate CA bundle (can also be set via %(env)s "
            "environment variable).",
        )
        parser.add_argument(
            "--client-cert",
            metavar="path",
            help="Path to SSL client certificate, a single file containing the"
            " private key and the certificate in PEM format.",
        )
        parser.add_argument(
            "--verbose",
            default=False,
            required=False,
            action="store_true",
            help="Show verbose output.",
        )
        parser.add_argument(
            "--disable-progress-bar",
            default=False,
            required=False,
            action="store_true",
            help="Disable the progress bar.",
        )

    @classmethod
    def from_argparse(cls, args: argparse.Namespace) -> "Settings":
        """Generate the Settings from parsed arguments."""
        settings = vars(args)
        settings["repository_name"] = settings.pop("repository")
        settings["cacert"] = settings.pop("cert")
        return cls(**settings)

    def _handle_package_signing(
        self, sign: bool, sign_with: str, identity: Optional[str]
    ) -> None:
        if not sign and identity:
            raise exceptions.InvalidSigningConfiguration(
                "sign must be given along with identity"
            )
        self.sign = sign
        self.sign_with = sign_with
        self.identity = identity

    def _handle_repository_options(
        self, repository_name: str, repository_url: Optional[str]
    ) -> None:
        self.repository_config = utils.get_repository_from_config(
            self.config_file,
            repository_name,
            repository_url,
        )

    def _handle_trusted_token_refresh(
        self, trusted_token_max_age: Optional[int]
    ) -> Optional[int]:
        """Validate the refresh option against the configured upload.

        Everything here is decided from the command line, environment, and
        configuration file only; no credential source (keyring or a prompt) is
        consulted, so an invalid combination fails before any request is made.

        :raises twine.exceptions.InvalidConfiguration:
            The lifetime, repository URL, username, or password is not suitable
            for trusted publishing with token refreshing.
        """
        if trusted_token_max_age is None:
            return None

        max_age = trusted_publishing.validate_max_age(trusted_token_max_age)
        repository_url = cast(str, self.repository_config["repository"])
        if repository_url not in (utils.DEFAULT_REPOSITORY, utils.TEST_REPOSITORY):
            raise exceptions.InvalidConfiguration(
                "--trusted-token-max-age only supports the default PyPI and "
                f"TestPyPI upload URLs ({utils.DEFAULT_REPOSITORY} and "
                f"{utils.TEST_REPOSITORY}), not {repository_url}"
            )

        username = self.auth.input.username
        if username is None:
            username = self.repository_config.get("username")
        if username not in (None, "", "__token__"):
            raise exceptions.InvalidConfiguration(
                "--trusted-token-max-age only supports an empty username or "
                f"'__token__', not {username!r}"
            )

        password = self.auth.input.password
        if not password:
            password = self.repository_config.get("password")
        if password:
            raise exceptions.InvalidConfiguration(
                "--trusted-token-max-age requires a token obtained through "
                "trusted publishing, but a password is configured. Remove the "
                "password from the command line, environment, and config file."
            )

        return max_age

    def _handle_certificates(
        self, cacert: Optional[str], client_cert: Optional[str]
    ) -> None:
        self.cacert = utils.get_cacert(cacert, self.repository_config)
        self.client_cert = utils.get_clientcert(client_cert, self.repository_config)

    def check_repository_url(self) -> None:
        """Verify we are not using legacy PyPI.

        :raises twine.exceptions.UploadToDeprecatedPyPIDetected:
            The configured repository URL is for legacy PyPI.
        """
        repository_url = cast(str, self.repository_config["repository"])

        if repository_url.startswith(
            (repository.LEGACY_PYPI, repository.LEGACY_TEST_PYPI)
        ):
            raise exceptions.UploadToDeprecatedPyPIDetected.from_args(
                repository_url, utils.DEFAULT_REPOSITORY, utils.TEST_REPOSITORY
            )

    def check_verified_receipt_options(self) -> None:
        """Validate the options used together with ``--verified-receipt``.

        :raises twine.exceptions.InvalidDistribution:
            The flag is combined with an incompatible option, or the
            repository is not the default PyPI URL.
        """
        if self.verified_receipt is None:
            return

        incompatible = []
        if self.skip_existing:
            incompatible.append("--skip-existing")
        if self.sign:
            incompatible.append("--sign")
        if self.attestations:
            incompatible.append("--attestations")
        if incompatible:
            raise exceptions.InvalidDistribution(
                "--verified-receipt cannot be combined with "
                f"{', '.join(incompatible)}"
            )

        repository_url = cast(str, self.repository_config["repository"])
        if repository_url != utils.DEFAULT_REPOSITORY:
            raise exceptions.InvalidDistribution(
                "--verified-receipt only supports the default PyPI repository "
                f"({utils.DEFAULT_REPOSITORY}), not {repository_url}"
            )

    def create_repository(self) -> repository.Repository:
        """Create a new repository for uploading."""
        if self._trusted_tokens is not None:
            # Never resolve credentials in this mode: no keyring lookup and no
            # prompt. Every upload supplies its own freshly minted token.
            username: Optional[str] = None
            password: Optional[str] = None
        else:
            username = self.username
            password = self.password

        repo = repository.Repository(
            cast(str, self.repository_config["repository"]),
            username,
            password,
            self.disable_progress_bar,
            trusted_tokens=self._trusted_tokens,
        )
        repo.set_certificate_authority(self.cacert)
        repo.set_client_certificate(self.client_cert)
        return repo
