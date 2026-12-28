# -*- coding: utf-8 -*-
"""
数据库连接配置 (QTrader)

配置优先级：系统环境变量 QTRADER_SQL_* > 同目录 .env 文件 > 内置默认值。
只依赖 pymysql（QMT 内置 Python 3.6 环境无需额外安装 python-dotenv）。
"""
import os
from pathlib import Path

import pymysql


def _load_dotenv(path):
    """解析 KEY=VALUE 格式的 .env 文件，返回字典"""
    values = {}
    if not Path(path).exists():
        return values
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, val = line.partition('=')
            values[key.strip()] = val.strip().strip('"').strip("'")
    return values


_env = _load_dotenv(Path(__file__).parent / '.env')


def _get(key, default):
    """按 系统环境变量 > .env > 默认值 取配置"""
    return os.environ.get(key) or _env.get(key) or default


def _require(key):
    """必填配置：系统环境变量 > .env；缺失即报错（**不提供内置默认值**）

    六轮 P0-6：原先 `password` 的默认值是明文口令，导致「干净克隆即可用真实
    口令连库」。安全兜底必须与安全设计同向 —— 缺失就失败，而不是静默用默认值。
    """
    val = os.environ.get(key) or _env.get(key)
    if not val:
        raise RuntimeError(
            "缺少必填配置 %s：请复制 qmt_collect/.env.example 为 .env 并填写，"
            "或设置同名系统环境变量。" % key)
    return val


DB_CONFIG = {
    'host': _get('QTRADER_SQL_HOST', '127.0.0.1'),
    'user': _get('QTRADER_SQL_USERNAME', 'root'),
    'password': _require('QTRADER_SQL_PASSWORD'),
    'database': _get('QTRADER_SQL_DB', 'QTrader'),
    'port': int(_get('QTRADER_SQL_PORT', '3306')),
    'charset': 'utf8mb4',
}


def get_connection():
    """获取数据库连接"""
    return pymysql.connect(**DB_CONFIG)


def execute_query(sql, params=None):
    """执行查询，返回字典列表"""
    conn = get_connection()
    cursor = conn.cursor(pymysql.cursors.DictCursor)
    cursor.execute(sql, params or ())
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    return result
