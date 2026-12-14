def _build_context(cats, doc, storage, rg):
    names = [c[0] for c in cats]
    m = None
    for c in cats:
        if c[0] == "DG/TG":
            m = c[1].split("dg_match:")[1]
        if c[0] == "_dg_approve":
            m = c[1].split("dg_approve:")[1]
    return {"cat_names": names, "categories": cats, "dg_tg_match": m,
            "dg_verdict": "REJECT" if "DG/TG" in names else ("APPROVE" if "_dg_approve" in names else None),
            "doc_types": doc.get("doc_types", []), "doc_detail": doc.get("doc_detail", ""),
            "storage_class": None, "has_misleading": False, "md_confirmed": False, "is_food": False,
            "has_md_label": False, "has_variable_info": False,
            "understand_text": ""}
def _evaluate_condition(node, ctx):
    if node == "DG_VERDICT_CHECK":
        return ctx.get("dg_verdict", "REJECT")
    if node == "DG_S2_MSDS15":
        if "MSDS" in " ".join(ctx["doc_types"]):
            return "석유류" if "석유류" in ctx["doc_detail"] else "자료없음"
        return "서류없음"
    if node == "DG_LABEL_HAZARD":
        return "위험물표시 없음"
    return ""
def _evaluate_check_any(items, ctx):
    return False
def _match_exception(exc, ctx):
    return False
def judge_with_tree(*a):
    return ("APPROVE", "가짜", "PASS")
