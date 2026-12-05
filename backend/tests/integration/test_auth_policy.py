import hashlib
import secrets

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import String, delete, func, select
from sqlalchemy.orm import Mapped, mapped_column

from app.api.errors import PlatformError
from app.auth.entities import (
    Account,
    Menu,
    Organization,
    Role,
    Session,
    User,
    UserOrganization,
    UserRole,
)
from app.auth.policy import ResourceRef, authorize, register_resource, resource_predicate
from app.auth.principal import Principal
from app.auth.seed import seed
from app.db import Base
from app.main import create_app
from app.settings import Settings


class PrivateConversation(Base):
    __tablename__ = 'test_policy_conversations'
    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(50))
    owner_id: Mapped[str] = mapped_column(String(50))
    visibility: Mapped[str] = mapped_column(String(10), default='PRIVATE')


register_resource('conversation', PrivateConversation)


@pytest.fixture
async def auth_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None, database_url=f'sqlite+aiosqlite:///{tmp_path / "auth.db"}',
        bootstrap_admin_password=SecretStr(password),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            await seed(db, settings)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            yield client, database, password


async def login(client, username, password):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': password,
    })
    assert response.status_code == 200, response.text
    return response.json()['data']


async def test_login_binds_session_to_account_and_organization(auth_app):
    client, database, password = auth_app
    # The seed admin's password lives on the global account (migration 0028), so the
    # account is provisioned while seeding and the user row points at it.
    async with database.sessions() as db:
        admin_user = await db.get(User, 'user_admin')
        assert admin_user.account_id is not None
        admin_account = await db.get(Account, admin_user.account_id)
        assert admin_account.password_hash.startswith('$argon2id$')

    await login(client, 'admin', password)

    async with database.sessions() as db:
        user = await db.get(User, 'user_admin')
        account = await db.get(Account, user.account_id)
        session = await db.scalar(select(Session))
        memberships = list(await db.scalars(select(UserOrganization)))
    assert account.email == 'admin@langchat.local'
    assert session.account_id == account.id
    assert session.organization_id == user.organization_id == 'org_default'
    assert session.auth_method == 'LOCAL'
    assert [(m.account_id, m.organization_id, m.user_id, m.status, m.is_default)
            for m in memberships] == [
        (account.id, 'org_default', 'user_admin', 'ACTIVE', True),
    ]

    # A second login reuses the same account and membership.
    await login(client, 'admin', password)
    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Account)) == 1
        assert await db.scalar(select(func.count()).select_from(UserOrganization)) == 1
        sessions = list(await db.scalars(select(Session)))
    assert len(sessions) == 2
    assert {row.account_id for row in sessions} == {account.id}
    assert {row.organization_id for row in sessions} == {'org_default'}


async def test_raw_token_contract_logout_and_password_secrecy(auth_app):
    client, database, password = auth_app
    data = await login(client, 'admin', password)
    assert data['tokenName'] == 'Authorization'
    assert data['userId'] == 'user_admin'
    assert 'ADMIN' in data['roles']
    headers = {'Authorization': data['tokenValue']}
    assert (await client.get('/api/v1/auth/me', headers=headers)).json()['data']['username'] == 'admin'
    assert (await client.get('/api/v1/auth/me', headers={
        'Authorization': f'Bearer {data["tokenValue"]}',
    })).status_code == 401
    users = await client.get('/api/v1/auth/users', headers=headers)
    assert 'password' not in users.text.lower()
    assert 'argon2' not in users.text
    assert 'createTime' in users.json()['data'][0]
    async with database.sessions() as db:
        session = await db.scalar(select(Session))
        assert session.token_hash == hashlib.sha256(data['tokenValue'].encode()).hexdigest()
        assert await db.scalar(select(func.count()).select_from(User)) == 1
        assert await db.scalar(select(func.count()).select_from(Role)) == 4
        admin_user = await db.get(User, 'user_admin')
        admin_account = await db.get(Account, admin_user.account_id)
        assert admin_account.password_hash.startswith('$argon2id$')
    assert (await client.post('/api/v1/auth/logout', headers=headers)).status_code == 200
    assert (await client.get('/api/v1/auth/me', headers=headers)).status_code == 401
    assert (await client.post('/api/v1/auth/refresh', headers=headers)).status_code == 404


