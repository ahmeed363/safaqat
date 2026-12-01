import os
import sys
import sqlite3
import asyncio
import hmac
import hashlib
import time
from typing import Optional, Dict, Any, List
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Query, Body, Request, Response, Depends, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse
from pydantic import BaseModel

# Add root directory to path
sys.path.insert(0, os.path.abspath("."))

from config.settings import settings
from database.db_manager import db
from telegram import Bot

tg_application_instance = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    """إدارة دورة حياة السيرفر: مزامنة Turso Cloud وتشغيل بوت التليجرام مباشرة داخل حلقة asyncio الرئيسية"""
    global tg_application_instance

    # 1. استيراد أحدث نسخة من قاعدة بيانات Turso Cloud عند الإقلاع
    try:
        from database.turso_sync import sync_from_turso_on_boot
        sync_from_turso_on_boot()
    except Exception as e:
        print(f"[Lifespan] ⚠️ تعذر المزامنة من Turso: {e}")

    token = os.getenv("TELEGRAM_BOT_TOKEN") or settings.TELEGRAM_BOT_TOKEN
    
    if token:
        try:
            print("[Lifespan] 🤖 بدء تهيئة وتشغيل بوت التليجرام...")
            from bot.telegram_bot import create_telegram_app
            tg_application_instance = create_telegram_app()
            await tg_application_instance.initialize()
            await tg_application_instance.start()
            await tg_application_instance.updater.start_polling(drop_pending_updates=False)
            print("[Lifespan] 🚀 بوت التليجرام يعمل الآن ويستقبل الرسائل بنجاح!")
        except Exception as e:
            print(f"[Lifespan] ⚠️ تعذر تشغيل بوت التليجرام: {e}")
            import traceback
            traceback.print_exc()

    yield

    if tg_application_instance:
        try:
            print("[Lifespan] 🛑 إيقاف بوت التليجرام...")
            await tg_application_instance.updater.stop()
            await tg_application_instance.stop()
            await tg_application_instance.shutdown()
        except Exception as e:
            print(f"[Lifespan] ⚠️ خطأ أثناء إيقاف البوت: {e}")

app = FastAPI(title="رادار صفقات غزة - لوحة تحكم الإدارة", version="1.0.0", lifespan=lifespan)

TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "dashboard.html")
LOGIN_TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "login.html")
OFFERS_TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "offers.html")
SUBMIT_TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "submit.html")
SESSION_COOKIE_NAME = "safaqat_admin_session"

# --- Authentication Helpers ---

def create_session_token(username: str, duration_seconds: int = 7 * 86400) -> str:
    """توليد رمز جلسة موقع مشفر بتقنية HMAC-SHA256"""
    expires_at = int(time.time() + duration_seconds)
    payload = f"{username}:{expires_at}"
    secret = getattr(settings, "SECRET_KEY", "safaqat-secure-admin-session-key-2026")
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"

def verify_session_token(token: Optional[str]) -> bool:
    """التحقق من صحة وصلاحية رمز الجلسة"""
    if not token:
        return False
    try:
        parts = token.split(":")
        if len(parts) != 3:
            return False
        username, exp_str, sig = parts
        if int(exp_str) < time.time():
            return False
        secret = getattr(settings, "SECRET_KEY", "safaqat-secure-admin-session-key-2026")
        expected_sig = hmac.new(secret.encode(), f"{username}:{exp_str}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, sig):
            return False
        expected_user = getattr(settings, "ADMIN_USERNAME", "admin")
        return hmac.compare_digest(username, expected_user)
    except Exception:
        return False

def is_authenticated(request: Request) -> bool:
    """فحص ما إذا كان المستخدم مسجل الدخول حالياً"""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return verify_session_token(token)

async def require_admin(request: Request) -> bool:
    """حاجز أمني لمنع أي طلبات API غير مصرح بها"""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token and "Authorization" in request.headers:
        auth_header = request.headers["Authorization"]
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()

    if not verify_session_token(token):
        raise HTTPException(
            status_code=401, 
            detail="جلسة العمل غير صالحة أو منتهية. يرجى تسجيل الدخول أولاً."
        )
    return True

# --- Schemas ---

class LoginPayload(BaseModel):
    username: str
    password: str
    remember: Optional[bool] = True

class DealUpdatePayload(BaseModel):
    product_name: str
    price: float
    summary_ar: Optional[str] = ""
    location: Optional[str] = ""

class CustomTestDealPayload(BaseModel):
    product_name: str
    price: float
    store_name: Optional[str] = "متجر تجريبي"
    location: Optional[str] = "قطاع غزة"
    summary_ar: Optional[str] = ""
    currency: Optional[str] = "ILS"

class StoreCreatePayload(BaseModel):
    url: str
    name: str
    city_area: Optional[str] = "مدينة غزة"
    category: Optional[str] = "تموين وسوبرماركت"
    phone: Optional[str] = ""

class StoreUpdatePayload(BaseModel):
    name: str
    city_area: str
    category: Optional[str] = "تموين وسوبرماركت"
    phone: Optional[str] = ""
    url: Optional[str] = ""

class BroadcastPayload(BaseModel):
    message: str
    attach_share_button: bool = False
    button_text: Optional[str] = "📤 مشاركة فورية على تليجرام"
    target: Optional[str] = "subscribers"  # subscribers | channel

class ReferralGatePayload(BaseModel):
    enabled: bool
    required_count: int = 5
    admin_preview_lock: Optional[bool] = None

class DigestSendPayload(BaseModel):
    image_base64: str
    caption: Optional[str] = ""

class MerchantSubmitPayload(BaseModel):
    store_name: str
    city_area: str
    phone: Optional[str] = ""
    product_name: str
    price: float
    currency: Optional[str] = "ILS"
    notes: Optional[str] = ""

class PublicTrackSearchPayload(BaseModel):
    query: str

class PartnerClickPayload(BaseModel):
    store_name: str
    deal_id: Optional[int] = 0

# --- Web Endpoints ---

@app.api_route("/login", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_login(request: Request):
    """عرض صفحة تسجيل الدخول إلى لوحة التحكم"""
    if is_authenticated(request):
        return RedirectResponse(url="/", status_code=302)
    if not os.path.exists(LOGIN_TEMPLATE_PATH):
        raise HTTPException(status_code=404, detail="Login template not found")
    with open(LOGIN_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)

@app.post("/api/login")
async def login_endpoint(payload: LoginPayload):
    """التحقق من بيانات الدخول وتعيين كوكيز الجلسة المشفر"""
    admin_user = getattr(settings, "ADMIN_USERNAME", "admin")
    admin_pass = getattr(settings, "ADMIN_PASSWORD", "safaqat2026")

    is_user_ok = hmac.compare_digest(payload.username.strip(), admin_user)
    is_pass_ok = hmac.compare_digest(payload.password, admin_pass)

    if not (is_user_ok and is_pass_ok):
        return JSONResponse(
            status_code=401,
            content={"status": "error", "message": "اسم المستخدم أو كلمة المرور غير صحيحة"}
        )

    # 30 يوماً إذا تم تفعيل 'تذكرني'، وإلا 7 أيام
    duration = (30 if payload.remember else 7) * 86400
    token = create_session_token(admin_user, duration)

    resp = JSONResponse(
        status_code=200,
        content={"status": "ok", "message": "تم تسجيل الدخول بنجاح", "redirect": "/"}
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=duration,
        httponly=True,
        samesite="lax",
        path="/"
    )
    return resp

@app.get("/logout")
async def logout_get():
    """تسجيل الخروج وإعادة التوجيه لصفحة الدخول"""
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp

@app.post("/api/logout")
async def logout_post():
    """تسجيل الخروج عبر طلب API"""
    resp = JSONResponse(
        status_code=200,
        content={"status": "ok", "message": "تم تسجيل الخروج بنجاح", "redirect": "/login"}
    )
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_dashboard(request: Request):
    """عرض صفحة لوحة تحكم الإدارة الرئيسية (محمية بتسجيل الدخول)"""
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=302)
    if not os.path.exists(TEMPLATE_PATH):
        raise HTTPException(status_code=404, detail="Template not found")
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)

