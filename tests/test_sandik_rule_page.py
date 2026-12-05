"""Kural ekleme/düzenleme sayfası (`sandik/page.py` → `add_sandik_rule_page`, `edit_sandik_rule_page`)."""
import pytest
from pony.orm import db_session, flush

from sandik.app import create_app
from sandik.utils.db_models import SandikRule, Log

from tests import factories


@pytest.fixture
def app():
    flask_app = create_app()
    flask_app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SECRET_KEY="test")
    flask_app.secret_key = "test"
    return flask_app


def _setup():
    with db_session:
        manager = factories.make_web_user()
        sandik = factories.make_sandik(created_by=manager)
        factories.make_member_with_share(sandik=sandik, web_user=manager, created_by=manager)
        rule = factories.make_sandik_rule(sandik=sandik, created_by=manager, type=SandikRule.TYPE.MAX_AMOUNT_OF_DEBT,
                                          value_formula="{hisse_toplam_aidat}*3")
        flush()
        return manager.id, sandik.id, rule.id


def _client(app, web_user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(web_user_id)
        session["_fresh"] = True
    return client


def test_add_page_preselects_type_from_url_and_lists_existing_rules(app):
    manager_id, sandik_id, _ = _setup()
    client = _client(app, manager_id)

    html = client.get(f"/sandik/{sandik_id}/sandik-kurali-ekle?type={SandikRule.TYPE.MAX_AMOUNT_OF_DEBT}").get_data(as_text=True)

    assert f'name="type" value="{SandikRule.TYPE.MAX_AMOUNT_OF_DEBT}" checked' in html
    assert "{hisse_toplam_aidat}*3" in html  # sıralama önizlemesindeki mevcut kural


def test_add_rule(app):
    manager_id, sandik_id, _ = _setup()
    client = _client(app, manager_id)

    response = client.post(f"/sandik/{sandik_id}/sandik-kurali-ekle", data={
        "type": str(SandikRule.TYPE.MAX_AMOUNT_OF_DEBT), "condition_formula": "{uyelik_ay}<3", "value_formula": "0",
    })

    assert response.status_code == 302
    with db_session:
        rules = SandikRule.select(lambda r: r.sandik_ref.id == sandik_id).order_by(SandikRule.order)[:]
        assert [(r.condition_formula, r.value_formula, r.order) for r in rules] == [
            ("", "{hisse_toplam_aidat}*3", 1), ("{uyelik_ay}<3", "0", 2)]


def test_edit_rule_changes_formulas_but_not_type_or_order(app):
    manager_id, sandik_id, rule_id = _setup()
    client = _client(app, manager_id)

    page = client.get(f"/sandik/{sandik_id}/sk-{rule_id}/duzenle").get_data(as_text=True)
    assert 'value="{hisse_toplam_aidat}*3"' in page

    response = client.post(f"/sandik/{sandik_id}/sk-{rule_id}/duzenle", data={
        "type": str(SandikRule.TYPE.MAX_NUMBER_OF_SHARE), "condition_formula": "{uyelik_ay}>=6",
        "value_formula": "{hisse_toplam_aidat}*2",
    })

    assert response.status_code == 302
    with db_session:
        rule = SandikRule[rule_id]
        assert (rule.type, rule.order) == (SandikRule.TYPE.MAX_AMOUNT_OF_DEBT, 1)
        assert (rule.condition_formula, rule.value_formula) == ("{uyelik_ay}>=6", "{hisse_toplam_aidat}*2")
        assert Log.select(lambda l: l.type == Log.TYPE.SANDIK_RULE.UPDATE).count() == 1


def test_edit_rejects_variable_of_other_type(app):
    manager_id, sandik_id, rule_id = _setup()
    client = _client(app, manager_id)

    response = client.post(f"/sandik/{sandik_id}/sk-{rule_id}/duzenle", data={
        "type": str(SandikRule.TYPE.MAX_AMOUNT_OF_DEBT), "condition_formula": "", "value_formula": "{borc-miktari}",
    })

    assert response.status_code == 200
    assert "kuralında kullanılamaz" in response.get_data(as_text=True)
    with db_session:
        assert SandikRule[rule_id].value_formula == "{hisse_toplam_aidat}*3"


def test_edit_rule_of_other_sandik_is_404(app):
    manager_id, sandik_id, _ = _setup()
    _, _, other_rule_id = _setup()
    client = _client(app, manager_id)

    assert client.get(f"/sandik/{sandik_id}/sk-{other_rule_id}/duzenle").status_code == 404
