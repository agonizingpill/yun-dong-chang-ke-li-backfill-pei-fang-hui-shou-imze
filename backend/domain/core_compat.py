from fastapi import Request


async def safe_json_body(request: Request):
    """空请求体或非 JSON 时返回空 dict，由业务层给出字段级报错。"""
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        try:
            return await request.json()
        except Exception:
            return {}
    try:
        return await request.json()
    except Exception:
        return {}
