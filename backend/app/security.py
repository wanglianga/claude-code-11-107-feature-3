import hashlib
import hmac
import os

from fastapi import Depends, Header, HTTPException
from sqlalchemy import select

from .database import get_db
from .models import Staff

SERVER_SECRET = os.getenv("SERVER_SECRET", "fictional-dining-secret").encode()


def issue_token(username: str) -> str:
    sig = hmac.new(SERVER_SECRET, username.encode(), hashlib.sha256).hexdigest()
    return f"{username}.{sig}"


def verify_token(token: str) -> str:
    try:
        username, sig = token.split(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="令牌格式错误")
    expect = hmac.new(SERVER_SECRET, username.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expect):
        raise HTTPException(status_code=401, detail="令牌无效")
    return username


def current_staff(
    authorization: str | None = Header(default=None),
    db=Depends(get_db),
) -> Staff:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少登录令牌")
    username = verify_token(authorization[7:])
    staff = db.scalar(select(Staff).where(Staff.username == username))
    if staff is None:
        raise HTTPException(status_code=401, detail="账号不存在")
    return staff
