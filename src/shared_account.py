"""Telegram UI backed by the same accounts/devices as the website."""
import html
import io
import os
import re
from datetime import datetime, timedelta, timezone

import aiohttp
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, BufferedInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from config import config

router = Router(name="shared_account")
BASE = os.getenv("TOPVPN_ACCOUNT_API_URL", "http://10.20.0.2:8090/v1").rstrip("/")
TOKEN = os.getenv("TOPVPN_BOT_API_TOKEN", "")
SITE = "https://topvpn.site"


class DeviceForm(StatesGroup):
    name = State()


class PurchaseForm(StatesGroup):
    first_device_name = State()
    promo = State()


class APIError(Exception):
    pass


async def api(tid, method, path, data=None):
    if not TOKEN:
        raise APIError("Общий кабинет временно недоступен. Попробуйте позже.")
    headers = {"Authorization": "Bot " + TOKEN, "X-TopVPN-Telegram-Id": str(tid)}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45, connect=5)) as session:
            async with session.request(method, BASE + path, json=data, headers=headers) as response:
                result = await response.json()
                if response.status == 401 and path == "/account":
                    return None
                if response.status >= 400:
                    raise APIError(result.get("message") or "Не удалось выполнить запрос. Обновите кабинет и повторите попытку.")
                return result
    except (aiohttp.ClientError, TimeoutError, ValueError):
        raise APIError("Кабинет временно не отвечает. Попробуйте позже.")


async def tariff_keyboard(tid):
    kb = InlineKeyboardBuilder()
    for months in (1, 3, 6, 12):
        result = await api(tid, "POST", "/payments/quote", {"months": months})
        quote = result["quote"]
        discount = f" (−{quote['discountPercent']}%)" if quote["discountPercent"] else ""
        kb.button(text=f"{months} мес. — {quote['amount']} ₽{discount}", callback_data=f"shared:buy:{months}")
    kb.button(text="Назад", callback_data="shared:menu")
    kb.adjust(1)
    return kb


def keyboard(account=None):
    kb = InlineKeyboardBuilder()
    if account:
        for device in account.get("devices", []):
            label = device["name"]
            if device.get("endpointHost"):
                label += " · " + device["endpointHost"]
            kb.button(text=label[:64], callback_data="shared:device:" + device["id"])
        if len(account.get("devices", [])) < account.get("deviceLimit", 5):
            kb.button(text="➕ Добавить подключение", callback_data="shared:add")
        kb.button(text="🔄 Обновить", callback_data="shared:menu")
        kb.button(text="💳 Оплатить / продлить", callback_data="shared:purchase")
        if account.get("recurringAvailable"):
            kb.button(text="⚙️ Автопродление", callback_data="shared:recurring")
        kb.button(text="Ввести промокод", callback_data="shared:promo")
        if not account.get("hasPassword"):
            kb.button(text="Создать вход на сайте", callback_data="shared:register")
    else:
        kb.button(text="Создать логин и пароль", callback_data="shared:signup")
        kb.button(text="Продолжить только в Telegram", callback_data="shared:guest")
        kb.button(text="Ввести промокод", callback_data="shared:promo")
        kb.button(text="Привязать существующий кабинет", url=SITE + "/account/#telegram")
        kb.button(text="Проверить привязку", callback_data="shared:menu")
    kb.button(text="Тарифы в Mini App", url="https://t.me/GetTopVPN_bot/app")
    kb.button(text="Кабинет на сайте", url=SITE + "/account/")
    kb.button(text="Поддержка", url=SITE + "/support/")
    kb.adjust(1)
    return kb


async def account_for(tid):
    result = await api(tid, "GET", "/account")
    return result["account"] if result else None


async def show(message, tid, edit=False, account=None):
    if account is None:
        account = await account_for(tid)
    if account:
        expiry = account.get("subscriptionExpiresAt", 0)
        until = datetime.fromtimestamp(expiry, timezone.utc).strftime("%d.%m.%Y %H:%M UTC") if expiry else "нет подписки"
        title = "TopVPN · " + html.escape(account["username"]) if account.get("hasPassword") else "TopVPN"
        text = (f"<b>{title}</b>\n"
                f"Подписка до: {until}\n"
                f"Подключения: {len(account.get('devices', []))} из {account.get('deviceLimit', 5)}\n\n"
                + ("На сайте и в Telegram доступны одни и те же подключения." if account.get("hasPassword") else "Вы можете зарегистрироваться на сайте позже: нажмите «Создать вход на сайте» — ваши подключения и подписка сохранятся."))
    else:
        text = ("<b>TopVPN</b>\n\nВыберите: создать логин и пароль для сайта или продолжить только в Telegram. "
                "Зарегистрироваться на сайте и связать его с Telegram можно позже — подписка и подключения сохранятся.\n\n"
                "Уже есть кабинет? Привяжите его в разделе «Telegram» на сайте.")
    kb = keyboard(account)
    if tid in config.ADMINS:
        kb.button(text="Админ. меню", callback_data="admin_menu")
    if edit:
        # Always replace the previous text so returning from a form is predictable.
        await message.edit_text(text, parse_mode="HTML", reply_markup=kb.as_markup())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb.as_markup())


