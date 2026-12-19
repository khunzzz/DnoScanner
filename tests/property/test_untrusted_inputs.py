from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dnoscanner.application.offline import verify_evidence_package
from dnoscanner.infrastructure.importers.har import HarImportError, HarJsonParser
from dnoscanner.infrastructure.mailbox.parsing import message_text


@settings(max_examples=50, deadline=None, suppress_health_check=(HealthCheck.too_slow,))
@given(payload=st.binary(max_size=2048))
def test_random_zip_input_never_crashes_verifier(payload: bytes) -> None:
    result = verify_evidence_package(payload)

    assert not result.valid
    assert result.issues


@settings(max_examples=50, deadline=None, suppress_health_check=(HealthCheck.too_slow,))
@given(payload=st.binary(max_size=2048))
def test_random_har_input_has_bounded_error_contract(payload: bytes) -> None:
    try:
        document = HarJsonParser(max_bytes=2048).parse(payload)
    except HarImportError:
        return
    assert document.log.entries is not None


@settings(max_examples=50, deadline=None, suppress_health_check=(HealthCheck.too_slow,))
@given(payload=st.binary(max_size=2048))
def test_random_mime_input_does_not_escape_parser_contract(payload: bytes) -> None:
    text, links, otp = message_text(payload)

    assert isinstance(text, str)
    assert all(isinstance(link, str) for link in links)
    assert otp is None or otp.isdigit()
