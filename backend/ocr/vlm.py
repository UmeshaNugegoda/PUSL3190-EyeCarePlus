"""
VLM (Claude Sonnet vision) extractors for topography and pachymetry images.
Complements eye_measurements_extractor.py which handles handwritten forms.
"""
import base64
import json
import os
import re

_TOPO_PROMPT = """\
You are a JSON-only extraction API. Your response must be ONLY a JSON object — no prose, no explanation, no markdown.

This is a corneal topography report (device may be Rexxam RET-700, Tomey RT-7000, Pentacam, or similar).

Your task: find the Simulated Keratometry section (labelled "Sim K's", "Sim Ks", "SimK", or similar) and extract the two K values in diopters.

The section typically shows two numeric diopter values, often paired with meridian angles (e.g. @ 90, @ 180).

Rules:
- K1_diopters = the LOWER (flatter) diopter value
- K2_diopters = the HIGHER (steeper) diopter value
- K1 must be <= K2; swap if needed
- astigmatism_diopters = K2 - K1 (always positive)
- Valid ranges: K values 30-65 D, astigmatism 0-15 D
- Use null only if the value is genuinely not visible

If the image is clearly not a topography report respond with:
{"error": "Invalid image: Not a topography report"}

Otherwise respond with ONLY this JSON (no text before or after):
{"K1_diopters": <number or null>, "K2_diopters": <number or null>, "astigmatism_diopters": <number or null>}
"""

_PACHY_PROMPT = """\
Analyze the image. First, verify if it is actually a corneal pachymetry or OCT analysis report.
If the image is clearly NOT a medical report (e.g., a photo of a person, animal, fruit, or random object), you MUST return EXACTLY this JSON:
{{
  "error": "Invalid image: Not a pachymetry report"
}}

If it IS a pachymetry report, extract the central corneal thickness (CCT) for the {eye_label} ONLY. Do NOT average or mix values \
from both eyes.

Return ONLY a JSON object (no markdown, no extra text) with exactly this key:
{{
  "corneal_thickness_um": numeric central corneal thickness in micrometres or null
}}

HOW TO READ THIS REPORT:

Layout: The page is split into two halves.
  - LEFT half  = OD (right eye): colour pachymetry map on the left, numeric zone table to its right.
  - RIGHT half = OS (left eye):  colour pachymetry map on the left, numeric zone table to its right.
  Look only at the half that matches {eye_label}.

The numeric zone table (to the right of the colour map) shows concentric ring averages:
  - The CENTRE cell / "Center" row / "0.0" or "0-1 mm" zone is the CCT.
  - Surrounding cells are inner and outer zone averages — ignore those.
  - The CCT is typically the LOWEST number in the table (cornea is thinnest centrally).
  - Typical post-DALK CCT: 400–650 µm. Valid range accepted: 150–1000 µm.

Below the pachymetry section there may be an "Epithelial Thickness" section — ignore those values \
entirely; we only need the full corneal thickness, not the epithelial layer.

If you cannot locate the zone table, look for any label "CCT", "Central", "Min Thickness", or \
"Minimum" near the correct eye's section.

Return null only if you genuinely cannot find a corneal thickness value for {eye_label}.
"""


def vlm_model_id():
    """Anthropic model id; override with ANTHROPIC_VLM_MODEL if the default is unavailable on your account."""
    mid = (os.environ.get("ANTHROPIC_VLM_MODEL") or "claude-sonnet-4-6").strip()
    return mid or "claude-sonnet-4-6"


def guess_image_media_type(image_bytes):
    """MIME type for Anthropic image blocks (browser uploads are often PNG or WebP)."""
    if not image_bytes or len(image_bytes) < 12:
        return "image/jpeg"
    if image_bytes[:4] == b"\x89PNG":
        return "image/png"
    if image_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def anthropic_message_text(msg):
    """Concatenate all text blocks (Claude may return thinking/tool blocks before text)."""
    parts = []
    for block in getattr(msg, "content", None) or []:
        if getattr(block, "type", None) == "text":
            parts.append(getattr(block, "text", "") or "")
    out = "\n".join(parts).strip()
    if out:
        return out
    try:
        return msg.content[0].text.strip()
    except (AttributeError, IndexError, TypeError):
        return ""


