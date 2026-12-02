import logging
import os
import shutil
import subprocess
import tempfile
import wave
from typing import Any, Callable, Dict, List, Optional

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
from database.db_manager import db, DEALS_RECENCY_ORDER_SQL

logger = logging.getLogger(__name__)

# أبعاد HD عمودية مثالية للريلز وسريعة الريندر على Render Free Tier
W, H = 720, 1280
FPS = 20


def _load_reel_fonts() -> Dict[str, Any]:
    if os.path.exists(FONT_BLACK_PATH):
        f_huge = _load_font(FONT_BLACK_PATH, 50)
        f_title = _load_font(FONT_BLACK_PATH, 40)
        f_price = _load_font(FONT_BLACK_PATH, 64)
        f_pill = _load_font(FONT_BLACK_PATH, 21)
    else:
        f_huge = f_title = f_price = f_pill = _load_font(FONT_BOLD_PATH, 28)

    if os.path.exists(FONT_BOLD_PATH):
        f_sub = _load_font(FONT_BOLD_PATH, 23)
        f_area = _load_font(FONT_BOLD_PATH, 22)
        f_curr = _load_font(FONT_BOLD_PATH, 24)
        f_cta = _load_font(FONT_BOLD_PATH, 22)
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
    """توليد خلفية رأسية عالية التدرج (720×1280)"""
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
    return Image.fromarray(arr, mode="RGB")


