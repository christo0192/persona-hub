"""Connection-string parsing, the project-ref guard, error masking and env files."""

from __future__ import annotations

import pytest

import deploylib
from deploylib import ToolError

REF = "abcdefghij0123456789"
OTHER = "zyxwvutsrq9876543210"


@pytest.mark.parametrize(
    "password",
    ["plain", "p@ss", "p:ss", "p/ss", "a@b:c/d", "@@::", "pa?ss", "pa#ss", "ends@", ":starts", "x/y@z:1/2?w"],
)
def test_password_with_special_characters_is_kept_whole(password):
    db = deploylib.parse_db_url(f"postgresql://postgres.{REF}:{password}@aws-0-xx.pooler.supabase.com:6543/postgres")
    assert db.user == f"postgres.{REF}"
    assert db.password == password
    assert db.host == "aws-0-xx.pooler.supabase.com"
    assert db.port == 6543
    assert db.dbname == "postgres"
    assert db.sslmode == "require"


def test_defaults_query_and_ipv6():
    db = deploylib.parse_db_url("postgres://u:pw@db.example.test")
    assert (db.port, db.dbname, db.sslmode) == (5432, "postgres", "require")
    db = deploylib.parse_db_url("postgresql://u:pw@[::1]:5433/x?sslmode=disable&application_name=a")
    assert (db.host, db.port, db.dbname, db.sslmode, db.is_local) == ("::1", 5433, "x", "disable", True)
    assert deploylib.parse_db_url("postgresql://u@127.0.0.1/x").sslmode == "prefer"
    assert deploylib.parse_db_url("postgresql://u@127.0.0.1/x").connect_kwargs().get("password") is None


@pytest.mark.parametrize(
    "url",
    [
        "mysql://u:secret-pw@h/x",
        "postgresql://h-without-user/x",
        "postgresql://u:secret-pw@h:notaport/x",
        "postgresql://u:secret-pw@h:99999/x",
        "postgresql://u:secret-pw@h/x?sslmode=sometimes",
        "postgresql://:secret-pw@h/x",
    ],
)
def test_bad_urls_are_refused_without_echoing_them(url):
    with pytest.raises(ToolError) as e:
        deploylib.parse_db_url(url)
    assert "secret-pw" not in str(e.value)
    assert url not in str(e.value)


def test_refs_named_by_pooler_user_and_direct_host():
    pooler = deploylib.parse_db_url(f"postgresql://postgres.{REF}:pw@aws-0-xx.pooler.supabase.com:5432/postgres")
    direct = deploylib.parse_db_url(f"postgresql://postgres:pw@db.{REF}.supabase.co:5432/postgres")
    assert deploylib.refs_named(pooler) == {REF}
    assert deploylib.refs_named(direct) == {REF}
    deploylib.check_project_ref(pooler, REF)
    deploylib.check_project_ref(direct, REF)


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://postgres.{OTHER}:pw@aws-0-xx.pooler.supabase.com:5432/postgres",
        f"postgresql://postgres:pw@db.{OTHER}.supabase.co:5432/postgres",
        f"postgresql://postgres.{OTHER}:pw@db.{REF}.supabase.co:5432/postgres",  # two different refs
        "postgresql://postgres:pw@127.0.0.1:5432/postgres",
        f"postgresql://postgres:{REF}@somewhere.example.test/postgres",  # a ref in the password does not count
        f"postgresql://postgres:pw@{REF}.example.test/postgres",  # not a supabase.co host
    ],
)
def test_ref_guard_refuses_other_or_missing_project(url):
    with pytest.raises(ToolError, match="REFUSED"):
        deploylib.check_project_ref(deploylib.parse_db_url(url), REF)


@pytest.mark.parametrize("ref", ["", "short", REF.upper(), REF + "x", "abcdefghij012345678-"])
def test_ref_guard_needs_a_valid_expected_ref(ref):
    db = deploylib.parse_db_url(f"postgresql://postgres:pw@db.{REF}.supabase.co/postgres")
    with pytest.raises(ToolError, match="20-character"):
        deploylib.check_project_ref(db, ref)


def test_local_guard():
    deploylib.check_local(deploylib.parse_db_url("postgresql://u@localhost/x"))
    with pytest.raises(ToolError, match="REFUSED"):
        deploylib.check_local(deploylib.parse_db_url(f"postgresql://u:pw@db.{REF}.supabase.co/x"))


def test_mask_hides_secrets_urls_password_settings_and_tokens():
    text = ("connection to postgresql://postgres:hunter2@db.x/y failed: password=hunter2 "
            "token sbp_0123456789abcdef Authorization: Bearer abc.def.ghi and p@ss:w/rd")
    out = deploylib.mask(text, ["sbp_0123456789abcdef", "p@ss:w/rd"])
    for leaked in ("hunter2", "sbp_0123456789abcdef", "abc.def.ghi", "p@ss:w/rd", "postgresql://"):
        assert leaked not in out
    assert deploylib.HIDDEN in out
    assert len(deploylib.mask("x" * 1000, [])) == 300


def test_describe_error_keeps_type_and_masked_first_line_only():
    e = RuntimeError("could not connect with password s3cr3t-value\nDETAIL: postgresql://u:s3cr3t-value@h/x")
    out = deploylib.describe_error(e, ["s3cr3t-value"])
    assert out.startswith("RuntimeError: ")
    assert "s3cr3t-value" not in out
    assert "DETAIL" not in out
    assert deploylib.describe_error(ValueError(), []) == "ValueError"


def test_secret_values_include_the_url_password():
    env = {"SUPABASE_DB_URL": "postgresql://u:pw-in-url@h/x", "SUPABASE_ACCESS_TOKEN": "sbp_tok",
           "SUPABASE_PROJECT_REF": REF}
    values = deploylib.secret_values(env, ["extra-secret"])
    assert "pw-in-url" in values and "sbp_tok" in values and "extra-secret" in values
    assert REF not in values


def test_load_env_and_set_env_values(tmp_path):
    p = tmp_path / ".env.deploy"
    p.write_bytes("﻿# comment\nA=1\nB = 'two words'\n\nC=\"x=y\"\nNOEQUALS\nA=dup\n".encode())
    env = deploylib.load_env(p)
    assert env == {"A": "dup", "B": "two words", "C": "x=y"}
    deploylib.set_env_values(p, {"A": "new", "D": "4"})
    text = p.read_text(encoding="utf-8")
    assert "\r" not in text
    assert text.count("A=") == 1 and "A=new" in text and "D=4" in text and "# comment" in text
    assert deploylib.load_env(p)["B"] == "two words"
    with pytest.raises(ToolError, match="cannot read"):
        deploylib.load_env(tmp_path / "missing.env")


def test_require_names_missing_keys_only():
    with pytest.raises(ToolError) as e:
        deploylib.require({"A": "1", "B": ""}, "A", "B", "C")
    assert str(e.value) == "missing in the env file: B, C"
