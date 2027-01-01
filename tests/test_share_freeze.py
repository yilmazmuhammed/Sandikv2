"""Hisse dondurma: aidat 0 olur, yeni borç alınamaz (bkz. CLAUDE.md → "Hisse dondurma")."""
from decimal import Decimal

import pytest
from pony.orm import db_session, flush

from sandik.debt_request import utils as debt_request_utils
from sandik.general import utils as general_utils
from sandik.sandik import utils
from sandik.transaction import db as transaction_db, utils as transaction_utils
from sandik.transaction.exceptions import MaximumDebtAmountExceeded
from sandik.utils import period as period_utils, reminder, sandik_preferences
from sandik.utils.db_models import Contribution, MoneyTransaction, SandikRule, Share, SubReceipt

from tests import factories
from tests.test_contribution_type import BASE_URL, FIXED, Browser, _sandik, app  # noqa: F401

THIS_MONTH, LAST_MONTH = period_utils.current_period(), period_utils.previous_period()


def _share(**kwargs):
    manager, sandik = _sandik(FIXED, ["100"], **kwargs)
    share = sandik.members_set.select().first().shares_set.select().first()
    return manager, sandik, share


def _amounts(share):
    return {c.term: (c.amount, c.is_fully_paid) for c in share.contributions_set}


@db_session
def test_freezing_zeroes_this_month_and_keeps_the_past():
    manager, sandik, share = _share()
    factories.make_contribution(share=share, term=LAST_MONTH, created_by=manager)
    _, mt = factories.pay_contribution_partially(share, THIS_MONTH, Decimal(40), manager)
    utils.freeze_share(share=share, frozen_by=manager)
    flush()
    assert _amounts(share) == {LAST_MONTH: (100, False), THIS_MONTH: (0, True)}
    assert mt.get_undistributed_amount() == 40 and not mt.is_fully_distributed

    utils.unfreeze_share(share=share, unfrozen_by=manager)
    assert _amounts(share) == {LAST_MONTH: (100, False), THIS_MONTH: (100, False)}


@db_session
def test_a_paid_month_is_not_touched():
    manager, sandik, share = _share()
    factories.pay_contribution_partially(share, THIS_MONTH, Decimal(100), manager)
    utils.freeze_share(share=share, frozen_by=manager)
    assert _amounts(share) == {THIS_MONTH: (100, True)}
    utils.unfreeze_share(share=share, unfrozen_by=manager)
    assert _amounts(share) == {THIS_MONTH: (100, True)}


@db_session
def test_nightly_job_creates_paid_zero_contributions_that_never_take_money():
    manager, sandik, share = _share()
    utils.freeze_share(share=share, frozen_by=manager)
    for _ in range(2):
        transaction_utils.create_due_contributions_for_sandik(sandik=sandik, created_by=manager)
    assert _amounts(share) == {THIS_MONTH: (0, True)}

    mt = factories.make_money_transaction(member=share.member_ref, amount=Decimal(50), created_by=manager)
    transaction_utils.add_revenue_transactions(money_transaction=mt, pay_future_payments=True, created_by=manager)
    assert SubReceipt.select().count() == 0 and mt.get_undistributed_amount() == 50


@db_session
def test_changing_the_fixed_amount_this_month_skips_the_frozen_share():
    manager, sandik, share = _share()
    other = factories.make_share(member=share.member_ref, created_by=manager)
    utils.freeze_share(share=share, frozen_by=manager)
    transaction_utils.create_due_contributions_for_sandik(sandik=sandik, created_by=manager)
    utils.update_contribution(sandik=sandik, contribution_type=FIXED, updated_by=manager,
                              contribution_amount=Decimal(150), update_contributions_of_this_month=True)
    assert _amounts(share) == {THIS_MONTH: (0, True)} and _amounts(other) == {THIS_MONTH: (150, False)}
    # Eski aidat eklerken ayın tutarı aranır; 0 ikinci bir tutar sayılmaz
    assert transaction_db.get_contribution_periods_with_amounts(
        sandik=sandik, first_period=THIS_MONTH, last_period=THIS_MONTH) == {THIS_MONTH: [150]}