async def mini_app_checkout(message, state, match):
    tid = message.from_user.id
    months, platform, code = match.groups()
    payload = {"months": int(months), "promoCode": code or ""}
    quote = (await api(tid, "POST", "/payments/quote", payload))["quote"]
    if code and not quote["firstPayment"]:
        raise APIError("Промокод действует только на первую оплату.")
    account = await account_for(tid)
    if not account:
        await api(tid, "POST", "/internal/telegram/create", {"telegramId": tid})
        account = await account_for(tid)
    if not account:
        raise APIError("Не удалось открыть кабинет. Попробуйте ещё раз.")
    if code:
        await api(tid, "POST", "/internal/telegram/promo", {"promoCode": code})
    if not account["devices"]:
        names = {"ios":"iPhone / iPad", "android":"Android", "windows":"Windows",
                 "macos":"macOS", "linux":"Linux", "renew":"Основное подключение"}
        await state.update_data(first_device_name=names[platform])
    kb = InlineKeyboardBuilder()
    kb.button(text="Посмотреть условия подписки", callback_data=f"shared:buy:{months}")
    kb.button(text="Выбрать другой тариф", callback_data="shared:purchase")
    kb.button(text="Кабинет", callback_data="shared:menu")
    kb.adjust(1)
    discount = f" · скидка {quote['discountPercent']}%" if quote["discountPercent"] else ""
    await message.answer(f"Подписка на {months} мес.{discount}", reply_markup=kb.as_markup())


async def apply_promo(message, tid, state, code):
    account = await account_for(tid)
    if not account:
        await api(tid, "POST", "/payments/quote", {"months": 1, "promoCode": code})
        await state.set_state(None)
        await state.update_data(promo=code)
        await message.answer(f"Промокод {code} будет применён при регистрации. Выберите способ входа.")
        await show(message, tid)
        return
    result = await api(tid, "POST", "/internal/telegram/promo", {"promoCode": code})
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="Выбрать тариф", callback_data="shared:purchase")
    kb.button(text="Кабинет", callback_data="shared:menu")
    kb.adjust(1)
    await message.answer(f"Промокод {result['code']} применён к первой оплате.", reply_markup=kb.as_markup())


@router.message(Command("start", "menu", "connect", "stats", "renew", "link"))
async def entry(message: Message, state: FSMContext):
    if message.chat.type != "private":
        await message.answer("Откройте личный чат с ботом для управления VPN.")
        return
    try:
        args = (message.text or "").split(maxsplit=1)
        if len(args) == 2 and args[1].startswith("buy_"):
            match = re.fullmatch(r"buy_(1|3|6|12)_(ios|android|windows|macos|linux|renew)(?:_ref_([A-Z0-9][A-Z0-9_-]{2,31}))?", args[1])
            if not match:
                raise APIError("Выберите тариф заново в Mini App.")
            await state.clear()
            await mini_app_checkout(message, state, match)
            return
        if len(args) == 2 and args[1].startswith("ref_"):
            await state.clear()
            await apply_promo(message, message.from_user.id, state, args[1][4:].upper())
            return
        if len(args) == 2 and args[1].startswith("link_"):
            await api(message.from_user.id, "POST", "/internal/telegram/link",
                      {"telegramId": message.from_user.id, "code": args[1][5:]})
            await message.answer("✅ Telegram привязан к кабинету.")
            promo = (await state.get_data()).get("promo")
            if promo:
                await apply_promo(message, message.from_user.id, state, promo)
                return
        else:
            await account_for(message.from_user.id)
        await state.clear()
        await show(message, message.from_user.id)
    except APIError as error:
        await message.answer(str(error))


