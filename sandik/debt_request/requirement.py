"""Borç talebi sayfaları ve API'si için yetki/kayıt dekoratörleri (`sandik/sandik/requirement.py` ile aynı kalıp).

Sitedeki kayıt dekoratörleri gibi (`member_required`, `sandik_rule_required` ...) sandığı kendileri yükler
(`@sandik_required`): hangi sırayla yazılırsa yazılsın `g.sandik` hazırdır. Giriş/üyelik/yetki kontrolü
`sandik/sandik/requirement.py`deki dekoratörlerdedir.
"""
from functools import wraps

from flask import abort, g

from sandik.debt_request import db
from sandik.sandik.requirement import sandik_required


def debt_request_enabled_required(func):
    """Özellik sandıkta kapalıysa 404. Üye tarafı için; yönetici sayfası özellik kapalıyken de açılır (ayarlar)."""
    @wraps(func)
    @sandik_required
    def decorated_view(*args, **kwargs):
        if not g.sandik.is_debt_request_enabled:
            abort(404, "Bu sandıkta borç talebi özelliği açık değil.")
        return func(*args, **kwargs)

    return decorated_view


def debt_request_required(of_member=False):
    """Adresteki `request_id`yi `g.debt_request`e yükler. Kayıt **sandık kapsamında** aranır (CLAUDE.md:
    "Kaynağa id ile erişen her yerde sandık kapsamı kontrol edilmelidir"); `of_member=True` ise yalnızca
    giriş yapmış üyenin (`g.member`) kendi talebi kabul edilir."""
    def debt_request_required_decorator(func):
        @wraps(func)
        @sandik_required
        def decorated_view(request_id, *args, **kwargs):
            debt_request = db.get_debt_request(id=request_id)
            if not debt_request or debt_request.sandik_ref != g.sandik:
                abort(404, "Borç talebi bulunamadı")
            if of_member and (not g.get("member") or debt_request.member_ref != g.member):
                abort(404, "Borç talebi bulunamadı")
            g.debt_request = debt_request
            return func(request_id=request_id, *args, **kwargs)

        return decorated_view

    return debt_request_required_decorator
