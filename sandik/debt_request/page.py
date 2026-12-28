"""Borç talebi sayfaları.

Üye tarafı iki sayfadır (sitedeki liste / ekleme ayrımı gibi): "Borç taleplerim" (`/sandik/<id>/u-borc-talepleri`)
bekleyen ve sonuçlanmış talepleri sunucuda çizer, iptal de oradan yapılır; "Borç iste" (`/sandik/<id>/borc-iste`)
yalnızca yeni talep içindir: sohbet olarak açılır, düğmeyle form görünümüne geçilir. İki görünüm de `api.py`deki aynı
JSON uçlarını ve aynı doğrulamayı kullanır; formda tahmin alanlar değiştikçe canlı güncellenir.
Yönetici tarafı (`/sandik/<id>/borc-talepleri`) bekleyen talepleri ve kasaya göre öneriyi gösterir; yönetici
üye adına da talep girebilir (`/sandik/<id>/borc-talepleri/ekle`). Özellik sandık
ayarlarından (`Sandık bilgilerini güncelle`) açılıp kapatılır.
"""
from datetime import date

from dateutil.relativedelta import relativedelta
from flask import Blueprint, flash, g, redirect, render_template, request, url_for
from flask_login import current_user
from pony.orm import desc

from sandik.debt_request import db, forms, notify, utils
from sandik.debt_request.exceptions import DebtRequestException
from sandik.debt_request.requirement import debt_request_required
from sandik.sandik import db as sandik_db
from sandik.sandik.requirement import sandik_authorization_required, to_be_member_of_sandik_required
from sandik.utils import LayoutPI, rollback_and_reload
from sandik.utils.exceptions import Sandikv2Exception
from sandik.utils.forms import FormPI

debt_request_page_bp = Blueprint('debt_request_page_bp', __name__, template_folder='templates')


"""
######################################################################################################################
#################################################  Üye  ##############################################################
######################################################################################################################
"""


@debt_request_page_bp.route('u-borc-talepleri')
@to_be_member_of_sandik_required
def debt_requests_of_member_page(sandik_id):
    """Üyenin talepleri: bekleyenler (sıra, tahmin, iptal) ve sonuçlanmışlar. Talep açma ayrı sayfadır."""
    # Özellik kapalıyken üye talepleri görmez (yönetici onları kendi takibi için girmiş olabilir)
    g.requests = (utils.get_member_requests(g.member) if g.sandik.is_debt_request_enabled
                  else {"waiting": [], "resolved": []})
    return render_template("debt_request/debt_requests_of_member_page.html",
                           page_info=LayoutPI(title="Borç taleplerim", active_dropdown="member-debt-request"))


@debt_request_page_bp.route('u-borc-talepleri/<int:request_id>/iptal', methods=["POST"])
@to_be_member_of_sandik_required
@debt_request_required(of_member=True)
def cancel_debt_request_page(sandik_id, request_id):
    try:
        utils.cancel_request(g.debt_request, cancelled_by=current_user)
        flash("Talebiniz iptal edildi.", "info")
    except DebtRequestException as e:
        rollback_and_reload()
        flash(str(e), "danger")
    return redirect(url_for("debt_request_page_bp.debt_requests_of_member_page", sandik_id=sandik_id))


@debt_request_page_bp.route('borc-iste')
@to_be_member_of_sandik_required
def create_debt_request_page(sandik_id):
    """Sohbet olarak açılır, düğmeyle form görünümüne geçilir; ikisi de `api.py`deki aynı uçlara gönderir.
    Gönderilen talep "Borç taleplerim"de görünür; bu sayfa yalnızca bekleyen talep sayısını söyler."""
    today = date.today()
    form = forms.DebtRequestForm()
    form.needed_date.render_kw = {"min": today.isoformat(),
                                  "max": (today + relativedelta(months=utils.MAX_NEEDED_MONTHS)).isoformat()}
    form.needed_date.data = today
    form.number_of_installment.data = 1
    g.form = form
    g.waiting_count = db.get_waiting_requests_of_member(g.member).count() if g.sandik.is_debt_request_enabled else 0
    return render_template("debt_request/create_debt_request_page.html",
                           page_info=LayoutPI(title="Borç iste", active_dropdown="member-debt-request"))


"""
######################################################################################################################
###########################################  Yönetici: talepler  #####################################################
######################################################################################################################
"""


