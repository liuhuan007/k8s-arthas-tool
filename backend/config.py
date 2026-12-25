#!/usr/bin/env python3
"""配置管理模块"""
import os
import json
import secrets
import warnings


class Config:
    """应用配置"""

    # 基础路径
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # 数据库
    DB_FILE = os.environ.get('DB_FILE', os.path.join(BASE_DIR, 'data', 'db', 'arthas.db'))

    # 配置文件
    CLUSTERS_FILE = os.environ.get('CLUSTERS_FILE', os.path.join(BASE_DIR, 'data', 'config', 'clusters.json'))
    EXTERNAL_LINKS_FILE = os.environ.get('EXTERNAL_LINKS_FILE', os.path.join(BASE_DIR, 'data', 'config', 'external_links.json'))

    # Flask - 未设置环境变量时自动生成随机密钥
    SECRET_KEY = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
    STATIC_FOLDER = 'static'
    STATIC_URL_PATH = ''  # 空字符串：从根路径提供静态文件 (如 /js/core/api.js)
    
    # 默认页面
    DEFAULT_PAGE = 'login.html'
    
    # 服务器
    DEFAULT_PORT = int(os.environ.get('PORT', 5005))
    DEFAULT_HOST = os.environ.get('HOST', '127.0.0.1')
    
    # 输出目录
    OUTPUT_DIR = os.environ.get('OUTPUT_DIR', 'data/profiler')
    
    # 认证
    MIN_PASSWORD_LENGTH = 6
    
    # ── LDAP 认证配置（可选）──────────────────────────────────────────────────
    # 配置来源优先级：环境变量 LDAP_*  >  配置文件 data/config/ldap.json  >  内置默认值
    # 本地 Windows / 开发环境直接编辑 data/config/ldap.json 即可，无需设置环境变量。
    # 具体加载逻辑见文件末尾的模块级代码（类定义之后）。

    # 分页

    DEFAULT_PAGE_SIZE = 50
    MAX_PAGE_SIZE = 500

    # ── Phase 5: 健康检查配置 ──────────────────────────────────────────────
    # 健康检查后台线程扫描间隔（秒），默认 30 秒
    HEALTH_CHECK_INTERVAL_SECONDS = int(os.environ.get('HEALTH_CHECK_INTERVAL_SECONDS', '30'))
    # TTL 清理扫描间隔（秒），默认 300 秒（5 分钟）
    TTL_CLEANUP_INTERVAL_SECONDS = int(os.environ.get('TTL_CLEANUP_INTERVAL_SECONDS', '300'))
    # 默认 TTL 过期阈值（分钟），当连接未设置自定义 TTL 时使用此值，0 表示不自动过期
    DEFAULT_TTL_THRESHOLD_MINUTES = int(os.environ.get('DEFAULT_TTL_THRESHOLD_MINUTES', '30'))
    # 健康检查日志保留天数
    HEALTH_CHECK_LOG_RETENTION_DAYS = int(os.environ.get('HEALTH_CHECK_LOG_RETENTION_DAYS', '7'))

    @classmethod
    def validate_production(cls):
        """启动时校验生产环境安全配置"""
        if not os.environ.get('SECRET_KEY'):
            warnings.warn(
                "⚠ SECRET_KEY 未设置，当前使用随机生成值（重启后会话失效）。生产环境请设置 SECRET_KEY 环境变量！",
                stacklevel=2
            )


# ═══════════════════════════════════════════════════════════════════════════
# LDAP 认证配置加载
# 配置来源优先级：环境变量 LDAP_*  >  配置文件 data/config/ldap.json  >  内置默认值
# 这样在本地 Windows / 开发环境无需设置环境变量，直接编辑配置文件即可启用 LDAP。
# 自定义配置文件路径可用环境变量 LDAP_CONFIG_FILE 指定（默认指向 data/config/ldap.json）。
# ═══════════════════════════════════════════════════════════════════════════
_LDAP_CONFIG_FILE = os.environ.get(
    'LDAP_CONFIG_FILE', os.path.join(Config.BASE_DIR, 'data', 'config', 'ldap.json')
)
_ldap_file_data: dict = {}
if os.path.exists(_LDAP_CONFIG_FILE):
    try:
        with open(_LDAP_CONFIG_FILE, 'r', encoding='utf-8') as _f:
            _ldap_file_data = json.load(_f)
    except Exception as _e:
        warnings.warn(
            f"⚠ 读取 LDAP 配置文件 {_LDAP_CONFIG_FILE} 失败，将使用内置默认值: {_e}",
            stacklevel=2,
        )


def _ldap_val(key: str, env_key: str, default):
    """环境变量优先，其次配置文件，最后默认值。"""
    env_v = os.environ.get(env_key)
    if env_v is not None:
        return env_v
    if key in _ldap_file_data:
        return _ldap_file_data[key]
    return default


Config.LDAP_CONFIG_FILE = _LDAP_CONFIG_FILE
Config.LDAP_ENABLED = str(_ldap_val('enabled', 'LDAP_ENABLED', 'false')).lower() in (
    '1', 'true', 'yes', 'on'
)
Config.LDAP_SERVER_HOST = _ldap_val('server_host', 'LDAP_SERVER_HOST', 'localhost')
Config.LDAP_SERVER_PORT = int(_ldap_val('server_port', 'LDAP_SERVER_PORT', '389'))
Config.LDAP_USE_SSL = str(_ldap_val('use_ssl', 'LDAP_USE_SSL', 'false')).lower() in (
    '1', 'true', 'yes', 'on'
)
Config.LDAP_BIND_DN = _ldap_val('bind_dn', 'LDAP_BIND_DN', '')
Config.LDAP_BIND_PASSWORD = _ldap_val('bind_password', 'LDAP_BIND_PASSWORD', '')
Config.LDAP_BASE_DN = _ldap_val('base_dn', 'LDAP_BASE_DN', '')
Config.LDAP_USER_FILTER = _ldap_val('user_filter', 'LDAP_USER_FILTER', '(uid={username})')
Config.LDAP_USER_DN_TEMPLATE = _ldap_val(
    'user_dn_template', 'LDAP_USER_DN_TEMPLATE', 'uid={username},ou=users,dc=example,dc=com'
)
Config.LDAP_ATTR_USERNAME = _ldap_val('attr_username', 'LDAP_ATTR_USERNAME', 'uid')
Config.LDAP_ATTR_DISPLAY_NAME = _ldap_val('attr_display_name', 'LDAP_ATTR_DISPLAY_NAME', 'cn')
Config.LDAP_DEFAULT_ROLE = _ldap_val('default_role', 'LDAP_DEFAULT_ROLE', 'user')
Config.LDAP_DEFAULT_STATUS = _ldap_val('default_status', 'LDAP_DEFAULT_STATUS', 'active')
