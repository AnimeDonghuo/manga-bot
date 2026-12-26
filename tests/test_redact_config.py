import pytest

from config import ConfigError, Settings
from redact import redact

TOKEN = "123456789:AAFakeTokenForTestingOnly_abcdefghijk"


def test_redacts_bot_token_mongo_uri_and_proxy_password():
    text = (f"error at https://api.telegram.org/bot{TOKEN}/getMe "
            "uri mongodb+srv://user:s3cret@cluster.example.net/db "
            "proxy socks5://alice:hunter2@10.0.0.1:1080 password=abc123")
    out = redact(text)
    for leaked in (TOKEN, "s3cret", "hunter2", "abc123", "alice:"):
        assert leaked not in out
    assert "<redacted-mongo-uri>" in out


def test_redacts_explicit_secrets():
    assert "topsecretvalue" not in redact("value topsecretvalue here", ("topsecretvalue",))


def test_settings_require_env_and_never_default_secrets():
    with pytest.raises(ConfigError) as exc:
        Settings.from_env({})
    assert "TELEGRAM_BOT_TOKEN" in str(exc.value)


def test_settings_from_env_and_owner_must_be_int():
    env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHANNEL_ID": "-100123", "OWNER_USER_ID": "42",
           "MONGODB_URI": "mongodb://x", "MONGODB_DB": "d", "PORT": "9000"}
    s = Settings.from_env(env)
    assert s.owner_user_id == 42 and s.port == 9000 and s.api_id is None
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "OWNER_USER_ID": "abc"})


def test_settings_repr_hides_secrets():
    s = Settings.from_env({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHANNEL_ID": "-1", "OWNER_USER_ID": "1",
                           "MONGODB_URI": "mongodb://u:pw@h", "MONGODB_DB": "d"})
    assert TOKEN not in repr(s) and "pw@h" not in repr(s)


def test_weibo_cookie_env_accepted_and_secret():
    cookie = "SUB=_2A25loginvalue; SUBP=003xyz; _T_WM=abc"
    s = Settings.from_env({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHANNEL_ID": "-1", "OWNER_USER_ID": "1",
                           "MONGODB_URI": "mongodb://x", "MONGODB_DB": "d", "WEIBO_COOKIE": cookie})
    assert s.weibo_cookie == cookie
    assert cookie in s.secrets            # log redaction covers it
    assert "loginvalue" not in repr(s)    # repr=False field


def test_weibo_cookie_without_sub_is_rejected_at_startup():
    with pytest.raises(ConfigError) as exc:
        Settings.from_env({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHANNEL_ID": "-1", "OWNER_USER_ID": "1",
                           "MONGODB_URI": "mongodb://x", "MONGODB_DB": "d", "WEIBO_COOKIE": "FOO=bar"})
    assert "WEIBO_COOKIE" in str(exc.value) and "SUB=" in str(exc.value)


def test_redact_hides_weibo_sub_cookie_values():
    out = redact("Cookie: SUB=_2A25secretvalue; SUBP=003xyz; XSRF-TOKEN=tok123; other=keep")
    assert "_2A25secretvalue" not in out and "003xyz" not in out and "tok123" not in out
    assert "other=keep" in out
