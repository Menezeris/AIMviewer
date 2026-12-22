from etl.stored_file import storage_request

BASE = "https://x.supabase.co"


def test_own_storage_is_read_with_the_service_key():
    req = storage_request(f"{BASE}/storage/v1/object/public/documents/OCB/Pl%C3%A1n%201.pdf#page=2", BASE, "k")
    assert req.full_url == f"{BASE}/storage/v1/object/authenticated/documents/OCB/Pl%C3%A1n%201.pdf"
    assert req.get_header("Authorization") == "Bearer k"


def test_the_key_never_leaves_our_storage():
    for location in (
        "https://elsewhere.example/storage/v1/object/public/documents/a.pdf",
        "http://x.supabase.co/storage/v1/object/public/documents/a.pdf",
        "https://x.supabase.co.elsewhere.example/storage/v1/object/public/documents/a.pdf",
    ):
        req = storage_request(location, BASE, "k")
        assert req.full_url == location
        assert not req.has_header("Authorization")


def test_without_a_key_the_address_is_opened_as_it_is():
    location = f"{BASE}/storage/v1/object/public/documents/a.pdf"
    assert storage_request(location, BASE, "").full_url == location
