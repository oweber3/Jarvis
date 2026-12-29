"""Tests for the extended structural-redaction rules added so tool-output
carryover and recall-gate debug logs cannot leak credentials.
"""

import pytest

from src.jarvis.utils.redact import redact, scrub_secrets


@pytest.mark.unit
class TestVendorAccessKeys:
    def test_aws_akia_key_redacted(self):
        out = redact("key=AKIAIOSFODNN7EXAMPLE rest")
        assert "AKIAIOSFODNN7EXAMPLE" not in out
        assert "[REDACTED_AWS_KEY]" in out

    def test_aws_asia_key_redacted(self):
        out = redact("ASIAIOSFODNN7EXAMPLE")
        assert "ASIAIOSFODNN7EXAMPLE" not in out
        assert "[REDACTED_AWS_KEY]" in out

    def test_stripe_live_secret_redacted(self):
        token = "sk_live_" + "a" * 24
        out = redact(f"see {token} please")
        assert token not in out
        assert "[REDACTED_STRIPE_KEY]" in out

    def test_stripe_test_publishable_redacted(self):
        token = "pk_test_" + "Z" * 24
        out = redact(token)
        assert token not in out
        assert "[REDACTED_STRIPE_KEY]" in out

    def test_github_pat_redacted(self):
        token = "ghp_" + "A" * 36
        out = redact(token)
        assert token not in out
        assert "[REDACTED_GH_TOKEN]" in out

    def test_openai_key_redacted(self):
        token = "sk-" + "A" * 40
        out = redact(token)
        assert token not in out
        assert "[REDACTED_OPENAI_KEY]" in out

    def test_openai_project_key_with_separators_redacted(self):
        token = "sk-proj-abc_DEF-1234567890abcdefghijklmnop"
        out = redact(f"key is {token} here")
        assert token not in out
        assert "[REDACTED_OPENAI_KEY]" in out

    def test_anthropic_key_redacted(self):
        token = "sk-ant-api03-abcdef1234567890_ABCDEF-ghijkl"
        out = redact(f"key is {token} here")
        assert token not in out
        assert "[REDACTED_ANTHROPIC_KEY]" in out

    def test_github_fine_grained_pat_redacted(self):
        token = "github_pat_11ABCDEFG0123456789abcdefghijk"
        out = redact(f"token: {token}")
        assert token not in out
        assert "[REDACTED_GH_TOKEN]" in out

    def test_slack_and_prefixed_tokens_redacted(self):
        for token in ("xoxb-1234567890-abcdef", "gh_1234567890abcdef", "GCP-1234567890abcdef"):
            out = redact(f"tok {token}")
            assert token not in out
            assert "[REDACTED_TOKEN]" in out

    def test_google_api_key_redacted(self):
        token = "AIza" + "B" * 35
        out = redact(token)
        assert token not in out
        assert "[REDACTED_GOOG_KEY]" in out


@pytest.mark.unit
class TestOrdinaryWordsPreserved:
    @pytest.mark.parametrize("text", [
        "ghostbusters film",
        "ghostwriting guide",
        "awesome-project-name",
        "My github repository is public",
        "AWS is a cloud provider",
    ])
    def test_ordinary_words_are_unchanged(self, text):
        assert redact(text) == text
        assert scrub_secrets(text) == text


@pytest.mark.unit
class TestAuthorizationHeaders:
    def test_bearer_header_redacted(self):
        out = scrub_secrets("Authorization: Bearer abc.def.ghi")
        assert "abc.def.ghi" not in out
        assert "Authorization: Bearer [REDACTED]" in out

    def test_basic_header_redacted(self):
        out = scrub_secrets("Authorization: Basic dXNlcjpwYXNz")
        assert "dXNlcjpwYXNz" not in out
        assert "Authorization: Basic [REDACTED]" in out


