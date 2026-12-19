from types import SimpleNamespace
from app.voice_pipeline.approved_pronunciation import approved_hindi_names, english_voice_for_text
from app.voice_pipeline.plivo_stream import normalize_piper_speech_text


def test_approved_hindi_spelling_is_speech_only_and_name_scoped():
    canonical = "Parveen Kumar Arora और Bhawna Narula"
    assert approved_hindi_names(canonical) == "परवीन कुमार अरोड़ा और भावना नरूला"
    assert normalize_piper_speech_text(canonical, "hi", phonetic_english=True) == "परवीन कुमार अरोड़ा और भावना नरूला"
    assert canonical == "Parveen Kumar Arora और Bhawna Narula"
    assert approved_hindi_names("Kumar Narula Customer Name") == "Kumar Narula Customer Name"


def test_english_phonemizer_is_request_local_and_matches_approved_sample():
    class Voice:
        config = SimpleNamespace(phoneme_id_map={c: [i] for i, c in enumerate("pəɹvˈiːn kʊmɑo bvl u")})
        def phonemize(self, text):
            return [list(text)]
    voice = Voice()
    original = voice.phonemize
    candidate = english_voice_for_text(voice, "Parveen Kumar Arora")
    assert candidate is not voice and candidate.config is voice.config
    assert "".join(candidate.phonemize("Parveen Kumar Arora")[0]) == "pəɹvˈiːn kʊmˈɑːɹ əɹˈoːɹɑː"
    assert voice.phonemize == original
    assert "".join(voice.phonemize("Parveen Kumar Arora")[0]) == "Parveen Kumar Arora"
    assert english_voice_for_text(voice, "An unrelated customer") is voice
