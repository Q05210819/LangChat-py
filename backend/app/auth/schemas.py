from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints, field_validator

from app.api.errors import PlatformDTO

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class LoginInput(PlatformDTO):
    username: Name
    password: SecretStr = Field(min_length=1, max_length=1024)


class AuditDTO(PlatformDTO):
    id: str
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int

    model_config = {'from_attributes': True}


class UserDTO(AuditDTO):
    username: str
    real_name: str | None = None
    sex: str | None = None
    phone: str | None = None
    email: str | None = None
    avatar: str | None = None
    dept_id: str | None = None
    status: int


class UserInput(PlatformDTO):
    username: Name | None = None
    password: SecretStr | None = Field(default=None, max_length=1024)
    real_name: str | None = Field(default=None, max_length=200)
    sex: str | None = Field(default=None, max_length=20)
    phone: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=254)
    avatar: str | None = Field(default=None, max_length=2000)
    dept_id: str | None = Field(default=None, max_length=50)
    status: Literal[0, 1] | None = None

    @field_validator('password')
    @classmethod
    def password_strength(cls, value):
        if value and value.get_secret_value() and len(value.get_secret_value()) < 12:
            raise ValueError('密码至少需要 12 个字符')
        return value


class RoleDTO(AuditDTO):
    code: str
    name: str
    description: str | None = None


class RoleInput(PlatformDTO):
    code: Name | None = None
    name: Name | None = None
    description: str | None = Field(default=None, max_length=4000)


class MenuDTO(AuditDTO):
    name: str
    parent_id: str | None = None
    path: str | None = None
    perms: str | None = None
    type: str
    order_no: int
    icon: str | None = None
    component: str | None = None
    is_disabled: bool
    is_ext: bool
    is_keepalive: bool
    is_show: bool


class MenuInput(PlatformDTO):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    parent_id: str | None = Field(default=None, max_length=50)
    path: str | None = Field(default=None, max_length=2000)
    perms: str | None = Field(default=None, max_length=200)
    type: Literal['CATALOG', 'MENU', 'BUTTON'] | None = None
    order_no: int | None = None
    icon: str | None = Field(default=None, max_length=200)
    component: str | None = Field(default=None, max_length=500)
    is_disabled: bool | None = None
    is_ext: bool | None = None
    is_keepalive: bool | None = None
    is_show: bool | None = None


class UserRoleInput(PlatformDTO):
    user_id: str = Field(min_length=1, max_length=50)
    role_id: str = Field(min_length=1, max_length=50)


class RoleMenuInput(PlatformDTO):
    role_id: str = Field(min_length=1, max_length=50)
    menu_id: str = Field(min_length=1, max_length=50)


class ProfileDTO(PlatformDTO):
    user_id: str
    username: str
    display_name: str
    tenant_id: str
    roles: list[str]
    permissions: list[str]


class LoginDTO(ProfileDTO):
    token_name: str = 'Authorization'
    token_value: str
