import pytest

from notify.adapters.ack import check_ack_body


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"accepted":true,"notification_id":"n-1"}', True),
        (b'{"accepted":false,"notification_id":"n-1"}', False),
        (b'{"accepted":"true","notification_id":"n-1"}', False),
        (b"not json", False),
        (b"", False),
        (b'{"accepted":true,"notification_id":"other"}', False),
        (b'{"notification_id":"n-1"}', False),
    ],
)
def test_check_ack_body(body, expected):
    assert check_ack_body(body, "n-1") is expected
