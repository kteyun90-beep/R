"""시험용 가짜 기존 엔진. 함수 이름과 인자만 기존 엔진과 같다."""
DATA = {
    "1": {"product_name": "가짜 방향제", "notices": [{"noticeCategoryDetailName": "품명", "content": "방향제"}],
          "required_docs": [{"documentPath": "a/b.pdf"}], "contents": []},
    "2": {"product_name": "가짜 방향제 서류누락", "notices": [{"noticeCategoryDetailName": "품명", "content": "방향제"}],
          "required_docs": [{"documentPath": "a/c.pdf"}], "contents": []},
    "4": {"product_name": "가짜 상품 (등록X)", "notices": [{"noticeCategoryDetailName": "품명", "content": "y"}], "contents": []},
    "5": {"product_name": "가짜 방향제 이미지누락", "notices": [{"noticeCategoryDetailName": "품명", "content": "방향제"}],
          "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": "x/image/a.jpg"}]}]},
    "6": {"product_name": "가짜 방향제 표기있음", "notices": [{"noticeCategoryDetailName": "품명", "content": "방향제"}],
          "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": "x/image/b.jpg"}]}]},
    "7": {"product_name": "가짜 물티슈 검수불필요", "notices": [{"noticeCategoryDetailName": "품명", "content": "물티슈"}], "contents": []},
    "3": {"product_name": "이해실패 상품", "notices": [{"noticeCategoryDetailName": "품명", "content": "x"}], "contents": []},
}
def build_viid_index():
    return {k: dict(v) for k, v in DATA.items()}
def get_viid_detail(viid):
    return {}
