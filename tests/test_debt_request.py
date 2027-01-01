"""Borç talebi (`sandik/debt_request/utils.py`): kurallara uygunluk, sıra ve yöneticiye öneri."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from pony.orm import db_session, flush

from sandik.debt_request import db as dr_db, forms, utils
from sandik.debt_request.exceptions import DebtRequestIsNotWaiting, InvalidDebtRequest
from sandik.transaction import utils as transaction_utils
from sandik.utils import period as period_utils
from sandik.utils.db_models import DebtRequest, MoneyTransaction, SandikRule

from tests import factories

TODAY = date.today()
SOON = TODAY + timedelta(days=7)
LONG_AGO = TODAY - timedelta(days=400)


def setup_sandik(enabled=True):
    admin = factories.make_web_user()
    sandik = factories.make_sandik(created_by=admin, contribution_amount=Decimal("250"))
    factories.make_sandik_rule(sandik=sandik, created_by=admin, type=SandikRule.TYPE.MAX_AMOUNT_OF_DEBT,
                               value_formula="{hisse_toplam_aidat}*3")
    factories.make_sandik_rule(sandik=sandik, created_by=admin, type=SandikRule.TYPE.MAX_NUMBER_OF_INSTALLMENT,
                               value_formula="5", condition_formula="{borc-miktari}<2500", order=1)
    factories.make_sandik_rule(sandik=sandik, created_by=admin, type=SandikRule.TYPE.MAX_NUMBER_OF_INSTALLMENT,
                               value_formula="10", order=2)
    sandik.is_debt_request_enabled = enabled
    return admin, sandik


def add_member(sandik, admin, paid, opened=LONG_AGO):
    member = factories.make_member(sandik=sandik, created_by=admin, date_of_membership=opened)
    share = factories.make_share(member=member, created_by=admin, date_of_opening=opened)
    if paid:
        factories.pay_contribution_partially(share=share, term=period_utils.current_period(), paid_amount=paid,
                                             created_by=admin, contribution_amount=paid)
    flush()
    return member


@db_session
def test_feature_is_off_until_enabled():
    admin, sandik = setup_sandik(enabled=False)
    member = add_member(sandik, admin, paid=Decimal("1000"))

    problems, _ = utils.check_request(member, Decimal("500"), SOON, 5)
    assert problems == ["Bu sandıkta borç talebi özelliği açık değil."]


@db_session
def test_limit_and_installment_rules_are_checked():
    admin, sandik = setup_sandik()
    member = add_member(sandik, admin, paid=Decimal("1000"))  # limit 3.000

    problems, info = utils.check_request(member, Decimal("2000"), SOON, 5)
    assert problems == [] and info["max_amount"] == Decimal("3000") and info["max_installments"] == 5

    problems, _ = utils.check_request(member, Decimal("3500"), SOON, 5)
    assert any("en fazla" in p for p in problems)

    problems, _ = utils.check_request(member, Decimal("2000"), SOON, 6)
    assert any("en fazla 5 taksit" in p for p in problems)


@db_session
def test_new_member_waiting_period_is_a_rule_and_needed_date_is_checked():
    """"Yeni üye ilk N ay borç alamaz" ayrı bir ayar değil, `{uyelik_ay}` ile yazılmış borç limiti kuralıdır."""
    admin, sandik = setup_sandik()
    factories.make_sandik_rule(sandik=sandik, created_by=admin, type=SandikRule.TYPE.MAX_AMOUNT_OF_DEBT,
                               value_formula="0", condition_formula="{uyelik_ay}<3", order=0)
    new = add_member(sandik, admin, paid=Decimal("1000"), opened=TODAY - timedelta(days=40))
    old = add_member(sandik, admin, paid=Decimal("1000"))

    problems, _ = utils.check_request(new, Decimal("400"), SOON, 1)
    assert problems == [utils.NO_LIMIT_TEXT]
    assert utils.get_member_overview(new)["block_reason"] == utils.NO_LIMIT_TEXT
    assert utils.check_request(old, Decimal("400"), SOON, 1)[0] == []

    problems, _ = utils.check_request(old, Decimal("400"), TODAY - timedelta(days=1), 1)
    assert problems == ["Geçmiş bir tarih seçilemez."]
    problems, _ = utils.check_request(old, Decimal("400"), TODAY + timedelta(days=800), 1)
    assert any("En fazla 24 ay" in p for p in problems)


@db_session
def test_each_waiting_request_is_checked_against_the_limit_on_its_own():
    """Birden çok bekleyen talep olabilir ve her biri limite ayrı ayrı bakar (Muhammed istedi, PR #77): bekleyenlerin
    toplamı limiti geçebilir, çünkü üye her birinin tarihinde o limite ulaşmış olabilir."""
    admin, sandik = setup_sandik()
    member = add_member(sandik, admin, paid=Decimal("1000"))  # limit 3.000
    first = utils.create_request(member, Decimal("2500"), SOON, 5, created_by=member.web_user_ref)
    second = utils.create_request(member, Decimal("3000"), SOON, 5, created_by=member.web_user_ref)
    flush()

    overview = utils.get_member_overview(member)
    assert overview["waiting_count"] == 2
    assert [r["id"] for r in utils.get_member_requests(member)["waiting"]] == [first.id, second.id]
    assert overview["max_amount"] == Decimal("3000") and overview["block_reason"] is None
    # İkinci talebin sırası hesaplanırken ilki verilmiş sayılmaz: ikisi de sırada, ikisi de limitin içinde
    states = {i["request"]: i["state"] for i in utils.build_plan(sandik)["items"]}
    assert utils.ITEM_STATE.OVER_LIMIT not in states.values() and len(states) == 2
    problems, _ = utils.check_request(member, Decimal("3500"), SOON, 5)
    assert problems == ["Kurallara göre şu an en fazla 3.000 ₺ isteyebilirsiniz."]


@db_session
def test_request_over_a_lowered_limit_is_marked_in_the_plan():
    """Talep gönderildikten sonra limit düşerse limiti aşan talep "limit aşıldı" olur, diğeri etkilenmez."""
    admin, sandik = setup_sandik()
    member = add_member(sandik, admin, paid=Decimal("1000"))  # limit 3.000
    add_member(sandik, admin, paid=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("1000"))  # kasa 3.000
    first = utils.create_request(member, Decimal("2000"), SOON, 5, created_by=member.web_user_ref)
    second = utils.create_request(member, Decimal("1000"), SOON, 5, created_by=member.web_user_ref)
    flush()

    for rule in sandik.sandik_rules_set.filter(lambda r: r.type == SandikRule.TYPE.MAX_AMOUNT_OF_DEBT):
        rule.value_formula = "{hisse_toplam_aidat}*1.5"
    flush()
    items = {i["request"]: i for i in utils.build_plan(sandik)["items"]}
    assert items[first]["state"] == utils.ITEM_STATE.OVER_LIMIT and items[first]["limit"] == Decimal("1500")
    assert items[second]["state"] == utils.ITEM_STATE.READY


@pytest.mark.parametrize("text, expected", [
    ("5000", "5000"), ("5.000", "5000"), ("5.000,50", "5000.50"), ("1,5", "1.5"), ("1500.5", "1500.5"),
    ("1.500.000", "1500000"), (" 5 000 ₺ ", "5000"), ("5000.00", "5000.00"),
    ("beş bin", None), ("5a", None), ("", None), (None, None), ("1,5,0", None), ("-5", None),
])
def test_amount_text_is_read_the_turkish_way(text, expected):
    """"5.000" eskiden 5 diye okunuyordu (PR #77)."""
    value = forms.parse_amount_text(text)
    assert value == (Decimal(expected) if expected is not None else None)


@db_session
def test_queue_uses_official_priority_only_among_requesters():
    """Resmi sırada üstte olan ama talep etmeyen üye kimseyi bekletmez."""
    admin, sandik = setup_sandik()
    add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO)
    b = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO + timedelta(days=1))
    c = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO + timedelta(days=2))
    # Kasada 3.000 var. A talep etmiyor; önce C, sonra B ister.
    req_c = utils.create_request(c, Decimal("2000"), SOON, 5, created_by=c.web_user_ref)
    req_b = utils.create_request(b, Decimal("2000"), SOON, 5, created_by=b.web_user_ref)
    flush()

    plan = utils.build_plan(sandik)
    assert plan["cash"] == Decimal("3000")
    assert [i["request"] for i in plan["items"]] == [req_b, req_c]  # B resmi sırada önde
    assert plan["items"][0]["state"] == utils.ITEM_STATE.READY
    assert plan["items"][1]["state"] == utils.ITEM_STATE.WAITING_CASH
    assert plan["items"][1]["ahead_amount"] == Decimal("2000")
    assert [i["priority_number"] for i in plan["items"]] == [2, 3] and plan["priority_total"] == 3


