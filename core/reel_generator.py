import logging
import math
import os
import shutil
import subprocess
import tempfile
import wave
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image, ImageDraw

from core.digest_scheduler import (
    FONT_BLACK_PATH,
    FONT_BOLD_PATH,
    MONTHS_AR,
    _ar,
    _load_font,
    _wrap_arabic_lines,
    extract_general_area,
    get_gaza_now,
)
from core.price_insights import compute_price_insight
from database.db_manager import db

logger = logging.getLogger(__name__)

W, H = 1080, 1920
FPS = 24  # 24 بدل 30 لتقليل عدد الفريمات وتسريع التوليد


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _ease_out_back(t: float) -> float:
    t = max(0.0, min(1.0, t))
    c1 = 1.70158
    c3 = c1 + 1.0
    return 1.0 + c3 * ((t - 1.0) ** 3) + c1 * ((t - 1.0) ** 2)


def _load_reel_fonts() -> Dict[str, Any]:
    if os.path.exists(FONT_BLACK_PATH):
        f_huge = _load_font(FONT_BLACK_PATH, 74)
        f_title = _load_font(FONT_BLACK_PATH, 58)
        f_price = _load_font(FONT_BLACK_PATH, 92)
        f_pill = _load_font(FONT_BLACK_PATH, 30)
    else:
        f_huge = f_title = f_price = f_pill = _load_font(FONT_BOLD_PATH, 40)

    if os.path.exists(FONT_BOLD_PATH):
        f_sub = _load_font(FONT_BOLD_PATH, 34)
        f_area = _load_font(FONT_BOLD_PATH, 32)
        f_curr = _load_font(FONT_BOLD_PATH, 34)
        f_cta = _load_font(FONT_BOLD_PATH, 32)
    else:
        f_sub = f_area = f_curr = f_cta = f_title

    return {
        "huge": f_huge,
        "title": f_title,
        "price": f_price,
        "pill": f_pill,
        "sub": f_sub,
        "area": f_area,
        "curr": f_curr,
        "cta": f_cta,
    }


def _make_base_background() -> Image.Image:
    """توليد خلفية رأسية عالية التدرج (1080×1920) مرة واحدة لسرعة الريندر"""
    y = np.linspace(0.0, 1.0, H, dtype=np.float32)[:, None]
    bg_top = np.array([4, 59, 47], dtype=np.float32)
    bg_mid = np.array([7, 23, 40], dtype=np.float32)
    bg_bot = np.array([3, 8, 18], dtype=np.float32)

    upper = np.clip(y / 0.42, 0.0, 1.0)
    lower = np.clip((y - 0.42) / 0.58, 0.0, 1.0)

    top_grad = bg_top * (1.0 - upper[..., None]) + bg_mid * upper[..., None]
    full_grad = np.where(
        (y < 0.42)[..., None],
        top_grad,
        bg_mid * (1.0 - lower[..., None]) + bg_bot * lower[..., None],
    )
    arr = np.repeat(full_grad.astype(np.uint8), W, axis=1)
    return Image.fromarray(arr, mode="RGB").convert("RGBA")


