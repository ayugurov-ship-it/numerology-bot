"""Experimental palmistry photo analysis using Groq vision + Pillow overlays.

Entertainment only; not a scientific, medical, or personality assessment.
"""
from __future__ import annotations
import base64, io, json, logging, os
from typing import Any
import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps

logger = logging.getLogger(__name__)
VISION_MODEL = os.getenv("PALMISTRY_VISION_MODEL", "qwen/qwen3.8-27b")
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
LINE_META = {
    "heart": ("Линия сердца", (224, 72, 139)),
    "head": ("Линия головы", (63, 111, 180)),
    "life": ("Линия жизни", (211, 76, 54)),
    "fate": ("Линия судьбы", (139, 85, 166)),
    "sun": ("Линия солнца", (235, 174, 47)),
    "mercury": ("Линия Меркурия", (83, 151, 105)),
}
VISION_PROMPT = """
Ты выполняешь предварительную визуальную разметку фотографии ладони для развлекательного
приложения по хиромантии. Не делай выводов о здоровье, судьбе или характере.
Сначала проверь, что на фото видна раскрытая ладонь внутренней стороной к камере.
Если это не так, верни is_open_palm=false и reason с кратким объяснением.
Если ладонь видна, оцени качество снимка и разметь только действительно различимые линии.
Не дорисовывай невидимые или сомнительные линии. Координаты точек в масштабе 0..1000
относительно всего изображения: x=0 слева, x=1000 справа, y=0 сверху, y=1000 снизу.
Для каждой линии верни от 2 до 8 точек вдоль видимой борозды. Если нельзя уверенно
проследить линию, visible=false, confidence=0, points=[].
Не путай складки пальцев, контуры ладони, тени, блики и текстуру кожи с линиями.
Верни только JSON с полями is_open_palm, reason, hand_side, image_quality,
overall_observation и lines. В lines включи heart, head, life, fate, sun, mercury.
Каждая линия: visible (boolean), confidence (0..1), points ([[x,y],...]),
visual_observation (строка). Не возвращай Markdown или текст вне JSON.
"""

def _normalise_analysis(raw: str) -> dict[str, Any]:
    data = json.loads((raw or "").strip())
    if not isinstance(data, dict):
        raise ValueError("Vision response is not a JSON object")
    if not data.get("is_open_palm"):
        return {"is_open_palm": False, "reason": str(data.get("reason") or "Не удалось распознать раскрытую ладонь."),
                "hand_side": "unknown", "image_quality": str(data.get("image_quality") or "poor"),
                "overall_observation": "", "lines": {}}
    cleaned = {"is_open_palm": True, "reason": "", "hand_side": str(data.get("hand_side") or "unknown"),
               "image_quality": str(data.get("image_quality") or "acceptable"),
               "overall_observation": str(data.get("overall_observation") or ""), "lines": {}}
    source_lines = data.get("lines") if isinstance(data.get("lines"), dict) else {}
    for key in LINE_META:
        item = source_lines.get(key, {})
        if not isinstance(item, dict):
            item = {}
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence", 0))))
        except (TypeError, ValueError):
            confidence = 0.0
        points = []
        for point in (item.get("points", []) if isinstance(item.get("points"), list) else [])[:8]:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                continue
            try:
                x, y = int(float(point[0])), int(float(point[1]))
            except (TypeError, ValueError):
                continue
            if 0 <= x <= 1000 and 0 <= y <= 1000:
                points.append([x, y])
        visible = bool(item.get("visible")) and confidence >= 0.35 and len(points) >= 2
        cleaned["lines"][key] = {"visible": visible, "confidence": confidence if visible else 0.0,
                                 "points": points if visible else [],
                                 "visual_observation": str(item.get("visual_observation") or "")[:300]}
    return cleaned

async def analyze_palm_image(image_bytes: bytes) -> dict[str, Any]:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not configured")
    with Image.open(io.BytesIO(image_bytes)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((1280, 1280))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    payload = {"model": VISION_MODEL, "messages": [{"role": "user", "content": [
        {"type": "text", "text": VISION_PROMPT},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}},
    ]}], "temperature": 0.1, "max_completion_tokens": 1800,
        "response_format": {"type": "json_object"}}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
        async with session.post(GROQ_CHAT_URL, headers=headers, json=payload) as response:
            if response.status != 200:
                details = (await response.text())[:1200]
                logger.error("Palmistry vision API error %s: %s", response.status, details)
                raise RuntimeError(f"Сервис распознавания вернул ошибку {response.status}")
            result = await response.json()
    choices = result.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
    if not content:
        raise RuntimeError("Сервис распознавания не вернул результат")
    return _normalise_analysis(content)

def render_palm_overlay(image_bytes: bytes, analysis: dict[str, Any]) -> bytes:
    with Image.open(io.BytesIO(image_bytes)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    image.thumbnail((1600, 1600))
    draw = ImageDraw.Draw(image, "RGBA")
    width, height = image.size
    stroke = max(4, round(min(width, height) * 0.006))
    font = None
    font_size = max(14, round(min(width, height) * 0.022))
    for font_path in (
        "DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ):
        try:
            font = ImageFont.truetype(font_path, font_size)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    for key, (label, color) in LINE_META.items():
        item = (analysis.get("lines") or {}).get(key, {})
        if not item.get("visible"):
            continue
        coords = [(round(x * width / 1000), round(y * height / 1000)) for x, y in item.get("points", [])]
        if len(coords) < 2:
            continue
        draw.line(coords, fill=(*color, 225), width=stroke, joint="curve")
        radius = max(4, stroke // 2)
        for x, y in coords:
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=(*color, 245))
        x, y = coords[0]
        confidence_label = f"{round(float(item.get('confidence', 0))*100)}%"
        tag = f"{label} · {confidence_label}" if getattr(font, "path", None) else f"{key.title()} · {confidence_label}"
        box = draw.textbbox((0, 0), tag, font=font)
        pad = 5
        box_w, box_h = box[2]-box[0]+pad*2, box[3]-box[1]+pad*2
        x = min(max(0, x), max(0, width-box_w))
        y = min(max(0, y-box_h), max(0, height-box_h))
        draw.rounded_rectangle((x, y, x+box_w, y+box_h), radius=7, fill=(255, 250, 240, 225))
        draw.text((x+pad, y+pad), tag, fill=(45, 35, 28, 255), font=font)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=92, optimize=True)
    return output.getvalue()