@db_session
def test_smaller_request_cannot_jump_a_waiting_one():
    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO)
    b = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO + timedelta(days=1))
    # Kasa 2.000. A 3.000 ister (yetmez), B 1.000 ister: A'yı geçemez.
    utils.create_request(a, Decimal("3000"), SOON, 10, created_by=a.web_user_ref)
    req_b = utils.create_request(b, Decimal("1000"), SOON, 5, created_by=b.web_user_ref)
    flush()

    states = {i["request"]: i["state"] for i in utils.build_plan(sandik)["items"]}
    assert states[req_b] == utils.ITEM_STATE.WAITING_CASH


@db_session
def test_forecast_counts_future_contributions_and_installments():
    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"))  # aylık 250 aidat
    add_member(sandik, admin, paid=Decimal("1000"))
    utils.approve_request(utils.create_request(a, Decimal("1000"), SOON, 2, created_by=a.web_user_ref),
                          approved_by=admin)  # 2 x 500 taksit, gelecek aydan başlar
    flush()

    forecast = dict(utils.cash_forecast(sandik, months=4))
    p0, p1, p2, p3 = utils.forecast_periods(4)
    cash = sandik.get_final_status()  # 1.000
    # Bu ayın aidatları ödendi (factories ödenmiş aidat açar); sonraki aylarda 2 x 250 aidat + taksit
    assert forecast[p0] == cash
    assert forecast[p1] == cash + 500 + 500
    assert forecast[p2] == cash + 1000 + 1000
    assert forecast[p3] == cash + 1000 + 1000 + 500


