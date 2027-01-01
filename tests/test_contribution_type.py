"""Aidat türü: sabit aidatlı sandıkta aidatı sandık, diğerinde üye belirler (bkz. CLAUDE.md → "Aidat türü")."""
import re
import sqlite3
from decimal import Decimal

import pytest
from pony.orm import db_session, flush, select

from sandik.app import create_app
from sandik.auth import login_limit
from sandik.sandik import utils
from sandik.utils import migrations
from sandik.utils import period as period_utils
from sandik.utils.db_models import Contribution, Log, Member, Sandik, SandikRule

from tests import factories

BASE_URL = "https://localhost"
FIXED, BY_MEMBER = Sandik.CONTRIBUTION_TYPE.FIXED, Sandik.CONTRIBUTION_TYPE.BY_MEMBER


def _sandik(contribution_type, amounts=(), sandik_amount="100"):
    manager = factories.make_web_user(name="Sandık", surname="Yöneticisi")
    sandik = factories.make_sandik(created_by=manager, contribution_type=contribution_type,
                                   contribution_amount=Decimal(sandik_amount))
    factories.make_sandik_rule(sandik=sandik, created_by=manager, type=SandikRule.TYPE.MAX_NUMBER_OF_SHARE,
                               value_formula="5")
    for amount in amounts:
        member = factories.make_member(sandik=sandik, created_by=manager, contribution_amount=Decimal(amount))
        factories.make_share(member=member, created_by=manager)
    flush()
    return manager, sandik


def _amounts(sandik):
    return sorted(m.contribution_amount for m in sandik.members_set)


# --- İş kuralları ------------------------------------------------------------------------------

@db_session
def test_updating_a_fixed_sandik_updates_active_members_only():
    manager, sandik = _sandik(FIXED, ["100", "100", "80"])
    left = Member.get(contribution_amount=Decimal("80"))
    left.is_active = False
    flush()
    utils.update_contribution(sandik=sandik, updated_by=manager, contribution_type=FIXED,
                              contribution_amount=Decimal(150))
    assert sandik.contribution_amount == 150
    assert _amounts(sandik) == [80, 150, 150]


def test_updating_the_fixed_amount_asks_when_it_starts(app):
    browser, sid, _, _ = _world(app, FIXED, ("100", "100", "100"))
    this_month, last_month = period_utils.current_period(), period_utils.previous_period()
    with db_session:
        manager = Sandik[sid].members_set.select().first().web_user_ref
        unpaid, partly, paid = [m.shares_set.select().first() for m in Sandik[sid].members_set.select().order_by(Member.id)]
        factories.make_contribution(share=unpaid, term=last_month, created_by=manager)
        factories.make_contribution(share=unpaid, term=this_month, created_by=manager)
        factories.pay_contribution_partially(partly, this_month, Decimal(40), manager)
        factories.pay_contribution_partially(paid, this_month, Decimal(100), manager)

    def contributions():
        with db_session:
            return sorted((c.term, c.amount, c.is_fully_paid) for c in Contribution.select())

    url = f"/sandik/{sid}/aidati-guncelle"
    browser.get(url)
    before = contributions()
    assert browser.post(url, contribution_type="1", contribution_amount="120",
                        update_contributions_of_this_month="").status_code == 302
    assert contributions() == before  # gelecek aydan itibaren

    assert browser.post(url, contribution_type="1", contribution_amount="150",
                        update_contributions_of_this_month="true").status_code == 302
    assert contributions() == [(last_month, 100, False)] + [(this_month, 150, False)] * 3
    with db_session:
        assert _amounts(Sandik[sid]) == [150, 150, 150]
        assert select(log for log in Log if log.type == Log.TYPE.CONTRIBUTION.UPDATE).count() == 3