def _draw_radar_rings(base: Image.Image, center_y: int, phase: float, accent=(16, 185, 129)) -> Image.Image:
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for idx in range(4):
        prog = (phase + idx * 0.25) % 1.0
        rad = int(130 + prog * 540)
        alpha = int(52 * (1.0 - prog))
        if alpha > 2:
            od.ellipse(
                [(W // 2 - rad, center_y - rad), (W // 2 + rad, center_y + rad)],
                outline=(*accent, alpha),
                width=3,
            )
    return Image.alpha_composite(base, overlay)


def _draw_centered_text(draw: ImageDraw.ImageDraw, cx: int, y: int, raw_text: str, font: Any, fill: Any):
    txt = _ar(raw_text)
    if not txt:
        return
    bb = draw.textbbox((0, 0), txt, font=font)
    w = bb[2] - bb[0]
    draw.text((cx - w // 2, y), txt, fill=fill, font=font)


def _draw_top_bar(draw: ImageDraw.ImageDraw, fonts: Dict[str, Any], date_ar: str):
    # شعار المنصة يميناً
    draw.rounded_rectangle([(W - 430, 88), (W - 56, 158)], radius=35, fill=(6, 42, 46, 235), outline=(16, 185, 129, 210), width=3)
    _draw_centered_text(draw, W - 243, 99, "رادار صفقات غزة", fonts["pill"], (110, 231, 183))
    # التاريخ يساراً
    draw.rounded_rectangle([(56, 88), (420, 158)], radius=35, fill=(251, 191, 36, 255))
    _draw_centered_text(draw, 238, 99, date_ar, fonts["pill"], (15, 23, 42))


def _synthesize_reel_audio(wav_path: str, total_sec: float, slide_times: List[float]):
    """توليد خلفية صوتية هادئة مع نغمة نقية عند انتقال كل بطاقة"""
    sr = 44100
    n_samples = int(total_sec * sr)
    t = np.linspace(0.0, total_sec, n_samples, endpoint=False, dtype=np.float32)

    # نبض إيقاعي خفيف جداً + باد دافئ غير مزعج
    pad = (
        0.045 * np.sin(2.0 * np.pi * 196.0 * t)
        + 0.035 * np.sin(2.0 * np.pi * 246.94 * t)
        + 0.025 * np.sin(2.0 * np.pi * 293.66 * t)
    )
    beat_env = np.exp(-8.0 * (t % 0.5))
    sub_pulse = 0.09 * np.sin(2.0 * np.pi * 78.0 * t) * beat_env
    audio = pad + sub_pulse

    # نغمة انتقال ناعمة عند بداية كل شريحة
    notes = [523.25, 587.33, 659.25, 698.46, 783.99, 880.0, 987.77, 1046.5]
    for i, st in enumerate(slide_times):
        start_idx = int(st * sr)
        dur_idx = min(int(0.32 * sr), n_samples - start_idx)
        if dur_idx <= 0:
            continue
        dt = np.linspace(0.0, dur_idx / sr, dur_idx, endpoint=False, dtype=np.float32)
        freq = notes[i % len(notes)]
        chime = 0.18 * np.sin(2.0 * np.pi * freq * dt) * np.exp(-11.0 * dt)
        audio[start_idx:start_idx + dur_idx] += chime

    # تلاشي ناعم في النهاية
    fade_len = min(int(0.8 * sr), n_samples)
    audio[-fade_len:] *= np.linspace(1.0, 0.0, fade_len, dtype=np.float32)
    pcm = np.clip(audio * 32767.0, -32767, 32767).astype(np.int16)

    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def fetch_today_reel_deals(limit: int = 6) -> List[Dict[str, Any]]:
    """جلب أفضل 6 صفقات متنوعة (حسب المتاجر والمناطق والأصناف) لفيديو اليوم"""
    from core.ai_evaluator import is_invalid_product_name

    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        SELECT d.id, d.store_id, d.product_name, d.price, d.currency, d.location, d.post_time_text,
               s.name AS store_name, s.city_area AS store_area, COALESCE(s.is_partner, 0) AS is_partner
        FROM deals d
        LEFT JOIN stores s ON d.store_id = s.id
        WHERE d.is_bargain = 1 AND d.price > 0 AND d.price <= 150
        ORDER BY COALESCE(s.is_partner, 0) DESC, d.id DESC
        LIMIT 220
        """)
        rows = [dict(r) for r in cursor.fetchall()]

    picked: List[Dict[str, Any]] = []
    seen_stores = set()
    seen_words = set()
    seen_areas = set()

    for pass_num in (1, 2):
        for r in rows:
            p = str(r.get("product_name") or "").strip()
            if is_invalid_product_name(p) or len(p) < 4:
                continue
            fw = p.split()[0]
            sid = r.get("store_id")
            area = extract_general_area(r.get("location", ""), r.get("store_area", ""))
            if pass_num == 1:
                if sid in seen_stores or fw in seen_words or (len(seen_areas) < 3 and area in seen_areas):
                    continue
            else:
                if any(x["id"] == r["id"] for x in picked) or fw in seen_words:
                    continue

            seen_stores.add(sid)
            seen_words.add(fw)
            seen_areas.add(area)

            curr_raw = str(r.get("currency") or "ILS").upper()
            curr_label = "شيكل" if curr_raw in ("ILS", "NIS", "SHEKEL", "شيكل") else ("$" if curr_raw in ("USD", "دولار") else curr_raw)
            try:
                p_val = float(r.get("price", 0))
                p_str = str(int(p_val)) if p_val.is_integer() else f"{p_val:.1f}".rstrip("0").rstrip(".")
            except Exception:
                p_str = str(r.get("price", ""))

            ins = compute_price_insight(p, r.get("price"), curr_raw, rows, deal_id=r["id"])
            picked.append({
                "id": r["id"],
                "product_name": p[:34],
                "price": p_str,
                "currency": curr_label,
                "area": area,
                "is_partner": bool(r.get("is_partner", 0)),
                "drop_pct": ins["drop_pct"] if ins else None,
            })
            if len(picked) >= limit:
                return picked
    return picked


def _get_ffmpeg_exe() -> str:
    """إرجاع مسار ffmpeg من النظام أو من حزمة imageio-ffmpeg المدمجة على Render"""
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        logger.info(f"ffmpeg found at system path: {sys_ff}")
        return sys_ff
    try:
        import imageio_ffmpeg
        path = imageio_ffmpeg.get_ffmpeg_exe()
        logger.info(f"ffmpeg found via imageio-ffmpeg: {path}")
        return path
    except Exception as e:
        logger.warning(f"imageio-ffmpeg fallback failed: {e}")
    # آخر محاولة - ممكن يكون في PATH بدون shutil.which
    logger.warning("ffmpeg not found - using bare 'ffmpeg' command")
    return "ffmpeg"


def generate_daily_reel_video(
    output_mp4_path: str,
    deals: Optional[List[Dict[str, Any]]] = None,
    date_ar: Optional[str] = None,
    stores_count: Optional[int] = None,
) -> str:
    """توليد فيديو ريلز عمودي احترافي (1080×1920 MP4) لأسعار اليوم"""
    import gc
    logger.info("=== بداية توليد فيديو الريلز ===")

    if deals is None:
        deals = fetch_today_reel_deals(limit=6)
    if not deals:
        raise ValueError("لا توجد صفقات كافية لتوليد الفيديو")

    logger.info(f"عدد الصفقات المختارة: {len(deals)}")

    if stores_count is None:
        try:
            with db.get_connection() as conn:
                c = conn.cursor()
                c.execute("SELECT COUNT(*) FROM stores WHERE is_verified = 1")
                stores_count = c.fetchone()[0] or 108
        except Exception:
            stores_count = 108

    if not date_ar:
        now_gaza = get_gaza_now()
        date_ar = f"{now_gaza.day} {MONTHS_AR.get(now_gaza.month, '')} {now_gaza.year}"

    # التحقق من وجود ffmpeg قبل البدء
    ffmpeg_exe = _get_ffmpeg_exe()
    try:
        result = subprocess.run([ffmpeg_exe, "-version"], capture_output=True, timeout=10)
        logger.info(f"ffmpeg version check: return code {result.returncode}")
    except FileNotFoundError:
        raise RuntimeError(f"ffmpeg غير موجود في المسار: {ffmpeg_exe} - يرجى تثبيت ffmpeg على السيرفر")
    except Exception as e:
        logger.warning(f"ffmpeg version check warning: {e}")

    fonts = _load_reel_fonts()
    logger.info("تم تحميل الخطوط بنجاح")
    base_bg = _make_base_background()
    logger.info("تم توليد الخلفية")

    intro_sec = 2.6
    slide_sec = 2.5
    outro_sec = 3.6
    n_deals = len(deals)
    total_sec = intro_sec + n_deals * slide_sec + outro_sec
    total_frames = int(round(total_sec * FPS))

    logger.info(f"إجمالي: {total_sec:.1f} ثانية، {total_frames} فريم @ {FPS} fps")

    slide_times = [intro_sec + i * slide_sec for i in range(n_deals)] + [intro_sec + n_deals * slide_sec]

    os.makedirs(os.path.dirname(os.path.abspath(output_mp4_path)), exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = tf.name

    try:
        _synthesize_reel_audio(wav_path, total_sec, slide_times)
        logger.info("تم توليد الصوت")

        cmd = [
            ffmpeg_exe, "-y",
            "-f", "rawvideo", "-vcodec", "rawvideo",
            "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
            "-i", "-",
            "-i", wav_path,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-crf", "23",
            "-c:a", "aac", "-b:a", "96k",
            "-shortest", "-movflags", "+faststart",
            output_mp4_path,
        ]
        logger.info(f"أمر ffmpeg: {' '.join(cmd[:6])}...")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        for f_idx in range(total_frames):
            t_sec = f_idx / float(FPS)
            frame = _draw_radar_rings(base_bg, center_y=640 if t_sec < intro_sec else 920, phase=t_sec * 0.45)
            draw = ImageDraw.Draw(frame)
            _draw_top_bar(draw, fonts, date_ar)

            if t_sec < intro_sec:
                # --- مشهد البداية (Intro Slam) ---
                p1 = _ease_out_cubic(t_sec / 0.65)
                p2 = _ease_out_back(max(0.0, t_sec - 0.25) / 0.7)
                y_off = int((1.0 - p1) * 90)

                # كبسولة تنبيه سريعة
                draw.rounded_rectangle([(240, 560 + y_off), (840, 636 + y_off)], radius=38, fill=(251, 191, 36, 255))
                _draw_centered_text(draw, W // 2, 574 + y_off, "تحديث حي لأسواق غزة", fonts["pill"], (15, 23, 42))

                _draw_centered_text(draw, W // 2, 700 + y_off, "أهم وأرخص الأسعار", fonts["huge"], (255, 255, 255))
                _draw_centered_text(draw, W // 2, 815 + y_off, "في قطاع غزة اليوم", fonts["huge"], (52, 211, 153))

                if t_sec > 0.35:
                    sub_y = int(1010 + (1.0 - min(1.0, p2)) * 60)
                    draw.rounded_rectangle([(120, sub_y), (W - 120, sub_y + 118)], radius=28, fill=(15, 23, 42, 225), outline=(16, 185, 129, 170), width=3)
                    _draw_centered_text(draw, W // 2, sub_y + 34, f"رصد آلي من أكثر من {stores_count} متجر وسوبرماركت", fonts["sub"], (226, 232, 240))

                _draw_centered_text(draw, W // 2, 1650, "شاهد أقوى 6 عروض الآن 👇", fonts["sub"], (251, 191, 36))

            elif t_sec < intro_sec + n_deals * slide_sec:
                # --- مشاهد الصفقات (6 شرائح متحركة) ---
                rel = t_sec - intro_sec
                idx = min(n_deals - 1, int(rel // slide_sec))
                local_t = rel - idx * slide_sec
                deal = deals[idx]

                # شريط التقدم العلوي
                bar_y, seg_gap = 225, 14
                seg_w = (W - 112 - seg_gap * (n_deals - 1)) // n_deals
                for si in range(n_deals):
                    sx = 56 + si * (seg_w + seg_gap)
                    draw.rounded_rectangle([(sx, bar_y), (sx + seg_w, bar_y + 10)], radius=5, fill=(30, 41, 59, 220))
                    if si < idx:
                        draw.rounded_rectangle([(sx, bar_y), (sx + seg_w, bar_y + 10)], radius=5, fill=(16, 185, 129, 255))
                    elif si == idx:
                        fill_w = max(8, int(seg_w * min(1.0, local_t / slide_sec)))
                        draw.rounded_rectangle([(sx, bar_y), (sx + fill_w, bar_y + 10)], radius=5, fill=(251, 191, 36, 255))

                _draw_centered_text(draw, W // 2, 285, f"عرض رقم {idx + 1} من {n_deals}", fonts["area"], (148, 163, 184))

                # حركة انزلاق البطاقة
                enter = _ease_out_cubic(local_t / 0.45)
                card_y = int(420 + (1.0 - enter) * 140)
                card_x, card_w, card_h = 72, W - 144, 960
                is_p = deal.get("is_partner", False)
                border_col = (251, 191, 36, 240) if is_p else (16, 185, 129, 210)

                draw.rounded_rectangle(
                    [(card_x, card_y), (card_x + card_w, card_y + card_h)],
                    radius=44,
                    fill=(15, 23, 42, 242),
                    outline=border_col,
                    width=5,
                )
                # شريط ذهبي/زمردي أعلى البطاقة
                draw.rounded_rectangle([(card_x + 120, card_y), (card_x + card_w - 120, card_y + 10)], radius=5, fill=border_col)

                # كبسولة المنطقة
                area_label = f"{deal['area']} - شريك معتمد" if is_p else deal["area"]
                draw.rounded_rectangle([(240, card_y + 76), (W - 240, card_y + 150)], radius=37, fill=(6, 78, 59, 235), outline=(52, 211, 153, 200), width=3)
                _draw_centered_text(draw, W // 2, card_y + 92, area_label, fonts["area"], (167, 243, 208))

                # اسم السلعة
                lines = _wrap_arabic_lines(draw, deal["product_name"], fonts["title"], card_w - 110, 2)
                prod_start_y = card_y + (260 if len(lines) == 2 else 295)
                for li, ln in enumerate(lines):
                    _draw_centered_text(draw, W // 2, prod_start_y + li * 86, ln, fonts["title"], (255, 255, 255))

                # كبسولة السعر المتحركة (Scale Bounce)
                pop = _ease_out_back(max(0.0, local_t - 0.15) / 0.5)
                pill_scale = 0.75 + 0.25 * pop
                pw = int(520 * pill_scale)
                ph = int(235 * pill_scale)
                px = (W - pw) // 2
                py = card_y + 520 + (235 - ph) // 2
                draw.rounded_rectangle([(px, py), (px + pw, py + ph)], radius=40, fill=(6, 62, 52, 245), outline=(251, 191, 36, 255), width=5)
                _draw_centered_text(draw, W // 2, py + 24, deal["price"], fonts["price"], (251, 191, 36))
                _draw_centered_text(draw, W // 2, py + 150, deal["currency"], fonts["curr"], (241, 245, 249))

                # شارة نسبة التوفير إن وجدت
                if deal.get("drop_pct"):
                    draw.rounded_rectangle([(260, card_y + 795), (W - 260, card_y + 862)], radius=24, fill=(5, 150, 105, 255))
                    _draw_centered_text(draw, W // 2, card_y + 806, f"أرخص بـ {deal['drop_pct']}% من متوسط السوق", fonts["pill"], (255, 255, 255))

                _draw_centered_text(draw, W // 2, 1540, "تفاصيل المحل وأرقام التوصيل في أول تعليق", fonts["sub"], (251, 191, 36))
                _draw_centered_text(draw, W // 2, 1620, "تصفح كافة الأسعار مجاناً على صفحة رادار صفقات غزة", fonts["area"], (148, 163, 184))

            else:
                # --- مشهد الخاتمة (Outro CTA) ---
                rel = t_sec - (intro_sec + n_deals * slide_sec)
                p = _ease_out_cubic(rel / 0.6)
                y_off = int((1.0 - p) * 70)

                _draw_centered_text(draw, W // 2, 430 + y_off, "لا تدفع زيادة!", fonts["huge"], (251, 191, 36))
                _draw_centered_text(draw, W // 2, 550 + y_off, "قارن أرخص أسعار غزة يومياً مجاناً", fonts["title"], (255, 255, 255))

                cta_boxes = [
                    (760, (5, 150, 105, 245), "دليل الأسعار الحي بالموقع:", "safaqat-pi7r.onrender.com/gaza"),
                    (1010, (2, 132, 199, 245), "بوت البحث وتنبيهات السعر:", "@gaza_safaqat_bot"),
                    (1260, (217, 119, 6, 245), "قناة العروض اليومية:", "@gaza_safaqat"),
                ]
                for idx_c, (cy, col, lbl, val) in enumerate(cta_boxes):
                    cp = _ease_out_cubic(max(0.0, rel - idx_c * 0.22) / 0.45)
                    box_y = int(cy + (1.0 - cp) * 60)
                    draw.rounded_rectangle([(96, box_y), (W - 96, box_y + 190)], radius=34, fill=col, outline=(255, 255, 255, 110), width=3)
                    _draw_centered_text(draw, W // 2, box_y + 28, lbl, fonts["area"], (241, 245, 249))
                    # القيم اللاتينية لا تحتاج إعادة ترتيب
                    bb = draw.textbbox((0, 0), val, font=fonts["cta"])
                    draw.text((W // 2 - (bb[2] - bb[0]) // 2, box_y + 100), val, fill=(255, 255, 255), font=fonts["cta"])

                _draw_centered_text(draw, W // 2, 1600, "شارك الفيديو مع أهلك في غزة لتعم الفائدة", fonts["sub"], (167, 243, 208))

            rgb_bytes = frame.convert("RGB").tobytes()
            proc.stdin.write(rgb_bytes)

            # تحرير الذاكرة كل 50 فريم
            if f_idx % 50 == 0:
                gc.collect()
                if f_idx > 0:
                    logger.info(f"  تم توليد {f_idx}/{total_frames} فريم...")

        proc.stdin.close()
        logger.info("تم إرسال جميع الفريمات لـ ffmpeg، بانتظار الإنتهاء...")
        stderr = proc.stderr.read().decode("utf-8", errors="ignore")
        ret = proc.wait()
        if ret != 0:
            logger.error(f"ffmpeg failed ({ret}): {stderr[-600:]}")
            raise RuntimeError(f"ffmpeg failed ({ret}): {stderr[-400:]}")
        
        file_size = os.path.getsize(output_mp4_path) if os.path.exists(output_mp4_path) else 0
        logger.info(f"=== تم توليد الفيديو بنجاح: {file_size / 1024:.0f} KB ===")
    finally:
        if os.path.exists(wav_path):
            try:
                os.remove(wav_path)
            except Exception:
                pass

    return output_mp4_path