@db_session
def test_estimate_tells_when_money_will_be_there():
    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO)
    b = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO + timedelta(days=1))
    # Kasa 2.000; her ay 500 aidat girer. A 2.000 alır (hazır), B 1.500 ister: 3 ay sonra birikir.
    req_a = utils.create_request(a, Decimal("2000"), SOON, 5, created_by=a.web_user_ref)
    req_b = utils.create_request(b, Decimal("1500"), SOON, 5, created_by=b.web_user_ref)
    flush()

    items = {i["request"]: i for i in utils.build_plan(sandik)["items"]}
    assert items[req_a]["estimate"]["kind"] == "now"
    estimate = items[req_b]["estimate"]
    assert estimate["kind"] == "period" and estimate["period"] == utils.forecast_periods(4)[3]
    assert estimate["on_time"] is False  # 1 hafta sonrasına istemişti

    # Hipotetik üçüncü talep: toplam 5.000 gerekir, 6 ay sonra birikir. Tahmin ay bazında olduğu için istenen gün
    # "bugün + N gün" değil aydan hesaplanır; yoksa sonuç testin ayın kaçında çalıştığına göre değişir.
    money_month, next_month = (date.fromisoformat(f"{p}-01") for p in utils.forecast_periods(8)[6:])
    late_ok = utils.preview_for_member(b, Decimal("1500"), next_month)
    assert late_ok["queue_number"] == 3 and late_ok["estimate"]["on_time"] is True
    same_month = utils.preview_for_member(b, Decimal("1500"), money_month)["estimate"]
    assert same_month["on_time"] is False and same_month["same_month"] is True


