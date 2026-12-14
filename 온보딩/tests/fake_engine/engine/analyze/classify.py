_understand_cache = {}
CALLS = []
def load_medical_items():
    return []
def understand_product(name, text):
    CALLS.append(name)
    if "이해실패" in name:
        return {}
    if "검수불필요" in name:
        return {"dg_tg_match": "물티슈", "dg_class": "approve", "is_food": False}
    return {"dg_tg_match": "방향제" if "방향제" in name else None, "is_food": False}
def classify_product(name, s3, vision, cfg, md):
    u = _understand_cache.get("x") or understand_product(name, name)
    if not u:
        return []
    cats = [("_understand", name)]
    if u.get("dg_class") == "approve":
        cats.append(("_dg_approve", "dg_approve:" + u["dg_tg_match"]))
    elif u.get("dg_tg_match"):
        cats.append(("DG/TG", "dg_match:" + u["dg_tg_match"]))
    return cats
