"""Borç talebi JSON uçları (`/api/sandik/<id>/borc-talebi/...`): üyenin "Borç iste" ekranı (sohbet ve form
görünümü) bunları çağırır.

İstek `forms.DebtRequestForm` ile okunur (alanlar elle okunmaz), kurallara uygunluğu `utils.check_request` söyler;
iki görünümün doğrulaması böylece tektir. CSRF uygulama genelindeki `CSRFProtect` ile `X-CSRFToken` başlığından
denetlenir; formun kendi `csrf_token` alanı JSON'da olmadığı için burada kapatılır (`meta={"csrf": False}`).
Yönetici işlemleri (üye adına talep, ver/reddet) form gönderen sayfalardır, `page.py`dedir; yöneticinin üye adına
talep girdiği sayfa seçilen üyenin limitini `yonetici/uye-durumu` ucundan okur.
"""
from dateutil.relativedelta import relativedelta
from flask import Blueprint, abort, flash, g, jsonify, request, url_for
from flask_login import current_user

from sandik.debt_request import notify, utils
from sandik.debt_request.exceptions import DebtRequestException
from sandik.debt_request.forms import DebtRequestForm, parse_amount_text
from sandik.debt_request.requirement import debt_request_enabled_required
from sandik.sandik import db as sandik_db
from sandik.sandik.requirement import sandik_authorization_required, to_be_member_of_sandik_required
from sandik.utils import rollback_and_reload

debt_request_api_bp = Blueprint('debt_request_api_bp', __name__)


def _json_error(message, status=400):
    return jsonify(result=False, msg=message), status


def _amount_json(sandik, amount):
    return {"value": str(amount), "text": sandik.amount_str(amount)} if amount is not None else None


def _request_form():
    return DebtRequestForm(meta={"csrf": False})


def _plan_response(sandik, info):
    """Borcun hisselere bölünüşü: `parts` (bölünmüyorsa tek parça), `uniform` (taksit bir kez mi seçilir),
    `max_installments` (yalnızca uniform ise), `split_text` (bölünüyorsa üyeye söylenecek cümle)."""
    plan = info.get("plan")
    return {"max_installments": info.get("max_installments"), "split_text": info.get("split_text", ""),
            "parts": utils.plan_json(sandik, plan) if plan else [],
            "uniform": utils.is_uniform(plan) if plan else True}


@debt_request_api_bp.route('borc-talebi/durum')
@to_be_member_of_sandik_required
def member_status_api(sandik_id):
    overview = utils.get_member_overview(g.member)
    sandik = g.sandik
    today = overview.pop("today")
    return jsonify(result=True, **{
        **overview,
        "max_amount": _amount_json(sandik, overview["max_amount"]),
        "overdue_amount": _amount_json(sandik, overview["overdue_amount"]),
        "today": today.isoformat(),
        "max_needed_date": (today + relativedelta(months=utils.MAX_NEEDED_MONTHS)).isoformat(),
    })


@debt_request_api_bp.route('borc-talebi/kontrol', methods=["POST"])
@to_be_member_of_sandik_required
@debt_request_enabled_required
def member_check_api(sandik_id):
    """Tutar kurallara uygun mu? Okunan tutar ("5.000 ₺") ve yapılabilecek en fazla taksit sayısı da döner."""
    form = _request_form()
    problems = form.validate_fields("amount")
    info = {}
    if not problems:
        problems, info = utils.check_request(g.member, amount=form.amount.data)
    return jsonify(result=not problems, problems=problems, amount=_amount_json(g.sandik, form.amount.data),
                   **_plan_response(g.sandik, info))


@debt_request_api_bp.route('borc-talebi/tahmin', methods=["POST"])
@to_be_member_of_sandik_required
@debt_request_enabled_required
def member_preview_api(sandik_id):
    """Göndermeden önce: talep edenler arasında kaçıncı olur, para istenen tarihte birikir mi?"""
    form = _request_form()
    problems = form.validate_fields("amount", "needed_date")
    info = {}
    if not problems:
        problems, info = utils.check_request(g.member, amount=form.amount.data)
        date_problem = utils.check_needed_date(form.needed_date.data)
        if date_problem:
            problems.append(date_problem)
    response = {"amount": _amount_json(g.sandik, form.amount.data), **_plan_response(g.sandik, info)}
    if problems:
        return jsonify(result=False, problems=problems, **response)
    return jsonify(result=True, needed_date=utils.date_text(form.needed_date.data), **response,
                   preview=utils.preview_for_member(g.member, amount=form.amount.data,
                                                    needed_date=form.needed_date.data))


@debt_request_api_bp.route('borc-talebi/gonder', methods=["POST"])
@to_be_member_of_sandik_required
@debt_request_enabled_required
def member_create_api(sandik_id):
    form = _request_form()
    if not form.validate():
        return _json_error(" ".join(e if e.endswith(".") else e + "." for e in form.get_all_errors()))
    try:
        debt_request = utils.create_request(
            member=g.member, amount=form.amount.data, needed_date=form.needed_date.data,
            number_of_installment=form.number_of_installment.data, note=(form.note.data or "").strip(),
            created_by=current_user, notify=notify.new_request, share_installments=form.share_installments_list(),
        )
    except ValueError as e:
        return _json_error(str(e))
    except DebtRequestException as e:
        rollback_and_reload()
        return _json_error(str(e))
    # Ekran gönderimden sonra "Borç taleplerim"e geçer; bildirim orada görünür
    flash("Talebiniz yöneticiye iletildi. Durumunu bu sayfadan takip edebilirsiniz.", "success")
    return jsonify(result=True, request=utils.describe_request_for_member(debt_request),
                   next_url=url_for("debt_request_page_bp.debt_requests_of_member_page", sandik_id=sandik_id))


@debt_request_api_bp.route('borc-talebi/yonetici/uye-durumu')
@sandik_authorization_required("write")
def manager_member_info_api(sandik_id):
    """Yönetici üye adına talep girerken: seçilen üyenin limiti, bekleyen talepleri, tutar verildiyse en fazla taksit.
    Üye **sandık kapsamında** aranır (başka sandığın üyesi 404)."""
    member_id = request.args.get("uye", type=int)
    member = sandik_db.get_member(id=member_id, sandik_ref=g.sandik) if member_id else None
    if not member or not member.is_active or not member.web_user_ref:
        abort(404, "Üye bulunamadı")
    amount = parse_amount_text(request.args.get("tutar"))
    info = utils.member_info_for_manager(member, amount=amount)
    sandik = g.sandik
    return jsonify(result=True, block_reason=info["block_reason"], waiting_count=info["waiting_count"],
                   max_amount=_amount_json(sandik, info["max_amount"]),
                   overdue_amount=_amount_json(sandik, info["overdue_amount"]) if info["overdue_amount"] else None,
                   amount=_amount_json(sandik, amount), **_plan_response(sandik, info))