def test_money_due_in_the_needed_month_may_not_be_on_time():
    """Bir ayın ödemeleri ay sonuna kadar yapılabilir: "Aralık'ta birikir" 15 Aralık'a yetişir demek değildir."""
    forecast = [("2026-12", Decimal("1000")), ("2027-01", Decimal("2000"))]
    need, cash = Decimal("1500"), Decimal("500")

    mid_month = utils._estimate(need, cash, forecast, date(2027, 1, 15))
    assert mid_month["on_time"] is False and mid_month["same_month"] is True
    assert "yetişmeyebilir" in utils.estimate_line(mid_month, "15.01.2027")

    month_end = utils._estimate(need, cash, forecast, date(2027, 1, 31))
    assert month_end["on_time"] is True and month_end["same_month"] is False

    next_month = utils._estimate(need, cash, forecast, date(2027, 2, 1))
    assert next_month["on_time"] is True and next_month["same_month"] is False

    earlier = utils._estimate(need, cash, forecast, date(2026, 12, 31))
    assert earlier["on_time"] is False and earlier["same_month"] is False
    assert "sonra" in utils.estimate_line(earlier, "31.12.2026")


@db_session
def test_approve_writes_the_debt_and_closes_the_request():
    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("1000"))
    request = utils.create_request(a, Decimal("2000"), SOON, 4, created_by=a.web_user_ref)
    flush()

    money_transaction = utils.approve_request(request, approved_by=admin)
    flush()

    # "Verildi" ayrı bir durum değildir: talebi verildi yapan, bağlı para işlemidir (Muhammed istedi, PR #77)
    assert request.money_transaction_ref == money_transaction
    assert request.is_given() and not request.is_waiting() and request.status_str() == "Verildi"
    debts = list(a.get_unpaid_debts())
    assert len(debts) == 1 and debts[0].amount == Decimal("2000") and debts[0].number_of_installment == 4
    assert sandik.get_final_status() == Decimal("0")
    with pytest.raises(DebtRequestIsNotWaiting):
        utils.approve_request(request, approved_by=admin)

    # Para işlemi silinince (borç geri alındı) Pony bağı boşaltır, talep kendiliğinden yeniden bekler
    transaction_utils.remove_money_transaction(money_transaction, removed_by=admin)
    flush()
    assert request.money_transaction_ref is None and request.is_waiting()
    assert request in dr_db.get_waiting_requests_of_sandik(sandik)


@db_session
def test_a_money_transaction_meets_only_one_request():
    """Para işlemi ile talep birebirdir (PR #77 ikinci tur): aynı işlem ikinci bir talebe bağlanamaz."""
    from pony.orm.core import CacheIndexError

    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("1000"))
    first = utils.create_request(a, Decimal("1000"), SOON, 2, created_by=a.web_user_ref)
    second = utils.create_request(a, Decimal("1000"), SOON, 2, created_by=a.web_user_ref)
    flush()
    money_transaction = utils.approve_request(first, approved_by=admin)
    flush()
    assert money_transaction.debt_request_ref == first
    with pytest.raises(CacheIndexError):
        second.money_transaction_ref = money_transaction
        flush()


@db_session
def test_waiting_condition_is_one_method_in_queries_too():
    """`is_waiting()` sorgularda da kullanılır; sayılar ve listeler aynı tanıma bakar."""
    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("1000"))
    given = utils.create_request(a, Decimal("500"), SOON, 1, created_by=a.web_user_ref)
    rejected = utils.create_request(a, Decimal("500"), SOON, 1, created_by=a.web_user_ref)
    waiting = utils.create_request(a, Decimal("500"), SOON, 1, created_by=a.web_user_ref)
    flush()
    utils.approve_request(given, approved_by=admin)
    utils.reject_request(rejected, rejected_by=admin, reason="Kasa yok")
    flush()

    assert sandik.waiting_debt_requests_count() == 1
    assert list(dr_db.get_waiting_requests_of_member(a)) == [waiting]
    assert set(dr_db.get_resolved_requests_of_sandik(sandik)) == {given, rejected}
    requests = utils.get_member_requests(a)
    assert [r["id"] for r in requests["waiting"]] == [waiting.id] and requests["waiting"][0]["state_text"]
    assert {r["status_key"] for r in requests["resolved"]} == {"given", "rejected"}
    assert next(r for r in requests["resolved"] if r["id"] == rejected.id)["resolution_note"] == "Kasa yok"


