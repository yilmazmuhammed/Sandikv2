"""Borç talebi iş mantığı: kurallara uygunluk, bekleme sırası, yöneticiye öneri ve kasa tahmini.

Sıra mantığı (kullanıcıyla konuşularak belirlendi, 2026-12):

* Talep geldiği anda değerlendirilir; "ayın şu günleri talep toplanır" diye bir pencere yoktur.
* Borç türü (planlı/acil) yoktur; bütün talepler aynı sıraya girer.
* Resmi borç sırası (`sandik/utils.py -> get_borrowing_priority`) **yalnızca talep edenler arasında** önceliği
  belirler. Talep etmeyen üye hesaba katılmaz ve yeri değişmez (kurallar: "Sırası gelen üye borç almak
  istemiyorsa bir sonraki kişi alabilir; sırası geldiği halde almayanın sırası değişmez").
* Talepler sırayla karşılanır: sıradakine kasa yetmiyorsa **arkasındakiler onu geçemez** (geçebilseydi büyük
  tutarlı talep hiç karşılanmazdı).
* Kasa yetiyorsa bile borç sandığa yönetici onaylayınca işlenir; bu modül yalnızca öneri üretir.

Kasa tahmini (`cash_forecast`): bugünkü kasa + önümüzdeki aylarda **vadesi gelecek** aidat ve taksitler (herkes
zamanında öderse). Vadesi geçmiş ödenmemiş borçlar, onaylanacak yeni borçların taksitleri ve hisse değişiklikleri
hesaba katılmaz; ay bazındadır. Sıradaki her talep için "kasada şimdi var" ya da "kasada tahminen hangi ay
birikir" bulunur ve üyenin istediği tarihle karşılaştırılır.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from dateutil.relativedelta import relativedelta
from pony.orm import select

from sandik.debt_request import db
from sandik.debt_request.exceptions import DebtRequestIsNotWaiting, InvalidDebtRequest
from sandik.sandik.exceptions import NoValidRuleFound
from sandik.transaction import db as transaction_db, utils as transaction_utils
from sandik.utils import period as period_utils, sandik_preferences
from sandik.utils.db_models import DebtRequest, Installment, MoneyTransaction

FORECAST_MONTHS = 36  # tahmin ufku
MAX_NEEDED_MONTHS = 24  # "ne zamana lazım" en fazla bu kadar ileri olabilir


class ITEM_STATE:
    READY = "ready"  # kasa yetiyor, yönetici verebilir
    WAITING_CASH = "waiting_cash"  # kasa yetmiyor / önündeki talep bekliyor
    OVER_LIMIT = "over_limit"  # talep edildikten sonra üyenin limiti düştü, yönetici bakmalı
    NOT_APPROVABLE = "not_approvable"  # hisse limiti/taksit kuralı değişti ya da bölünüş kayıtlı değil: onay reddedilir

    strings = {READY: "Verilebilir", WAITING_CASH: "Para bekliyor", OVER_LIMIT: "Limit aşıldı",
               NOT_APPROVABLE: "Onaylanamaz"}


def member_limit(member):
    """Kurallara göre üyenin bugün isteyebileceği en yüksek tutar (kasadan bağımsız)."""
    return member.max_amount_can_borrow(dont_care_sandik_status=True)


def installment_plan(member, amount):
    """Borç verilince hisselere nasıl bölünür ve her hissenin parçası en fazla kaç taksit olabilir?

    `[{"share", "share_order", "amount", "max_installments"}, ...]`. Borç, yöneticinin elle verdiği borçta olduğu gibi
    hisselere bölünür (`transaction_utils.split_debt_over_shares`) ve her parçanın taksit sınırı **kendi tutarına**
    göre kuraldan gelir; toplam tutara göre değil (kullanıcı fark etti, 2026-12: 2 hisseli üyenin talebine toplamın
    taksit sayısı veriliyordu, oysa borç hisse hisse ayrı borçlar olarak yazılır). Hisse limiti kasadan bağımsızdır
    (talep kasa beklerken de gönderilir). Tutar hisselerin limitlerini aşıyorsa `None`.
    """
    sandik = member.sandik_ref
    shares = [(share, max(Decimal(0), sandik_preferences.remaining_debt_balance(sandik=sandik, whose=share)))
              for share in member.get_active_shares()]
    if amount > sum((limit for _, limit in shares), Decimal(0)):
        return None
    return [{"share": share, "share_order": share.share_order_of_member, "amount": part_amount,
             "max_installments": sandik_preferences.max_number_of_installment(sandik=sandik, amount=part_amount)}
            for share, part_amount in transaction_utils.split_debt_over_shares(amount, shares)]


def is_uniform(plan):
    """Parçaların taksit sınırı aynı mı? Aynıysa taksit sayısı bir kez seçilir ve bütün parçalara uygulanır; farklıysa
    üye her hisse için ayrı seçer (kullanıcı istedi, 2026-12)."""
    return len({part["max_installments"] for part in plan}) == 1


def plan_json(sandik, plan):
    """Ekran için: `[{"share_order", "amount": {value, text}, "max_installments"}, ...]`."""
    return [{"share_order": part["share_order"], "max_installments": part["max_installments"],
             "amount": {"value": str(part["amount"]), "text": sandik.amount_str(part["amount"])}} for part in plan]


def resolve_installments(sandik, plan, number_of_installment=None, share_installments=None, by_manager=False):
    """Seçilen taksitleri parçalara dağıtır: `(parça başına taksit listesi ya da None, sorunlar)`.

    `share_installments` parça sırasıyla (planın sırası) her hissenin taksitidir; `number_of_installment` tek sayıdır
    ve yalnızca parçaların sınırı aynıyken kabul edilir. İkisi de yoksa `None` (sohbette taksit henüz sorulmadı).
    """
    if share_installments:
        if len(share_installments) != len(plan):
            return None, ["Borcun hisselere bölünüşü değişti; taksitleri yeniden seçiniz."]
        problems = []
        for part, n in zip(plan, share_installments):
            if n < 1:
                problems.append("Taksit sayısı en az 1 olmalı.")
            elif n > part["max_installments"]:
                problems.append(f"{part['share_order']}. hisseden {sandik.amount_str(part['amount'])} için en fazla "
                                f"{part['max_installments']} taksit yapılabilir.")
        return (None if problems else list(share_installments)), problems
    if number_of_installment is None:
        return None, []
    if not is_uniform(plan):
        return None, ["Borç hisselere bölünüyor ve hisselerin taksit sınırı farklı; her hisse için taksit sayısını "
                      "ayrı seçiniz."]
    limit = plan[0]["max_installments"]
    if number_of_installment < 1:
        return None, ["Taksit sayısı en az 1 olmalı."]
    if number_of_installment > limit:
        amount = sum((part["amount"] for part in plan), Decimal(0))
        return None, [f"{sandik.amount_str(amount)} için en fazla {limit} taksit yapılabilir."]
    return [number_of_installment] * len(plan), []


def split_text(sandik, plan, by_manager=False):
    """Borç birden çok hisseye bölünüyorsa üyeye açıkça söylenir; tek hisseyse boş."""
    if not plan or len(plan) < 2:
        return ""
    whose = "Bu tutar üyenin tek hissesine sığmıyor" if by_manager else "Bu tutar tek hissenize sığmıyor"
    parts = ", ".join(f"{p['share_order']}. hisseden {sandik.amount_str(p['amount'])} "
                      f"(en fazla {p['max_installments']} taksit)" for p in plan)
    text = f"{whose}; {len(plan)} ayrı borç olarak yazılır: {parts}."
    if is_uniform(plan):
        text += " Taksit sayısı bir kez seçilir, hepsine uygulanır."
    else:
        text += " Her birinin taksit sayısı ayrı seçilir."
    return text


def installments_text(request):
    """Talebin taksitleri: "5 taksit" ya da hisselere bölündüyse "1. hisseden 3.000 ₺ 5 taksit, 2. hisseden ...".

    Hisseler "+" ile birleştirilmez: "5 + 2" toplam 7 taksit sanılabiliyordu (kullanıcı uyardı)."""
    parts = list(request.parts_set.order_by(lambda p: p.id))
    if not parts:
        return f"{request.number_of_installment} taksit"
    sandik = request.sandik_ref
    return ", ".join(f"{p.share_ref.share_order_of_member}. hisseden {sandik.amount_str(p.amount)} "
                      f"{p.number_of_installment} taksit" for p in parts)


def installments_short(request):
    """Kısa hâli ("5" ya da "1. hisse 5, 2. hisse 3"), yönetici kartındaki kutu için."""
    parts = list(request.parts_set.order_by(lambda p: p.id))
    if not parts:
        return str(request.number_of_installment)
    return ", ".join(f"{p.share_ref.share_order_of_member}. hisse {p.number_of_installment}" for p in parts)


def date_text(value: date) -> str:
    return value.strftime("%d.%m.%Y")


"""
######################################################################################################################
###############################################  Üye: kontrol  #######################################################
######################################################################################################################
"""


NO_LIMIT_TEXT = "Sandık kurallarına göre şu an borç alamıyorsunuz."
NO_LIMIT_TEXT_FOR_MANAGER = "Sandık kurallarına göre bu üye şu an borç alamıyor."


def limit_state(member, by_manager=False):
    """`(max_amount, block_reason)`: kuralların verdiği limit ve talep gönderilemiyorsa sebebi.

    "Yeni üye ilk N ay borç alamaz" ayrı bir ayar değildir, borç limiti kuralıdır (`{uyelik_ay}<3` -> `0`); kural
    limiti 0 verirse üye talep gönderemez ve ekran kurallar sayfasına bağlantı verir. `by_manager`: talebi yönetici
    üye adına giriyor; metinler üyeye değil yöneticiye yazılır.
    """
    try:
        max_amount = member_limit(member)
    except NoValidRuleFound:
        return None, ("Sandığın borç limiti kuralı tanımlı değil." if by_manager
                      else "Sandığın borç limiti kuralı tanımlı değil; yöneticiye yazınız.")
    if max_amount <= 0:
        return max_amount, NO_LIMIT_TEXT_FOR_MANAGER if by_manager else NO_LIMIT_TEXT
    return max_amount, None


def overdue_amount(member):
    """Üyenin **vadesi geçmiş** ödemesi: geçmiş aylardan kalan ödenmemiş aidat ve taksitler, işleme konmamış parası
    düşülerek (o para önce en eski ödemelere gider). Bu ayın ödemesi vadesi geçmiş sayılmaz; ay içinde ödenir.

    `sum_of_unpaid_and_due_payments` bu ayı da sayar; eskiden o kullanılıyordu ve ayın ödemesini henüz yapmamış
    üyeye "vadesi geçmiş ödemeniz görünüyor" deniyordu (Muhammed fark etti, 2026-12).
    """
    this_term = period_utils.current_period()
    past = Decimal(0)
    for payment in list(transaction_db.get_unpaid_and_due_contributions(whose=member)) + \
            list(transaction_db.get_unpaid_and_due_installments(whose=member)):
        if payment.term < this_term:
            past += payment.get_unpaid_amount()
    return max(Decimal(0), past - (member.total_of_undistributed_amount() or Decimal(0)))


def get_member_overview(member, today=None):
    """Ekranın açılışında üyeye gösterilecek durum: ne kadar isteyebilir, bekleyen talepleri neler?

    Bir üyenin birden çok bekleyen talebi olabilir ve **her talep limite ayrı ayrı bakar** (Muhammed istedi,
    PR #77): bekleyenlerin toplamı limiti geçebilir, çünkü üye her birinin tarihinde o limite ulaşmış olabilir.
    """
    today = today or date.today()
    sandik = member.sandik_ref
    overview = {
        "enabled": sandik.is_debt_request_enabled,
        "member_name": member.web_user_ref.name if member.web_user_ref else "",
        "currency_symbol": sandik.currency_symbol(),
        "max_amount": None,
        "block_reason": None,
        "overdue_amount": overdue_amount(member),
        "waiting_count": 0,
        "today": today,
    }
    if not overview["enabled"]:
        return overview

    # Bekleyen taleplerin durumu "Borç taleplerim" sayfasındadır; "Borç iste" ekranı yalnızca sayısını söyler
    overview["waiting_count"] = db.get_waiting_requests_of_member(member).count()
    overview["max_amount"], overview["block_reason"] = limit_state(member)
    return overview


def check_needed_date(needed_date, today=None):
    today = today or date.today()
    if needed_date is None:
        return "Borcun ne zamana lazım olduğunu seçiniz."
    if needed_date < today:
        return "Geçmiş bir tarih seçilemez."
    if needed_date > today + relativedelta(months=MAX_NEEDED_MONTHS):
        return f"En fazla {MAX_NEEDED_MONTHS} ay sonrası için talep gönderilebilir."
    return None


def check_request(member, amount: Decimal, needed_date: date = None, number_of_installment=None, today=None,
                  by_manager=False, share_installments=None):
    """Talep kurallara uygun mu? `(problems, info)` döner; `problems` boşsa talep gönderilebilir.

    Kasada para olup olmaması burada sorun sayılmaz: para yoksa talep bekleme listesine girer.
    `needed_date` verilmezse tarih kontrol edilmez (sohbette tutar tarihten önce sorulur).
    Yöneticinin üye adına girdiği talep (`by_manager`) aynı kurallara bakar; yalnızca metinler yöneticiye yazılır.
    Özellik üyelere kapalı olsa da yönetici talep girebilir: talepleri kendisi takip etmek için kullanır.
    Taksit: tutar tek hisseye sığmıyorsa borç hisselere bölünür (`installment_plan`); parçaların sınırı aynıysa
    `number_of_installment`, farklıysa parça parça `share_installments` beklenir (`resolve_installments`).
    `info`: `max_amount`, `plan`, `max_installments` (sınırlar aynıysa), `split_text`, `installments` (seçim geçerliyse).
    """
    sandik = member.sandik_ref
    max_amount, block_reason = limit_state(member, by_manager=by_manager)
    info = {"max_amount": max_amount, "max_installments": None, "plan": None, "split_text": "", "installments": None}

    if not sandik.is_debt_request_enabled and not by_manager:
        return ["Bu sandıkta borç talebi özelliği açık değil."], info
    if block_reason:
        return [block_reason], info
    if amount is None or not amount.is_finite() or amount <= 0:
        return ["Tutar sıfırdan büyük bir sayı olmalı."], info
    if amount % sandik.unit() != 0:
        return [f"Tutar {sandik.amount_str(sandik.unit())} ve katları olmalı."], info

    problems = []
    if amount > max_amount:
        problems.append(f"Kurallara göre bu üye şu an en fazla {sandik.amount_str(max_amount)} isteyebilir."
                        if by_manager else
                        f"Kurallara göre şu an en fazla {sandik.amount_str(max_amount)} isteyebilirsiniz.")
    if needed_date is not None or number_of_installment is not None or share_installments:
        date_problem = check_needed_date(needed_date, today=today)
        if date_problem:
            problems.append(date_problem)

    if amount > max_amount:
        return problems, info
    try:
        plan = installment_plan(member, amount)
    except NoValidRuleFound:
        problems.append("Bu tutar için taksit kuralı tanımlı değil." if by_manager
                        else "Bu tutar için taksit kuralı tanımlı değil; yöneticiye yazınız.")
        return problems, info
    info["plan"] = plan
    info["split_text"] = split_text(sandik, plan, by_manager=by_manager)
    if is_uniform(plan):
        info["max_installments"] = plan[0]["max_installments"]
    installments, installment_problems = resolve_installments(
        sandik, plan, number_of_installment=number_of_installment, share_installments=share_installments,
        by_manager=by_manager)
    problems += installment_problems
    info["installments"] = installments
    return problems, info


def member_info_for_manager(member, amount=None):
    """Yönetici üye adına talep girerken seçilen üye için ipucu: limit, bekleyen talepleri, tutar verildiyse borcun
    hisselere bölünüşü ve taksit sınırları. Yalnızca yol gösterir; asıl doğrulama kaydederken `check_request`tedir."""
    sandik = member.sandik_ref
    max_amount, block_reason = limit_state(member, by_manager=True)
    info = {"max_amount": max_amount, "block_reason": block_reason,
            "waiting_count": db.get_waiting_requests_of_member(member).count(),
            "overdue_amount": overdue_amount(member), "max_installments": None, "plan": None, "split_text": ""}
    if amount is not None and amount > 0 and not block_reason and amount <= max_amount:
        try:
            plan = installment_plan(member, amount)
        except NoValidRuleFound:
            pass
        else:
            info["plan"] = plan
            info["split_text"] = split_text(sandik, plan, by_manager=True)
            if is_uniform(plan):
                info["max_installments"] = plan[0]["max_installments"]
    return info


def create_request(member, amount, needed_date, number_of_installment, created_by, note="", today=None,
                   notify=None, by_manager=False, share_installments=None):
    """Talebi kaydeder. Üye kendisi gönderir ya da yönetici üye adına girer (`by_manager`; telefonla, yüz yüze
    istenen borç da sıraya girsin diye). İkisinde de kurallar aynıdır; kimin girdiğini `created_by_ref` gösterir.
    Borç hisselere bölünüyorsa bölünüş ve her hissenin taksiti `DebtRequestPart` olarak saklanır; onayda aynen yazılır.
    """
    problems, info = check_request(member=member, amount=amount, needed_date=needed_date,
                                   number_of_installment=number_of_installment, today=today, by_manager=by_manager,
                                   share_installments=share_installments)
    if not problems and info["installments"] is None:
        problems = ["Taksit sayısını seçiniz."]
    if problems:
        raise InvalidDebtRequest(" ".join(problems))
    plan, installments = info["plan"], info["installments"]
    request = db.create_debt_request(member=member, amount=amount, number_of_installment=max(installments),
                                     needed_date=needed_date, created_by=created_by, note=note)
    if len(plan) > 1:
        db.create_debt_request_parts(request, [(part["share"], part["amount"], n)
                                               for part, n in zip(plan, installments)])
    if notify:
        notify(request)
    return request


"""
######################################################################################################################
#############################################  Kasa tahmini  #########################################################
######################################################################################################################
"""


def forecast_periods(months=FORECAST_MONTHS):
    current = period_utils.current_period()
    return [period_utils.get_period_by_difference(current, i) for i in range(months)]


def monthly_inflows(sandik, periods):
    """Her ay sandığa girmesi beklenen para: o ay vadesi gelen ödenmemiş taksitler + aidatlar.

    Bu ayın aidatı ya da taksidi kısmen ödendiyse yalnızca kalanı sayılır. Henüz oluşturulmamış gelecek ay
    aidatları, aktif üyelerin aktif hisseleri için üyenin aylık aidat tutarıyla tahmin edilir.
    """
    first = periods[0]
    inflow = {p: Decimal(0) for p in periods}

    installments = select(i for i in Installment
                          if i.debt_ref.share_ref.member_ref.sandik_ref == sandik and not i.is_fully_paid
                          and i.term >= first)
    for installment in installments:
        if installment.term in inflow:
            inflow[installment.term] += installment.amount - installment.get_paid_amount()

    for member in sandik.get_active_members():
        for share in member.get_active_shares():
            opening = period_utils.date_to_period(share.date_of_opening)
            existing = {c.term: c for c in share.contributions_set if c.term >= first}
            for p in periods:
                if p < opening:
                    continue
                contribution = existing.get(p)
                if contribution is None:
                    if not share.is_frozen:
                        inflow[p] += member.contribution_amount
                elif not contribution.is_fully_paid:
                    inflow[p] += contribution.amount - contribution.get_paid_amount()
    return inflow


def cash_forecast(sandik, months=FORECAST_MONTHS):
    """`[(dönem, o ayın sonunda tahmini kasa), ...]` — bugünkü kasa + o aya kadar beklenen girişler."""
    periods = forecast_periods(months)
    inflow = monthly_inflows(sandik, periods)
    running = sandik.get_final_status()
    result = []
    for p in periods:
        running += inflow[p]
        result.append((p, running))
    return result


def _estimate(need: Decimal, cash: Decimal, forecast, needed_date: date):
    """Kasada `need` kadar para ne zaman olur? İstenen tarihe yetişir mi?

    Tahmin ay bazındadır ve bir ayın ödemeleri ay sonuna kadar yapılabilir; yani "X ayında birikir" "X ayının
    sonunda kasada olur" demektir. Bu yüzden istenen tarihe ancak para istenen aydan **önceki** bir ayda birikiyorsa
    (ya da istenen gün ayın son günüyse) yetişir. Para istenen ayın içinde birikiyorsa ayın ödemeleri o güne kadar
    yapılmamış olabilir: `on_time` yanlıştır, `same_month` doğrudur ve ekran "yetişmeyebilir" der.
    """
    needed_period = period_utils.date_to_period(needed_date)
    if need <= cash:
        return {"kind": "now", "period": None, "text": "Kasada şu an var", "on_time": True, "same_month": False}
    needed_is_month_end = (needed_date + timedelta(days=1)).month != needed_date.month
    for p, amount in forecast:
        if amount >= need:
            text = ("Tahminen bu ay içinde birikir" if p == forecast[0][0]
                    else f"Tahminen {period_utils.period_to_tr_text(p)} içinde birikir")
            on_time = p < needed_period or (p == needed_period and needed_is_month_end)
            return {"kind": "period", "period": p, "text": text, "on_time": on_time,
                    "same_month": p == needed_period and not on_time,
                    "period_text": period_utils.period_to_tr_text(p)}
    return {"kind": "beyond", "period": None, "on_time": False, "same_month": False,
            "text": f"{len(forecast) // 12} yıl içinde birikmiyor"}


"""
######################################################################################################################
###############################################  Sıra ve öneri  ######################################################
######################################################################################################################
"""


@dataclass
class HypotheticalRequest:
    """Üye talebi göndermeden önce "gönderirsem nerede olurum" hesabı için; veritabanına yazılmaz."""
    member_ref: object
    amount: Decimal
    needed_date: date
    number_of_installment: int = 1
    creation_time: datetime = field(default_factory=datetime.now)
    id: int = 10 ** 12
    is_hypothetical: bool = True


def borrowing_priority(sandik):
    """`(üye id -> resmi borç sırasındaki en öndeki hissesinin yeri (1'den), sıradaki hisse sayısı)`."""
    from sandik.sandik.utils import get_borrowing_priority
    shares = list(get_borrowing_priority(sandik=sandik))
    positions = {}
    for index, share in enumerate(shares, start=1):
        positions.setdefault(share.member_ref.id, index)
    return positions, len(shares)


def build_plan(sandik, hypothetical: Optional[HypotheticalRequest] = None):
    """Bekleyen talepler sırasıyla; kasaya göre durum, resmi sıra ve tahmin.

    Dönen `items` karşılanma sırasına dizilidir; her biri `request`, `state`, `queue_number` (1'den),
    `priority_number` (resmi borç sırasındaki yeri), `ahead_amount` (önündeki taleplerin toplamı) ve `estimate`
    taşır. `hypothetical` verilirse o talep de sıraya konur (üyeye göndermeden önce gösterilen hesap).
    """
    requests = list(db.get_waiting_requests_of_sandik(sandik))
    if hypothetical is not None:
        requests.append(hypothetical)
    positions, priority_total = borrowing_priority(sandik)
    never = float("inf")
    requests.sort(key=lambda r: (positions.get(r.member_ref.id, never), r.creation_time, r.id))

    cash = sandik.get_final_status()
    forecast = cash_forecast(sandik) if requests else []
    remaining = cash
    blocked = False
    need = Decimal(0)
    limits = {}  # her talep limite ayrı ayrı bakar; öndeki kendi talepleri verilmiş sayılmaz
    items = []

    for number, request in enumerate(requests, start=1):
        member = request.member_ref
        item = {
            "request": request,
            "queue_number": number,
            "priority_number": positions.get(member.id),
            "priority_total": priority_total,
            "ahead_amount": need,
            "estimate": None,
        }
        if member.id not in limits:
            try:
                limits[member.id] = member_limit(member)
            except NoValidRuleFound:
                limits[member.id] = Decimal(0)
        limit = limits[member.id]

        if request.amount > limit:
            item["state"] = ITEM_STATE.OVER_LIMIT
            item["limit"] = limit
            items.append(item)
            continue

        # Yönetici parayı önce gönderip sonra "işle" der; onayın reddedeceği talep listede baştan söylenir ve limiti
        # aşan talep gibi sırayı tutmaz (kullanıcı istedi, 2026-12)
        problem = None if getattr(request, "is_hypothetical", False) else approval_problem(request)
        if problem:
            item["state"] = ITEM_STATE.NOT_APPROVABLE
            item["problem"] = problem
            items.append(item)
            continue

        available = remaining
        if sandik.is_type_with_trust_relationship():
            available = min(available, member.max_borrow_amount_from_accepted_trust_links())
        if not blocked and request.amount <= available:
            item["state"] = ITEM_STATE.READY
            remaining -= request.amount
        else:
            item["state"] = ITEM_STATE.WAITING_CASH
            blocked = True
        need += request.amount
        item["estimate"] = _estimate(need, cash, forecast, request.needed_date)
        items.append(item)

    real_items = [i for i in items if not getattr(i["request"], "is_hypothetical", False)]
    return {"cash": cash, "remaining": remaining, "items": items, "priority_total": priority_total,
            "ready": [i for i in real_items if i["state"] == ITEM_STATE.READY],
            "waiting": [i for i in real_items if i["state"] != ITEM_STATE.READY]}


def _member_view_of_item(sandik, item, waiting_count):
    data = {
        "state": item["state"],
        "queue_number": item["queue_number"],
        "waiting_count": waiting_count,
        "ahead_count": item["queue_number"] - 1,
        "ahead_amount": sandik.amount_str(item["ahead_amount"]),
        "priority_number": item["priority_number"],
        "priority_total": item["priority_total"],
    }
    estimate = item.get("estimate")
    if estimate:
        data["estimate"] = {"kind": estimate["kind"], "text": estimate["text"], "on_time": estimate["on_time"],
                            "same_month": estimate["same_month"], "period_text": estimate.get("period_text")}
    return data


def preview_for_member(member, amount, needed_date):
    """Talep göndermeden önce: sıraya girersem kaçıncı olurum, para ne zaman birikir?"""
    sandik = member.sandik_ref
    hypothetical = HypotheticalRequest(member_ref=member, amount=amount, needed_date=needed_date)
    plan = build_plan(sandik, hypothetical=hypothetical)
    item = next(i for i in plan["items"] if i["request"] is hypothetical)
    return _member_view_of_item(sandik, item, len(plan["items"]))


def is_entered_by_manager(request):
    """Talebi üyenin kendisi değil, başka biri (yönetici) mi girdi?"""
    return request.created_by_ref != request.member_ref.web_user_ref


def entered_by_name(request):
    return request.created_by_ref.name_surname if is_entered_by_manager(request) else ""


def describe_request_for_member(request, plan=None):
    """Üyeye gösterilecek talep durumu. Başka üyelerin adı ve kasadaki tutar gösterilmez."""
    sandik = request.sandik_ref
    data = {
        "id": request.id,
        "amount": sandik.amount_str(request.amount),
        "number_of_installment": request.number_of_installment,
        "installments_text": installments_text(request),
        "needed_date": date_text(request.needed_date),
        "status": request.status_str(),
        "creation_time": request.creation_time.strftime("%d.%m.%Y %H:%M"),
        "is_waiting": request.is_waiting(),
        "is_given": request.is_given(),
        "status_key": ("given" if request.is_given() else "waiting" if request.is_waiting()
                       else "rejected" if request.status == DebtRequest.STATUS.REJECTED else "cancelled"),
        "resolution_note": request.resolution_note,
        "resolved_time": request.resolved_time.strftime("%d.%m.%Y %H:%M") if request.resolved_time else "",
        "note": request.note,
        # Yönetici üye adına girdiyse adı; üye kendisi gönderdiyse boş
        "entered_by": entered_by_name(request),
    }
    if request.is_waiting():
        plan = plan or build_plan(sandik)
        item = next((i for i in plan["items"] if i["request"] == request), None)
        if item:
            data.update(_member_view_of_item(sandik, item, len(plan["items"])))
    return data


def estimate_line(estimate, needed_text):
    """Tahminin tek satırlık anlatımı ("Borç iste" ekranındaki `estimateLine` ile aynı metinler)."""
    if not estimate:
        return ""
    if estimate["kind"] == "now":
        return "Kasada şu an bu kadar para var ✅"
    if estimate["kind"] == "beyond":
        return "Bu tutar önümüzdeki yıllarda kasada birikmiyor gibi görünüyor ❗"
    if estimate["on_time"]:
        return f"{estimate['text']} — istediğiniz tarihe ({needed_text}) yetişiyor ✅"
    if estimate.get("same_month"):
        return (f"{estimate['text']} — ama bu ayın ödemeleri ay sonuna kadar yapılabildiği için istediğiniz tarihe "
                f"({needed_text}) yetişmeyebilir ⚠️")
    return f"{estimate['text']} — istediğiniz tarihten ({needed_text}) sonra ⏳"


def waiting_state_text(data):
    """Bekleyen talebin üyeye anlatımı (`describe_request_for_member` çıktısından)."""
    state = data.get("state")
    if state == ITEM_STATE.READY:
        return "Kasada bu talep için yeterli para var. Yönetici parayı gönderdiğinde size bildirim gelecek."
    if state == ITEM_STATE.OVER_LIMIT:
        return ("Talebiniz şu anki borç limitinizin üstünde kaldı. Yönetici sizinle iletişime geçebilir ya da talebi "
                "iptal edip daha düşük bir tutar isteyebilirsiniz.")
    if state == ITEM_STATE.NOT_APPROVABLE:
        return ("Talebiniz bu hâliyle karşılanamıyor: tutar ya da taksit sayısı hisselerinizin sınırlarına uymuyor. "
                "Talebi iptal edip yenisini gönderebilirsiniz.")
    if state == ITEM_STATE.WAITING_CASH:
        ahead = (f" (önünüzdeki {data['ahead_count']} talebin toplamı {data['ahead_amount']})"
                 if data["ahead_count"] > 0 else "")
        return (f"Kasada şu an yeterli para yok. Sıranız: {data['queue_number']} / {data['waiting_count']}{ahead}\n"
                f"{estimate_line(data.get('estimate'), data['needed_date'])} (tahmini)")
    return ""


def get_member_requests(member):
    """"Borç taleplerim" sayfası: bekleyenler (sıra, tahmin ve anlatımıyla) ve sonuçlanmışlar (en yenisi önce)."""
    waiting = list(db.get_waiting_requests_of_member(member))
    plan = build_plan(member.sandik_ref) if waiting else None
    waiting_data = []
    for request in waiting:
        data = describe_request_for_member(request, plan=plan)
        data["state_text"] = waiting_state_text(data)
        waiting_data.append(data)
    resolved = [describe_request_for_member(r) for r in db.get_resolved_requests_of_member(member)]
    return {"waiting": waiting_data, "resolved": resolved}


"""
######################################################################################################################
###############################################  Yönetici işlemleri  #################################################
######################################################################################################################
"""


def _ensure_waiting(request):
    if not request.is_waiting():
        raise DebtRequestIsNotWaiting(f"Bu talep artık beklemede değil ({request.status_str()}).")


def debt_parts_for_approval(request):
    """Onayda yazılacak borçlar: `[(hisse, tutar, taksit), ...]`. Talep gönderilirken hisselere bölündüyse o bölünüş
    ve üyenin seçtiği taksitler aynen yazılır; arada hisselerin limiti ya da taksit kuralı değiştiyse hata verir
    (yönetici talebi reddedip üyeden yenisini ister). Bölünmemiş talepte borç bugün de tek hisseye sığmalıdır."""
    sandik = request.sandik_ref
    parts = list(request.parts_set.order_by(lambda p: p.id))
    changed = ("Talep gönderildiğinden beri hisselerin borç limiti ya da taksit kuralı değişti; talebi reddedip "
               "üyeden yeni talep isteyiniz.")
    if not parts:
        plan = installment_plan(request.member_ref, request.amount)
        if plan is None:
            raise InvalidDebtRequest(changed)
        if len(plan) > 1:
            # Limit sonradan düşmüş olabilir ya da talep, bölünüş saklanmaya başlamadan önce gönderilmiştir
            raise InvalidDebtRequest(f"{sandik.amount_str(request.amount)} üyenin tek hissesine sığmıyor ve talepte "
                                     f"hisselere nasıl bölüneceği kayıtlı değil; talebi reddedip üyeden yeni talep "
                                     f"isteyiniz.")
        if request.number_of_installment > plan[0]["max_installments"]:
            raise InvalidDebtRequest(f"{sandik.amount_str(request.amount)} için en fazla "
                                     f"{plan[0]['max_installments']} taksit yapılabilir. {changed}")
        return [(plan[0]["share"], request.amount, request.number_of_installment)]
    for part in parts:
        share = part.share_ref
        limit = sandik_preferences.remaining_debt_balance(sandik=sandik, whose=share)
        if not share.is_active or part.amount > limit:
            raise InvalidDebtRequest(f"{share.share_order_of_member}. hisse artık en fazla "
                                     f"{sandik.amount_str(max(limit, Decimal(0)))} borç alabilir. {changed}")
        max_noi = sandik_preferences.max_number_of_installment(sandik=sandik, amount=part.amount)
        if part.number_of_installment > max_noi:
            raise InvalidDebtRequest(f"{share.share_order_of_member}. hisseden {sandik.amount_str(part.amount)} için "
                                     f"en fazla {max_noi} taksit yapılabilir. {changed}")
    return [(part.share_ref, part.amount, part.number_of_installment) for part in parts]


def approval_problem(request):
    """Talep bu hâliyle onaylanamıyorsa sebebi, onaylanabiliyorsa `None`. Kasaya bakmaz (onu `build_plan` yapar)."""
    try:
        debt_parts_for_approval(request)
    except InvalidDebtRequest as e:
        return str(e)
    except NoValidRuleFound:
        return "Bu tutar için taksit kuralı tanımlı değil; önce sandık kuralı ekleyiniz."
    return None


def approve_request(request, approved_by, mt_date=None, notify=None):
    """Borcu verir: para çıkışını ve borç(lar)ı sandığa işler, talebi o işleme bağlar.

    Limit ve kasa, yöneticinin elle para çıkışı girdiği sayfadakiyle aynı doğrulamadan geçer; borçlar talepteki
    bölünüş ve taksitlerle yazılır (`debt_parts_for_approval`).
    """
    _ensure_waiting(request)
    member = request.member_ref
    mt_date = mt_date or date.today()
    transaction_utils.validate_money_transaction_for_expense(
        mt_type=MoneyTransaction.TYPE.EXPENSE, use_untreated_amount=False, whose=member, amount=request.amount,
    )
    debt_parts = debt_parts_for_approval(request)
    money_transaction = transaction_utils.add_money_transaction(
        member=member, created_by=approved_by, use_untreated_amount=False, pay_future_payments=False,
        creation_type=MoneyTransaction.CREATION_TYPE.BY_MANUEL, number_of_installment=request.number_of_installment,
        debt_parts=debt_parts,
        type=MoneyTransaction.TYPE.EXPENSE, amount=request.amount, date=mt_date,
        detail=f"Borç talebi #{request.id}",
    )
    db.mark_given(request, given_by=approved_by, money_transaction=money_transaction)
    if notify:
        notify(request)
    return money_transaction


def reject_request(request, rejected_by, reason="", notify=None):
    _ensure_waiting(request)
    db.mark_rejected(request, rejected_by=rejected_by, reason=reason)
    if notify:
        notify(request)
    return request


def cancel_request(request, cancelled_by):
    _ensure_waiting(request)
    return db.mark_cancelled(request, cancelled_by=cancelled_by)
