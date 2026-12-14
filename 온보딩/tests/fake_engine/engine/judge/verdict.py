def verify_documents(viid, dp, cats):
    docs = dp.get(str(viid), {}).get("docs", [])
    if not docs:
        return {"has_docs": False, "doc_verdict": None, "doc_detail": "서류 없음"}
    return {"has_docs": True, "doc_verdict": "REJECT", "doc_detail": "석유류", "doc_types": ["MSDS"]}
def judge(*a):
    return ("REJECT", "가짜", "X")
