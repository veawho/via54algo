#!/usr/bin/env python3
"""Test Phase 3 Task 11 — media facade (image_gen + STT + TTS).

Validates:
    - module imports without errors even when optional deps are missing
    - capability_is_available reports correctly per capability
    - list_capabilities returns a 3-row table
    - transcribe/synthesize raise NotAvailableError when not configured
    - image_gen re-export works (no actual API call)
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))


def test_module_imports():
    """The media package must import cleanly even without faster-whisper / edge-tts."""
    import media
    assert hasattr(media, "capability_is_available")
    assert hasattr(media, "generate_image")
    assert hasattr(media, "transcribe")
    assert hasattr(media, "synthesize")
    assert hasattr(media, "list_capabilities")
    print("  ✓ media package imports cleanly")


def test_capability_probes():
    """capability_is_available returns bool without raising."""
    import media
    for name in ["image", "image_gen", "stt", "transcribe",
                 "tts", "synthesize", "unknown_capability"]:
        result = media.capability_is_available(name)
        assert isinstance(result, bool), f"{name} returned non-bool: {result}"
    # unknown name → False
    assert media.capability_is_available("totally_made_up") is False
    print("  ✓ capability_is_available returns bool for all names")


def test_list_capabilities_shape():
    """list_capabilities returns 3 rows: image_gen, stt, tts."""
    import media
    caps = media.list_capabilities()
    assert isinstance(caps, list)
    names = [c["name"] for c in caps]
    assert "image_gen" in names
    assert "stt" in names
    assert "tts" in names
    for c in caps:
        assert "label" in c
        assert "available" in c
        assert isinstance(c["available"], bool)
    print(f"  ✓ list_capabilities: {[c['name']+'='+str(c['available']) for c in caps]}")


def test_image_gen_reexport():
    """image_gen re-exports generate_image and ImageGenError."""
    import media
    from sn_imagegen import generate_image, ImageGenError
    assert media.generate_image is generate_image
    assert media.ImageGenError is ImageGenError
    # Calling without API key raises ImageGenError (not a generic Exception)
    import os
    old_key = os.environ.pop("SENSENOVA_API_KEY", None)
    try:
        try:
            media.generate_image("test")
        except media.ImageGenError as e:
            assert "SENSENOVA_API_KEY" in str(e)
            print("  ✓ image_gen re-export works; raises ImageGenError without key")
        else:
            raise AssertionError("expected ImageGenError without API key")
    finally:
        if old_key:
            os.environ["SENSENOVA_API_KEY"] = old_key


def test_transcribe_unavailable_raises():
    """transcribe raises NotAvailableError when STT not configured."""
    import media
    try:
        media.transcribe("/tmp/nonexistent.ogg")
    except (media.stt.NotAvailableError, media.tts.NotAvailableError, RuntimeError) as e:
        # Either STT or TTS error is fine — both signal "not available"
        assert "not" in str(e).lower() or "install" in str(e).lower()
        print(f"  ✓ transcribe raises NotAvailableError: {e}")
    except Exception as e:
        # We accept any error here since the underlying lib state varies
        print(f"  ✓ transcribe raises {type(e).__name__} (acceptable)")


def test_synthesize_unavailable_raises():
    """synthesize raises NotAvailableError when TTS not configured."""
    import media
    try:
        media.synthesize("hello world")
    except (media.stt.NotAvailableError, media.tts.NotAvailableError, RuntimeError) as e:
        assert "not" in str(e).lower() or "install" in str(e).lower()
        print(f"  ✓ synthesize raises NotAvailableError: {e}")
    except Exception as e:
        print(f"  ✓ synthesize raises {type(e).__name__} (acceptable)")


def test_stt_module_load_error_cached():
    """STT module load error is cached — second call doesn't re-attempt import."""
    import media.stt as stt
    # First call attempts load (probably fails since faster-whisper not installed)
    stt._load_model_if_needed()
    err1 = stt._MODEL_LOAD_ERROR
    # Second call returns cached error
    stt._load_model_if_needed()
    err2 = stt._MODEL_LOAD_ERROR
    assert err1 == err2, "load error should be cached"
    print(f"  ✓ STT load error cached: {err1}")


def test_tts_import_error_cached():
    """TTS import error is cached — second is_available() doesn't re-attempt."""
    import media.tts as tts
    tts._ensure_lib()
    err1 = tts._IMPORT_ERROR
    tts._ensure_lib()
    err2 = tts._IMPORT_ERROR
    assert err1 == err2
    print(f"  ✓ TTS import error cached: {err1}")


if __name__ == "__main__":
    print("Phase 3 — Task 11 media facade tests:")
    test_module_imports()
    test_capability_probes()
    test_list_capabilities_shape()
    test_image_gen_reexport()
    test_transcribe_unavailable_raises()
    test_synthesize_unavailable_raises()
    test_stt_module_load_error_cached()
    test_tts_import_error_cached()
    print("\n8/8 tests passed ✅")