import json

VISION_PROMPT = '''분석하세요.
```json
{
  "texts": [],
  "ghs": true/false,
  "summary": "한 줄 요약"
}
```
JSON만 답변하세요.'''
ASKED = []


def _download_cdn_image(cdn_path):
    return b"img"


def _analyze_image_with_prompt(image_bytes, prompt, mime_type="image/jpeg"):
    ASKED.append(prompt)
    if "spray_device" in prompt:
        return '{"spray_device": "finger_pump", "gas_marking": false, "spray_confidence": "high"}'
    return '```json\n{"ghs_types": ["exclamation", "모르는값"]}\n```'

DATA = {"6": [{"cdn_path": "b.jpg", "result": json.dumps({"texts": ["제4류 제2석유류", "화기엄금"]}, ensure_ascii=False)}]}


def get_vision_for_viid(viid, s3):
    return DATA.get(str(viid), [])


def load_vision_for_viid(viid):
    return DATA.get(str(viid), [])
