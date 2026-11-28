#!/usr/bin/env python3
"""认证 API"""
from flask import Blueprint, request, jsonify
from flask_login import login_user, logout_user, current_user, login_required

from services.auth_service import AuthService
from services.ldap_service import LdapService

auth_bp = Blueprint('auth', __name__, url_prefix='/api/auth')


@auth_bp.route('/login', methods=['POST'])
def login():
    """用户登录（支持 local 与 ldap）"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '用户名或密码格式不正确'}), 400
    username = data.get('username', '')
    password = data.get('password', '')
    auth_type = data.get('auth_type', 'local')
    remember = data.get('remember', False)

    if (not isinstance(username, str) or not isinstance(password, str)
            or not isinstance(auth_type, str) or not isinstance(remember, bool)):
        return jsonify({'error': '用户名或密码格式不正确'}), 400
    username = username.strip()
    auth_type = auth_type.strip().lower()
    if len(username) > 128 or len(password) > 1024 or len(password.encode('utf-8')) > 72:
        return jsonify({'error': '用户名或密码格式不正确'}), 400

    if auth_type not in ('local', 'ldap'):
        return jsonify({'error': '不支持的认证类型'}), 400

    # 未启用 LDAP 时拒绝 LDAP 登录
    if auth_type == 'ldap' and not LdapService.is_enabled():
        return jsonify({'error': 'LDAP 认证未启用'}), 400

    user, error = AuthService.login(username, password, auth_type=auth_type)

    if error:
        return jsonify({'error': error}), 401

    if not login_user(user, remember=remember):
        return jsonify({'error': '用户名或密码错误'}), 401

    return jsonify({
        'ok': True,
        'user': user.to_dict()
    })


@auth_bp.route('/config', methods=['GET'])
def auth_config():
    """返回前端需要的认证可用性配置。"""
    return jsonify({'ldap_enabled': LdapService.is_enabled()})


@auth_bp.route('/logout', methods=['POST'])
def logout():
    """用户登出（不要求 @login_required，确保已过期 session 也能正常登出）"""
    if current_user.is_authenticated:
        user_id = current_user.id
        username = current_user.username
        logout_user()
        AuthService.logout(user_id, username)
    else:
        logout_user()
    
    return jsonify({'ok': True})


@auth_bp.route('/current', methods=['GET'])
def current():
    """获取当前用户信息"""
    if not current_user.is_authenticated:
        return jsonify({'authenticated': False, 'user': None})
    
    return jsonify({
        'authenticated': True,
        'user': current_user.to_dict()
    })


@auth_bp.route('/change-password', methods=['POST'])
@login_required
def change_password():
    """修改当前用户密码"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求格式不正确'}), 400
    old_password = data.get('old_password', '')
    new_password = data.get('new_password', '')
    if (not isinstance(old_password, str) or not isinstance(new_password, str)
            or len(old_password.encode('utf-8')) > 72
            or len(new_password.encode('utf-8')) > 72):
        return jsonify({'error': '请求格式不正确'}), 400

    error = AuthService.change_password(current_user.id, old_password, new_password)
    
    if error:
        return jsonify({'error': error}), 400
    
    return jsonify({'ok': True})