async def test_role_changes_and_disabled_accounts_apply_to_existing_sessions(auth_app):
    client, database, password = auth_app
    admin = {'Authorization': (await login(client, 'admin', password))['tokenValue']}
    user_password = secrets.token_urlsafe(20)
    response = await client.post('/api/v1/auth/users', headers=admin, json={
        'username': 'alice', 'password': user_password, 'status': 1,
        'ownerId': 'user_admin', 'organizationId': 'forged',
    })
    assert response.json()['data'] is True
    async with database.sessions() as db:
        user = await db.scalar(select(User).where(User.username == 'alice'))
        user_id = user.id
        assert user.organization_id == 'org_default'
    alice = {'Authorization': (await login(client, 'alice', user_password))['tokenValue']}
    assert (await client.get('/api/v1/auth/users', headers=alice)).status_code == 403
    assert (await client.get('/api/v1/auth/access-routes', headers=alice)).json()['data'] == []
    relation = {'userId': user_id, 'roleId': 'role_admin'}
    assert (await client.post('/api/v1/auth/user-roles', headers=alice, json=relation)).status_code == 403
    assert (await client.post('/api/v1/auth/user-roles', headers=admin, json=relation)).status_code == 200
    assert (await client.get('/api/v1/auth/users', headers=alice)).status_code == 200
    assert (await client.request('DELETE', '/api/v1/auth/user-roles', headers=admin, json=relation)).status_code == 200
    assert (await client.get('/api/v1/auth/users', headers=alice)).status_code == 403
    assert (await client.put(f'/api/v1/auth/users/{user_id}', headers=admin, json={
        'status': 0,
    })).status_code == 200
    assert (await client.get('/api/v1/auth/me', headers=alice)).status_code == 401
    denied = await client.post('/api/v1/auth/login', json={
        'username': 'alice', 'password': user_password,
    })
    assert denied.status_code == 401
    assert denied.json()['code'] == 'AUTH_1001'


async def test_private_conversations_and_query_scope_never_get_admin_bypass(auth_app):
    _, database, _ = auth_app
    async with database.sessions.begin() as db:
        db.add_all([
            PrivateConversation(id='a', organization_id='org_default', owner_id='alice'),
            PrivateConversation(id='b', organization_id='org_default', owner_id='user_admin'),
            PrivateConversation(id='c', organization_id='other', owner_id='user_admin'),
        ])
    principal = Principal(kind='USER', subject_id='user_admin', organization_id='org_default',
                          user_id='user_admin', permissions=frozenset({'*'}))
    async with database.sessions() as db:
        await authorize(db, principal, 'read', ResourceRef('conversation', 'b'))
        for resource_id in ['a', 'c', 'missing']:
            with pytest.raises(PlatformError) as denied:
                await authorize(db, principal, 'read', ResourceRef('conversation', resource_id))
            assert denied.value.http_status == 403
        visible = await db.scalars(select(PrivateConversation.id).where(
            resource_predicate(PrivateConversation, principal, 'read', kind='conversation')
        ))
        assert list(visible) == ['b']
        with pytest.raises(PlatformError):
            await authorize(db, principal, 'read', ResourceRef('unknown', 'b'))


