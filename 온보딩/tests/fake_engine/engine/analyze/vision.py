import json

DATA = {"6": [{"cdn_path": "b.jpg", "result": json.dumps({"texts": ["제4류 제2석유류", "화기엄금"]}, ensure_ascii=False)}]}


def get_vision_for_viid(viid, s3):
    return DATA.get(str(viid), [])


def load_vision_for_viid(viid):
    return DATA.get(str(viid), [])