@debt_request_page_bp.route('borc-talepleri')
@sandik_authorization_required("read")
def debt_requests_page(sandik_id):
    g.plan = utils.build_plan(g.sandik)
    g.history = db.get_resolved_requests_of_sandik(g.sandik).order_by(lambda r: desc(r.resolved_time))[:30]
    g.can_write = current_user.has_permission(sandik=g.sandik, permission="write")
    g.ITEM_STATE = utils.ITEM_STATE
    g.installments_text = utils.installments_text
    g.installments_short = utils.installments_short
    g.reject_forms = {
        item["request"].id: forms.RejectDebtRequestForm(
            request_id=item["request"].id,
            f_action=url_for("debt_request_page_bp.reject_page", sandik_id=sandik_id,
                             request_id=item["request"].id))
        for item in g.plan["items"]
    }
    return render_template("debt_request/debt_requests_page.html",
                           page_info=LayoutPI(title="Borç talepleri", active_dropdown="management-debt-requests"))


def _back_to_list(sandik_id):
    return redirect(url_for("debt_request_page_bp.debt_requests_page", sandik_id=sandik_id))


@debt_request_page_bp.route('borc-talepleri/ekle', methods=["GET", "POST"])
@sandik_authorization_required("write")
def create_debt_request_by_manager_page(sandik_id):
    """Yönetici üye adına talep girer (telefonla, yüz yüze istenen borç da sıraya girsin diye). Kurallar üyenin
    kendi gönderdiği taleple aynıdır (`utils.check_request`); talebi kimin girdiğini `created_by_ref` gösterir.
    Özellik üyelere kapalıyken de açılır: yönetici üyelerin taleplerini kendisi takip etmek için kullanabilir; o
    zaman üyeler talepleri görmez ve bildirim almaz (`notify`)."""
    today = date.today()
    form = forms.ManagerDebtRequestForm(sandik=g.sandik)
    form.needed_date.render_kw = {"min": today.isoformat(),
                                  "max": (today + relativedelta(months=utils.MAX_NEEDED_MONTHS)).isoformat()}
    if form.validate_on_submit():
        member = sandik_db.get_member(id=int(form.member.data), sandik_ref=g.sandik)
        if not member or not member.is_active or not member.web_user_ref:
            form.member.errors.append("Üye bulunamadı.")
        else:
            try:
                utils.create_request(
                    member=member, amount=form.amount.data, needed_date=form.needed_date.data,
                    number_of_installment=form.number_of_installment.data, note=(form.note.data or "").strip(),
                    created_by=current_user, notify=notify.new_request, by_manager=True,
                    share_installments=form.share_installments_list(),
                )
                flash(f"{member.web_user_ref.name_surname} adına {g.sandik.amount_str(form.amount.data)} borç talebi "
                      f"eklendi" + ("; üyeye bildirim gönderildi." if g.sandik.is_debt_request_enabled else "."),
                      "success")
                return _back_to_list(sandik_id)
            except ValueError as e:
                form.number_of_installment.errors.append(str(e))
            except DebtRequestException as e:
                rollback_and_reload()
                # Bildirim (flash) değil form hatası: ortak kabukta bildirimler hem üstte hem formda iki kez çıkıyor
                form.amount.errors.append(str(e))
    elif not form.is_submitted():
        form.needed_date.data = today
        form.number_of_installment.data = 1
        member_id = request.args.get("uye", type=int)
        if member_id and str(member_id) in dict(form.member.choices):
            form.member.data = str(member_id)
    return render_template("debt_request/create_debt_request_by_manager_page.html",
                           page_info=FormPI(title="Üye adına borç talebi", form=form,
                                            active_dropdown="management-debt-requests"))


@debt_request_page_bp.route('borc-talepleri/<int:request_id>/ver', methods=["POST"])
@sandik_authorization_required("write")
@debt_request_required()
def approve_page(sandik_id, request_id):
    debt_request = g.debt_request
    name = debt_request.member_ref.web_user_ref.name_surname
    amount_str = g.sandik.amount_str(debt_request.amount)
    try:
        utils.approve_request(debt_request, approved_by=current_user, notify=notify.resolved)
        flash(f"{name} için {amount_str} borç sandığa işlendi.", "success")
    except Sandikv2Exception as e:  # talep beklemede değil, limit/kasa/taksit kuralı aşıldı vb.
        rollback_and_reload()
        flash(str(e), "danger")
    return _back_to_list(sandik_id)


@debt_request_page_bp.route('borc-talepleri/<int:request_id>/reddet', methods=["POST"])
@sandik_authorization_required("write")
@debt_request_required()
def reject_page(sandik_id, request_id):
    form = forms.RejectDebtRequestForm(request_id=request_id)
    if not form.validate_on_submit():
        for error in form.get_all_errors():
            flash(error, "danger")
        return _back_to_list(sandik_id)
    try:
        utils.reject_request(g.debt_request, rejected_by=current_user, reason=(form.reason.data or "").strip(),
                             notify=notify.resolved)
        flash("Talep reddedildi.", "info")
    except DebtRequestException as e:
        rollback_and_reload()
        flash(str(e), "danger")
    return _back_to_list(sandik_id)