@db_session
def test_lowering_this_month_returns_the_overpaid_part():
    manager, sandik = _sandik(FIXED, ["100", "100", "100"])
    shares = [m.shares_set.select().first() for m in sandik.members_set.select().order_by(Member.id)]
    term = period_utils.current_period()
    paid, mt = factories.pay_contribution_partially(shares[0], term, Decimal(70), manager)
    second = factories.make_money_transaction(member=shares[0].member_ref, amount=Decimal(30), created_by=manager)
    factories.make_sub_receipt(second, Decimal(30), manager, contribution_ref=paid)
    partly, _ = factories.pay_contribution_partially(shares[1], term, Decimal(40), manager)
    closed, _ = factories.pay_contribution_partially(shares[2], term, Decimal(100), manager)
    flush()
    utils.remove_share_from_member(share=shares[2], removed_by=manager)
    balances = [s.member_ref.get_balance() for s in shares]

    utils.update_contribution(sandik=sandik, updated_by=manager, contribution_type=FIXED,
                              contribution_amount=Decimal(60), update_contributions_of_this_month=True)
    flush()
    assert (paid.amount, paid.is_fully_paid, paid.get_paid_amount()) == (60, True, 60)
    assert (mt.get_undistributed_amount(), second.get_undistributed_amount()) == (10, 30)
    assert not mt.is_fully_distributed and not second.is_fully_distributed
    assert (partly.amount, partly.is_fully_paid, partly.get_paid_amount()) == (60, False, 40)
    assert closed.amount == 100  # kapatılmış hissenin aidatı iade edilmişti
    assert [s.member_ref.get_balance() for s in shares] == balances


@pytest.mark.parametrize("contribution_type", [FIXED, BY_MEMBER])
def test_sandik_info_page_never_changes_the_contribution(app, contribution_type):
    browser, sid, _, _ = _world(app, contribution_type, ("100", "100"))
    url = f"/sandik/{sid}/guncelle"
    assert 'name="contribution_amount"' not in browser.get(url)
    assert browser.post(url, name="Yeni ad", detail="", contribution_amount="999",
                        contribution_type="1").status_code == 302
    with db_session:
        sandik = Sandik[sid]
        assert sandik.name == "Yeni ad" and sandik.contribution_type == contribution_type
        assert sandik.contribution_amount == 100 and _amounts(sandik) == [100, 100]


@db_session
def test_switching_to_fixed_equalizes_members_but_not_existing_contributions():
    manager, sandik = _sandik(BY_MEMBER, ["100", "250", "300"])
    member = Member.get(contribution_amount=Decimal("250"))
    contribution = factories.make_contribution(share=member.shares_set.select().first(),
                                               term=period_utils.current_period(), created_by=manager)
    flush()
    updates_before = select(log for log in Log if log.type == Log.TYPE.MEMBER.UPDATE).count()

    utils.update_contribution(sandik=sandik, contribution_type=FIXED, updated_by=manager,
                              contribution_amount=Decimal("300"))
    flush()
    assert sandik.is_contribution_fixed() and _amounts(sandik) == [300, 300, 300]
    assert contribution.amount == 250
    # Yalnızca değişen iki üye için, eski tutarı da taşıyan kayıt
    logs = select(log for log in Log if log.type == Log.TYPE.MEMBER.UPDATE)[:]
    assert len(logs) - updates_before == 2 and any("250" in log.detail for log in logs)


@db_session
def test_switching_to_by_member_changes_no_amount():
    manager, sandik = _sandik(FIXED, ["100", "100"])
    utils.update_contribution(sandik=sandik, contribution_type=BY_MEMBER, updated_by=manager)
    assert not sandik.is_contribution_fixed() and _amounts(sandik) == [100, 100]


@db_session
def test_new_member_amount_depends_on_the_type():
    manager, fixed = _sandik(FIXED)
    member = utils.confirm_membership_application(sandik=fixed, web_user=factories.make_web_user(),
                                                  confirmed_by=manager, contribution_amount=Decimal("5"))
    assert member.contribution_amount == 100
    manager, by_member = _sandik(BY_MEMBER)
    member = utils.confirm_membership_application(sandik=by_member, web_user=factories.make_web_user(),
                                                  confirmed_by=manager, contribution_amount=Decimal("70"))
    assert member.contribution_amount == 70


# --- Var olan veriler --------------------------------------------------------------------------