@db_session
def test_member_view_hides_other_members():
    admin, sandik = setup_sandik()
    a = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO)
    b = add_member(sandik, admin, paid=Decimal("1000"), opened=LONG_AGO + timedelta(days=1))
    utils.create_request(a, Decimal("1500"), SOON, 5, created_by=a.web_user_ref)
    req_b = utils.create_request(b, Decimal("1500"), SOON, 5, created_by=b.web_user_ref)
    utils.approve_request(dr_db.get_waiting_requests_of_member(a).first(), approved_by=admin)
    flush()

    view = utils.describe_request_for_member(req_b)
    assert view["queue_number"] == 1 and view["ahead_count"] == 0
    assert view["state"] == utils.ITEM_STATE.WAITING_CASH  # kasada 500 kaldı
    assert "Üye" not in str(view)  # başka üyenin adı yok


def test_json_backup_keeps_the_request_transaction_link():
    """Birebir bağın sütunu talep tablosundadır: para işlemi yedekten geri yüklenirken bağ atlanır, talep yazılınca
    kurulur (`backup/db.py → EXCLUDED_RELATIONS`). Alan eski yedeklerde yoksa da geri yükleme çalışır."""
    import json

    from sandik.backup import utils as backup_utils
    from sandik.utils.db_models import MoneyTransaction

    with db_session:
        admin, sandik = setup_sandik()
        a = add_member(sandik, admin, paid=Decimal("1000"))
        add_member(sandik, admin, paid=Decimal("1000"))
        request = utils.create_request(a, Decimal("1000"), SOON, 2, created_by=a.web_user_ref)
        flush()
        money_transaction = utils.approve_request(request, approved_by=admin)
        flush()
        request_id, money_transaction_id = request.id, money_transaction.id
    with db_session:
        dumped = json.dumps(backup_utils.backup_database(), default=str)
    with db_session:
        backup_utils.restore_database(json.loads(dumped))
    with db_session:
        assert DebtRequest[request_id].money_transaction_ref.id == money_transaction_id
        assert MoneyTransaction[money_transaction_id].debt_request_ref.id == request_id

    old_backup = json.loads(dumped)
    for row in old_backup["MoneyTransaction"]:  # alan eklenmeden önce alınmış yedek
        row.pop("debt_request_ref")
    with db_session:
        backup_utils.restore_database(old_backup)
        assert DebtRequest[request_id].money_transaction_ref.id == money_transaction_id


@db_session
def test_this_months_payment_is_not_overdue():
    """Bu ayın ödenmemiş aidatı "vadesi geçmiş" değildir; geçen ayınki öyledir, işleme konmamış para düşülür
    (Muhammed fark etti, 2026-12: ayın ödemesini henüz yapmamış üyeye "vadesi geçmiş ödemeniz görünüyor" deniyordu)."""
    admin, sandik = setup_sandik()
    member = add_member(sandik, admin, paid=None)
    share = member.shares_set.select().first()
    factories.make_contribution(share=share, term=period_utils.current_period(), created_by=admin,
                                amount=Decimal("250"))
    flush()
    assert transaction_utils.sum_of_unpaid_and_due_payments(whose=member) == Decimal("250")
    assert utils.overdue_amount(member) == Decimal("0")
    assert utils.get_member_overview(member)["overdue_amount"] == Decimal("0")

    factories.make_contribution(share=share, term=period_utils.previous_period(), created_by=admin,
                                amount=Decimal("250"))
    flush()
    assert utils.overdue_amount(member) == Decimal("250")

    factories.make_money_transaction(member=member, amount=Decimal("100"), created_by=admin)
    flush()
    assert utils.overdue_amount(member) == Decimal("150")


def add_member_with_two_shares(sandik, admin, paid_per_share):
    member = factories.make_member(sandik=sandik, created_by=admin, date_of_membership=LONG_AGO)
    for _ in range(2):
        share = factories.make_share(member=member, created_by=admin, date_of_opening=LONG_AGO)
        factories.pay_contribution_partially(share=share, term=period_utils.current_period(),
                                             paid_amount=paid_per_share, created_by=admin,
                                             contribution_amount=paid_per_share)
    flush()
    return member


