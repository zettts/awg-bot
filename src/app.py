import asyncio
import logging
import warnings
import coloredlogs
from config import config
from aiogram import Bot, Dispatcher
from aiogram.utils.keyboard import InlineKeyboardBuilder
from handlers import setup_handlers
from datetime import datetime, timedelta
from database import Session, User, init_db, init_default_pricing

warnings.filterwarnings("ignore", category=DeprecationWarning)

# Настройка логирования
coloredlogs.install(level='info')
logger = logging.getLogger(__name__)

async def check_subscriptions(bot: Bot):
    """The panel expires keys automatically. Read the shared subscription for reminders."""
    from sqlalchemy import text
    while True:
        try:
            with Session() as session:
                reminders = session.execute(text("""
                    SELECT t.telegram_id, a.id, a.subscription_expires_at
                    FROM accounts a JOIN telegram_links t ON t.account_id=a.id
                    WHERE a.status='active' AND a.subscription_expires_at BETWEEN unixepoch() AND unixepoch()+86400
                    AND NOT EXISTS (SELECT 1 FROM email_notifications n WHERE n.account_id=a.id
                        AND n.notification_type='telegram_1_day' AND n.subscription_expires_at=a.subscription_expires_at)
                """)).all()
            for tid, account_id, expiry in reminders:
                try:
                    builder = InlineKeyboardBuilder()
                    builder.button(text="🔄 Продлить подписку", callback_data="shared:purchase")
                    await bot.send_message(tid, "⚠️ Ваша подписка истекает менее чем через сутки.", reply_markup=builder.as_markup())
                    with Session() as session:
                        session.execute(text("""INSERT OR IGNORE INTO email_notifications
                            (account_id,notification_type,subscription_expires_at,status,updated_at)
                            VALUES (:id,'telegram_1_day',:expiry,'sent',unixepoch())"""), {"id":account_id,"expiry":expiry})
                        session.commit()
                except Exception:
                    logger.warning("Could not send subscription reminder")
        except Exception:
            logger.exception("Subscription check failed")
        await asyncio.sleep(3600)

async def update_admins_status():
    """Обновляет статус администраторов в базе данных"""
    with Session() as session:
        # Сбрасываем статус администратора у всех пользователей
        session.query(User).update({User.is_admin: False})
        
        # Устанавливаем статус администратора для пользователей из config.ADMINS
        for admin_id in config.ADMINS:
            user = session.query(User).filter_by(telegram_id=admin_id).first()
            if user:
                user.is_admin = True
            else:
                # Если администратора нет в базе, создаем запись
                new_admin = User(
                    telegram_id=admin_id,
                    full_name=f"Admin {admin_id}",
                    is_admin=True,
                    subscription_end=datetime.now() + timedelta(days=365)
                )
                session.add(new_admin)
        
        session.commit()
    logger.info("✅ Admin status updated in database")

async def setup_bot_commands(bot: Bot):
    """Регистрация команд бота в меню Telegram"""
    from aiogram.types import BotCommand
    
    commands = [
        BotCommand(command="menu", description="📋 Главное меню"),
        BotCommand(command="renew", description="💵 Продлить подписку"),
        BotCommand(command="connect", description="✅ Подключить VPN"),
        BotCommand(command="stats", description="📊 Статистика"),
        BotCommand(command="help", description="ℹ️ Справка"),
    ]
    
    try:
        await bot.set_my_commands(commands)
        logger.info("✅ Bot commands registered successfully")
    except Exception as e:
        logger.error(f"❌ Failed to register bot commands: {e}")

async def main():
    bot = Bot(token=config.BOT_TOKEN)
    dp = Dispatcher()
    
    try:
        await init_db()
        logger.info("✅ Database initialized")

        # Обновляем статус администраторов
        await update_admins_status()
        await init_default_pricing()
    except Exception as e:
        logger.error(f"❌ Database initialization error: {e}")
        return
    
    try:
        # Регистрируем команды бота
        await setup_bot_commands(bot)
    except Exception as e:
        logger.error(f"❌ Bot commands setup error: {e}")
    
    try:
        setup_handlers(dp)
        logger.info("✅ Handlers registered")
    except Exception as e:
        logger.error(f"❌ Handler registration error: {e}")
        return
    
    # Запускаем фоновую задачу проверки подписок
    try:
        asyncio.create_task(check_subscriptions(bot))
    except Exception as e:
        logger.error(f"❌ Subscription check task failed to start: {e}")
    
    logger.info("ℹ️  Starting bot...")
    try:
        await dp.start_polling(bot)
    except Exception as e:
        logger.error(f"❌ Bot start error: {e}")
        return

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("👋 Stopping bot...")
        exit(0)
    except Exception as e:
        logger.error(f"❌ Main loop error: {e}")
        exit(1)