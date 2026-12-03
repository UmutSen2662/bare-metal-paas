import database


def test_upsert_assigns_a_token_on_insert(make_app):
    database.upsert_app(make_app(port=None, deploy_token=None))

    stored = database.get_app_by_name("demo")
    assert stored is not None
    assert stored.deploy_token


def test_upsert_preserves_port_and_token_when_omitted(make_app):
    database.upsert_app(make_app(port=8123, deploy_token="secret"))

    database.upsert_app(make_app(port=None, deploy_token=None, domain="new.example.com"))

    stored = database.get_app_by_name("demo")
    assert stored is not None
    assert stored.port == 8123
    assert stored.deploy_token == "secret"
    assert stored.domain == "new.example.com"


def test_lookup_by_domain_and_token(make_app):
    database.upsert_app(make_app(port=8123, deploy_token="abc"))

    by_domain = database.get_app_by_domain("demo.example.com")
    by_token = database.get_app_by_token("abc")
    assert by_domain is not None and by_domain.name == "demo"
    assert by_token is not None and by_token.name == "demo"
    assert database.get_app_by_domain("missing.example.com") is None
    assert database.get_app_by_token("missing") is None


def test_settings_round_trip():
    assert database.get_setting("base_domain") is None

    database.set_setting("base_domain", "paas.example.com")
    assert database.get_setting("base_domain") == "paas.example.com"

    database.set_setting("base_domain", "new.example.com")
    assert database.get_setting("base_domain") == "new.example.com"
