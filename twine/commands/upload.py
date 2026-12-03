"""Module containing the logic for ``twine upload``."""

# Copyright 2013 Donald Stufft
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
import logging
import os
from typing import Dict, List, cast

import requests
from rich import print

from twine import commands
from twine import exceptions
from twine import package as package_file
from twine import receipt
from twine import repository as repository_module
from twine import settings
from twine import stable
from twine import utils

logger = logging.getLogger(__name__)


def skip_upload(
    response: requests.Response, skip_existing: bool, package: package_file.PackageFile
) -> bool:
    """Determine if a failed upload is an error or can be safely ignored.

    :param response:
        The response from attempting to upload ``package`` to a repository.
    :param skip_existing:
        If ``True``, use the status and content of ``response`` to determine if the
        package already exists on the repository. If so, then a failed upload is safe
        to ignore.
    :param package:
        The package that was being uploaded.

    :return:
        ``True`` if a failed upload can be safely ignored, otherwise ``False``.
    """
    if not skip_existing:
        return False

    status = response.status_code
    reason = getattr(response, "reason", "").lower()
    text = getattr(response, "text", "").lower()

    # NOTE(sigmavirus24): PyPI presently returns a 400 status code with the
    # error message in the reason attribute. Other implementations return a
    # 403 or 409 status code.
    return (
        # pypiserver (https://pypi.org/project/pypiserver)
        status == 409
        # PyPI / TestPyPI / GCP Artifact Registry
        or (status == 400 and any("already exist" in x for x in [reason, text]))
        # Nexus Repository OSS (https://www.sonatype.com/nexus-repository-oss)
        or (status == 400 and any("updating asset" in x for x in [reason, text]))
        # Artifactory (https://jfrog.com/artifactory/)
        or (status == 403 and "overwrite artifact" in text)
        # Gitlab Enterprise Edition (https://about.gitlab.com)
        or (status == 400 and "already been taken" in text)
    )


def _make_package(
    filename: str,
    signatures: Dict[str, str],
    attestations: List[str],
    upload_settings: settings.Settings,
) -> package_file.PackageFile:
    """Create and sign a package, based off of filename, signatures, and settings.

    Additionally, any supplied attestations are attached to the package when
    the settings indicate to do so.
    """
    package = package_file.PackageFile.from_filename(filename, upload_settings.comment)

    signed_name = package.signed_basefilename
    if signed_name in signatures:
        package.add_gpg_signature(signatures[signed_name], signed_name)
    elif upload_settings.sign:
        package.sign(upload_settings.sign_with, upload_settings.identity)

    # Attestations are only attached if explicitly requested with `--attestations`.
    if upload_settings.attestations:
        # Passing `--attestations` without any actual attestations present
        # indicates user confusion, so we fail rather than silently allowing it.
        if not attestations:
            raise exceptions.InvalidDistribution(
                "Upload with attestations requested, but "
                f"{filename} has no associated attestations"
            )
        package.add_attestations(attestations)

    file_size = utils.get_file_size(package.filename)
    logger.info(f"{package.filename} ({file_size})")
    if package.gpg_signature:
        logger.info(f"Signed with {package.signed_filename}")

    return package


def _verify_upload(
    repository: repository_module.Repository,
    package: package_file.PackageFile,
) -> bool:
    """Return whether the repository confirms ``package``, logging problems."""
    try:
        return repository.verify_package_integrity(package)
    except exceptions.InvalidDistribution as err:
        logger.error(str(err))
        return False