def test_migration_classifies_existing_sandiks_without_changing_amounts(tmp_path):
    path = str(tmp_path / "eski.sqlite")
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE "Sandik" ("id" INTEGER PRIMARY KEY, "contribution_amount" DECIMAL(12, 2) NOT NULL)')
    con.execute('CREATE TABLE "Member" ("id" INTEGER PRIMARY KEY, "sandik_ref" INTEGER NOT NULL, '
                '"contribution_amount" DECIMAL(12, 2) NOT NULL, "is_active" BOOLEAN NOT NULL)')
    con.executemany('INSERT INTO "Sandik" VALUES (?, ?)', [(1, 100), (2, 100), (3, 100), (4, 0), (5, 50)])
    members = [(1, 1, 100, 1), (2, 1, 100, 1),  # hepsi aynı -> sabit
               (3, 2, 100, 1), (4, 2, 250, 1),  # farklı -> üyeye göre
               (5, 3, 100, 1), (6, 3, 80, 0),  # farklı olan ayrılmış -> sabit
               (7, 4, 0, 1)]  # aidatsız sandık -> üyeye göre; 5: üyesi yok -> sabit
    con.executemany('INSERT INTO "Member" VALUES (?, ?, ?, ?)', members)
    con.commit()
    con.close()

    migrations.run_migrations(provider="sqlite", params={"filename": path})

    con = sqlite3.connect(path)
    assert dict(con.execute('SELECT "id", "contribution_type" FROM "Sandik"')) == {
        1: FIXED, 2: BY_MEMBER, 3: FIXED, 4: BY_MEMBER, 5: FIXED}
    assert con.execute('SELECT "id", "sandik_ref", "contribution_amount", "is_active" FROM "Member"').fetchall() \
        == members
    con.close()


# --- Sayfalar ----------------------------------------------------------------------------------

@pytest.fixture
def app():
    flask_app = create_app()
    flask_app.config.update(TESTING=True, SECRET_KEY="test")
    flask_app.secret_key = "test"
    login_limit.reset()
    return flask_app


class Browser:
    def __init__(self, app, web_user_id):
        self.client = app.test_client()
        with self.client.session_transaction(base_url=BASE_URL) as session:
            session["_user_id"] = str(web_user_id)
            session["_fresh"] = True

    def get(self, url):
        response = self.client.get(url, base_url=BASE_URL)
        assert response.status_code == 200, response.status_code
        self.page = response.get_data(as_text=True)
        self.token = re.search(r'<meta name="csrf-token" content="([^"]+)"', self.page).group(1)
        return self.page

    def post(self, url, **data):
        return self.client.post(url, data=dict(data, csrf_token=self.token), base_url=BASE_URL,
                                headers={"Referer": f"{BASE_URL}/ana-sayfa"})


def _world(app, contribution_type, amounts=("100", "100")):
    with db_session:
        manager, sandik = _sandik(contribution_type, amounts)
        member = sandik.members_set.select().first()
        applicant = factories.make_web_user(name="Başvuran", surname="Kişi")
        sandik.applicant_web_users_set.add(applicant)
        flush()
        return Browser(app, manager.id), sandik.id, member.id, applicant.id


def test_create_page_for_both_types(app):
    with db_session:
        user = factories.make_web_user()
        flush()
        browser = Browser(app, user.id)
    browser.get("/sandik/olustur")
    common = dict(type="1", currency="1")
    assert browser.post("/sandik/olustur", name="Sabit", contribution_type="1", contribution_amount="120",
                        **common).status_code == 302
    assert browser.post("/sandik/olustur", name="Değişen", contribution_type="2", **common).status_code == 302
    for data in (dict(contribution_type="1"), dict(contribution_type="1", contribution_amount="0"), dict()):
        assert browser.post("/sandik/olustur", name="Hatalı", **data, **common).status_code == 200
    with db_session:
        assert {(s.name, s.contribution_type, s.contribution_amount) for s in Sandik.select()} == {
            ("Sabit", FIXED, Decimal(120)), ("Değişen", BY_MEMBER, Decimal(0))}


def test_fixed_sandik_ignores_a_posted_member_amount(app):
    browser, sid, mid, applicant = _world(app, FIXED)
    url = f"/sandik/{sid}/uye-{mid}/guncelle"
    page = browser.get(url)
    assert re.search(r'<input[^>]*disabled[^>]*name="contribution_amount"[^>]*value="100"', page)
    with db_session:
        email = Member[mid].web_user_ref.email_address
        joined = Member[mid].date_of_membership.isoformat()
    assert browser.post(url, email_address=email, date_of_membership=joined, detail="x",
                        contribution_amount="999").status_code == 302
    assert browser.post(f"/sandik/{sid}/uye-ekle", web_user=applicant, date_of_membership=joined, detail="",
                        number_of_share="1", contribution_amount="999").status_code == 302
    with db_session:
        assert Member[mid].detail == "x" and _amounts(Sandik[sid]) == [100, 100, 100]


