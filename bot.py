
import logging
import asyncio
from collections import OrderedDict
import httpx
from telegram import Update, ChatPermissions
from telegram.ext import ApplicationBuilder, MessageHandler, filters, ContextTypes

# ==================== الإعدادات والمفاتيح ====================
BOT_TOKEN = "8952026625:AAHakCw_Xaej_QIbhHXoZ-X6tAWAVcJ8as4"
SE_USER = "340914713"
SE_SECRET = "xgHPf2Vt4dJypf5i8ryuRJW3RUYVm5W2"

SIGHTENGINE_URL = "https://api.sightengine.com/1.0/check.json"

# حدود ذكية لتوازن الدقة ومنع الأخطاء الكاذبة
STRICT_THRESHOLD = 0.72      # نسبة عالية جداً للمحتوى الإباحي الصريح
MODERATE_THRESHOLD = 0.85    # نسبة مرتفعة عند تداخل عدة مؤشرات
CACHE_MAX_SIZE = 512         # تخزين مؤقت لنتائج الصور لتسريع الفحص وتوفير الكوتا

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.WARNING,
)
logger = logging.getLogger("SilentGuardBot")

# كاش سريع في الذاكرة (LRU) لتجنب إعادة فحص نفس الصورة مراراً
scan_cache: OrderedDict[str, bool] = OrderedDict()
cache_lock = asyncio.Lock()


def put_cache(key: str, value: bool) -> None:
    scan_cache[key] = value
    scan_cache.move_to_end(key)
    while len(scan_cache) > CACHE_MAX_SIZE:
        scan_cache.popitem(last=False)


def evaluate_nsfw_score(data: dict) -> bool:
    """تقييم ذكي لنتائج الفحص بناءً على مؤشرات الصراحة والعري والحدود التراكمية."""
    if data.get("status") != "success":
        return False

    nudity = data.get("nudity", {})
    sexual_activity = float(nudity.get("sexual_activity", 0.0) or 0.0)
    sexual_display = float(nudity.get("sexual_display", 0.0) or 0.0)
    erotica = float(nudity.get("erotica", 0.0) or 0.0)
    very_suggestive = float(nudity.get("very_suggestive", 0.0) or 0.0)

    # أعلى درجة مباشرة للمحتوى الصريح
    primary_max = max(sexual_activity, sexual_display, erotica)
    if primary_max >= STRICT_THRESHOLD:
        return True

    # تقييم مركب ذكي لو كانت المؤشرات متقاربة ومرتفعة معاً
    combined_signal = (primary_max * 0.75) + (very_suggestive * 0.25)
    if combined_signal >= MODERATE_THRESHOLD and primary_max >= 0.55:
        return True

    return False


async def is_photo_nsfw(client: httpx.AsyncClient, unique_id: str, photo_url: str) -> bool:
    """فحص الصورة بسرعة مع استخدام الكاش."""
    async with cache_lock:
        if unique_id in scan_cache:
            scan_cache.move_to_end(unique_id)
            return scan_cache[unique_id]

    try:
        response = await client.get(
            SIGHTENGINE_URL,
            params={
                "url": photo_url,
                "models": "nudity-2.1",
                "api_user": SE_USER,
                "api_secret": SE_SECRET,
            },
            timeout=10.0,
        )
        response.raise_for_status()
        payload = response.json()
        verdict = evaluate_nsfw_score(payload)

        async with cache_lock:
            put_cache(unique_id, verdict)

        return verdict
    except Exception as exc:
        logger.warning("Scan request issue: %s", exc)
        return False


async def enforce_restriction(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int) -> None:
    """حذف الصورة فوراً وتقييد العضو وإرسال التنبيه المحدد."""
    message = update.effective_message
    user = update.effective_user

    # حذف الصورة أولاً بأقصى سرعة
    if message:
        try:
            await message.delete()
        except Exception as exc:
            logger.warning("Failed to delete photo: %s", exc)

    # تقييد العضو من إرسال الرسائل والميديا والروابط
    permissions = ChatPermissions(
        can_send_messages=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )
    try:
        await context.bot.restrict_chat_member(
            chat_id=chat_id,
            user_id=user_id,
            permissions=permissions,
        )
    except Exception as exc:
        logger.warning("Failed to restrict user %s: %s", user_id, exc)

    # إرسال التنبيه المطلوب فقط عند اكتشاف المخالفة
    mention = user.mention_html() if user else f"<code>{user_id}</code>"
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"تم كشف اباحيه العقوبه تقييد\nالمستخدم: {mention}",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("Failed to send notice: %s", exc)


async def scan_group_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """معالج صامت يفحص صور الجروب فقط دون أي ردود على الصور السليمة."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not message.photo or not chat or not user:
        return

    # استثناء المشرفين ومنشئ الجروب
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if member.status in ("administrator", "creator"):
            return
    except Exception:
        return

    # اختيار أعلى دقة متاحة للصورة للفحص الأدق
    best_photo = message.photo[-1]
    try:
        tg_file = await context.bot.get_file(best_photo.file_id)
        photo_url = tg_file.file_path
    except Exception:
        return

    if not photo_url:
        return

    http_client: httpx.AsyncClient = context.bot_data["http_client"]
    nsfw_detected = await is_photo_nsfw(http_client, best_photo.file_unique_id, photo_url)

    if nsfw_detected:
        await enforce_restriction(update, context, user.id, chat.id)


async def post_init(application) -> None:
    application.bot_data["http_client"] = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        timeout=10.0,
    )


async def post_shutdown(application) -> None:
    client: httpx.AsyncClient | None = application.bot_data.get("http_client")
    if client:
        await client.aclose()


def main() -> None:
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(True)
        .build()
    )

    # يعمل في الجروبات والسوبر جروب فقط على الصور، وصامت تماماً لباقي الرسائل
    app.add_handler(
        MessageHandler(
            filters.PHOTO & filters.ChatType.GROUPS,
            scan_group_photo,
        )
    )

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
  