def _upload_with_receipt(
    receipt_file: receipt.Receipt,
    packages: List[package_file.PackageFile],
    repository: repository_module.Repository,
) -> List[package_file.PackageFile]:
    """Upload packages, recording and confirming each in a verified receipt.

    Each package is checked against the repository before anything is sent.
    A package that the repository already confirms is recorded as ``verified``
    and is not uploaded again.  Otherwise, the attempt is persisted as
    ``attempted`` *before* the upload request is issued, so that a crash mid-
    request leaves a trace.  The repository is then queried again -- regardless
    of whether the upload returned a response or raised -- and only packages it
    confirms become ``verified``.

    :raises twine.exceptions.InvalidDistribution:
        A package could not be confirmed before exiting.
    """
    path = receipt_file.path

    uploaded_packages = []
    failed = []

    def confirm(package: package_file.PackageFile, message: str) -> bool:
        """Record ``package`` as verified, or remember that it failed."""
        if _verify_upload(repository, package):
            receipt_file.mark_verified(package)
            logger.info(f"{message}: {package.basefilename}")
            uploaded_packages.append(package)
            return True

        logger.error(
            f"{package.basefilename} was not confirmed by the repository; {message}"
        )
        failed.append(package)
        return False

    for package in packages:
        filename = package.basefilename
        state = receipt_file.state(package)

        if state == receipt.STATE_VERIFIED:
            # A previous run already saw the repository confirm this file; it is
            # never downgraded, even if the repository cannot confirm it now.
            confirm(package, "already verified in the receipt")
            continue

        if state == receipt.STATE_ATTEMPTED:
            # This package is already recorded (possibly by another process).
            # Never send it again: only the repository can promote it.
            confirm(package, "already recorded as attempted; not sending it")
            continue

        # No record yet: confirm first, then claim and upload exactly once.
        if _verify_upload(repository, package):
            receipt_file.mark_verified(package)
            logger.info(f"Already present on the repository: {filename}")
            uploaded_packages.append(package)
            continue

        if not receipt_file.claim(package):
            # Another process recorded this package between our read and our
            # claim; leave the upload to it.
            confirm(package, "claimed for upload by another process")
            continue

        try:
            resp = repository.upload(package, single_attempt=True)
        except Exception as err:
            logger.error(f"Upload of {filename} failed: {err}")
            confirm(package, "the upload request failed")
            continue

        logger.info(f"Response from {resp.url}:\n{resp.status_code} {resp.reason}")
        if resp.text:
            logger.info(resp.text)

        if resp.is_redirect:
            # A redirect does not prove the file was not stored: confirm it,
            # then abort before touching any other distribution.
            confirm(package, "the upload response was a redirect")
            raise exceptions.RedirectDetected.from_args(
                repository.url, utils.sanitize_url(resp.headers["location"])
            )

        # Re-check regardless of the response status: an error response does
        # not prove that the file was not stored.
        if not confirm(package, "the upload response did not confirm it"):
            logger.warning(f"{filename} was not confirmed; keeping it as attempted")

    if failed:
        names = ", ".join(p.basefilename for p in failed)
        raise exceptions.InvalidDistribution(
            f"Upload receipt {path}: the repository did not confirm {names}"
        )

    return uploaded_packages


def _validate_stable_input(
    upload_settings: settings.Settings, dists: List[str]
) -> List[str]:
    """Validate the options and inputs of a ``--stable-input`` upload.

    Stable-input mode only sends plain wheel, ``.tar.gz``, and ``.zip``
    archives that were preflighted from a pinned handle. Signing,
    attestations, verified receipts, and attached signature/attestation
    files all change or augment the archive in ways the pinning guarantees
    cannot cover, so they are configuration errors.

    :raises twine.exceptions.InvalidConfiguration:
        An incompatible option or input was supplied.
    """
    incompatible_options: List[str] = []
    if upload_settings.sign:
        incompatible_options.append("--sign")
    if upload_settings.attestations:
        incompatible_options.append("--attestations")
    if upload_settings.verified_receipt is not None:
        incompatible_options.append("--verified-receipt")
    if incompatible_options:
        raise exceptions.InvalidConfiguration(
            "--stable-input cannot be combined with "
            + ", ".join(incompatible_options)
            + "; it only uploads plain .whl, .tar.gz, and .zip archives"
        )

    resolved_dists = commands._find_dists(dists)
    uploads, signatures, attestations_by_dist = commands._split_inputs(resolved_dists)

    attached_files: List[str] = []
    if signatures:
        attached_files.extend(sorted(signatures.values()))
    for attestation_paths in attestations_by_dist.values():
        attached_files.extend(sorted(attestation_paths))
    if attached_files:
        raise exceptions.InvalidConfiguration(
            "--stable-input does not accept GPG signature (.asc) or "
            "attestation files: " + ", ".join(attached_files)
        )

    unsupported = [
        filename
        for filename in uploads
        if not filename.endswith(stable.STABLE_EXTENSIONS)
    ]
    if unsupported:
        raise exceptions.InvalidConfiguration(
            "--stable-input only accepts wheel (.whl), source tarballs "
            "(.tar.gz), and zip archives (.zip); unsupported input: "
            + ", ".join(os.path.basename(filename) for filename in unsupported)
        )

    return uploads


