"""用户表与网关会话存储（SQLite）。"""

import hashlib
import secrets
import time
from pathlib import Path

import bcrypt
from sqlalchemy import String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    is_admin: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[float] = mapped_column(default=time.time)


class GatewaySession(Base):
    """网关自己的登录会话（cookie → user）。"""

    __tablename__ = "gateway_sessions"
    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(default=0, index=True)
    created_at: Mapped[float] = mapped_column(default=time.time)


_engine = None
_session_factory = None


def init() -> None:
    global _engine, _session_factory
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(f"sqlite:///{settings.data_dir / 'gateway.db'}")
    Base.metadata.create_all(_engine)
    _session_factory = sessionmaker(_engine, expire_on_commit=False)


def db_session():
    assert _session_factory is not None, "db.init() 未调用"
    return _session_factory()


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except ValueError:
        return False


def new_session_token() -> str:
    return secrets.token_hex(32)


def create_user(username: str, password: str, is_admin: bool = False) -> User:
    with db_session() as s:
        exists = s.query(User).filter_by(username=username).first()
        if exists:
            raise ValueError("用户名已存在")
        user = User(username=username, password_hash=hash_password(password), is_admin=is_admin)
        s.add(user)
        s.commit()
        return user


def login(username: str, password: str) -> User | None:
    with db_session() as s:
        user = s.query(User).filter_by(username=username).first()
        if user is None or not verify_password(password, user.password_hash):
            return None
        return user


def count_users() -> int:
    with db_session() as s:
        return s.query(User).count()
