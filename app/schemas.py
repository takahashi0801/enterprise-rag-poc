"""リクエスト定義。入力値をFastAPI/Pydanticでバリデーションする。"""
from pydantic import BaseModel, Field


class LoginIn(BaseModel):
    login_id: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class AclIn(BaseModel):
    public_all: bool = False
    department_ids: list[str] = Field(default_factory=list, max_length=100)


class DepartmentIn(BaseModel):
    department_id: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,15}$")
    name: str = Field(min_length=1, max_length=100)


class UserIn(BaseModel):
    login_id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{3,64}$")
    employee_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    password: str = Field(min_length=12, max_length=256)
    role: str = Field(pattern=r"^(employee|doc_admin|sys_admin)$")
    department_ids: list[str] = Field(default_factory=list, max_length=100)


class UserPatch(BaseModel):
    role: str | None = Field(default=None, pattern=r"^(employee|doc_admin|sys_admin)$")
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=256)
    department_ids: list[str] | None = Field(default=None, max_length=100)