async def test_crud_routes_menu_tree_and_cross_org_relations(auth_app):
    client, database, password = auth_app
    admin = {'Authorization': (await login(client, 'admin', password))['tokenValue']}
    routes = (await client.get('/api/v1/auth/access-routes', headers=admin)).json()['data']
    assert any(route['path'] == '/permissions' for route in routes)
    # M7 (f6a1d9d) 决定 studio 菜单默认显示并给 role_user；管理员路由应包含 /studio 及其子页。
    studio = next(route for route in routes if route['path'] == '/studio')
    assert {'/studio/image-generation', '/studio/ocr', '/studio/video'} <= {
        child['path'] for child in studio['children']
    }
    # 保留"不越权暴露"语义：普通用户可用 /studio，但看不到治理/系统管理菜单。
    async with database.sessions.begin() as db:
        viewer = User(organization_id='org_default', username='viewer', status=1,
                      password_hash=(await db.get(
                          Account, (await db.get(User, 'user_admin')).account_id,
                      )).password_hash)
        db.add(viewer)
        await db.flush()
        viewer_id = viewer.id
        db.add(UserRole(organization_id='org_default', user_id=viewer_id, role_id='role_user'))
    viewer_headers = {'Authorization': (await login(client, 'viewer', password))['tokenValue']}
    viewer_routes = (await client.get('/api/v1/auth/access-routes', headers=viewer_headers)).json()['data']
    viewer_paths = {route['path'] for route in viewer_routes}
    assert '/studio' in viewer_paths
    assert '/governance' not in viewer_paths
    assert '/permissions' not in viewer_paths
    async with database.sessions.begin() as db:
        await db.execute(delete(UserRole).where(UserRole.user_id == viewer_id))
        # Login provisions the viewer's account membership.
        await db.execute(delete(UserOrganization).where(
            UserOrganization.user_id == viewer_id,
        ))
        await db.execute(delete(User).where(User.id == viewer_id))
    tree = (await client.get('/api/v1/auth/menus/tree', params={'keyword': '用户管理'}, headers=admin)).json()['data']
    assert tree[0]['id'] == 'menu_permissions'
    assert tree[0]['children'][0]['id'] == 'menu_users'
    assert (await client.put('/api/v1/auth/roles/role_admin', headers=admin, json={
        'code': 'OTHER',
    })).status_code == 400
    assert (await client.delete('/api/v1/auth/users/user_admin', headers=admin)).status_code == 400
    response = await client.post('/api/v1/auth/roles', headers=admin, json={
        'name': 'Test role', 'code': 'TEST',
    })
    assert response.json()['data'] is True
    roles = (await client.get('/api/v1/auth/roles', headers=admin)).json()['data']
    role_id = next(role['id'] for role in roles if role['code'] == 'TEST')
    assert (await client.put(f'/api/v1/auth/roles/{role_id}', headers=admin, json={
        'name': 'Renamed',
    })).json()['data'] is True
    async with database.sessions.begin() as db:
        db.add(Organization(id='other', name='Other'))
        await db.flush()
        db.add(Role(id='other_role', organization_id='other', code='OTHER', name='Other'))
    response = await client.post('/api/v1/auth/user-roles', headers=admin, json={
        'userId': 'user_admin', 'roleId': 'other_role',
    })
    assert response.status_code == 404
    assert (await client.delete(f'/api/v1/auth/roles/{role_id}', headers=admin)).json()['data'] is True
    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Menu)) > 0
        assert await db.scalar(select(func.count()).select_from(UserRole)) == 1


