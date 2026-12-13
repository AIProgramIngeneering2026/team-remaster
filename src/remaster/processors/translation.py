"""Translate text extracted from a document."""

import re
from typing import Any

from remaster.processors.contracts import Document, InvalidParams, ProcessingResult
from remaster.processors.text_reader import DocumentParseError, extract_document_text
from remaster.translation_client import TranslationClient, TranslationError

MAX_TEXT_LENGTH = 50_000

class TranslationProcessor:
    name = "translate"

    def __init__(self, client: TranslationClient) -> None:
        self._client = client

    def validate_params(self, params: dict[str, Any]) -> None:
        if params.keys() - {"target_lang", "source_lang"}:
            raise InvalidParams("params", "Unexpected translation parameter")
        for name in ("target_lang", "source_lang"):
            if name == "source_lang" and name not in params:
                continue
            value = params.get(name)
            if not isinstance(value, str) or re.fullmatch("[a-z]{2}", value) is None:
                raise InvalidParams(f"params.{name}", "Expected a two-letter lowercase language code")

    def run(self, document: Document, params: dict[str, Any]) -> ProcessingResult:
        try:
            text = extract_document_text(document)
        except DocumentParseError:
            return ProcessingResult(ok=False, error_code="parse_error", error_message="Document could not be parsed")
        if len(text) > MAX_TEXT_LENGTH:
            return ProcessingResult(
                ok=False, error_code="text_too_long", error_message="Translation accepts up to 50000 characters",
            )
        source = params.get("source_lang", "auto")
        target = params["target_lang"]
        try:
            result = self._client.translate(text, source, target)
        except TranslationError as error:
            return ProcessingResult(ok=False, error_code=error.code, error_message=str(error))
        return ProcessingResult(ok=True, data={"text": result, "source_lang": source, "target_lang": target})
