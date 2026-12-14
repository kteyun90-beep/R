def load_all_doc_parses():
    return {"1": {"docs": [{"parse": {"doc_type": "MSDS", "text": "석유류", "detail": {"kind": "msds", "msds15_dg": "class", "msds15_dg_text": "제4류 제2석유류"}}}]}}
def ensure_doc_parsed(viid, s3, dp):
    return dp.get(viid, {})
