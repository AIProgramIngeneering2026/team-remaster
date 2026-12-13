from remaster.processors.contracts import Document
from remaster.processors.translation import TranslationProcessor


def test_translation_with_oversized_text_does_not_call_provider(tmp_path):
    class UnusedProvider:
        def translate(self, *_args):
            raise AssertionError("Oversized text must not reach the provider")

    source = tmp_path / "text.txt"
    source.write_text("a" * 50_001, encoding="utf-8")
    document = Document("doc", str(source), "txt", 50_001)

    result = TranslationProcessor(UnusedProvider()).run(document, {"target_lang": "fr"})

    assert not result.ok
    assert result.error_code == "text_too_long"
