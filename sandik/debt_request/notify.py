"""Borç talebi bildirimleri: site bildirimi (`general_db.create_notification`).

Ayrıca e-posta gönderilmez: alıcı "Site bildirimleri e-postayla da gelsin" tercihini açtıysa bildirimin e-postası
`create_notification` içinde **e-posta kuyruğuna** yazılır (bkz. CLAUDE.md "Site bildirimlerinin e-postası"). İlk
sürüm yöneticiye ayrıca kendi e-postasını gönderiyordu; Muhammed istedi (PR #77): aynı olay iki e-posta olmasın.
"""
from flask import url_for

from sandik.debt_request.utils import installments_text
from sandik.general import db as general_db
from sandik.utils.db_models import DebtRequest


def managers_of(sandik):
    """Sandıkta işlem girme yetkisi olan (yönetici ya da yazma yetkili) kullanıcılar."""
    users = set()
    for authority in sandik.sandik_authority_types_set:
        if authority.is_admin or authority.can_write:
            users.update(authority.web_users_set)
    return sorted(users, key=lambda u: u.id)


def new_request(request: DebtRequest):
    """Yöneticilere yeni talep bildirimi; talebi giren kişiye (üye ya da üye adına giren yönetici) gitmez.

    Talebi yönetici üye adına girdiyse üyeye de "adınıza talep girildi" bildirimi gider: talebi "Borç taleplerim"de
    görür, isterse iptal eder. Özellik üyelere kapalıysa üyeye bildirim gitmez (yönetici talepleri kendi takibi için
    giriyordur, üye "Borç taleplerim"i göremez).
    """
    sandik = request.sandik_ref
    member_web_user = request.member_ref.web_user_ref
    member_name = member_web_user.name_surname
    creator = request.created_by_ref
    by_manager = creator != member_web_user
    details = (f"{sandik.amount_str(request.amount)} ({installments_text(request)}, "
               f"{request.needed_date:%d.%m.%Y} tarihine)")
    title = f"Yeni borç talebi: {member_name}"
    if by_manager:
        text = f"{creator.name_surname}, {member_name} adına {sandik.name} sandığına {details} borç talebi girdi."
    else:
        text = f"{member_name}, {sandik.name} sandığından {details} borç istedi."
    url = url_for("debt_request_page_bp.debt_requests_page", sandik_id=sandik.id)
    for manager in managers_of(sandik):
        if manager != creator:
            general_db.create_notification(to_web_user=manager, title=title, text=text, url=url)
    if by_manager and sandik.is_debt_request_enabled:
        general_db.create_notification(
            to_web_user=member_web_user, title="Adınıza borç talebi girildi",
            text=f"{creator.name_surname}, {sandik.name} sandığında adınıza {details} borç talebi girdi. "
                 f"Talebi “Borç taleplerim” sayfasında görebilir, isterseniz iptal edebilirsiniz.",
            url=url_for("debt_request_page_bp.debt_requests_of_member_page", sandik_id=sandik.id))


def resolved(request: DebtRequest):
    sandik = request.sandik_ref
    web_user = request.member_ref.web_user_ref
    if not web_user or not sandik.is_debt_request_enabled:  # özellik kapalıyken üye talepleri görmez
        return
    if request.is_given():
        title = "Borç talebiniz karşılandı"
        text = (f"{sandik.name}: {sandik.amount_str(request.amount)} borç hesabınıza gönderildi ve sandığa "
                f"{installments_text(request)} olarak işlendi.")
    else:
        title = "Borç talebiniz reddedildi"
        text = f"{sandik.name}: {sandik.amount_str(request.amount)} borç talebiniz reddedildi."
        if request.resolution_note:
            text += f" Not: {request.resolution_note}"
    general_db.create_notification(to_web_user=web_user, title=title, text=text,
                                   url=url_for("debt_request_page_bp.debt_requests_of_member_page", sandik_id=sandik.id))
