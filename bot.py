import os

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]


def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 پلنر", callback_data="planner")],
        [InlineKeyboardButton("✅ هبیت ترکر", callback_data="habits")],
    ])


def back_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data="menu")]])


async def delete_quietly(message):
    try:
        await message.delete()
    except Exception:
        pass


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await delete_quietly(update.message)
    await context.bot.send_message(
        update.effective_chat.id, "منوی اصلی:", reply_markup=main_menu()
    )


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "planner":
        await query.edit_message_text("📋 بخش پلنر (به‌زودی)", reply_markup=back_button())
    elif query.data == "habits":
        await query.edit_message_text("✅ بخش هبیت ترکر (به‌زودی)", reply_markup=back_button())
    else:
        await query.edit_message_text("منوی اصلی:", reply_markup=main_menu())


async def ignore_other(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        await delete_quietly(update.message)
        await context.bot.send_message(
            update.effective_chat.id, "لطفا فقط از کلیدها استفاده کنید"
        )


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, ignore_other))
    app.run_polling()


if __name__ == "__main__":
    main()