def setup_share_installment_rules():
    """Taksit kuralı: 1.000'e kadar 3, 3.000'e kadar 5, üstü 10 taksit. Borç limiti hisse başına aidatın 3 katı."""
    admin, sandik = setup_sandik()
    for rule in list(sandik.sandik_rules_set.filter(lambda r: r.type == SandikRule.TYPE.MAX_NUMBER_OF_INSTALLMENT)):
        rule.delete()
    for order, (value, condition) in enumerate([("3", "{borc-miktari}<=1000"), ("5", "{borc-miktari}<=3000"),
                                                ("10", "")], start=1):
        factories.make_sandik_rule(sandik=sandik, created_by=admin, type=SandikRule.TYPE.MAX_NUMBER_OF_INSTALLMENT,
                                   value_formula=value, condition_formula=condition, order=order)
    flush()
    return admin, sandik


@db_session
def test_installments_are_counted_per_share_not_on_the_total():
    """Borç hisselere bölünür, her parçanın taksit sınırı kendi tutarının kuralından gelir (kullanıcı fark etti,
    2026-12): 2 hisseli üyenin 6.000'lik talebi 2 x 3.000'dir, 3.000'in kuralı 5 taksittir; toplamın kuralı (10) değil.
    Sınırlar aynıysa taksit bir kez seçilir ve iki borca da uygulanır."""
    admin, sandik = setup_share_installment_rules()
    member = add_member_with_two_shares(sandik, admin, paid_per_share=Decimal("1000"))  # hisse başına limit 3.000
    add_member(sandik, admin, paid=Decimal("5000"))

    problems, info = utils.check_request(member, Decimal("6000"), SOON, 5)
    assert problems == [] and info["max_installments"] == 5 and info["installments"] == [5, 5]
    assert "2 ayrı borç" in info["split_text"] and "bir kez seçilir" in info["split_text"]
    problems, _ = utils.check_request(member, Decimal("6000"), SOON, 10)
    assert any("en fazla 5 taksit" in p for p in problems)

    request = utils.create_request(member, Decimal("6000"), SOON, 4, created_by=member.web_user_ref)
    flush()
    utils.approve_request(request, approved_by=admin)
    flush()
    assert sorted((d.amount, d.number_of_installment) for d in member.get_unpaid_debts()) == \
        [(Decimal("3000"), 4), (Decimal("3000"), 4)]

    # Tek hisseye sığan talep bölünmez, anlatım da yazılmaz
    problems, info = utils.check_request(add_member_with_two_shares(sandik, admin, Decimal("1000")),
                                         Decimal("2000"), SOON, 5)
    assert problems == [] and info["max_installments"] == 5 and info["split_text"] == ""


@db_session
def test_different_share_limits_are_chosen_one_by_one():
    """Parçaların taksit sınırı farklıysa üye her hisse için ayrı seçer (kullanıcı istedi, 2026-12); seçim talepte
    saklanır, onayda borçlar aynen yazılır."""
    admin, sandik = setup_share_installment_rules()
    member = add_member_with_two_shares(sandik, admin, paid_per_share=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("5000"))

    # 4.000 = 1. hisseden 3.000 (en fazla 5) + 2. hisseden 1.000 (en fazla 3)
    problems, info = utils.check_request(member, Decimal("4000"))
    assert problems == [] and info["max_installments"] is None
    assert [(p["amount"], p["max_installments"]) for p in info["plan"]] == [(Decimal("3000"), 5), (Decimal("1000"), 3)]
    assert "Her birinin taksit sayısı ayrı seçilir" in info["split_text"]

    problems, _ = utils.check_request(member, Decimal("4000"), SOON, 3)
    assert any("ayrı seçiniz" in p for p in problems)
    problems, _ = utils.check_request(member, Decimal("4000"), SOON, share_installments=[5, 4])
    assert any("1.000 ₺ için en fazla 3 taksit" in p for p in problems)

    request = utils.create_request(member, Decimal("4000"), SOON, None, created_by=member.web_user_ref,
                                   share_installments=[5, 2])
    flush()
    assert request.number_of_installment == 5
    assert utils.installments_text(request) == "1. hisseden 3.000 ₺ 5 taksit, 2. hisseden 1.000 ₺ 2 taksit"
    assert utils.installments_short(request) == "1. hisse 5, 2. hisse 2"
    utils.approve_request(request, approved_by=admin)
    flush()
    assert sorted((d.amount, d.number_of_installment) for d in member.get_unpaid_debts()) == \
        [(Decimal("1000"), 2), (Decimal("3000"), 5)]


