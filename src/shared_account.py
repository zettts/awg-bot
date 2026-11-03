"""Telegram UI backed by the same accounts/devices as the website."""
import html
import io
import os
from datetime import datetime, timezone

import aiohttp
from aiogram import Router, F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, BufferedInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from config import config
from database import get_user

router = Router(name="shared_account")
BASE = os.getenv("TOPVPN_ACCOUNT_API_URL", "http://10.20.0.2:8090/v1").rstrip("/")
TOKEN = os.getenv("TOPVPN_BOT_API_TOKEN", "")
SITE = "https://topvpn.site"


class DeviceForm(StatesGroup):
    name = State()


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


def keyboard(account=None):
    kb = InlineKeyboardBuilder()
    if account:
        for device in account.get("devices", []):
            kb.button(text=device["name"], callback_data="shared:device:" + device["id"])
        if len(account.get("devices", [])) < account.get("deviceLimit", 5):
            kb.button(text="➕ Добавить подключение", callback_data="shared:add")
        kb.button(text="🔄 Обновить", callback_data="shared:menu")
        kb.button(text="💳 Оплатить / продлить", url=SITE + "/account/")
    else:
        kb.button(text="Создать аккаунт", url=SITE + "/#registration")
        kb.button(text="Привязать существующий кабинет", url=SITE + "/account/#telegram")
        kb.button(text="Проверить привязку", callback_data="shared:menu")
    kb.button(text="Кабинет на сайте", url=SITE + "/account/")
    kb.button(text="Поддержка", url=SITE + "/support/")
    kb.adjust(1)
    return kb


async def account_for(tid, legacy=True):
    result = await api(tid, "GET", "/account")
    if not result and legacy:
        user = await get_user(tid)
        if user and user.awg_profile_data:
            raise SkipHandler()
    return result["account"] if result else None


async def show(message, tid, edit=False, account=None):
    if account is None:
        account = await account_for(tid, legacy=False)
    if account:
        expiry = account.get("subscriptionExpiresAt", 0)
        until = datetime.fromtimestamp(expiry, timezone.utc).strftime("%d.%m.%Y %H:%M UTC") if expiry else "нет подписки"
        text = (f"<b>TopVPN · {html.escape(account['username'])}</b>\n"
                f"Подписка до: {until}\n"
                f"Подключения: {len(account.get('devices', []))} из {account.get('deviceLimit', 5)}\n\n"
                "На сайте и в Telegram доступны одни и те же подключения.")
    else:
        text = ("<b>TopVPN</b>\n\nСоздайте аккаунт на сайте или войдите в свой кабинет. "
                "В разделе «Telegram» нажмите «Привязать Telegram» и откройте ссылку в этом боте.\n\n"
                "После привязки здесь будут ваши подключения и подписка.")
    kb = keyboard(account)
    if tid in config.ADMINS:
        kb.button(text="Админ. меню", callback_data="admin_menu")
    if edit:
        # Always replace the previous text so returning from a form is predictable.
        await message.edit_text(text, parse_mode="HTML", reply_markup=kb.as_markup())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb.as_markup())


@router.message(Command("start", "menu", "connect", "stats", "renew", "link"))
async def entry(message: Message, state: FSMContext):
    if message.chat.type != "private":
        await message.answer("Откройте личный чат с ботом для управления VPN.")
        return
    try:
        args = (message.text or "").split(maxsplit=1)
        if len(args) == 2 and args[1].startswith("link_"):
            await api(message.from_user.id, "POST", "/internal/telegram/link",
                      {"telegramId": message.from_user.id, "code": args[1][5:]})
            await message.answer("✅ Telegram привязан к кабинету.")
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
        if len(parts) < 2 or parts[1] not in {"menu", "add", "device", "rename", "key", "conf", "delete", "confirm"}:
            return
        action = parts[1]
        if action not in {"menu", "add"} and len(parts) != 3:
            return
        account = await account_for(tid, legacy=False)
        if action == "menu" or not account:
            await state.clear()
            await show(callback.message, tid, account=account)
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
            await callback.message.answer("<b>"+html.escape(device["name"])+"</b>\nСтатус: "+("активно" if device["status"] == "active" else "неактивно"), parse_mode="HTML", reply_markup=kb.as_markup())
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


@router.message(F.web_app_data)
async def shared_webapp(message: Message, state: FSMContext):
    try:
        account = await account_for(message.from_user.id)
        await state.clear()
        await show(message, message.from_user.id, account=account)
    except APIError as error:
        await message.answer(str(error))