def _upload_stable(
    upload_settings: settings.Settings,
    dists: List[str],
    repository_url: str,
) -> None:
    """Upload in stable-input mode.

    Every package is preflighted (metadata and SHA-256 from one archive
    handle) before the first POST. Packages are then sent in order using the
    pinned inode handle; a package whose archive no longer matches its
    preflight identity aborts the batch before that package and any later
    package are sent, while already uploaded packages remain published.
    """
    uploads = _validate_stable_input(upload_settings, dists)

    print(f"Uploading distributions to {utils.sanitize_url(repository_url)}")

    # Preflight the whole batch before any upload POST is issued.
    stable_packages = [
        stable.preflight(filename, upload_settings.comment) for filename in uploads
    ]

    repository = upload_settings.create_repository()
    uploaded_packages: List[package_file.PackageFile] = []

    try:
        for stable_package in stable_packages:
            package = stable_package.package
            skip_message = (
                f"Skipping {package.basefilename} because it appears to "
                "already exist"
            )

            # The skip_existing check needs to be first to avoid generating
            # extra HTTP requests against a hardcoded URL for no reason. It
            # does not need the pinned archive handle.
            if upload_settings.skip_existing and repository.package_is_uploaded(
                package
            ):
                logger.warning(skip_message)
                continue

            # Open the send-time handle and verify the path still resolves to
            # the preflighted inode. Raises InvalidDistribution if the archive
            # was replaced or deleted after preflight; no POST is sent for it.
            package = stable_package.acquire()
            try:
                resp = repository.upload(package)
                logger.info(
                    f"Response from {resp.url}:\n{resp.status_code} {resp.reason}"
                )
                if resp.text:
                    logger.info(resp.text)

                # Bug 92. If we get a redirect we should abort because
                # something seems funky.
                if resp.is_redirect:
                    raise exceptions.RedirectDetected.from_args(
                        utils.sanitize_url(repository_url),
                        utils.sanitize_url(resp.headers["location"]),
                    )

                if skip_upload(resp, upload_settings.skip_existing, package):
                    logger.warning(skip_message)
                    continue

                utils.check_status_code(resp, upload_settings.verbose)

                uploaded_packages.append(package)
            finally:
                # Close the pinned handle after this package's upload, including
                # the 5xx retries performed inside repository.upload, finishes.
                stable_package.release()
    finally:
        # Bug 28. Try to silence a ResourceWarning by clearing the pool.
        repository.close()

    release_urls = repository.release_urls(uploaded_packages)
    if release_urls:
        print("\n[green]View at:")
        for url in release_urls:
            print(url)