@app.api_route("/gaza", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/offers", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_public_offers(request: Request):
    """عرض الواجهة العامة المجانية لعروض اليوم في غزة مع تتبع مصدر الزيارة"""
    if request.method == "GET":
        ref = str(request.query_params.get("ref") or "").strip().lower()
        src_map = {"fb": "facebook", "facebook": "facebook", "tg": "telegram", "telegram": "telegram", "wa": "whatsapp", "whatsapp": "whatsapp"}
        src = src_map.get(ref, ref or "direct")
        db.log_analytics_event("visit", "gaza", source=src)
    if not os.path.exists(OFFERS_TEMPLATE_PATH):
        raise HTTPException(status_code=404, detail="Offers page not found")
    with open(OFFERS_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)

@app.api_route("/submit", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_merchant_submit():
    """بوابة التجار المجانية لإضافة عرض جديد"""
    if not os.path.exists(SUBMIT_TEMPLATE_PATH):
        raise HTTPException(status_code=404, detail="Submit page not found")
    with open(SUBMIT_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)

@app.post("/api/public/track_search")
async def track_public_search(payload: PublicTrackSearchPayload):
    """تسجيل كلمات البحث العامة من الزوار لمعرفة السلع الأكثر طلباً"""
    q = str(payload.query or "").strip()
    if len(q) >= 2:
        db.log_analytics_event("search", q, source="web")
    return {"status": "ok"}

@app.post("/api/public/partner_click")
async def track_partner_click(payload: PartnerClickPayload):
    """تسجيل نقرات التواصل مع الشركاء المعتمدين لإثبات العائد للتاجر"""
    sname = str(payload.store_name or "").strip()
    if sname:
        db.log_analytics_event("partner_click", sname, source=str(payload.deal_id or ""))
    return {"status": "ok"}

@app.post("/api/public/submit_deal")
async def submit_merchant_deal(payload: MerchantSubmitPayload):
    """استلام عرض تاجر جديد وحفظه للمراجعة مع تنبيه الإدارة على تليجرام"""
    if len(payload.store_name.strip()) < 2 or len(payload.product_name.strip()) < 2 or payload.price <= 0:
        raise HTTPException(status_code=400, detail="يرجى إدخال اسم المتجر واسم السلعة وسعر صالح")

    sub_id = db.create_merchant_submission(
        store_name=payload.store_name,
        city_area=payload.city_area,
        phone=payload.phone or "",
        product_name=payload.product_name,
        price=payload.price,
        currency=payload.currency or "ILS",
        notes=payload.notes or "",
    )

    if settings.TELEGRAM_BOT_TOKEN and settings.ADMIN_TELEGRAM_ID:
        try:
            async with Bot(token=settings.TELEGRAM_BOT_TOKEN) as bot:
                msg = (
                    f"🏪 **طلب عرض جديد من تاجر (#{sub_id})**\n\n"
                    f"• **المتجر:** {payload.store_name}\n"
                    f"• **المنطقة:** {payload.city_area}\n"
                    f"• **الهاتف:** `{payload.phone or 'غير مرفق'}`\n"
                    f"• **السلعة:** {payload.product_name}\n"
                    f"• **السعر:** {payload.price} {payload.currency or 'ILS'}\n"
                    f"• **ملاحظات:** {payload.notes or '-'}\n\n"
                    f"👇 راجعه واعتمد نشره من لوحة التحكم ← تبويب *تحليلات وطلبات التجار*."
                )
                await bot.send_message(chat_id=str(settings.ADMIN_TELEGRAM_ID), text=msg, parse_mode="Markdown")
        except Exception:
            pass

    return {"status": "ok", "submission_id": sub_id, "message": "تم استلام عرضك بنجاح! ستتم مراجعته ونشره في دليل الأسعار وتليجرام وفيسبوك قريباً."}

def _extract_general_area(raw_loc: str, store_area: str = "") -> str:
    """استدعاء الدالة المشتركة لتحديد المحافظة العامة"""
    from core.digest_scheduler import extract_general_area
    return extract_general_area(raw_loc, store_area)

def _normalize_whatsapp_phone(raw_phone: str) -> tuple[str, str]:
    """تطبيع رقم الجوال للعرض المحلي ولرابط واتساب المباشر"""
    import re
    arabic_digits = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
    s = str(raw_phone or "").translate(arabic_digits)
    # أخذ أول رقم عند وجود أكثر من رقم مفصول بفاصلة
    first_part = re.split(r"[,،/|\n]", s)[0]
    digits = re.sub(r"\D", "", first_part)
    if not digits or len(digits) < 7:
        return "", ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("05") and len(digits) == 10:
        return digits, "970" + digits[1:]
    if digits.startswith("970") or digits.startswith("972"):
        local = "0" + digits[3:] if len(digits) >= 12 else digits
        return local, digits
    return digits, digits


def _is_fresh_deal(post_time_text: str, creation_time: Any) -> bool:
    """تحديد هل العرض حديث (اليوم أو أمس أو خلال 48 ساعة)"""
    pt = str(post_time_text or "")
    if any(k in pt for k in ("اليوم", "أمس", "ساعة", "ساعات", "دقيقة", "دقائق", "الآن")):
        return True
    try:
        ct = int(creation_time or 0)
        if ct > 0 and (time.time() - ct) <= 48 * 3600:
            return True
    except Exception:
        pass
    return False


@app.get("/api/public/deals")
async def get_public_deals(limit: int = Query(120, ge=10, le=200)):
    """جلب أحدث الصفقات للعرض العام: فتح اسم وواتساب الشريك المعتمد، وإخفاء غير الشريك"""
    from core.ai_evaluator import is_invalid_product_name
    from core.price_insights import compute_price_insight
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM stores WHERE is_verified = 1")
        stores_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM deals WHERE is_bargain = 1 AND (post_time_text LIKE 'اليوم%' OR created_at >= date('now'))")
        today_deals_count = cursor.fetchone()[0]

        cursor.execute("""
        SELECT d.id, d.product_name, d.price, d.currency, d.location, d.post_time_text, d.creation_time,
               d.phone_contact, s.name as store_name, s.phone as store_phone,
               s.city_area as store_area, s.category as store_category, COALESCE(s.is_partner, 0) as is_partner
        FROM deals d
        LEFT JOIN stores s ON d.store_id = s.id
        WHERE d.is_bargain = 1
        ORDER BY
            CASE
                WHEN d.post_time_text LIKE 'اليوم%' THEN 1
                WHEN d.post_time_text LIKE 'أمس%' THEN 2
                ELSE 3
            END ASC,
            COALESCE(s.is_partner, 0) DESC,
            COALESCE(d.creation_time, 0) DESC,
            d.id DESC
        LIMIT ?
        """, (limit,))
        rows = [dict(r) for r in cursor.fetchall()]

    public_deals = []
    for r in rows:
        p_name = str(r.get("product_name") or "").strip()
        if is_invalid_product_name(p_name):
            continue
        curr_raw = str(r.get("currency") or "ILS").upper()
        curr_label = "شيكل" if curr_raw in ("ILS", "NIS", "SHEKEL", "شيكل") else ("$" if curr_raw in ("USD", "دولار") else curr_raw)
        try:
            p_val = float(r.get("price", 0))
            p_str = str(int(p_val)) if p_val.is_integer() else f"{p_val:.1f}".rstrip("0").rstrip(".")
        except Exception:
            p_str = str(r.get("price", ""))

        insight = compute_price_insight(p_name, r.get("price"), curr_raw, rows, deal_id=r["id"])
        is_partner = bool(r.get("is_partner", 0))
        phone_disp, phone_wa = ("", "")
        if is_partner:
            phone_disp, phone_wa = _normalize_whatsapp_phone(r.get("store_phone") or r.get("phone_contact") or "")

        public_deals.append({
            "id": r["id"],
            "product_name": p_name,
            "price": p_str,
            "currency": curr_label,
            "area": _extract_general_area(r.get("location", ""), r.get("store_area", "")),
            "post_time_text": r.get("post_time_text") or "اليوم",
            "category": r.get("store_category") or "عام",
            "is_partner": is_partner,
            "store_name": (r.get("store_name") or "") if is_partner else None,
            "phone": phone_disp if is_partner else "",
            "whatsapp": phone_wa if is_partner else "",
            "is_fresh": _is_fresh_deal(r.get("post_time_text", ""), r.get("creation_time")),
            "drop_pct": insight["drop_pct"] if insight else None,
            "avg_price": insight["avg_price"] if insight else None,
        })

    return {
        "stores_count": stores_count,
        "today_deals_count": today_deals_count,
        "deals": public_deals,
    }

# --- API Endpoints ---

@app.api_route("/api/health", methods=["GET", "HEAD"])
def health_status():
    """فحص سلامة السيرفر ومتغيرات البيئة السحابية (مفتوح لفحص Render Health Checks)"""
    import os
    from config.settings import settings
    return {
        "status": "healthy",
        "has_telegram_bot_token": bool(os.getenv("TELEGRAM_BOT_TOKEN") or settings.TELEGRAM_BOT_TOKEN),
        "has_gemini_api_key": bool(os.getenv("GEMINI_API_KEY") or settings.GEMINI_API_KEY),
        "has_turso_db": bool(os.getenv("TURSO_DATABASE_URL") or os.getenv("TURSO_AUTH_TOKEN")),
        "verified_stores": len(db.get_all_stores(verified_only=True)),
        "night_mode": getattr(settings, "NIGHT_MODE_ENABLED", True)
    }

@app.get("/api/stats")
async def get_stats(_: bool = Depends(require_admin)):
    """إحصائيات المنظومة الحية"""
    return db.get_system_stats()

@app.get("/api/deals")
async def get_deals(limit: int = 150, _: bool = Depends(require_admin)):
    """جلب أحدث الصفقات المسجلة بالرادار"""
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        SELECT d.*, s.name as store_name, s.url as store_url 
        FROM deals d 
        LEFT JOIN stores s ON d.store_id = s.id 
        ORDER BY 
            CASE 
                WHEN d.post_time_text LIKE 'اليوم%' THEN 1 
                WHEN d.post_time_text LIKE 'أمس%' THEN 2 
                ELSE 3 
            END ASC,
            COALESCE(d.creation_time, 0) DESC,
            d.id DESC
        LIMIT ?
        """, (limit,))
        return [dict(row) for row in cursor.fetchall()]

@app.put("/api/deals/{deal_id}")
async def update_deal_endpoint(deal_id: int, payload: DealUpdatePayload, _: bool = Depends(require_admin)):
    """تعديل بيانات صفقة وسعرها"""
    success = db.update_deal(
        deal_id=deal_id,
        product_name=payload.product_name,
        price=payload.price,
        summary_ar=payload.summary_ar or "",
        location=payload.location or ""
    )
    if not success:
        raise HTTPException(status_code=404, detail="الصفقة غير موجودة")
    return {"status": "ok", "message": "تم تحديث الصفقة بنجاح"}

@app.delete("/api/deals/{deal_id}")
async def delete_deal_endpoint(deal_id: int, _: bool = Depends(require_admin)):
    """حذف صفقة من المنظومة"""
    success = db.delete_deal(deal_id)
    if not success:
        raise HTTPException(status_code=404, detail="الصفقة غير موجودة")
    return {"status": "ok", "message": "تم حذف الصفقة بنجاح"}

@app.post("/api/deals/{deal_id}/test_send")
async def test_send_deal_endpoint(deal_id: int, _: bool = Depends(require_admin)):
    """إرسال بطاقة صفقة محددة مباشرة إلى تليجرام الإدارة كتجربة عمل"""
    token = settings.TELEGRAM_BOT_TOKEN
    admin_id = settings.ADMIN_TELEGRAM_ID
    if not token or not admin_id:
        raise HTTPException(status_code=500, detail="إعدادات التليجرام غير مكتملة")

    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        SELECT d.*, s.name as store_name, s.url as store_url 
        FROM deals d 
        LEFT JOIN stores s ON d.store_id = s.id 
        WHERE d.id = ?
        """, (deal_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="الصفقة غير موجودة")
        deal = dict(row)

    from bot.telegram_bot import render_deal_card
    card_text = "🧪 **[معاينة بطاقة عرض - تجربة لوحة التحكم]**\n\n" + render_deal_card(deal, is_admin=True, is_broadcast=True, compact=False)
    
    from telegram import Bot, InlineKeyboardMarkup, InlineKeyboardButton
    async with Bot(token=token) as bot:
        reply_markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("👁️ فتح تفاصيل العرض", callback_data=f"deal_expand:{deal_id}")
        ]])
        try:
            await bot.send_message(
                chat_id=str(admin_id),
                text=card_text,
                parse_mode="Markdown",
                protect_content=True,
                reply_markup=reply_markup
            )
        except Exception:
            await bot.send_message(
                chat_id=str(admin_id),
                text=card_text.replace("*", "").replace("`", ""),
                protect_content=True,
                reply_markup=reply_markup
            )

    return {"status": "ok", "message": f"تم إرسال بطاقة ({deal['product_name']}) بنجاح إلى تليجرام الإدارة! 🚀"}