def test_by_member_sandik_edits_and_adds_with_own_amount(app):
    browser, sid, mid, applicant = _world(app, BY_MEMBER, ("100", "250"))
    page = browser.get(f"/sandik/{sid}/guncelle")
    assert 'name="contribution_amount"' not in page
    browser.get(f"/sandik/{sid}/uye-{mid}/guncelle")
    with db_session:
        email = Member[mid].web_user_ref.email_address
        joined = Member[mid].date_of_membership.isoformat()
    assert browser.post(f"/sandik/{sid}/uye-{mid}/guncelle", email_address=email, date_of_membership=joined, detail="",
                        contribution_amount="130").status_code == 302
    assert browser.post(f"/sandik/{sid}/uye-ekle", web_user=applicant, date_of_membership=joined, detail="",
                        number_of_share="1").status_code == 200  # aidat zorunlu
    assert browser.post(f"/sandik/{sid}/uye-ekle", web_user=applicant, date_of_membership=joined, detail="",
                        number_of_share="1", contribution_amount="70").status_code == 302
    with db_session:
        assert Member[mid].contribution_amount == 130 and 70 in _amounts(Sandik[sid])


def test_membership_approval(app):
    browser, sid, _, applicant = _world(app, FIXED)
    browser.get(f"/sandik/{sid}/uyelik-basvurulari")
    assert f"basvuru-onayla/{applicant}/aidat" not in browser.page
    browser.post(f"/sandik/{sid}/basvuru-onayla/{applicant}")
    with db_session:
        assert _amounts(Sandik[sid]) == [100, 100, 100]

    browser, sid, _, applicant = _world(app, BY_MEMBER)
    url = f"/sandik/{sid}/basvuru-onayla/{applicant}/aidat"
    assert url in browser.get(f"/sandik/{sid}/uyelik-basvurulari") and url in browser.get(f"/sandik/{sid}/detay")
    # Eski bir sayfadaki doğrudan onay düğmesi üyeyi eklemez, aidat sayfasına götürür
    assert browser.post(f"/sandik/{sid}/basvuru-onayla/{applicant}").headers["Location"].endswith(url)
    browser.get(url)
    assert browser.post(url).status_code == 200
    with db_session:
        assert len(_amounts(Sandik[sid])) == 2
    assert browser.post(url, contribution_amount="70").status_code == 302
    with db_session:
        sandik = Sandik[sid]
        assert _amounts(sandik) == [70, 100, 100] and sandik.applicant_web_users_set.is_empty()
        contributions = select(c for c in Contribution if c.share_ref.member_ref.contribution_amount == 70)[:]
        assert contributions and all(c.amount == 70 for c in contributions)
    assert browser.post(url, contribution_amount="70").status_code == 302  # başvuru artık yok


def test_approval_is_rolled_back_without_a_share_rule(app):
    browser, sid, _, applicant = _world(app, BY_MEMBER)
    with db_session:
        Sandik[sid].sandik_rules_set.clear()
    url = f"/sandik/{sid}/basvuru-onayla/{applicant}/aidat"
    browser.get(url)
    response = browser.post(url, contribution_amount="70")
    assert response.status_code == 200 and "kural" in response.get_data(as_text=True)
    with db_session:
        assert len(_amounts(Sandik[sid])) == 2 and not Sandik[sid].applicant_web_users_set.is_empty()


def test_contribution_page_switches_the_type(app):
    browser, sid, mid, _ = _world(app, BY_MEMBER, ("100", "250", "250"))
    url = f"/sandik/{sid}/aidati-guncelle"
    page = browser.get(url)
    assert 'value="250"' in page  # en çok kullanılan aidat önerilir
    assert browser.post(url, contribution_type="1").status_code == 200  # tutar zorunlu
    assert browser.post(url, contribution_type="1", contribution_amount="1.5").status_code == 200
    with db_session:
        assert _amounts(Sandik[sid]) == [100, 250, 250]
    form = dict(contribution_type="1", contribution_amount="200")
    assert browser.post(url, **form).status_code == 302
    with db_session:
        assert Sandik[sid].is_contribution_fixed() and _amounts(Sandik[sid]) == [200, 200, 200]

    browser.get(url)
    assert browser.post(url, contribution_type="2").status_code == 302
    with db_session:
        assert not Sandik[sid].is_contribution_fixed() and _amounts(Sandik[sid]) == [200, 200, 200]
        outsider = Browser(app, Member[mid].web_user_ref.id)
    outsider.get("/ana-sayfa")
    assert outsider.post(url, **form).status_code in (302, 403)
    with db_session:
        assert not Sandik[sid].is_contribution_fixed()
