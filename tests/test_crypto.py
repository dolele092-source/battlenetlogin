import os
import pytest
from bnet_switcher.core.crypto import protect_bytes, unprotect_bytes, protect_str, unprotect_str, CryptoError


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI only")
@pytest.mark.parametrize("value", [b"", "비밀번호🔐".encode()])
def test_dpapi_roundtrip(value):
    assert unprotect_bytes(protect_bytes(value)) == value


def test_string_helpers_empty():
    assert unprotect_str(protect_str("")) == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI only")
def test_tampered_blob_rejected():
    with pytest.raises(CryptoError):
        unprotect_bytes(b"invalid")
