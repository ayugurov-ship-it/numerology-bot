# SoulCode palmistry test mode

## User flow
1. Open the bot and choose **🖐 Хиромантия**.
2. Send a clear photo of one open palm, inner side facing the camera.
3. The bot downloads the Telegram photo, sends it to Groq Vision, validates the returned line coordinates, draws only sufficiently confident lines, and asks the text model for a cautious traditional interpretation.

## Environment
- `GROQ_API_KEY` must already be configured.
- Optional `PALMISTRY_VISION_MODEL` overrides the default `qwen/qwen3.8-27b`.
- `Pillow` is installed from requirements.txt.

Groq's current vision documentation lists `qwen/qwen3.8-27b` as an image-capable model. See https://console.groq.com/docs/vision.

## Photo guidance
Use an evenly lit, unfiltered photo with the full palm and wrist visible. Avoid glare, strong shadows, motion blur, and busy backgrounds.

## Test status and limitations
- Parser tests cover non-palm rejection and filtering of invalid/low-confidence coordinates.
- The actual Groq request and Telegram photo round-trip require a configured key and a live bot deployment; they cannot be verified by the repository-only change.
- Vision coordinates are approximate. The overlay must not be presented as anatomically precise.
- Palmistry interpretations are entertainment, not scientific or medical advice.
- This branch intentionally does not add a trial, paywall, subscription, or payment handling.
