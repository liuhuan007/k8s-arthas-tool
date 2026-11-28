#!/usr/bin/env python3
"""LDAP 认证服务。

支持两种模式：
1. 服务账号绑定搜索用户 DN 后再验证（推荐，用于 OpenLDAP/AD）。
2. 直接根据用户 DN 模板绑定验证（简单 OpenLDAP 场景）。

认证通过后，如果本地用户不存在则自动创建普通用户；后续权限由管理员
通过 user_clusters / user_namespaces 分配。
"""
import logging
from typing import Optional, Tuple, Dict

import bcrypt

from backend.config import Config
from models.db import db
from models.user import User
from services.agent_harness.proactive_access import PROACTIVE_SYSTEM_USERNAME

log = logging.getLogger(__name__)


def _get_ldap3():
    """延迟导入 ldap3，避免未安装时影响整个应用启动。"""
    try:
        from ldap3 import Server, Connection, ALL, NTLM, AUTO_BIND_NO_TLS
        return Server, Connection, ALL, NTLM, AUTO_BIND_NO_TLS
    except ImportError as e:
        raise LdapServiceError(
            "ldap3 模块未安装，请执行: pip install ldap3>=2.9"
        ) from e


class LdapServiceError(Exception):
    """LDAP 服务内部错误（配置不可用、连接失败等）。"""


class LdapAuthError(Exception):
    """LDAP 认证失败（用户不存在或密码错误）。"""


class LdapService:
    """LDAP 企业认证服务。"""

    @staticmethod
    def is_enabled() -> bool:
        return bool(Config.LDAP_ENABLED)

    @staticmethod
    def _make_connection(user_dn: str, password: str, auto_bind: bool = True) -> 'Connection':
        """创建并返回一个 LDAP 连接。"""
        Server, Connection, ALL, NTLM, AUTO_BIND_NO_TLS = _get_ldap3()
        server = Server(
            Config.LDAP_SERVER_HOST,
            port=Config.LDAP_SERVER_PORT,
            use_ssl=Config.LDAP_USE_SSL,
            get_info=ALL,
        )
        kwargs = {
            'user': user_dn,
            'password': password,
            'read_only': True,
            'raise_exceptions': True,
            'auto_bind': AUTO_BIND_NO_TLS if auto_bind else False,
        }
        # AD 域名形式 user@domain.com 使用 NTLM 绑定更稳定
        if '@' in user_dn and 'DC=' in (Config.LDAP_BASE_DN or '').upper():
            kwargs['authentication'] = NTLM
        return Connection(server, **kwargs)

    @staticmethod
    def _search_user_dn(username: str) -> Optional[str]:
        """使用服务账号搜索用户 DN；未配置服务账号时返回 None。"""
        if not Config.LDAP_BIND_DN or not Config.LDAP_BIND_PASSWORD:
            return None

        Server, Connection, ALL, NTLM, AUTO_BIND_NO_TLS = _get_ldap3()
        server = Server(
            Config.LDAP_SERVER_HOST,
            port=Config.LDAP_SERVER_PORT,
            use_ssl=Config.LDAP_USE_SSL,
            get_info=ALL,
        )
        conn = None
        try:
            conn = Connection(
                server,
                user=Config.LDAP_BIND_DN,
                password=Config.LDAP_BIND_PASSWORD,
                read_only=True,
                raise_exceptions=True,
                auto_bind=AUTO_BIND_NO_TLS,
            )
            user_filter = Config.LDAP_USER_FILTER.format(username=username)
            log.debug("LDAP search base=%s filter=%s", Config.LDAP_BASE_DN, user_filter)
            conn.search(
                search_base=Config.LDAP_BASE_DN,
                search_filter=user_filter,
                search_scope='SUBTREE',
                attributes=[Config.LDAP_ATTR_USERNAME, Config.LDAP_ATTR_DISPLAY_NAME],
            )
            if not conn.entries:
                return None
            return conn.entries[0].entry_dn
        finally:
            if conn:
                try:
                    conn.unbind()
                except Exception:
                    pass

    @staticmethod
    def _try_bind(dn: str, password: str) -> bool:
        """尝试使用指定 DN 和密码绑定 LDAP。"""
        conn = None
        try:
            conn = LdapService._make_connection(dn, password)
            return conn.bind()
        except Exception as e:
            log.debug("LDAP bind failed for %s: %s", dn, e)
            return False
        finally:
            if conn:
                try:
                    conn.unbind()
                except Exception:
                    pass

    @staticmethod
    def authenticate(username: str, password: str) -> Tuple[Optional[User], Optional[str]]:
        """
        使用 LDAP 验证用户名密码。

        返回: (User对象, error_message)
        - 认证成功且本地存在该用户：直接返回本地用户。
        - 认证成功但本地不存在：自动创建 role=user、status=active、auth_source=ldap 的本地用户。
        - 认证失败：返回 None 和错误信息。
        """
        if not LdapService.is_enabled():
            return None, "LDAP 认证未启用"

        if not username or not password:
            return None, "用户名和密码必填"

        if username == PROACTIVE_SYSTEM_USERNAME:
            return None, "系统服务账户不可登录"

        # 确保依赖已安装
        _get_ldap3()

        # 1. 定位用户 DN
        user_dn = LdapService._search_user_dn(username)
        if user_dn is None:
            # 未配置服务账号或搜索无结果，回退到 DN 模板直接绑定
            user_dn = Config.LDAP_USER_DN_TEMPLATE.format(username=username)

        # 2. 绑定验证
        if not LdapService._try_bind(user_dn, password):
            return None, "用户名或密码错误"

        # 3. 本地用户处理
        from services.audit_service import AuditService

        user = User.get_by_username(username)
        if user:
            if not user.is_active:
                AuditService.log_login_failed(user.id, username, "账户已停用")
                return None, "账户已被停用"
            # 如果本地是 local 账号，不允许走 LDAP 通道登录（避免账号冲突）
            if user.auth_source == 'local':
                return None, "该用户名已存在本地账号，请使用标准登录"
            return user, None

        # 4. 首次 LDAP 登录：自动创建本地账号（默认普通用户，需管理员授权）
        placeholder_password = bcrypt.hashpw(
            b"__ldap_no_local_login__",
            bcrypt.gensalt()
        ).decode('utf-8')
        user_id = User.create(
            username=username,
            password_hash=placeholder_password,
            role=Config.LDAP_DEFAULT_ROLE,
            status=Config.LDAP_DEFAULT_STATUS,
            auth_source='ldap',
        )
        user = User.get_by_id(user_id)
        if not user.is_active:
            AuditService.log_login_failed(user.id, user.username, "账户已停用")
            return None, "账户已被停用"
        AuditService.log_login_success(user.id, user.username)
        return user, None

    @staticmethod
    def get_settings() -> Dict:
        """返回前端需要的 LDAP 配置暴露项（不含敏感密码）。"""
        return {
            'enabled': LdapService.is_enabled(),
            'server_host': Config.LDAP_SERVER_HOST,
            'server_port': Config.LDAP_SERVER_PORT,
            'use_ssl': Config.LDAP_USE_SSL,
            'base_dn': Config.LDAP_BASE_DN,
            'user_filter': Config.LDAP_USER_FILTER,
            'user_dn_template': Config.LDAP_USER_DN_TEMPLATE,
            'attr_username': Config.LDAP_ATTR_USERNAME,
            'attr_display_name': Config.LDAP_ATTR_DISPLAY_NAME,
        }
