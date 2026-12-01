"""The mock Konimbo store's own reset call.

Konimbo has nothing like it: this talks only to the mock store (``teva_delivery.mock_konimbo``),
at ``TEVA_KONIMBO_MOCK_URL``, and is built only next to it. ``POST {mock}/mock/reset`` throws
away the mock's orders and makes new ones as the options say; the token travels in the body.
"""

import logging

import httpx

from ..domain.errors import ProviderError
from ..domain.mock_orders import MockOrderOptions, MockResetResult

logger = logging.getLogger("teva_delivery.providers.mock_admin")

TIMEOUT = httpx.Timeout(30.0, connect=5.0)


class MockStoreAdmin:
    """The mock store's reset, at the mock's base URL (``…/v1``)."""

    def __init__(
        self, token: str, *, base_url: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._token = token
        self._client = httpx.Client(
            base_url=base_url,
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    def close(self) -> None:
        self._client.close()

    def reset(self, options: MockOrderOptions) -> MockResetResult:
        body = {"token": self._token, "options": options.model_dump(mode="json")}
        try:
            response = self._client.post("mock/reset", json=body)
        except httpx.TimeoutException:
            raise ProviderError("konimbo_mock_unavailable", retryable=True) from None
        except httpx.HTTPError:
            raise ProviderError("konimbo_mock_unavailable", retryable=True, sent=False) from None
        if response.status_code in (401, 403):
            raise ProviderError("konimbo_unauthorized", sent=False)
        if response.status_code != 200:
            logger.error(
                "The mock store refused the reset",
                extra={"event": {"status": response.status_code}},
            )
            raise ProviderError("konimbo_mock_unavailable")
        try:
            return MockResetResult.model_validate(response.json())
        except ValueError:
            raise ProviderError("konimbo_mock_unavailable") from None