@app.post("/api/deals/test_custom")
async def test_custom_deal_endpoint(payload: CustomTestDealPayload, _: bool = Depends(require_admin)):
    """إرسال بطاقة تجريبية مخصصة بالسلعة والسعر المحددين إلى تليجرام الإدارة"""
    token = settings.TELEGRAM_BOT_TOKEN
    admin_id = settings.ADMIN_TELEGRAM_ID
    if not token or not admin_id:
        raise HTTPException(status_code=500, detail="إعدادات التليجرام غير مكتملة")

    fake_deal = {
        "id": 999999,
        "product_name": payload.product_name,
        "price": payload.price,
        "currency": payload.currency or "ILS",
        "store_name": payload.store_name or "متجر تجريبي",
        "location": payload.location or "قطاع غزة",
        "summary_ar": payload.summary_ar or f"عرض تجريبي لـ {payload.product_name} بسعر {payload.price} {payload.currency or 'ILS'}",
        "post_time_text": "الآن مباشرة ⚡",
        "raw_post_url": "https://facebook.com",
        "phone_contact": "0590000000"
    }

    from bot.telegram_bot import render_deal_card
    card_text = "🧪 **[إرسال تجريبي مخصص من لوحة التحكم]**\n\n" + render_deal_card(fake_deal, is_admin=True, is_broadcast=True, compact=False)
    
    from telegram import Bot
    async with Bot(token=token) as bot:
        try:
            await bot.send_message(
                chat_id=str(admin_id),
                text=card_text,
                parse_mode="Markdown",
                protect_content=True
            )
        except Exception:
            await bot.send_message(
                chat_id=str(admin_id),
                text=card_text.replace("*", "").replace("`", ""),
                protect_content=True
            )

    return {"status": "ok", "message": f"تم إرسال التجربة لـ ({payload.product_name}) بنجاح إلى تليجرام الإدارة! 🚀"}

