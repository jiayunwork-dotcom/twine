"""Refreshing trusted-publishing tokens for long upload batches.

A trusted-publishing token is exchanged from a short-lived OIDC credential and
is itself short-lived.  When uploading many distributions in one command the
token obtained before the first upload may expire before the last one, so the
uploader needs to exchange the credential again.

:class:`TokenSource` owns one "generation" of token at a time and mints a new
one, on demand and at most once per round, once the current generation is
older than ``max_age`` seconds on the monotonic clock.  Calls that arrive while
a mint is in flight wait for it and share its result (or receive its failure);
a call made after that round has finished may start a new one.

The module deliberately has no dependency on Twine's settings or on keyring:
it is handed a callable that performs the actual exchange.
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
import threading
import time
from typing import Callable, Optional

from twine import exceptions

logger = logging.getLogger(__name__)

MIN_MAX_AGE = 1
MAX_MAX_AGE = 900


def validate_max_age(value: object) -> int:
    """Return ``value`` as a valid token lifetime, or raise.

    :raises twine.exceptions.InvalidConfiguration:
        The value is not an integer between 1 and 900 seconds.
    """
    # bool is a subclass of int, but True/False are not sensible lifetimes.
    if isinstance(value, bool) or not isinstance(value, int):
        raise exceptions.InvalidConfiguration(
            "trusted_token_max_age must be an integer number of seconds"
        )
    if not MIN_MAX_AGE <= value <= MAX_MAX_AGE:
        raise exceptions.InvalidConfiguration(
            f"trusted_token_max_age must be between {MIN_MAX_AGE} and "
            f"{MAX_MAX_AGE} seconds, not {value}"
        )
    return value


class Generation:
    """One exchanged token, valid until ``expires_at`` on the monotonic clock.

    Generations are compared by identity, never by the token string: two
    exchanges that happen to return the same string still produce two distinct
    generations, so revoking one leaves the other usable.
    """

    __slots__ = ("token", "expires_at")

    def __init__(self, token: str, expires_at: float) -> None:
        self.token = token
        self.expires_at = expires_at

    def is_valid(self, now: float) -> bool:
        return now < self.expires_at


class _Round:
    """A single in-flight exchange, shared by everyone who waited for it."""

    __slots__ = ("done", "generation", "error")

    def __init__(self) -> None:
        self.done = False
        self.generation: Optional[Generation] = None
        self.error: Optional[BaseException] = None


class TokenSource:
    """Mint trusted-publishing tokens, keeping at most one valid generation."""

    def __init__(self, make_token: Callable[[], Optional[str]], max_age: int) -> None:
        self._make_token = make_token
        self.max_age = validate_max_age(max_age)

        self._condition = threading.Condition()
        self._generation: Optional[Generation] = None
        # The exchange currently in flight, if any.  Exactly one caller owns
        # it and performs the exchange; everyone else waits for its outcome.
        self._round: Optional[_Round] = None

    def acquire(self) -> Generation:
        """Return a valid generation, minting one if needed.

        Concurrent callers that need a new token share a single exchange.  If
        that exchange fails, all of them raise the same exception; a later call
        is free to try again.

        :raises twine.exceptions.TrustedPublishingFailure:
            The token could not be obtained or exchanged.
        """
        with self._condition:
            while True:
                generation = self._generation
                if generation is not None and generation.is_valid(time.monotonic()):
                    return generation

                current_round = self._round
                if current_round is None:
                    round_ = _Round()
                    self._round = round_
                    break

                # Wait for this specific round: even if it finishes and the
                # next caller starts another one, this call still observes the
                # outcome of the round it joined.
                while not current_round.done:
                    self._condition.wait()
                if current_round.error is not None:
                    # This call waited on the round that failed; hand it the
                    # same failure instead of starting another exchange.
                    raise current_round.error
                # The round installed its generation (or it was already
                # revoked); re-check from the top.

        try:
            generation = self._mint()
        except BaseException as err:
            round_.error = err
        else:
            round_.generation = generation

        with self._condition:
            round_.done = True
            if round_.generation is not None:
                self._generation = round_.generation
            self._round = None
            self._condition.notify_all()

        if round_.error is not None:
            raise round_.error
        assert round_.generation is not None
        return round_.generation

    def _mint(self) -> Generation:
        try:
            token = self._make_token()
        except exceptions.TrustedPublishingFailure:
            raise
        except Exception as err:
            raise exceptions.TrustedPublishingFailure(
                f"Unable to obtain a trusted publishing token: {err}"
            ) from err

        if not token:
            raise exceptions.TrustedPublishingFailure(
                "Unable to obtain a trusted publishing token: the CI platform "
                "did not provide one for this environment"
            )

        logger.debug("Exchanged a trusted publishing token")
        return Generation(token, time.monotonic() + self.max_age)

    def invalidate(self, generation: Generation) -> None:
        """Revoke ``generation`` if it is still the current one.

        Revoking an older generation is a no-op: by then a newer exchange has
        already replaced it, and that newer generation must stay usable even if
        its token string is identical.
        """
        with self._condition:
            if self._generation is generation:
                self._generation = None