def _call_vlm(image_bytes, prompt):
    import anthropic

    media_type = guess_image_media_type(image_bytes)

    b64 = base64.standard_b64encode(image_bytes).decode()
    client = anthropic.Anthropic()
    model = vlm_model_id()
    try:
        msg = client.messages.create(
            model=model,
            max_tokens=512,
            messages=[{
                'role': 'user',
                'content': [
                    {'type': 'image', 'source': {'type': 'base64', 'media_type': media_type, 'data': b64}},
                    {'type': 'text', 'text': prompt},
                ]
            }]
        )
    except Exception as e:
        print(f"[VLM] Anthropic request failed (model={model!r}): {e!r}")
        return {}
    raw = anthropic_message_text(msg)
    print(f"[VLM raw] {raw[:300]!r}")
    # Strip markdown fences
    if raw.startswith('```'):
        raw = re.sub(r'^```[a-z]*\n?', '', raw)
        raw = re.sub(r'\n?```$', '', raw)
    raw = raw.strip()
    # Extract JSON even if Claude added prose before/after
    start, end = raw.find('{'), raw.rfind('}')
    if start != -1 and end != -1 and end > start:
        raw = raw[start:end + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        print(f"[VLM] non-JSON response: {raw[:300]!r}")
        return {}


def extract_topography_vlm(image_bytes, eye='OD'):
    data = _call_vlm(image_bytes, _TOPO_PROMPT)

    if 'error' in data:
        return {'error': data['error']}

    result = {}
    k1 = data.get('K1_diopters')
    k2 = data.get('K2_diopters')
    astig = data.get('astigmatism_diopters')

    if k1 is not None:
        k1 = float(k1)
        if 30.0 <= k1 <= 65.0:
            result['K1_diopters'] = round(k1, 2)
    if k2 is not None:
        k2 = float(k2)
        if 30.0 <= k2 <= 65.0:
            result['K2_diopters'] = round(k2, 2)

    # Enforce K1 ≤ K2
    if 'K1_diopters' in result and 'K2_diopters' in result:
        if result['K1_diopters'] > result['K2_diopters']:
            result['K1_diopters'], result['K2_diopters'] = result['K2_diopters'], result['K1_diopters']

    if astig is not None:
        astig = abs(float(astig))
        if 0.0 <= astig <= 15.0:
            result['astigmatism_diopters'] = round(astig, 2)

    # Derive astigmatism from K values if not extracted directly
    if 'astigmatism_diopters' not in result and 'K1_diopters' in result and 'K2_diopters' in result:
        result['astigmatism_diopters'] = round(result['K2_diopters'] - result['K1_diopters'], 2)

    return result


def extract_pachymetry_vlm(image_bytes, eye='OD'):
    eye_label = 'right eye (OD)' if eye == 'OD' else 'left eye (OS)'
    data = _call_vlm(image_bytes, _PACHY_PROMPT.format(eye_label=eye_label))
    print(f"[VLM/pachy raw] eye={eye} data={data}")

    if 'error' in data:
        return {'error': data['error']}

    result = {}
    cct = data.get('corneal_thickness_um')
    if cct is not None:
        cct = float(cct)
        if 150.0 <= cct <= 1000.0:
            result['corneal_thickness_um'] = round(cct, 0)
        else:
            print(f"[VLM/pachy] CCT {cct} out of valid range 150–1000 µm — discarded")
    return result


def extract_image_vlm(image_bytes, image_type, eye='OD'):
    """Dispatch to the correct VLM extractor based on image_type."""
    try:
        if image_type == 'topography':
            return extract_topography_vlm(image_bytes, eye)
        if image_type == 'pachymetry':
            return extract_pachymetry_vlm(image_bytes, eye)
    except Exception as e:
        print(f"[VLM/{image_type}] unhandled error — falling back to EasyOCR: {e!r}")
    return {}
