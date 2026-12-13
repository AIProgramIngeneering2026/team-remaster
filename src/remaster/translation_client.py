"""HTTP adapter for the LibreTranslate translation operation."""

import asyncio

import httpx

RETRYABLE_STATUSES = {502, 503, 504}

class TranslationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TranslationClient:
    def __init__(
        self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None,
        attempt_timeout: float = 5.0, total_timeout: float = 12.0, max_attempts: int = 3,
    ) -> None:
        if attempt_timeout <= 0 or total_timeout <= 0 or max_attempts < 1:
            raise ValueError("Translation timeouts and attempt count must be positive")
        self._url = base_url.rstrip("/") + "/translate"
        self._transport = transport
        self._attempt_timeout = attempt_timeout
        self._total_timeout = total_timeout
        self._max_attempts = max_attempts

    def translate(self, text: str, source: str, target: str) -> str:
        return asyncio.run(self._translate(text, source, target))

    async def _translate(self, text: str, source: str, target: str) -> str:
        payload = {"q": text, "source": source, "target": target, "format": "text"}
        try:
            async with asyncio.timeout(self._total_timeout):
                async with httpx.AsyncClient(
                    transport=self._transport, timeout=self._attempt_timeout,
                ) as client:
                    return await self._request(client, payload)
        except TimeoutError:
            raise TranslationError("translation_unavailable", "Translation time budget exhausted") from None

    async def _request(self, client: httpx.AsyncClient, payload: dict[str, str]) -> str:
        for _ in range(self._max_attempts):
            try:
                async with asyncio.timeout(self._attempt_timeout):
                    response = await client.post(self._url, json=payload)
            except (TimeoutError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                continue
            except httpx.RequestError:
                raise TranslationError("translation_unavailable", "Translation service unavailable") from None
            if response.status_code not in RETRYABLE_STATUSES:
                return self._decode(response)
        raise TranslationError("translation_unavailable", "Translation service unavailable after retries")

    @staticmethod
    def _decode(response: httpx.Response) -> str:
        if response.status_code != 200:
            if 400 <= response.status_code < 500:
                raise TranslationError(
                    "translation_rejected", f"Translation service rejected the request (HTTP {response.status_code})",
                )
            raise TranslationError("translation_bad_response", "Unexpected translation response status")
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise TranslationError("translation_bad_response", "Expected a JSON translation response")
        try:
            body = response.json()
        except ValueError:
            raise TranslationError("translation_bad_response", "Invalid translation response JSON") from None
        result = body.get("translatedText") if isinstance(body, dict) else None
        if not isinstance(result, str) or not result.strip():
            raise TranslationError("translation_bad_response", "Expected a non-empty translatedText field")
        return result