@router.callback_query(F.data.in_({"connect", "stats", "back_to_menu", "renew_sub"}) | F.data.startswith("pay_") | F.data.startswith("plat_") | F.data.startswith("qr_"))
async def old_buttons(callback: CallbackQuery, state: FSMContext):
    try:
        account = await account_for(callback.from_user.id)
        await callback.answer()
        await state.clear()
        await show(callback.message, callback.from_user.id, account=account)
    except APIError as error:
        await callback.answer(str(error), show_alert=True)


@router.callback_query(F.data.startswith("shared:"))
async def actions(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    tid = callback.from_user.id
    if callback.message.chat.type != "private":
        return
    try:
        parts = callback.data.split(":")
        if len(parts) < 2 or parts[1] not in {"menu", "add", "guest", "signup", "register", "purchase", "promo", "buy", "trialconfirm", "recurring", "cancelrecurring", "payment", "device", "rename", "key", "conf", "delete", "confirm"}:
            return
        action = parts[1]
        if action not in {"menu", "add", "guest", "signup", "register", "purchase", "promo", "recurring", "cancelrecurring"} and len(parts) != 3:
            return
        account = await account_for(tid)
        if action == "promo":
            await state.set_state(PurchaseForm.promo)
            kb = InlineKeyboardBuilder()
            kb.button(text="Отмена", callback_data="shared:menu")
            await callback.message.answer("Введите промокод для первой оплаты:", reply_markup=kb.as_markup())
            return
        if action in {"guest", "signup"} and not account:
            await api(tid, "POST", "/internal/telegram/create", {"telegramId":tid})
            account = await account_for(tid)
            if not account:
                raise APIError("Не удалось создать профиль. Попробуйте ещё раз.")
            promo = (await state.get_data()).get("promo")
            if promo:
                await apply_promo(callback.message, tid, state, promo)
                if action == "guest":
                    return
            if action == "guest":
                await show(callback.message, tid, account=account)
                return
            action = "register"
        if action == "menu" or not account:
            await state.clear()
            await show(callback.message, tid, account=account)
            return
        if action == "register":
            result = await api(tid, "POST", "/internal/telegram/register-link", {})
            kb = InlineKeyboardBuilder(); kb.button(text="Выбрать логин и пароль", url=result["url"])
            await callback.message.answer("Откройте ссылку и выберите логин и пароль. Ссылка одноразовая, действует 10 минут. Не пересылайте её.", reply_markup=kb.as_markup())
            return
        if action == "purchase":
            if not account.get("devices"):
                await state.set_state(PurchaseForm.first_device_name)
                kb = InlineKeyboardBuilder(); kb.button(text="Отмена", callback_data="shared:menu")
                await callback.message.answer("Введите название первого подключения (до 40 символов):", reply_markup=kb.as_markup())
                return
            kb = await tariff_keyboard(tid)
            await callback.message.answer("Выберите срок подписки:", reply_markup=kb.as_markup())
            return
        if action == "buy":
            if parts[2] not in {"1", "3", "6", "12"}:
                return
            purchase_data = await state.get_data()
            device_name = purchase_data.get("first_device_name") if not account.get("devices") else None
            if not account.get("devices") and not device_name:
                await state.set_state(PurchaseForm.first_device_name)
                await callback.message.answer("Сначала задайте название первого подключения, затем выберите тариф.")
                return
            quote = (await api(tid, "POST", "/payments/quote", {"months":int(parts[2])}))["quote"]
            if not quote.get("recurringAvailable"):
                result = await api(tid, "POST", "/payments", {"months": int(parts[2]), "deviceName": device_name})
                await state.clear()
                kb = InlineKeyboardBuilder()
                kb.button(text=f"Оплатить {result['amount']} ₽", url=result["payUrl"])
                kb.button(text="Проверить оплату", callback_data="shared:payment:" + result["paymentId"])
                kb.adjust(1)
                await callback.message.answer("После оплаты вернитесь в бот и нажмите «Проверить оплату».", reply_markup=kb.as_markup())
                return
            await state.update_data(trial_months=int(parts[2]), trial_first=quote["amount"], trial_regular=quote["baseAmount"],
                                    trial_available=quote["trialAvailable"], trial_device=device_name or "Основное подключение")
            date = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%d.%m.%Y")
            kb = InlineKeyboardBuilder()
            kb.button(text="Согласен, привязать счёт", callback_data="shared:trialconfirm:"+parts[2])
            kb.button(text="Выбрать другой тариф", callback_data="shared:purchase")
            kb.button(text="Отмена", callback_data="shared:menu"); kb.adjust(1)
            first_text = (f"7 дней бесплатно после привязки счёта СБП. Сегодня — 0 ₽. Через 7 дней, ориентировочно {date}, спишется {quote['amount']} ₽. "
                          if quote["trialAvailable"] else f"Пробный период уже использован. После привязки счёта СБП спишется {quote['amount']} ₽. ")
            await callback.message.answer(
                first_text +
                f"Затем каждые {parts[2]} мес. — {quote['baseAmount']} ₽. "
                "Промокод действует только на первое списание. Автопродление можно отменить в боте или кабинете до списания. "
                "Точную дату покажем после привязки. Нажимая «Согласен», вы подтверждаете эти условия.", reply_markup=kb.as_markup())
            return
        if action == "trialconfirm":
            purchase_data = await state.get_data()
            if parts[2] not in {"1", "3", "6", "12"} or purchase_data.get("trial_months") != int(parts[2]):
                raise APIError("Выберите тариф и подтвердите условия заново.")
            result = await api(tid, "POST", "/recurring", {"months":int(parts[2]),
                "deviceName":purchase_data["trial_device"], "consent":True,
                "expectedFirstAmount":purchase_data["trial_first"], "expectedRegularAmount":purchase_data["trial_regular"],
                "expectedTrialAvailable":purchase_data["trial_available"]})
            sub = result["subscription"]
            await state.clear()
            kb = InlineKeyboardBuilder(); kb.button(text="Привязать счёт СБП", url=sub["payUrl"])
            kb.button(text="Проверить привязку", callback_data="shared:recurring"); kb.adjust(1)
            await callback.message.answer("Привязка бесплатна. Подтвердите её в банке, затем вернитесь и проверьте статус.", reply_markup=kb.as_markup())
            return
        if action == "recurring":
            result = await api(tid, "GET", "/recurring")
            sub = result.get("subscription")
            if not sub:
                await callback.message.answer("Автопродление пока не настроено."); return
            kb = InlineKeyboardBuilder()
            if sub["status"] == "binding" and sub.get("payUrl"):
                kb.button(text="Продолжить привязку", url=sub["payUrl"])
            if sub["status"] in {"binding", "trial", "active"}:
                kb.button(text="Отменить автопродление", callback_data="shared:cancelrecurring")
            kb.button(text="Обновить", callback_data="shared:recurring"); kb.button(text="Кабинет", callback_data="shared:menu"); kb.adjust(1)
            if sub["status"] == "binding":
                text = "Ожидаем подтверждение привязки счёта в банке." + (" После привязки начнутся 7 бесплатных дней." if sub.get("trialEligible") else " После привязки начнётся первое списание.")
            elif sub.get("billingStatus") in {"failed", "review"}:
                text = "Списание не завершено. Обратитесь в поддержку для уточнения статуса."
            elif sub["status"] == "trial" and not sub.get("trialReady"):
                text = "Счёт привязан, подключение подготавливается. Обновите статус через несколько секунд."
            elif sub["status"] in {"trial", "active"}:
                date = datetime.fromtimestamp(sub["nextChargeAt"], timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
                amount = sub["firstAmount"] if sub.get("firstCharge") else sub["regularAmount"]
                text = f"Следующее списание: {date} — {amount} ₽. Далее каждые {sub['months']} мес. — {sub['regularAmount']} ₽."
            elif sub["status"] == "cancel_pending":
                text = "Ожидаем подтверждение отмены банком. Уже отправленное списание может завершиться."
            else:
                text = "Автопродление отключено. Доступ сохранится до конца оплаченного или пробного периода."
            await callback.message.answer(text, reply_markup=kb.as_markup())
            return
        if action == "cancelrecurring":
            result = await api(tid, "POST", "/recurring/cancel", {})
            status = result["subscription"]["status"]
            text = "Автопродление отключено." if status == "cancelled" else "Запрос на отмену отправлен, ждём подтверждения банка."
            kb = InlineKeyboardBuilder(); kb.button(text="Проверить статус", callback_data="shared:recurring")
            await callback.message.answer(text, reply_markup=kb.as_markup())
            return
        if action == "payment":
            result = await api(tid, "GET", "/payments/"+parts[2]); payment = result["payment"]
            if payment.get("fulfilled"):
                await callback.message.answer("✅ Оплата подтверждена, подключение готово.")
                await show(callback.message, tid)
            else:
                await callback.message.answer("Оплата ещё не подтверждена. Попробуйте проверить позже.")
            return
        if action in {"add", "rename"}:
            device_id = parts[2] if action == "rename" else None
            if device_id and not any(d["id"] == device_id for d in account["devices"]):
                raise APIError("Подключение не найдено. Обновите список.")
            await state.set_state(DeviceForm.name)
            await state.update_data(device_id=device_id)
            kb = InlineKeyboardBuilder(); kb.button(text="Отмена", callback_data="shared:menu")
            await callback.message.answer("Введите название подключения (до 40 символов):", reply_markup=kb.as_markup())
            return
        device = next((d for d in account["devices"] if d["id"] == parts[2]), None)
        if not device:
            raise APIError("Подключение не найдено. Обновите список.")
        did = device["id"]
        if action == "key":
            if not device.get("vpnLink"):
                raise APIError("Ключ пока недоступен. Попробуйте обновить кабинет.")
            if len(device["vpnLink"]) > 3500:
                await callback.message.answer_document(BufferedInputFile(device["vpnLink"].encode(), filename="TopVPN.vpn"), caption="Ключ с названием подключения. Импортируйте файл в приложение.")
            else:
                await callback.message.answer("<b>"+html.escape(device["name"])+"</b>\n<pre>"+html.escape(device["vpnLink"])+"</pre>", parse_mode="HTML")
        elif action == "conf":
            if not device.get("config"):
                raise APIError("Файл пока недоступен.")
            await callback.message.answer_document(BufferedInputFile(device["config"].encode(), filename="TopVPN.conf"))
        elif action == "delete":
            kb = InlineKeyboardBuilder()
            kb.button(text="Удалить подключение", callback_data="shared:confirm:"+did)
            kb.button(text="Отмена", callback_data="shared:menu")
            await callback.message.answer("Удалить «"+device["name"]+"»? Его ключ перестанет работать.", reply_markup=kb.as_markup())
        elif action == "confirm":
            await api(tid, "DELETE", "/devices/"+did)
            await show(callback.message, tid)
        else:
            kb = InlineKeyboardBuilder()
            for label, act in (("Получить ключ", "key"), ("Скачать .conf", "conf"), ("Переименовать", "rename"), ("Удалить", "delete")):
                kb.button(text=label, callback_data="shared:"+act+":"+did)
            kb.button(text="Все подключения", callback_data="shared:menu"); kb.adjust(1)
            text = "<b>"+html.escape(device["name"])+"</b>\nСтатус: "+("активно" if device["status"] == "active" else "неактивно")
            if device.get("endpointHost"):
                text += "\nСервер: " + html.escape(device["endpointHost"])
            await callback.message.answer(text, parse_mode="HTML", reply_markup=kb.as_markup())
    except APIError as error:
        await callback.message.answer(str(error))


@router.message(DeviceForm.name, F.text)
async def name_received(message: Message, state: FSMContext):
    if message.chat.type != "private":
        return
    data = await state.get_data()
    name = message.text.strip()
    if not 1 <= len(name) <= 40 or any(ord(c) < 32 for c in name):
        await message.answer("Введите название от 1 до 40 символов, без переносов строк.")
        return
    try:
        did = data.get("device_id")
        result = await api(message.from_user.id, "PATCH" if did else "POST", "/devices/"+did if did else "/devices", {"name":name})
        await state.clear()
        await show(message, message.from_user.id, account=result["account"])
    except APIError as error:
        await message.answer(str(error))


@router.message(PurchaseForm.promo, F.text, F.chat.type == "private")
async def promo_received(message: Message, state: FSMContext):
    try:
        await apply_promo(message, message.from_user.id, state, message.text.strip().upper())
    except APIError as error:
        await message.answer(str(error))


@router.message(PurchaseForm.first_device_name, F.text)
async def first_device_name_received(message: Message, state: FSMContext):
    if message.chat.type != "private":
        return
    name = message.text.strip()
    if not 1 <= len(name) <= 40 or any(ord(c) < 32 for c in name):
        await message.answer("Введите название от 1 до 40 символов, без переносов строк.")
        return
    await state.update_data(first_device_name=name)
    try:
        kb = await tariff_keyboard(message.from_user.id)
    except APIError as error:
        await message.answer(str(error))
        return
    await message.answer(
        f"Подключение «{html.escape(name)}» будет создано после оплаты. Выберите срок подписки:",
        reply_markup=kb.as_markup(), parse_mode="HTML",
    )


@router.message(F.web_app_data)
async def shared_webapp(message: Message, state: FSMContext):
    try:
        account = await account_for(message.from_user.id)
        await state.clear()
        await show(message, message.from_user.id, account=account)
    except APIError as error:
        await message.answer(str(error))