async def test_session_expiry_menu_permission_revocation_and_seed_preserves_edits(auth_app):
    from app.auth.entities import RoleMenu, now_ms

    client, database, password = auth_app
    admin = {'Authorization': (await login(client, 'admin', password))['tokenValue']}
    async with database.sessions.begin() as db:
        user = User(organization_id='org_default', username='operator', status=1,
                    password_hash=(await db.get(
                        Account, (await db.get(User, 'user_admin')).account_id,
                    )).password_hash)
        db.add(user)
        await db.flush()
        user_id = user.id
        db.add(UserRole(organization_id='org_default', user_id=user_id, role_id='role_ops'))
    operator = {'Authorization': (await login(client, 'operator', password))['tokenValue']}
    me = (await client.get('/api/v1/auth/me', headers=operator)).json()['data']
    assert 'aigc:model:list' in me['permissions']
    relation = {'roleId': 'role_ops', 'menuId': 'menu_models'}
    response = await client.request('DELETE', '/api/v1/auth/role-menus', headers=admin, json=relation)
    assert response.json()['data'] is True
    me = (await client.get('/api/v1/auth/me', headers=operator)).json()['data']
    assert 'aigc:model:list' not in me['permissions']
    async with database.sessions.begin() as db:
        menu = await db.get(Menu, 'menu_models')
        menu.name = 'Local rename'
        settings = Settings(_env_file=None, bootstrap_admin_password=SecretStr(secrets.token_urlsafe(20)))
        await seed(db, settings)
        assert (await db.get(Menu, 'menu_models')).name == 'Local rename'
        assert await db.get(RoleMenu, ('role_ops', 'menu_models')) is None
        session = await db.scalar(select(Session).where(Session.user_id == user_id))
        session.expires_at = now_ms() - 1
    assert (await client.get('/api/v1/auth/me', headers=operator)).status_code == 401
    # The seed did not reset an existing account's password.
    assert (await login(client, 'admin', password))['userId'] == 'user_admin'


async def test_menu_crud_rejects_cycles_and_dangerous_links(auth_app):
    client, _, password = auth_app
    admin = {'Authorization': (await login(client, 'admin', password))['tokenValue']}
    response = await client.post('/api/v1/auth/menus', headers=admin, json={
        'name': 'New menu', 'path': '/new-menu', 'parentId': 'menu_ai', 'type': 'MENU',
    })
    assert response.json()['data'] is True
    menus = (await client.get('/api/v1/auth/menus', headers=admin)).json()['data']
    entity_id = next(menu['id'] for menu in menus if menu['name'] == 'New menu')
    for payload in [
        {'parentId': entity_id}, {'path': 'javascript:alert(1)', 'isExt': True},
        {'path': '//evil.example'}, {'isDisabled': None},
    ]:
        assert (await client.put(f'/api/v1/auth/menus/{entity_id}', headers=admin, json=payload)).status_code == 400
    assert (await client.put('/api/v1/auth/menus/menu_ai', headers=admin, json={
        'parentId': entity_id,
    })).status_code == 400
    assert (await client.get(f'/api/v1/auth/menus/{entity_id}', headers=admin)).json()['data']['name'] == 'New menu'
    assert (await client.delete(f'/api/v1/auth/menus/{entity_id}', headers=admin)).json()['data'] is True


async def test_org_visibility_and_credentials_storage_scope(auth_app):
    from cryptography.fernet import Fernet

    from app.auth.credentials import CredentialService, EncryptedSecret

    _, database, _ = auth_app
    register_resource('test_shared', PrivateConversation)
    alice = Principal('USER', 'alice', 'org_default', 'alice', frozenset())
    bob = Principal('USER', 'bob', 'org_default', 'bob', frozenset())
    other = Principal('USER', 'other', 'other_org', 'other', frozenset())
    service = CredentialService(Settings(_env_file=None, encryption_master_key=SecretStr(
        Fernet.generate_key().decode(),
    )))
    async with database.sessions.begin() as db:
        db.add(PrivateConversation(id='shared', organization_id='org_default', owner_id='alice', visibility='ORG'))
        await db.flush()
        await authorize(db, bob, 'read', ResourceRef('test_shared', 'shared'))
        for principal, action in [(bob, 'update'), (other, 'read')]:
            with pytest.raises(PlatformError):
                await authorize(db, principal, action, ResourceRef('test_shared', 'shared'))
        stored = await service.save(db, alice, purpose='provider', value='secret')
        credential_id = stored.id
        assert service.decrypt(EncryptedSecret(stored.ciphertext, stored.key_version)) == 'secret'
        unchanged = await service.save(db, alice, purpose='provider', credential_id=credential_id, value='')
        assert unchanged.id == credential_id
        with pytest.raises(PlatformError):
            await service.save(db, other, purpose='provider', credential_id=credential_id, value='attack')
        assert await service.save(db, alice, purpose='provider', credential_id=credential_id, clear=True) is None
