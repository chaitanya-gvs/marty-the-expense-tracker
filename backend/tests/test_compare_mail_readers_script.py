"""The comparison of the two mail readers reports field names, never mail."""
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts" / "compare_mail_readers.py"


def _script():
    spec = importlib.util.spec_from_file_location("compare_mail_readers", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_compare_reports_field_names_only():
    differing_fields = _script().differing_fields
    same = {"subject": "s", "body": "very private text"}

    assert differing_fields(same, dict(same)) == []
    assert differing_fields(same, {"subject": "s", "body": "other private text"}) == ["body"]
    assert differing_fields({"parsed": None}, {"parsed": {"amount": 1}}) == ["parsed"]


class Client:
    def __init__(self, content, data=b"x"):
        self.content, self.data = content, data

    def get_email_content(self, message_id):
        return self.content

    def download_attachment(self, message_id, attachment_id):
        return self.data


def test_attachments_are_compared_by_their_bytes():
    script = _script()
    content = {
        "subject": "s", "sender": "a", "date": "d", "body": "b",
        "attachments": [{"filename": "f.pdf", "mime_type": "application/pdf", "size": 1, "attachment_id": "1"}],
        "raw_message": {"differs": "always"},
    }
    api = script.comparable(Client(content), "m1", None)

    assert script.differing_fields(api, script.comparable(Client(content), "m1", None)) == []
    assert script.differing_fields(api, script.comparable(Client(content, b"y"), "m1", None)) == ["attachments"]


def test_body_difference_is_described_without_the_mail():
    describe = _script().describe_body

    assert describe("Paid INR 500\r\nto Shop", "Paid INR 500\nto Shop") == (
        "only spacing or line breaks (21 by API, 20 by IMAP)"
    )
    report = describe("Paid 500 to Secretshop.", "Paid \u20b9500 to Secretshop.")

    assert "U+20B9" in report
    assert "Secret" not in report and "500" not in report and "Paid" not in report


def test_body_difference_masks_letters_and_digits_that_differ():
    report = _script().describe_body("ref Zebra 4821 end", "ref Mango 9377 end").split(": ", 1)[1]

    for secret in ("Zebra", "Mango", "4821", "9377", "ebr", "ang"):
        assert secret not in report


def test_attachment_difference_names_what_differs_without_the_file_name():
    describe = _script().describe_attachments
    api = [("Secretname 4821.pdf", "application/pdf", 10, "h1")]
    imap = [("Secretname 4821.pdf", "application/octet-stream", 10, "h1"), ("logo.png", "image/png", 5, "h2")]

    report = describe(api, imap)

    assert "1 by API, 2 by IMAP" in report
    assert "application/pdf -> application/octet-stream" in report
    assert "image/png" in report
    assert "Secret" not in report and "4821" not in report and "logo" not in report


def test_attachment_difference_shows_the_shape_of_a_changed_name():
    report = _script().describe_attachments(
        [("Acct 4821.pdf", "application/pdf", 10, "h1")], [("Acct_4821.pdf", "application/pdf", 12, "h2")]
    )

    assert "name:" in report and "[ ] -> [_]" in report
    assert "size 10 -> 12" in report and "content differs" in report
    assert "Acct" not in report and "4821" not in report