@db_session
def test_split_request_is_refused_if_share_limits_changed():
    admin, sandik = setup_share_installment_rules()
    member = add_member_with_two_shares(sandik, admin, paid_per_share=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("5000"))
    request = utils.create_request(member, Decimal("4000"), SOON, None, created_by=member.web_user_ref,
                                   share_installments=[5, 3])
    flush()
    for rule in sandik.sandik_rules_set.filter(lambda r: r.type == SandikRule.TYPE.MAX_AMOUNT_OF_DEBT):
        rule.value_formula = "{hisse_toplam_aidat}*2"
    flush()
    item = utils.build_plan(sandik)["items"][0]
    assert item["state"] == utils.ITEM_STATE.NOT_APPROVABLE and "en fazla 2.000 ₺" in item["problem"]
    with pytest.raises(InvalidDebtRequest):
        utils.approve_request(request, approved_by=admin)


@db_session
def test_borrow_debt_split_is_unchanged():
    """Bölme ortak fonksiyona taşındı; yöneticinin taksit vermeden girdiği borç eskisi gibi her hissede payının en
    fazla taksitini alır."""
    admin, sandik = setup_share_installment_rules()
    member = add_member_with_two_shares(sandik, admin, paid_per_share=Decimal("1000"))
    add_member(sandik, admin, paid=Decimal("5000"))
    distribution = transaction_utils.get_debt_distribution(Decimal("4000"), member)
    assert [(d["amount"], d["number_of_installment"]) for d in distribution] == \
        [(Decimal("3000"), 5), (Decimal("1000"), 3)]
    transaction_utils.add_money_transaction(
        member=member, created_by=admin, use_untreated_amount=False, pay_future_payments=False,
        creation_type=MoneyTransaction.CREATION_TYPE.BY_MANUEL, type=MoneyTransaction.TYPE.EXPENSE, amount=Decimal("4000"), date=TODAY)
    flush()
    debts = sorted(member.get_unpaid_debts(), key=lambda d: d.amount)
    assert [(d.amount, d.number_of_installment) for d in debts] == [(Decimal("1000"), 3), (Decimal("3000"), 5)]


@db_session
def test_old_request_without_saved_parts_says_why_it_is_refused():
    """Bölünüş saklanmaya başlamadan önce gönderilmiş, tek hisseye sığmayan talep: "kural değişti" denmez."""
    admin, sandik = setup_share_installment_rules()
    add_member(sandik, admin, paid=Decimal("20000"))
    member = add_member_with_two_shares(sandik, admin, paid_per_share=Decimal("1000"))
    request = dr_db.create_debt_request(member=member, amount=Decimal("4000"), number_of_installment=5,
                                        needed_date=SOON, created_by=admin, note="")
    flush()
    later = utils.create_request(member, Decimal("1000"), SOON, 3, created_by=admin, by_manager=True)
    flush()
    plan = utils.build_plan(sandik)
    items = {i["request"]: i for i in plan["items"]}
    assert items[request]["state"] == utils.ITEM_STATE.NOT_APPROVABLE
    assert "tek hissesine sığmıyor" in items[request]["problem"]
    assert [i["request"] for i in plan["ready"]] == [later]  # onaylanamayan talep sırayı tutmaz
    assert "karşılanamıyor" in utils.get_member_requests(member)["waiting"][
        [r["id"] for r in utils.get_member_requests(member)["waiting"]].index(request.id)]["state_text"]
    with pytest.raises(InvalidDebtRequest) as e:
        utils.approve_request(request, approved_by=admin)
    assert "tek hissesine sığmıyor" in str(e.value) and "değişti" not in str(e.value)
    assert request.is_waiting()
