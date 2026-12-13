"""HTTP adapter for the LibreTranslate translation operation."""

import asyncio

import httpx


class TranslationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TranslationClient:
    def __init__(self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = base_url.rstrip("/") + "/translate"
        self._transport = transport

    def translate(self, text: str, source: str, target: str) -> str:
        return asyncio.run(self._translate(text, source, target))

    async def _translate(self, text: str, source: str, target: str) -> str:
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=5.0) as client:
                response = await client.post(
                    self._url, json={"q": text, "source": source, "target": target, "format": "text"},
                )
        except httpx.RequestError:
            raise TranslationError("translation_unavailable", "Translation service unavailable") from None
        if response.status_code != 200:
            if 400 <= response.status_code < 500:
                raise TranslationError("translation_rejected", "Translation service rejected the request")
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