@pytest.mark.unit
class TestKeywordAnchoredCredentials:
    def test_refresh_token_keyword_redacted(self):
        out = redact("refresh_token=abcdef123456")
        assert "abcdef123456" not in out
        assert "refresh_token=[REDACTED]" in out

    def test_access_token_keyword_redacted(self):
        out = redact("access_token: zzz999")
        assert "zzz999" not in out
        assert "access_token=[REDACTED]" in out

    def test_session_id_redacted(self):
        out = redact("session_id=deadbeefcafe")
        assert "deadbeefcafe" not in out
        assert "session_id=[REDACTED]" in out

    def test_oauth_token_redacted(self):
        out = redact("oauth_token=qwertyuiop")
        assert "qwertyuiop" not in out
        assert "oauth_token=[REDACTED]" in out

    @pytest.mark.parametrize("name, value", [
        ("OPENAI_API_KEY", "abcdef123456789"),
        ("ANTHROPIC_API_KEY", "fake1234567890abcd"),
        ("AWS_SECRET_ACCESS_KEY", "fake1234567890"),
        ("MY_TOKEN", "fake_value_123"),
        ("DB_PASSWORD", "hunter2_fake"),
    ])
    def test_prefixed_env_credentials_redacted(self, name, value):
        out = scrub_secrets(f"{name}={value}")
        assert value not in out
        assert f"{name}=[REDACTED]" in out

    def test_env_assignment_with_vendor_key_keeps_vendor_label(self):
        token = "sk-proj-abc_DEF-1234567890abcdefghijklmnop"
        out = scrub_secrets(f"OPENAI_API_KEY={token}")
        assert token not in out
        assert "OPENAI_API_KEY=[REDACTED_OPENAI_KEY]" in out

    def test_streaming_redaction_catches_split_keys(self):
        from jarvis.reply.streaming import next_unit

        samples = [
            "Here is OPENAI_API_KEY=abcdef123456789. Done.",
            "Token github_pat_11ABCDEFG0123456789abcdefghijk is fake. Done.",
            "Key sk-proj-abc_DEF-1234567890abcdefghijklmnop here. Done.",
            "Key sk-ant-api03-abcdef1234567890_ABCDEF-ghijkl here. Done.",
            "Use AWS_SECRET_ACCESS_KEY=fake1234567890 next. Done.",
            "Set MY_API_KEY= secret123456789 next. Done.",
        ]
        for text in samples:
            expected = scrub_secrets(text)
            for chunk_size in (1, 3, 7):
                buf = ""
                taken = 0
                out = []
                for idx in range(0, len(text), chunk_size):
                    buf += text[idx:idx + chunk_size]
                    while True:
                        end = next_unit(buf, taken)
                        if end is None:
                            break
                        out.append(scrub_secrets(buf[taken:end]))
                        taken = end
                out.append(scrub_secrets(buf[taken:]))
                assert "".join(out) == expected

    def test_redaction_does_not_backtrack_excessively(self):
        import time

        adversarial = [
            "a_" * 5000 + " end",
            "secret_" * 3000 + " end",
            "a-" * 5000 + " end",
            "sk-" + "a" * 10000 + "!",
            "AWS_" + "x" * 10000 + " end",
            "OPENAI_API_KEY=" + "x" * 10000,
        ]
        start = time.perf_counter()
        for sample in adversarial:
            scrub_secrets(sample)
        assert time.perf_counter() - start < 1.0


@pytest.mark.unit
class TestOneTimeCodes:
    def test_code_after_the_keyword_is_redacted(self):
        out = redact("Your verification code is 482913")
        assert "482913" not in out and "[REDACTED_OTP]" in out

    def test_code_before_the_keyword_is_still_redacted(self):
        assert "482913" not in redact("482913 is your 2FA code")

    def test_keyword_far_from_the_number_on_another_line_is_left_alone(self):
        out = scrub_secrets("code review notes\nInvoice 482913")
        assert "482913" in out

    def test_six_digits_without_a_keyword_are_kept(self):
        assert "482913" in redact("Order 482913 shipped")

    def test_code_after_a_colon_or_otp_label_is_redacted(self):
        assert "482913" not in redact("Login code: 482913")
        assert "482913" not in redact("OTP 482913")

    @pytest.mark.parametrize("text, number", [
        ("write code that counts from 1 to 100000", "100000"),
        ("my pin code 560001 is in Bangalore", "560001"),
        ("the barcode reads 012345", "012345"),
    ])
    def test_ordinary_requests_with_six_digits_stay_readable(self, text, number):
        assert number in redact(text)