@db_session
def test_forecasts_leave_the_frozen_share_out():
    manager, sandik, share = _share()
    factories.make_share(member=share.member_ref, created_by=manager)
    utils.freeze_share(share=share, frozen_by=manager)
    flush()
    term = period_utils.next_period()
    assert general_utils._future_contribution_amounts(member=share.member_ref, periods=[term]) == {term: 100}
    assert debt_request_utils.monthly_inflows(sandik, [term]) == {term: 100}
    rows = reminder._projected_contribution_rows(member=share.member_ref, term=term, show_share=True)
    assert [row["share"] for row in rows] == ["2. hisse"]


@db_session
def test_no_new_debt_from_a_frozen_share_but_existing_debt_is_paid():
    manager, sandik, share = _share()
    factories.make_sandik_rule(sandik=sandik, created_by=manager, type=SandikRule.TYPE.MAX_AMOUNT_OF_DEBT,
                               value_formula="1000")
    factories.make_sandik_rule(sandik=sandik, created_by=manager, type=SandikRule.TYPE.MAX_NUMBER_OF_INSTALLMENT,
                               value_formula="5")
    factories.make_money_transaction(member=share.member_ref, amount=Decimal(5000), created_by=manager)
    debt = factories.make_debt(share=share, amount=Decimal(300), created_by=manager, number_of_installment=3)
    utils.freeze_share(share=share, frozen_by=manager)
    flush()
    member = share.member_ref
    assert sandik_preferences.remaining_debt_balance(sandik=sandik, whose=share) == 0
    assert share.max_amount_can_borrow() == member.max_amount_can_borrow() == 0
    with pytest.raises(MaximumDebtAmountExceeded):
        transaction_utils.validate_money_transaction_for_expense(
            mt_type=MoneyTransaction.TYPE.EXPENSE, use_untreated_amount=False, whose=member, amount=Decimal(100))

    other = factories.make_share(member=member, created_by=manager)
    flush()
    assert member.max_amount_can_borrow() == 1000
    assert [p["share"] for p in debt_request_utils.installment_plan(member, Decimal(500))] == [other]

    mt = MoneyTransaction.get(amount=Decimal(5000))
    transaction_utils.add_revenue_transactions(money_transaction=mt, pay_future_payments=True, created_by=manager)
    assert debt.get_unpaid_amount() == 0


def test_freeze_and_unfreeze_from_the_member_page(app):  # noqa: F811
    with db_session:
        manager, sandik, share = _share()
        transaction_utils.create_due_contributions_for_sandik(sandik=sandik, created_by=manager)
        stranger = factories.make_web_user()
        flush()
        sid, mid, share_id = sandik.id, share.member_ref.id, share.id
        browser, other = Browser(app, manager.id), Browser(app, stranger.id)
    url = f"/sandik/{sid}/uye-{mid}/hisse-{share_id}"
    summary = f"/sandik/{sid}/uye-{mid}/ozet"

    page = browser.get(summary)
    assert f"{url}/dondur" in page and "Donduruldu" not in page
    other.get("/banka-hesaplarim")
    assert other.post(f"{url}/dondur").status_code == 403
    assert browser.client.get(f"{url}/dondur", base_url=BASE_URL).status_code == 405

    assert browser.post(f"{url}/dondur").status_code == 302
    page = browser.get(summary)
    assert f"{url}/coz" in page and "Donduruldu" in page
    with db_session:
        assert Share[share_id].is_frozen and _amounts(Share[share_id]) == {THIS_MONTH: (0, True)}

    assert browser.post(f"{url}/coz").status_code == 302
    with db_session:
        assert not Share[share_id].is_frozen and _amounts(Share[share_id]) == {THIS_MONTH: (100, False)}
        Share[share_id].is_active = False
    assert browser.post(f"{url}/dondur").status_code == 404