def upload(upload_settings: settings.Settings, dists: List[str]) -> None:
    """Upload one or more distributions to a repository, and display the progress.

    If a package already exists on the repository, most repositories will return an
    error response. However, if ``upload_settings.skip_existing`` is ``True``, a message
    will be displayed and any remaining distributions will be uploaded.

    For known repositories (like PyPI), the web URLs of successfully uploaded packages
    will be displayed.

    :param upload_settings:
        The configured options related to uploading to a repository.
    :param dists:
        The distribution files to upload to the repository. This can also include
        ``.asc`` and ``.attestation`` files, which will be added to their respective
        file uploads.

    :raises twine.exceptions.TwineException:
        The upload failed due to a configuration error.
    :raises requests.HTTPError:
        The repository responded with an error.
    """
    upload_settings.check_repository_url()
    repository_url = cast(str, upload_settings.repository_config["repository"])

    if upload_settings.stable_input:
        return _upload_stable(upload_settings, dists, repository_url)

    # Attestations are only supported on PyPI and TestPyPI at the moment.
    # We warn instead of failing to allow twine to be used in local testing
    # setups (where the PyPI deployment doesn't have a well-known domain).
    if upload_settings.attestations and not repository_url.startswith(
        (utils.DEFAULT_REPOSITORY, utils.TEST_REPOSITORY)
    ):
        logger.warning(
            "Only PyPI and TestPyPI support attestations; "
            "if you experience failures, remove the --attestations flag and "
            "re-try this command"
        )

    dists = commands._find_dists(dists)
    # Determine if the user has passed in pre-signed distributions or any attestations.
    uploads, signatures, attestations_by_dist = commands._split_inputs(dists)

    receipt_file = None
    if upload_settings.verified_receipt is not None:
        # Validate everything that can be known locally before the first
        # network request: incompatible options, input duplicates, and the
        # receipt's contents (including its recorded repository).
        upload_settings.check_verified_receipt_options()

        basenames = [os.path.basename(filename) for filename in uploads]
        duplicates = sorted({name for name in basenames if basenames.count(name) > 1})
        if duplicates:
            raise exceptions.InvalidDistribution(
                "--verified-receipt requires distinct distribution files; "
                f"duplicate basenames: {', '.join(duplicates)}"
            )

        if signatures or any(attestations_by_dist.values()):
            raise exceptions.InvalidDistribution(
                "--verified-receipt does not support signature or attestation files"
            )

        receipt_file = receipt.Receipt(upload_settings.verified_receipt, repository_url)

    print(f"Uploading distributions to {utils.sanitize_url(repository_url)}")

    packages_to_upload = [
        _make_package(
            filename, signatures, attestations_by_dist[filename], upload_settings
        )
        for filename in uploads
    ]

    if any(p.gpg_signature for p in packages_to_upload):
        if repository_url.startswith((utils.DEFAULT_REPOSITORY, utils.TEST_REPOSITORY)):
            # Warn the user if they're trying to upload a PGP signature to PyPI
            # or TestPyPI, which will (as of May 2023) ignore it.
            # This warning is currently limited to just those indices, since other
            # indices may still support PGP signatures.
            logger.warning(
                "One or more packages has an associated PGP signature; "
                "these will be silently ignored by the index"
            )
        else:
            # On other indices, warn the user that twine is considering
            # removing PGP support outright.
            logger.warning(
                "One or more packages has an associated PGP signature; "
                "a future version of twine may silently ignore these. "
                "See https://github.com/pypa/twine/issues/1009 for more "
                "information"
            )

    if receipt_file is not None:
        # Check the receipt's identities against the packages before creating
        # the repository (which may prompt for credentials).
        receipt_file.validate_packages(packages_to_upload)

    repository = upload_settings.create_repository()
    uploaded_packages = []

    if signatures and not packages_to_upload:
        raise exceptions.InvalidDistribution(
            "Cannot upload signed files by themselves, must upload with a "
            "corresponding distribution file."
        )

    if receipt_file is not None:
        try:
            uploaded_packages = _upload_with_receipt(
                receipt_file, packages_to_upload, repository
            )
        finally:
            repository.close()

        release_urls = repository.release_urls(uploaded_packages)
        if release_urls:
            print("\n[green]View at:")
            for url in release_urls:
                print(url)
        return

    for package in packages_to_upload:
        skip_message = (
            f"Skipping {package.basefilename} because it appears to already exist"
        )

        # Note: The skip_existing check *needs* to be first, because otherwise
        #       we're going to generate extra HTTP requests against a hardcoded
        #       URL for no reason.
        if upload_settings.skip_existing and repository.package_is_uploaded(package):
            logger.warning(skip_message)
            continue

        resp = repository.upload(package)
        logger.info(f"Response from {resp.url}:\n{resp.status_code} {resp.reason}")
        if resp.text:
            logger.info(resp.text)

        # Bug 92. If we get a redirect we should abort because something seems
        # funky. The behaviour is not well defined and redirects being issued
        # by PyPI should never happen in reality. This should catch malicious
        # redirects as well.
        if resp.is_redirect:
            raise exceptions.RedirectDetected.from_args(
                utils.sanitize_url(repository_url),
                utils.sanitize_url(resp.headers["location"]),
            )

        if skip_upload(resp, upload_settings.skip_existing, package):
            logger.warning(skip_message)
            continue

        utils.check_status_code(resp, upload_settings.verbose)

        uploaded_packages.append(package)

    release_urls = repository.release_urls(uploaded_packages)
    if release_urls:
        print("\n[green]View at:")
        for url in release_urls:
            print(url)

    # Bug 28. Try to silence a ResourceWarning by clearing the connection
    # pool.
    repository.close()


def main(args: List[str]) -> None:
    """Execute the ``upload`` command.

    :param args:
        The command-line arguments.
    """
    parser = argparse.ArgumentParser(prog="twine upload")
    settings.Settings.register_argparse_arguments(parser)
    parser.add_argument(
        "dists",
        nargs="+",
        metavar="dist",
        help="The distribution files to upload to the repository "
        "(package index). Usually dist/* . May additionally contain "
        "a .asc file to include an existing signature with the "
        "file upload.",
    )

    parsed_args = parser.parse_args(args)
    upload_settings = settings.Settings.from_argparse(parsed_args)

    # Call the upload function with the arguments from the command line
    return upload(upload_settings, parsed_args.dists)