def _draw_radar_rings(draw: ImageDraw.ImageDraw, center_y: int, phase: float = 0.2, accent=(16, 185, 129)):
    for idx in range(4):
        prog = (phase + idx * 0.25) % 1.0
        rad = int(90 + prog * 360)
        alpha = int(48 * (1.0 - prog))
        if alpha > 2:
            draw.ellipse(
                [(W // 2 - rad, center_y - rad), (W // 2 + rad, center_y + rad)],
                outline=(*accent, alpha),
                width=2,
            )


def _draw_centered_text(draw: ImageDraw.ImageDraw, cx: int, y: int, raw_text: str, font: Any, fill: Any):
    txt = _ar(raw_text)
    if not txt:
        return
    bb = draw.textbbox((0, 0), txt, font=font)
    w = bb[2] - bb[0]
    draw.text((cx - w // 2, y), txt, fill=fill, font=font)


def _draw_top_bar(draw: ImageDraw.ImageDraw, fonts: Dict[str, Any], date_ar: str):
    draw.rounded_rectangle([(W - 290, 58), (W - 38, 106)], radius=24, fill=(6, 42, 46, 235), outline=(16, 185, 129, 210), width=2)
    _draw_centered_text(draw, W - 164, 65, "رادار صفقات غزة", fonts["pill"], (110, 231, 183))
    draw.rounded_rectangle([(38, 58), (280, 106)], radius=24, fill=(251, 191, 36, 255))
    _draw_centered_text(draw, 159, 65, date_ar, fonts["pill"], (15, 23, 42))


def _synthesize_reel_audio(wav_path: str, total_sec: float, slide_times: List[float]):
    """توليد خلفية صوتية هادئة مع نغمة نقية عند انتقال كل بطاقة"""
    sr = 22050  # 22kHz خفيف وسريع وكافٍ تماماً لـ AAC 96k
    n_samples = int(total_sec * sr)
    t = np.linspace(0.0, total_sec, n_samples, endpoint=False, dtype=np.float32)

    pad = (
        0.045 * np.sin(2.0 * np.pi * 196.0 * t)
        + 0.035 * np.sin(2.0 * np.pi * 246.94 * t)
        + 0.025 * np.sin(2.0 * np.pi * 293.66 * t)
    )
    beat_env = np.exp(-8.0 * (t % 0.5))
    sub_pulse = 0.09 * np.sin(2.0 * np.pi * 78.0 * t) * beat_env
    audio = pad + sub_pulse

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
        cursor.execute(f"""
        SELECT d.id, d.store_id, d.product_name, d.price, d.currency, d.location, d.post_time_text,
               s.name AS store_name, s.city_area AS store_area, COALESCE(s.is_partner, 0) AS is_partner
        FROM deals d
        LEFT JOIN stores s ON d.store_id = s.id
        WHERE d.is_bargain = 1 AND d.price > 0 AND d.price <= 150
        ORDER BY COALESCE(s.is_partner, 0) DESC, {DEALS_RECENCY_ORDER_SQL}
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
    return "ffmpeg"


def _render_intro_slide(base_bg: Image.Image, fonts: Dict[str, Any], date_ar: str, stores_count: int, n_deals: int) -> Image.Image:
    frame = base_bg.copy()
    draw = ImageDraw.Draw(frame, "RGBA")
    _draw_radar_rings(draw, center_y=430, phase=0.2)
    _draw_top_bar(draw, fonts, date_ar)

    draw.rounded_rectangle([(155, 365), (565, 418)], radius=26, fill=(251, 191, 36, 255))
    _draw_centered_text(draw, W // 2, 375, "تحديث حي لأسواق غزة", fonts["pill"], (15, 23, 42))

    _draw_centered_text(draw, W // 2, 465, "أهم وأرخص الأسعار", fonts["huge"], (255, 255, 255))
    _draw_centered_text(draw, W // 2, 545, "في قطاع غزة اليوم", fonts["huge"], (52, 211, 153))

    draw.rounded_rectangle([(75, 675), (W - 75, 755)], radius=22, fill=(15, 23, 42, 225), outline=(16, 185, 129, 180), width=2)
    _draw_centered_text(draw, W // 2, 698, f"رصد آلي من أكثر من {stores_count} متجر وسوبرماركت", fonts["sub"], (226, 232, 240))

    _draw_centered_text(draw, W // 2, 1080, f"شاهد أقوى {n_deals} عروض الآن", fonts["sub"], (251, 191, 36))
    return frame


def _render_deal_slide(base_bg: Image.Image, fonts: Dict[str, Any], date_ar: str, deal: Dict[str, Any], idx: int, n_deals: int) -> Image.Image:
    frame = base_bg.copy()
    draw = ImageDraw.Draw(frame, "RGBA")
    _draw_radar_rings(draw, center_y=610, phase=(idx * 0.17) % 1.0)
    _draw_top_bar(draw, fonts, date_ar)

    # شريط التقدم العلوي
    bar_y, seg_gap = 152, 10
    seg_w = (W - 76 - seg_gap * (n_deals - 1)) // n_deals
    for si in range(n_deals):
        sx = 38 + si * (seg_w + seg_gap)
        col = (16, 185, 129, 255) if si < idx else ((251, 191, 36, 255) if si == idx else (30, 41, 59, 220))
        draw.rounded_rectangle([(sx, bar_y), (sx + seg_w, bar_y + 8)], radius=4, fill=col)

    _draw_centered_text(draw, W // 2, 190, f"عرض رقم {idx + 1} من {n_deals}", fonts["area"], (148, 163, 184))

    card_x, card_y, card_w, card_h = 48, 275, W - 96, 645
    is_p = deal.get("is_partner", False)
    border_col = (251, 191, 36, 240) if is_p else (16, 185, 129, 210)
    draw.rounded_rectangle([(card_x, card_y), (card_x + card_w, card_y + card_h)], radius=30, fill=(15, 23, 42, 240), outline=border_col, width=4)
    draw.rounded_rectangle([(card_x + 80, card_y), (card_x + card_w - 80, card_y + 8)], radius=4, fill=border_col)

    area_label = f"{deal['area']} - شريك معتمد" if is_p else deal["area"]
    draw.rounded_rectangle([(140, card_y + 52), (W - 140, card_y + 104)], radius=26, fill=(6, 78, 59, 235), outline=(52, 211, 153, 200), width=2)
    _draw_centered_text(draw, W // 2, card_y + 62, area_label, fonts["area"], (167, 243, 208))

    lines = _wrap_arabic_lines(draw, deal["product_name"], fonts["title"], card_w - 72, 2)
    prod_start_y = card_y + (165 if len(lines) == 2 else 190)
    for li, ln in enumerate(lines):
        _draw_centered_text(draw, W // 2, prod_start_y + li * 58, ln, fonts["title"], (255, 255, 255))

    px, py, pw, ph = 185, card_y + 340, W - 370, 162
    draw.rounded_rectangle([(px, py), (px + pw, py + ph)], radius=28, fill=(6, 62, 52, 245), outline=(251, 191, 36, 255), width=4)
    _draw_centered_text(draw, W // 2, py + 15, deal["price"], fonts["price"], (251, 191, 36))
    _draw_centered_text(draw, W // 2, py + 105, deal["currency"], fonts["curr"], (241, 245, 249))

    if deal.get("drop_pct"):
        draw.rounded_rectangle([(170, card_y + 536), (W - 170, card_y + 584)], radius=18, fill=(5, 150, 105, 255))
        _draw_centered_text(draw, W // 2, card_y + 544, f"أرخص بـ {deal['drop_pct']}% من متوسط السوق", fonts["pill"], (255, 255, 255))

    _draw_centered_text(draw, W // 2, 1015, "تفاصيل المحل وأرقام التوصيل في أول تعليق", fonts["sub"], (251, 191, 36))
    _draw_centered_text(draw, W // 2, 1075, "تصفح كافة الأسعار مجاناً على صفحة رادار صفقات غزة", fonts["area"], (148, 163, 184))
    return frame


def _render_outro_slide(base_bg: Image.Image, fonts: Dict[str, Any], date_ar: str) -> Image.Image:
    frame = base_bg.copy()
    draw = ImageDraw.Draw(frame, "RGBA")
    _draw_radar_rings(draw, center_y=620, phase=0.45)
    _draw_top_bar(draw, fonts, date_ar)

    _draw_centered_text(draw, W // 2, 285, "لا تدفع زيادة!", fonts["huge"], (251, 191, 36))
    _draw_centered_text(draw, W // 2, 365, "قارن أرخص أسعار غزة يومياً مجاناً", fonts["title"], (255, 255, 255))

    cta_boxes = [
        (505, (5, 150, 105, 245), "قناة العروض اللحظية على تليجرام:", "@gaza_safaqat"),
        (675, (2, 132, 199, 245), "بوت البحث وتنبيهات السعر:", "@gaza_safaqat_bot"),
        (845, (217, 119, 6, 245), "دليل الأسعار الحي بالموقع:", "safaqat-pi7r.onrender.com/gaza"),
    ]
    for cy, col, lbl, val in cta_boxes:
        draw.rounded_rectangle([(64, cy), (W - 64, cy + 128)], radius=24, fill=col, outline=(255, 255, 255, 110), width=2)
        _draw_centered_text(draw, W // 2, cy + 18, lbl, fonts["area"], (241, 245, 249))
        bb = draw.textbbox((0, 0), val, font=fonts["cta"])
        draw.text((W // 2 - (bb[2] - bb[0]) // 2, cy + 68), val, fill=(255, 255, 255), font=fonts["cta"])

    _draw_centered_text(draw, W // 2, 1070, "شارك الفيديو مع أهلك في غزة لتعم الفائدة", fonts["sub"], (167, 243, 208))
    return frame


def generate_daily_reel_video(
    output_mp4_path: str,
    deals: Optional[List[Dict[str, Any]]] = None,
    date_ar: Optional[str] = None,
    stores_count: Optional[int] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """توليد فيديو ريلز عمودي احترافي (720×1280 MP4) سريع ومنخفض الذاكرة (<50MB RAM) لبيئة Render"""
    logger.info("=== بداية توليد فيديو الريلز السريع منخفض الذاكرة ===")
    if progress_cb:
        progress_cb("جاري اختيار أقوى عروض اليوم...")

    if deals is None:
        deals = fetch_today_reel_deals(limit=6)
    if not deals:
        raise ValueError("لا توجد صفقات كافية لتوليد الفيديو")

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

    ffmpeg_exe = _get_ffmpeg_exe()
    try:
        subprocess.run([ffmpeg_exe, "-version"], capture_output=True, timeout=10, check=True)
    except FileNotFoundError:
        raise RuntimeError(f"ffmpeg غير موجود في المسار: {ffmpeg_exe}")
    except Exception:
        pass

    if progress_cb:
        progress_cb("جاري تصميم الشرائح والصوت...")

    fonts = _load_reel_fonts()
    base_bg = _make_base_background()
    n_deals = len(deals)

    intro_dur = 2.4
    slide_dur = 2.2
    outro_dur = 3.0

    durations = [intro_dur] + [slide_dur] * n_deals + [outro_dur]
    total_slides = len(durations)
    total_sec = sum(durations)

    slide_times = []
    acc = 0.0
    for i in range(total_slides - 1):
        acc += durations[i]
        slide_times.append(acc)

    os.makedirs(os.path.dirname(os.path.abspath(output_mp4_path)), exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="reel_slides_")

    try:
        slide_images: List[str] = []
        intro_im = _render_intro_slide(base_bg, fonts, date_ar, stores_count, n_deals)
        p0 = os.path.join(tmp_dir, "slide_0.png")
        intro_im.save(p0, format="PNG")
        slide_images.append(p0)

        for idx, deal in enumerate(deals):
            im = _render_deal_slide(base_bg, fonts, date_ar, deal, idx, n_deals)
            pi = os.path.join(tmp_dir, f"slide_{idx + 1}.png")
            im.save(pi, format="PNG")
            slide_images.append(pi)

        outro_im = _render_outro_slide(base_bg, fonts, date_ar)
        p_last = os.path.join(tmp_dir, f"slide_{total_slides - 1}.png")
        outro_im.save(p_last, format="PNG")
        slide_images.append(p_last)

        wav_path = os.path.join(tmp_dir, "audio.wav")
        _synthesize_reel_audio(wav_path, total_sec, slide_times)

        # ترميز كل شريحة منفردة بذاكرة ضئيلة جداً مع fade ناعم، ثم دمجها بدون إعادة ترميز (-c:v copy)
        clip_paths: List[str] = []
        for i, (sp, dur) in enumerate(zip(slide_images, durations)):
            if progress_cb:
                progress_cb(f"جاري تجهيز المشهد {i + 1} من {total_slides}...")
            clip_p = os.path.join(tmp_dir, f"clip_{i}.mp4")
            fade_out_st = max(0.2, dur - 0.22)
            vf = f"fps={FPS},fade=t=in:st=0:d=0.22,fade=t=out:st={fade_out_st:.2f}:d=0.22,format=yuv420p"
            cmd_clip = [
                ffmpeg_exe, "-y",
                "-loop", "1", "-t", f"{dur:.2f}", "-i", sp,
                "-vf", vf,
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                "-crf", "24", "-threads", "1",
                "-x264-params", "rc-lookahead=10:sync-lookahead=0:bframes=0:ref=1",
                "-an",
                clip_p,
            ]
            r_clip = subprocess.run(cmd_clip, capture_output=True, text=True, timeout=60)
            if r_clip.returncode != 0:
                raise RuntimeError(f"ffmpeg clip {i} failed ({r_clip.returncode}): {(r_clip.stderr or '')[-300:]}")
            clip_paths.append(clip_p)

        if progress_cb:
            progress_cb("جاري دمج الفيديو النهائي مع الصوت...")

        concat_txt = os.path.join(tmp_dir, "clips.txt")
        with open(concat_txt, "w", encoding="utf-8") as cf:
            for cp in clip_paths:
                safe_cp = cp.replace("\\", "/").replace("'", "'\\''")
                cf.write(f"file '{safe_cp}'\n")

        cmd_mux = [
            ffmpeg_exe, "-y",
            "-f", "concat", "-safe", "0", "-i", concat_txt,
            "-i", wav_path,
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "96k",
            "-shortest", "-movflags", "+faststart",
            output_mp4_path,
        ]
        res = subprocess.run(cmd_mux, capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg concat failed ({res.returncode}): {(res.stderr or '')[-400:]}")

        file_size = os.path.getsize(output_mp4_path) if os.path.exists(output_mp4_path) else 0
        logger.info(f"=== تم توليد الفيديو السريع بنجاح: {file_size / 1024:.0f} KB ===")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return output_mp4_path