@app.get("/api/digest")
async def get_daily_digest(slot_hour: Optional[int] = None, _: bool = Depends(require_admin)):
    """توليد قائمة متنوعة من أقوى وأرخص عروض اليوم مع 6 صيغ منشورات مختلفة"""
    from core.digest_scheduler import get_digest_data
    return get_digest_data(limit=80, slot_hour=slot_hour)

@app.get("/api/fb_post_generator")
async def generate_manual_facebook_post(
    count: int = Query(20, ge=3, le=60),
    product: str = Query(""),
    area: str = Query(""),
    include_store: bool = Query(True),
    group_safe: bool = Query(True),
    _: bool = Depends(require_admin),
):
    """توليد منشور فيسبوك نصي منسق جاهز للنسخ والنشر اليدوي (الكل / حسب سلعة / حسب المدينة)"""
    import re
    from core.ai_evaluator import is_invalid_product_name
    from core.digest_scheduler import get_gaza_now, MONTHS_AR

    raw_prod = str(product or "").strip()
    prod_terms_orig = [t.strip() for t in re.split(r"[-،,/+\n]+", raw_prod) if len(t.strip()) >= 2]
    if not prod_terms_orig and len(raw_prod) >= 1:
        prod_terms_orig = [raw_prod]
    prod_terms = [t.lower() for t in prod_terms_orig]
    area_q = str(area or "").strip()

    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        SELECT d.id, d.product_name, d.price, d.currency, d.location, d.summary_ar, d.post_time_text,
               s.name AS store_name, s.city_area AS store_area
        FROM deals d
        LEFT JOIN stores s ON d.store_id = s.id
        WHERE d.is_bargain = 1 AND d.price > 0
        ORDER BY
            CASE
                WHEN d.post_time_text LIKE 'اليوم%' THEN 1
                WHEN d.post_time_text LIKE 'أمس%' THEN 2
                ELSE 3
            END ASC,
            COALESCE(d.creation_time, 0) DESC,
            d.id DESC
        LIMIT 800
        """)
        rows = [dict(r) for r in cursor.fetchall()]

    def _format_fb_item(r: Dict[str, Any], gen_area: str, p_name: str) -> Dict[str, Any]:
        curr_raw = str(r.get("currency") or "ILS").upper()
        curr_label = "شيكل" if curr_raw in ("ILS", "NIS", "SHEKEL", "شيكل") else ("$" if curr_raw in ("USD", "دولار") else curr_raw)
        try:
            p_val = float(r.get("price", 0))
            p_str = str(int(p_val)) if p_val.is_integer() else f"{p_val:.1f}".rstrip("0").rstrip(".")
        except Exception:
            p_str = str(r.get("price", ""))
        return {
            "id": r["id"],
            "product_name": p_name,
            "price": p_str,
            "currency": curr_label,
            "area": gen_area,
            "store_name": str(r.get("store_name") or "متجر معتمد").strip(),
        }

    if len(prod_terms) > 1:
        # توزيع متوازن بالتناوب مع منع التكرار المتطابق
        buckets: Dict[str, List[Dict[str, Any]]] = {t: [] for t in prod_terms}
        seen_keys_bucket = set()
        for r in rows:
            p_name = str(r.get("product_name") or "").strip()
            if is_invalid_product_name(p_name):
                continue
            gen_area = _extract_general_area(r.get("location", ""), r.get("store_area", ""))
            raw_area_blob = f"{r.get('location', '')} {r.get('store_area', '')} {gen_area}"
            if area_q and area_q != "الكل" and (area_q not in raw_area_blob and gen_area != area_q):
                continue
            fmt = _format_fb_item(r, gen_area, p_name)
            dedup_key = (fmt["product_name"].lower(), fmt["price"], fmt["store_name"] if include_store else fmt["area"])
            if dedup_key in seen_keys_bucket:
                continue
            hay = f"{p_name} {r.get('summary_ar') or ''}".lower()
            for t in prod_terms:
                if t in hay:
                    seen_keys_bucket.add(dedup_key)
                    buckets[t].append(fmt)
                    break
        items = []
        seen_ids = set()
        idx_per = {t: 0 for t in prod_terms}
        while len(items) < count:
            added_any = False
            for t in prod_terms:
                while idx_per[t] < len(buckets[t]):
                    cand = buckets[t][idx_per[t]]
                    idx_per[t] += 1
                    if cand["id"] not in seen_ids:
                        seen_ids.add(cand["id"])
                        items.append(cand)
                        added_any = True
                        break
                if len(items) >= count:
                    break
            if not added_any:
                break
    else:
        items = []
        seen_keys = set()
        single_t = prod_terms[0] if prod_terms else ""
        for r in rows:
            p_name = str(r.get("product_name") or "").strip()
            if is_invalid_product_name(p_name):
                continue
            gen_area = _extract_general_area(r.get("location", ""), r.get("store_area", ""))
            raw_area_blob = f"{r.get('location', '')} {r.get('store_area', '')} {gen_area}"
            if single_t and single_t not in p_name.lower() and single_t not in str(r.get("summary_ar") or "").lower():
                continue
            if area_q and area_q != "الكل" and (area_q not in raw_area_blob and gen_area != area_q):
                continue
            fmt = _format_fb_item(r, gen_area, p_name)
            dedup_key = (fmt["product_name"].lower(), fmt["price"], fmt["store_name"] if include_store else fmt["area"])
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            items.append(fmt)
            if len(items) >= count:
                break

    now_gaza = get_gaza_now()
    date_ar = f"{now_gaza.day} {MONTHS_AR.get(now_gaza.month, '')}"
    prod_display = "، ".join(prod_terms_orig)

    if prod_display and area_q and area_q != "الكل":
        header = f"أسعار ({prod_display}) في {area_q} اليوم ({date_ar}):"
    elif prod_display:
        header = f"مقارنة أسعار ({prod_display}) في محلات غزة اليوم ({date_ar}):"
    elif area_q and area_q != "الكل":
        header = f"أسعار وعروض اليوم في {area_q} ({date_ar}):"
    else:
        header = f"تحديث أسعار أبرز {len(items)} عرض في أسواق غزة اليوم ({date_ar}):"

    single_area = bool(area_q and area_q != "الكل")
    lines = []
    for it in items:
        store_part = f" - {it['store_name']}" if include_store else ""
        area_part = "" if single_area else f" ({it['area']})"
        lines.append(f"• {it['product_name']}: {it['price']} {it['currency']}{store_part}{area_part}")

    body_lines = "\n".join(lines) if lines else "لا توجد عروض مطابقة لهذا البحث حالياً — جرّب تعديل اسم السلعة أو اختيار كل المدن."

    if group_safe:
        closing = (
            "💬 اكتب «تفاصيل» أو اسم منطقتك في التعليقات لنرسل لك اسم المحل والعنوان فوراً!\n"
            "أو ابحث عن «رادار صفقات غزة» لتشوف أسعار باقي السلع يومياً."
        )
    else:
        closing = (
            "📲 للمزيد من الأسعار الحية لحظة بلحظة وتفعيل تنبيهات نزول الأسعار، انضم لتليجرام (يفتح فوراً):\n"
            "📢 القناة: @gaza_safaqat\n"
            "🤖 البوت الذكي: @gaza_safaqat_bot\n"
            "👇 الروابط المباشرة متوفرة في أول تعليق!"
        )

    post_text = f"{header}\n\n{body_lines}\n\n{closing}"

    first_comment = (
        "📲 قناة العروض اليومية على تليجرام (تفتح فوراً بدون انتظار):\n"
        "https://t.me/gaza_safaqat\n\n"
        "🤖 بوت البحث وتنبيهات الأسعار الفورية على تليجرام:\n"
        "https://t.me/gaza_safaqat_bot?start=fb_manual\n\n"
        "🌐 دليل الأسعار الحي على الويب:\n"
        "https://safaqat-pi7r.onrender.com/gaza?ref=fb"
    )

    return {
        "matched_count": len(items),
        "post_text": post_text,
        "first_comment": first_comment,
        "items": items,
    }


def _safe_unlink(path: str):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


# --- Reel background job state ---
_reel_job: Dict[str, Any] = {"status": "idle", "path": None, "error": None, "progress": ""}
_reel_lock = None  # Created lazily inside the event loop

async def _get_reel_lock():
    global _reel_lock
    if _reel_lock is None:
        _reel_lock = asyncio.Lock()
    return _reel_lock

async def _reel_generate_bg():
    """Background coroutine: generate reel video and update _reel_job state"""
    import logging
    import tempfile
    from core.reel_generator import generate_daily_reel_video
    logger = logging.getLogger("reel_api")
    
    # Clean previous file
    if _reel_job.get("path") and os.path.exists(_reel_job["path"]):
        _safe_unlink(_reel_job["path"])
    
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False, dir=tempfile.gettempdir()) as tf:
        out_path = tf.name
    
    _reel_job["status"] = "generating"
    _reel_job["path"] = out_path
    _reel_job["error"] = None
    _reel_job["progress"] = "جاري تحضير الفيديو..."
    
    def _on_progress(msg: str):
        _reel_job["progress"] = msg

    try:
        logger.info(f"[reel bg] بداية التوليد -> {out_path}")
        await asyncio.to_thread(generate_daily_reel_video, out_path, None, None, None, _on_progress)
        _reel_job["status"] = "ready"
        _reel_job["progress"] = "جاهز للتحميل ✅"
        logger.info(f"[reel bg] تم التوليد بنجاح: {os.path.getsize(out_path)} bytes")
    except Exception as e:
        logger.error(f"[reel bg] فشل التوليد: {e}")
        _reel_job["status"] = "error"
        _reel_job["error"] = f"{type(e).__name__}: {e}"
        _reel_job["progress"] = ""
        _safe_unlink(out_path)
        _reel_job["path"] = None


@app.post("/api/reel/start")
async def start_reel_generation(_: bool = Depends(require_admin)):
    """بدء توليد الفيديو في الخلفية (بدون انتظار) - يعود فوراً"""
    lock = await _get_reel_lock()
    if lock.locked():
        return {"status": _reel_job["status"], "progress": _reel_job.get("progress", ""), "message": "التوليد قيد التنفيذ بالفعل"}
    
    async def run():
        async with lock:
            await _reel_generate_bg()
    
    asyncio.create_task(run())
    return {"status": "generating", "message": "بدأ توليد الفيديو في الخلفية..."}


@app.get("/api/reel/status")
async def reel_status(_: bool = Depends(require_admin)):
    """فحص حالة توليد الفيديو"""
    result = {"status": _reel_job["status"], "progress": _reel_job.get("progress", "")}
    if _reel_job["status"] == "error":
        result["error"] = _reel_job.get("error", "خطأ غير معروف")
    if _reel_job["status"] == "ready" and _reel_job.get("path") and os.path.exists(_reel_job["path"]):
        result["size_kb"] = round(os.path.getsize(_reel_job["path"]) / 1024)
    return result


@app.get("/api/reel/download")
async def download_daily_reel(background_tasks: BackgroundTasks, _: bool = Depends(require_admin)):
    """تحميل الفيديو الجاهز (يجب استدعاء /api/reel/start أولاً)"""
    if _reel_job["status"] != "ready" or not _reel_job.get("path") or not os.path.exists(_reel_job.get("path", "")):
        raise HTTPException(status_code=404, detail="الفيديو غير جاهز بعد. استخدم /api/reel/start أولاً ثم انتظر")
    
    out_path = _reel_job["path"]
    # لا نحذف الملف مباشرة - نبقيه لحين الطلب التالي
    return FileResponse(out_path, media_type="video/mp4", filename="safaqat_reel_today.mp4")


@app.post("/api/reel/send_telegram")
async def send_daily_reel_to_telegram(target: str = Query("channel"), _: bool = Depends(require_admin)):
    """إرسال فيديو ريلز اليوم الجاهز إلى قناة تليجرام أو الإدارة"""
    import httpx
    from core.digest_scheduler import get_gaza_now, MONTHS_AR

    # التحقق أن الفيديو جاهز
    if _reel_job["status"] != "ready" or not _reel_job.get("path") or not os.path.exists(_reel_job.get("path", "")):
        raise HTTPException(status_code=400, detail="يجب توليد الفيديو أولاً وانتظار اكتماله قبل الإرسال")

    token = settings.TELEGRAM_BOT_TOKEN
    if not token:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN غير مضبوط")

    chat_id = (
        (settings.TELEGRAM_BROADCAST_CHAT_ID or "@gaza_safaqat")
        if target == "channel"
        else str(settings.ADMIN_TELEGRAM_ID)
    )
    if not chat_id:
        raise HTTPException(status_code=400, detail="معرف الوجهة غير مضبوط")

    out_path = _reel_job["path"]
    try:
        now_gaza = get_gaza_now()
        date_ar = f"{now_gaza.day} {MONTHS_AR.get(now_gaza.month, '')} {now_gaza.year}"
        caption = (
            f"🎬 أهم وأرخص 6 أسعار في أسواق قطاع غزة اليوم ({date_ar}) ⚡🛒\n\n"
            f"🌐 دليل الأسعار الحي حسب منطقتك:\n"
            f"https://safaqat-pi7r.onrender.com/gaza?ref=tg\n\n"
            f"🤖 ابحث عن أي سلعة أو فعّل تنبيهات نزول الأسعار:\n"
            f"@gaza_safaqat_bot"
        )
        from core.reel_generator import W, H
        async with httpx.AsyncClient(timeout=180.0) as client:
            with open(out_path, "rb") as vf:
                res = await client.post(
                    f"https://api.telegram.org/bot{token}/sendVideo",
                    data={
                        "chat_id": str(chat_id),
                        "caption": caption,
                        "width": W,
                        "height": H,
                        "supports_streaming": "true",
                    },
                    files={"video": ("safaqat_reel_today.mp4", vf, "video/mp4")},
                )
        data = res.json()
        if res.status_code != 200 or not data.get("ok"):
            raise HTTPException(status_code=500, detail=f"خطأ تليجرام: {data}")
        return {"status": "ok", "message": f"تم إرسال فيديو ريلز اليوم إلى {chat_id} بنجاح! 🎬", "message_id": data["result"]["message_id"]}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"خطأ أثناء الإرسال: {type(e).__name__}: {e}")

@app.get("/api/analytics")
async def get_analytics_endpoint(days: int = Query(7, ge=1, le=90), _: bool = Depends(require_admin)):
    """تحليلات البحث والزيارات وطلبات التجار"""
    return db.get_analytics_summary(days=days)

@app.get("/api/submissions")
async def get_submissions_endpoint(status: str = Query("pending"), _: bool = Depends(require_admin)):
    """جلب طلبات العروض المقدمة من التجار"""
    return db.get_merchant_submissions(status=status)

@app.post("/api/submissions/{submission_id}/approve")
async def approve_submission_endpoint(submission_id: int, _: bool = Depends(require_admin)):
    """اعتماد عرض تاجر ونشره كصفقة حية"""
    deal_id = db.approve_merchant_submission(submission_id)
    if deal_id is None:
        raise HTTPException(status_code=404, detail="الطلب غير موجود أو تمت معالجته مسبقاً")
    return {"status": "ok", "deal_id": deal_id, "message": "تم اعتماد العرض ونشره في دليل الأسعار والرادار بنجاح! ✅"}

@app.post("/api/submissions/{submission_id}/reject")
async def reject_submission_endpoint(submission_id: int, _: bool = Depends(require_admin)):
    """رفض طلب عرض تاجر"""
    if not db.reject_merchant_submission(submission_id):
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    return {"status": "ok", "message": "تم رفض الطلب."}

@app.post("/api/digest/trigger_auto")
async def trigger_auto_digest_now(slot_hour: int = Query(10), _: bool = Depends(require_admin)):
    """تشغيل وإرسال نشرة مجدولة فورية إلى تليجرام الإدارة للاختبار أو النشر السريع"""
    from core.digest_scheduler import digest_scheduler
    ok = await digest_scheduler.dispatch_scheduled_post(slot_hour=slot_hour)
    if not ok:
        raise HTTPException(status_code=500, detail="تعذر توليد أو إرسال النشرة حالياً")
    return {"status": "ok", "message": "تم توليد وإرسال النشرة التلقائية إلى تليجرام بنجاح! 🚀"}

@app.post("/api/digest/send_telegram")
async def send_digest_to_telegram(payload: DigestSendPayload, _: bool = Depends(require_admin)):
    """إرسال صورة النشرة اليومية المصممة + النص الجاهز إلى تليجرام الإدارة"""
    import base64
    import io
    from telegram.request import HTTPXRequest

    token = settings.TELEGRAM_BOT_TOKEN
    admin_id = settings.ADMIN_TELEGRAM_ID
    if not token or not admin_id:
        raise HTTPException(status_code=500, detail="إعدادات التليجرام غير مكتملة")

    raw_b64 = payload.image_base64.split(",", 1)[-1].strip()
    try:
        img_bytes = base64.b64decode(raw_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الصورة غير صالحة")

    req = HTTPXRequest(read_timeout=30.0, connect_timeout=15.0)
    async with Bot(token=token, request=req) as bot:
        await bot.send_photo(
            chat_id=str(admin_id),
            photo=io.BytesIO(img_bytes),
            caption=(payload.caption or "📰 نشرة عروض أسواق غزة اليومية ⚡")[:1024]
        )

    return {"status": "ok", "message": "تم إرسال صورة النشرة والنص إلى تليجرام الإدارة بنجاح! 🚀"}

@app.post("/api/digest/publish_facebook")
async def publish_digest_to_facebook(payload: DigestSendPayload, _: bool = Depends(require_admin)):
    """نشر صورة النشرة اليومية المصممة + النص مباشرة على صفحة فيسبوك الرسمية"""
    import base64
    from core.facebook_publisher import facebook_publisher

    raw_b64 = payload.image_base64.split(",", 1)[-1].strip()
    try:
        img_bytes = base64.b64decode(raw_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الصورة غير صالحة")

    res = facebook_publisher.publish_photo_post(
        image_bytes=img_bytes,
        caption=payload.caption or "📰 نشرة عروض أسواق غزة اليومية ⚡"
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "تعذر النشر على فيسبوك"))
    return {"status": "ok", "message": res.get("message"), "post_id": res.get("post_id")}

@app.get("/api/stores")
async def get_stores(_: bool = Depends(require_admin)):
    """جلب كافة المتاجر المعتمدة"""
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM stores ORDER BY id ASC")
        return [dict(row) for row in cursor.fetchall()]

@app.post("/api/stores")
async def create_store(payload: StoreCreatePayload, _: bool = Depends(require_admin)):
    """إضافة متجر جديد لقائمة المراقبة"""
    store_id = db.add_store(
        name=payload.name,
        url=payload.url,
        city_area=payload.city_area or "مدينة غزة",
        category=payload.category or "تموين وسوبرماركت",
        phone=payload.phone or "",
        discovery_source="web_dashboard"
    )
    return {"status": "ok", "store_id": store_id}

@app.put("/api/stores/{store_id}")
async def update_store_endpoint(store_id: int, payload: StoreUpdatePayload, _: bool = Depends(require_admin)):
    """تعديل بيانات متجر (الاسم، العنوان، الجوال، والتصنيف)"""
    success = db.update_store(
        store_id=store_id,
        name=payload.name,
        city_area=payload.city_area,
        category=payload.category or "تموين وسوبرماركت",
        phone=payload.phone or "",
        url=payload.url or ""
    )
    if not success:
        raise HTTPException(status_code=404, detail="المتجر غير موجود")
    return {"status": "ok", "message": "تم تحديث بيانات المتجر بنجاح"}

@app.post("/api/stores/{store_id}/toggle")
async def toggle_store(store_id: int, _: bool = Depends(require_admin)):
    """تفعيل أو تعطيل مراقبة متجر"""
    new_status = db.toggle_store_status(store_id)
    if new_status is None:
        raise HTTPException(status_code=404, detail="المتجر غير موجود")
    return {"status": "ok", "is_verified": new_status}

@app.post("/api/stores/{store_id}/partner")
async def toggle_store_partner_endpoint(store_id: int, _: bool = Depends(require_admin)):
    """ترقية أو إلغاء تمييز متجر كشريك رسمي (أولوية في الويب والبوت)"""
    new_partner = db.toggle_store_partner(store_id)
    if new_partner is None:
        raise HTTPException(status_code=404, detail="المتجر غير موجود")
    return {"status": "ok", "is_partner": new_partner}

@app.delete("/api/stores/{store_id}")
async def delete_store_endpoint(store_id: int, _: bool = Depends(require_admin)):
    """حذف متجر وكافة صفقاته من المنظومة"""
    success = db.delete_store(store_id)
    if not success:
        raise HTTPException(status_code=404, detail="المتجر غير موجود")
    return {"status": "ok", "message": "تم حذف المتجر بنجاح"}

@app.get("/api/subscribers")
async def get_subscribers(_: bool = Depends(require_admin)):
    """جلب قائمة كافة المشتركين"""
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM subscribers ORDER BY id DESC")
        return [dict(row) for row in cursor.fetchall()]

@app.post("/api/subscribers/{chat_id}/extend")
async def extend_sub_endpoint(chat_id: str, days: int = Query(7, ge=1, le=365), _: bool = Depends(require_admin)):
    """تمديد اشتراك تجريبي"""
    success = db.extend_subscriber_trial(chat_id=chat_id, days=days)
    if not success:
        raise HTTPException(status_code=404, detail="المشترك غير موجود")
    return {"status": "ok", "message": f"تم تمديد التجربة لمدة {days} أيام"}

@app.post("/api/subscribers/{chat_id}/status")
async def update_sub_status_endpoint(chat_id: str, status: str = Query("active"), _: bool = Depends(require_admin)):
    """ترقية أو تغيير حالة اشتراك"""
    success = db.update_subscriber_status(chat_id=chat_id, status=status)
    if not success:
        raise HTTPException(status_code=404, detail="المشترك غير موجود")
    return {"status": "ok", "message": f"تم تغيير حالة المشترك إلى {status}"}

@app.get("/api/settings/referral_gate")
async def get_referral_gate_settings(_: bool = Depends(require_admin)):
    """جلب حالة بوابة الإحالات (حجب تفاصيل المتاجر حتى دعوة 5 أشخاص)"""
    return {
        "enabled": db.is_referral_gate_enabled(),
        "required_count": db.get_referral_required_count(),
        "admin_preview_lock": db.get_system_setting("admin_preview_lock", "0") == "1",
        "admin_chat_id": str(settings.ADMIN_TELEGRAM_ID or ""),
    }

@app.post("/api/settings/referral_gate")
async def update_referral_gate_settings(payload: ReferralGatePayload, _: bool = Depends(require_admin)):
    """تفعيل أو تعطيل بوابة الإحالات وتحديد العدد المطلوب"""
    req_cnt = max(1, min(50, int(payload.required_count or 5)))
    db.set_system_setting("referral_gate_enabled", "1" if payload.enabled else "0")
    db.set_system_setting("referral_gate_required", str(req_cnt))
    if payload.admin_preview_lock is not None:
        db.set_system_setting("admin_preview_lock", "1" if payload.admin_preview_lock else "0")
    preview_on = db.get_system_setting("admin_preview_lock", "0") == "1"
    return {
        "status": "ok",
        "enabled": payload.enabled,
        "required_count": req_cnt,
        "admin_preview_lock": preview_on,
        "message": f"{'تم تفعيل' if payload.enabled else 'تم إيقاف'} حجب تفاصيل المتاجر (المطلوب: {req_cnt} دعوات)",
    }

@app.post("/api/subscribers/{chat_id}/referral_unlock")
async def toggle_sub_referral_unlock(chat_id: str, unlocked: bool = Query(True), _: bool = Depends(require_admin)):
    """فتح أو قفل ميزة تفاصيل المتاجر يدوياً لمشترك محدد"""
    if not db.get_subscriber(chat_id):
        raise HTTPException(status_code=404, detail="المشترك غير موجود")
    db.set_referral_unlocked(chat_id, unlocked=unlocked)
    return {"status": "ok", "unlocked": unlocked, "message": "تم فتح الميزة للمشترك ✅" if unlocked else "تم إغلاق الميزة للمشترك 🔒"}

@app.post("/api/broadcast")
async def broadcast_endpoint(payload: BroadcastPayload, _: bool = Depends(require_admin)):
    """بث إشعار عام من لوحة الويب إلى مشتركي التليجرام أو القناة مع دعم زر المشاركة الفورية"""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.telegram_bot import get_referral_share_url

    token = settings.TELEGRAM_BOT_TOKEN
    if not token:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN غير مضبوط")

    bot = Bot(token=token)
    btn_label = (payload.button_text or "📤 مشاركة فورية على تليجرام").strip()

    async def _send_safe(target_chat_id: str, text_body: str, reply_markup=None, protect: bool = True):
        try:
            await bot.send_message(
                chat_id=target_chat_id,
                text=text_body,
                parse_mode="Markdown",
                reply_markup=reply_markup,
                protect_content=protect,
                disable_web_page_preview=True,
            )
        except Exception:
            await bot.send_message(
                chat_id=target_chat_id,
                text=text_body.replace("*", "").replace("`", ""),
                reply_markup=reply_markup,
                protect_content=protect,
                disable_web_page_preview=True,
            )

    if payload.target == "channel":
        channel_id = settings.TELEGRAM_BROADCAST_CHAT_ID or "@gaza_safaqat"
        bot_link = "https://t.me/gaza_safaqat_bot?start=channel_share"
        import urllib.parse
        share_copy = (
            "🛒 وفّر ع مصروف بيتك في غزة!\n"
            "شوف أسعار وتخفيضات أكثر من 100 سوبرماركت ومول بالقطاع يومياً أول بأول مجاناً ⚡"
        )
        tg_share_url = f"https://t.me/share/url?url={urllib.parse.quote(bot_link)}&text={urllib.parse.quote(share_copy)}"
        markup = (
            InlineKeyboardMarkup([
                [InlineKeyboardButton(btn_label, url=tg_share_url)],
                [InlineKeyboardButton("🤖 افتح البوت وخذ رابط دعوتك", url="https://t.me/gaza_safaqat_bot")],
            ])
            if payload.attach_share_button
            else None
        )
        text_body = (
            payload.message
            .replace("{ref_link}", bot_link)
            .replace("{ref_count}", "0")
            .replace("{name}", "أهلنا في غزة")
        )
        await _send_safe(str(channel_id), text_body, reply_markup=markup, protect=False)
        return {"status": "ok", "sent_count": 1, "target": channel_id}

    subs = db.get_active_subscribers()
    sent_count = 0

    for sub in subs:
        cid = str(sub["telegram_chat_id"])
        ref_link, tg_share_url = get_referral_share_url(cid)
        ref_cnt = str(sub.get("referral_count") or 0)
        full_name = str(sub.get("full_name") or "صديق صفقات")
        text_body = (
            payload.message
            .replace("{ref_link}", f"`{ref_link}`")
            .replace("{ref_count}", ref_cnt)
            .replace("{name}", full_name)
        )
        markup = (
            InlineKeyboardMarkup([
                [InlineKeyboardButton(btn_label, url=tg_share_url)],
                [InlineKeyboardButton("🎁 متابعة عداد دعواتي", callback_data="nav_share")],
            ])
            if payload.attach_share_button
            else None
        )
        try:
            await _send_safe(cid, text_body, reply_markup=markup, protect=True)
            sent_count += 1
        except Exception as e:
            print(f"[WebBroadcast] Error sending to {cid}: {e}")

    return {"status": "ok", "sent_count": sent_count}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("web.admin_app:app", host="127.0.0.1", port=8000, reload=True)
