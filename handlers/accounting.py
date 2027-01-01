# accounting.py - 完整的记账功能（带备注分组和国旗显示）

import re
import html
import time
import sqlite3
import logging
import aiohttp
import math
import asyncio as _asyncio
import re as _re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple, Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TimedOut, RetryAfter, NetworkError
from telegram.ext import ContextTypes, ConversationHandler, CallbackQueryHandler
from auth import is_authorized, add_temp_operator, remove_temp_operator
from constants import COUNTRY_FLAGS
from logger import bot_logger as logger

# 状态定义
ACCOUNTING_DATE_SELECT = 1
ACCOUNTING_CONFIRM_CLEAR = 2
ACCOUNTING_CONFIRM_CLEAR_ALL = 3
ACCOUNTING_VIEW_PAGE = 4
ACCOUNTING_YEAR_SELECT = 5
ACCOUNTING_MONTH_SELECT = 6
ACCOUNTING_DATE_SELECT_PAGE = 7
ACCOUNTING_EXPORT_YEAR_SELECT = 8
ACCOUNTING_EXPORT_MONTH_SELECT = 9
ACCOUNTING_EXPORT_DATE_RANGE_SELECT = 10
# 常量配置
MAX_DISPLAY_RECORDS = 8  # 账单显示的最大记录数
PAGE_SIZE = 10  # 分页每页显示记录数
DB_TIMEOUT = 10  # 数据库连接超时（秒）

# 每页显示的天数
DAYS_PER_PAGE = 10

# USDT 合约地址（可根据需要添加更多）
USDT_CONTRACTS = {
    'TRC20': 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t',  # TRC20 USDT
    'ERC20': '0xdAC17F958D2ee523a2206206994597C13D831ec7'  # ERC20 USDT
}

# API 配置
TRONGRID_API = "https://api.trongrid.io"
USDT_CONTRACT_ADDR = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
ETHERSCAN_API = "https://api.etherscan.io/api"
ETHERSCAN_API_KEY = "MVYZTUF89KQ117USY6WH8CT2M6W7TK3PUD"  # 需要去 https://etherscan.io 注册获取

# 设置北京时区 (UTC+8)
BEIJING_TZ = timezone(timedelta(hours=8))

def beijing_time(timestamp: int) -> datetime:
    """将时间戳转换为北京时间"""
    return datetime.fromtimestamp(timestamp, tz=BEIJING_TZ)

def get_today_beijing() -> str:
    """获取今天的北京时间日期字符串"""
    return beijing_time(int(time.time())).strftime('%Y-%m-%d')

def get_category_with_flag(category: str) -> str:
    """获取带国旗的类别名称"""
    if not category:
        return category

    category_lower = category.lower().strip()

    # 直接匹配
    if category_lower in COUNTRY_FLAGS:
        return f"{COUNTRY_FLAGS[category_lower]} {category}"

    # 尝试匹配部分（如"德国柏林" -> "德国"）
    for country, flag in COUNTRY_FLAGS.items():
        if country in category_lower or category_lower in country:
            return f"{flag} {category}"

    # 没有匹配到，返回原名称
    return category

def safe_escape_markdown(text: str) -> str:
    """转义 Markdown 特殊字符，防止报错"""
    if not text:
        return text
    # 需要转义的字符：_ * [ ] ( ) ~ ` > # + - = | { } . !
    escape_chars = r'_*[]()~`>#+-=|{}.!'
    for char in escape_chars:
        text = text.replace(char, f'\\{char}')
    return text

class Calculator:
    """安全计算器类"""

    # 允许的数学函数
    MATH_FUNCTIONS = {
        'sqrt': math.sqrt,
        'sin': math.sin,
        'cos': math.cos,
        'tan': math.tan,
        'asin': math.asin,
        'acos': math.acos,
        'atan': math.atan,
        'log': math.log,
        'log10': math.log10,
        'exp': math.exp,
        'abs': abs,
        'round': round,
        'floor': math.floor,
        'ceil': math.ceil,
        'pi': math.pi,
        'e': math.e,
    }

    @staticmethod
    def safe_eval(expr: str):
        """安全计算表达式"""
        try:
            # 在这里添加：将中文括号替换为英文括号
            expr = expr.replace('（', '(').replace('）', ')')
            # 预处理：替换 ^ 为 **
            expr = expr.replace('^', '**')

            # 创建安全的命名空间
            safe_dict = Calculator.MATH_FUNCTIONS.copy()
            safe_dict['__builtins__'] = {}

            # 计算
            result = eval(expr, {"__builtins__": {}}, safe_dict)

            return float(result)
        except:
            return None

    @staticmethod
    def format_result(result: float) -> str:
        """格式化结果"""
        if result.is_integer():
            return str(int(result))
        else:
            # 保留适当的小数位数
            s = f"{result:.6f}".rstrip('0').rstrip('.')
            return s


# 🔥 添加上标转换函数
def superscript_number(n) -> str:
    """将数字转换为上标形式，支持整数、小数和负数"""
    superscripts = {
        '0': '⁰', '1': '¹', '2': '²', '3': '³', '4': '⁴',
        '5': '⁵', '6': '⁶', '7': '⁷', '8': '⁸', '9': '⁹',
        '.': '·',   # 小数点用中点代替
        '-': '⁻'    # 负号用上标负号
    }

    s = str(n)
    result = []
    for c in s:
        if c in superscripts:
            result.append(superscripts[c])
        else:
            result.append(c)
    return ''.join(result)


def format_fee_info(fee_rate: float, exchange_rate: float) -> str:
    """格式化手续费和汇率显示，如 ⁵/7.2 或 ¹¹/7.2"""
    # 处理整数：5.0 显示为 5，不显示 .0
    if fee_rate == int(fee_rate):
        fee_display = int(fee_rate)
    else:
        fee_display = fee_rate

    fee_sup = superscript_number(fee_display)
    return f"{fee_sup}/{exchange_rate:.2f}"

def generate_export_html(records: List[Dict], group_name: str, start_date: str, end_date: str) -> str:
    """生成导出账单的 HTML"""

    per_transaction_fee = 0
    for r in records:
        if r['type'] == 'income':
            if r.get('per_transaction_fee', 0) != 0:
                per_transaction_fee = r.get('per_transaction_fee', 0)
            break

    # 按日期分组（分离代付记录 fee_rate<0）
    records_by_date = {}
    for r in records:
        date = r.get('date', '')
        if date not in records_by_date:
            records_by_date[date] = {
                'income': [], 'daifu': [], 'expense': [],
                'stats': {'income_cny': 0, 'income_usdt': 0, 'daifu_cny': 0, 'daifu_usdt': 0, 'expense_usdt': 0}
            }

        if r['type'] == 'income' and r.get('fee_rate', 0) >= 0:
            records_by_date[date]['income'].append(r)
            records_by_date[date]['stats']['income_cny'] += r['amount']
            records_by_date[date]['stats']['income_usdt'] += r['amount_usdt']
        elif r['type'] == 'income' and r.get('fee_rate', 0) < 0:
            records_by_date[date]['daifu'].append(r)
            records_by_date[date]['stats']['daifu_cny'] += r['amount']
            records_by_date[date]['stats']['daifu_usdt'] += r['amount_usdt']
        else:
            records_by_date[date]['expense'].append(r)
            records_by_date[date]['stats']['expense_usdt'] += r['amount_usdt']

    # 计算总计
    total_income_cny = sum(r['amount'] for r in records if r['type'] == 'income' and r.get('fee_rate', 0) >= 0)
    total_income_usdt = sum(r['amount_usdt'] for r in records if r['type'] == 'income' and r.get('fee_rate', 0) >= 0)
    total_daifu_cny = sum(r['amount'] for r in records if r['type'] == 'income' and r.get('fee_rate', 0) < 0)
    total_daifu_usdt = sum(r['amount_usdt'] for r in records if r['type'] == 'income' and r.get('fee_rate', 0) < 0)
    total_daifu_count = sum(1 for r in records if r['type'] == 'income' and r.get('fee_rate', 0) < 0)
    total_expense_usdt = sum(r['amount_usdt'] for r in records if r['type'] == 'expense')
    total_pending = total_income_usdt + total_daifu_usdt - total_expense_usdt

    # 获取费率、汇率和单笔费用
    fee_rate = 0
    exchange_rate = 1
    per_transaction_fee = 0
    for r in records:
        if r['type'] == 'income':
            if r.get('fee_rate', 0) != 0:
                fee_rate = r.get('fee_rate', 0)
            if r.get('rate', 0) != 0:
                exchange_rate = r.get('rate', 1)
            if r.get('per_transaction_fee', 0) != 0:
                per_transaction_fee = r.get('per_transaction_fee', 0)
            if fee_rate != 0 and exchange_rate != 1:
                break

    def get_flag(cat):
        if not cat:
            return ''
        cat_lower = cat.lower().strip()
        if cat_lower in COUNTRY_FLAGS:
            return COUNTRY_FLAGS[cat_lower]
        for country, flag in COUNTRY_FLAGS.items():
            if country in cat_lower or cat_lower in country:
                return flag
        return ''

    def fmt(num, decimals=2):
        if num == int(num):
            return str(int(num))
        return f"{num:.{decimals}f}"

    # ========== 按操作人分组（分离代付 fee_rate<0） ==========
    operator_income = {}
    operator_daifu = {}
    for r in records:
        if r['type'] == 'income':
            operator = r.get('display_name', r.get('username', '未知'))
            user_id = r.get('user_id', 0)
            key = f"op_{user_id}_{hash(operator) % 10000}"
            is_daifu = r.get('fee_rate', 0) < 0
            if not is_daifu:
                if key not in operator_income:
                    operator_income[key] = {
                        'name': operator,
                        'records': [],
                        'total_cny': 0.0,
                        'total_usdt': 0.0,
                    }
                operator_income[key]['records'].append(r)
                operator_income[key]['total_cny'] += r['amount']
                operator_income[key]['total_usdt'] += r['amount_usdt']
            else:
                if key not in operator_daifu:
                    operator_daifu[key] = {
                        'name': operator,
                        'records': [],
                        'total_cny': 0.0,
                        'total_usdt': 0.0,
                    }
                operator_daifu[key]['records'].append(r)
                operator_daifu[key]['total_cny'] += r['amount']
                operator_daifu[key]['total_usdt'] += r['amount_usdt']

    operator_expense = {}
    for r in records:
        if r['type'] == 'expense':
            operator = r.get('display_name', r.get('username', '未知'))
            user_id = r.get('user_id', 0)
            key = f"op_{user_id}_{hash(operator) % 10000}"
            if key not in operator_expense:
                operator_expense[key] = {
                    'name': operator,
                    'records': [],
                    'total_usdt': 0.0,
                }
            operator_expense[key]['records'].append(r)
            operator_expense[key]['total_usdt'] += r['amount_usdt']

    # ========== 生成每个操作人的可折叠记录（按日期分组） ==========
    operator_sections = ""
    all_operator_keys = set(list(operator_income.keys()) + list(operator_daifu.keys()) + list(operator_expense.keys()))

    if all_operator_keys:
        for idx, key in enumerate(sorted(all_operator_keys, key=lambda k: operator_income.get(k, {}).get('total_cny', 0), reverse=True)):
            safe_key = key.replace('.', '_').replace('-', '_')
            op_income = operator_income.get(key, {})
            op_daifu = operator_daifu.get(key, {})
            op_expense = operator_expense.get(key, {})

            name = op_income.get('name') or op_daifu.get('name') or op_expense.get('name', '未知')
            income_count = len(op_income.get('records', []))
            income_cny = op_income.get('total_cny', 0)
            income_usdt = op_income.get('total_usdt', 0)
            daifu_count = len(op_daifu.get('records', []))
            daifu_cny = op_daifu.get('total_cny', 0)
            daifu_usdt = op_daifu.get('total_usdt', 0)
            expense_count = len(op_expense.get('records', []))
            expense_usdt = op_expense.get('total_usdt', 0)

            # ✅ 头部：拼接所有部分
            header_parts = [f"👤 {name}"]
            if income_count:
                header_parts.append(f"入款{income_count}笔 {fmt(income_cny)}元 ≈ {fmt(income_usdt)}USDT")
            if daifu_count:
                header_parts.append(f"代付{daifu_count}笔 {fmt(daifu_cny)}元 ≈ {fmt(daifu_usdt)}USDT")
            if expense_count:
                header_parts.append(f"出款{expense_count}笔 {fmt(expense_usdt)}USDT")
            header_text = " · ".join(header_parts)

            # ✅ 按日期分组（入款 / 代付 / 出款）
            op_income_by_date = {}
            for r in op_income.get('records', []):
                date = r.get('date', '未知日期')
                if date not in op_income_by_date:
                    op_income_by_date[date] = []
                op_income_by_date[date].append(r)

            op_daifu_by_date = {}
            for r in op_daifu.get('records', []):
                date = r.get('date', '未知日期')
                if date not in op_daifu_by_date:
                    op_daifu_by_date[date] = []
                op_daifu_by_date[date].append(r)

            op_expense_by_date = {}
            for r in op_expense.get('records', []):
                date = r.get('date', '未知日期')
                if date not in op_expense_by_date:
                    op_expense_by_date[date] = []
                op_expense_by_date[date].append(r)

            operator_sections += f'''
        <div class="date-group operator-group">
            <div class="date-header" onclick="toggleSection(this)">
                <span>{header_text}</span>
                <span class="toggle-icon">▼</span>
            </div>
            <div class="date-content">
'''

            # ✅ 按日期显示入款
            for date, date_records in sorted(op_income_by_date.items()):
                date_cny = sum(r['amount'] for r in date_records)
                date_usdt = sum(r['amount_usdt'] for r in date_records)
                operator_sections += f'''
                <div class="section-title">📈 {date} · 入款{len(date_records)}笔 · {fmt(date_cny)}元 ≈ {fmt(date_usdt)}USDT</div>
                <table>
                    <thead>
                        <tr><th>时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th></tr>
                    </thead>
                    <tbody>
'''
                for r in date_records:
                    dt = beijing_time(r['created_at'])
                    time_str = dt.strftime('%H:%M')
                    cat = r.get('category', '') or ''
                    flag = get_flag(cat)
                    cat_display = f"{flag} {cat}" if flag else (cat or '无')
                    fr = r.get('fee_rate', 0)
                    rate = r.get('rate', 0)
                    per_fee = r.get('per_transaction_fee', 0)
                    fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
                    rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
                    per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                    operator_sections += f'''
                        <tr>
                            <td class="record-time">{time_str}</td>
                            <td class="record-amount income">+{fmt(r['amount'])}</td>
                            <td class="record-fee">{fee_display}</td>
                            <td>{rate_display}</td>
                            <td>{per_fee_display}</td>
                            <td>{fmt(r['amount_usdt'])}</td>
                            <td>{cat_display}</td>
                        </tr>'''
                operator_sections += '''
                    </tbody>
                </table>
'''

            # ✅ 按日期显示代付
            for date, date_records in sorted(op_daifu_by_date.items()):
                date_cny = sum(r['amount'] for r in date_records)
                date_usdt = sum(r['amount_usdt'] for r in date_records)
                operator_sections += f'''
                <div class="section-title" style="border-left-color:#8b5cf6;color:#8b5cf6;">📤 {date} · 代付{len(date_records)}笔 · {fmt(date_cny)}元 ≈ {fmt(date_usdt)}USDT</div>
                <table>
                    <thead>
                        <tr><th>时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th></tr>
                    </thead>
                    <tbody>
'''
                for r in date_records:
                    dt = beijing_time(r['created_at'])
                    time_str = dt.strftime('%H:%M')
                    cat = r.get('category', '') or ''
                    flag = get_flag(cat)
                    cat_display = f"{flag} {cat}" if flag else (cat or '无')
                    fr = r.get('fee_rate', 0)
                    rate = r.get('rate', 0)
                    per_fee = r.get('per_transaction_fee', 0)
                    fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
                    rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
                    per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                    operator_sections += f'''
                        <tr>
                            <td class="record-time">{time_str}</td>
                            <td class="record-amount" style="color:#8b5cf6;">-{fmt(r['amount'])}</td>
                            <td class="record-fee">{fee_display}</td>
                            <td>{rate_display}</td>
                            <td>{per_fee_display}</td>
                            <td style="color:#8b5cf6;">{fmt(r['amount_usdt'])}</td>
                            <td>{cat_display}</td>
                        </tr>'''
                operator_sections += '''
                    </tbody>
                </table>
'''

            # ✅ 按日期显示出款
            for date, date_records in sorted(op_expense_by_date.items()):
                date_usdt = sum(r['amount_usdt'] for r in date_records)
                operator_sections += f'''
                <div class="section-title expense">📉 {date} · 出款{len(date_records)}笔 · {fmt(date_usdt)}USDT</div>
                <table>
                    <thead>
                        <tr><th>时间</th><th>金额(USDT)</th></tr>
                    </thead>
                    <tbody>
'''
                for r in date_records:
                    dt = beijing_time(r['created_at'])
                    time_str = dt.strftime('%H:%M')
                    operator_sections += f'''
                        <tr>
                            <td class="record-time">{time_str}</td>
                            <td class="record-amount" style="color:#ef4444;">-{fmt(r['amount_usdt'])}</td>
                        </tr>'''
                operator_sections += '''
                    </tbody>
                </table>
'''

            operator_sections += '''
            </div>
        </div>
'''

    # 条件式的代付汇总卡片（避免嵌套 f-string）
    if total_daifu_count > 0:
        daifu_summary_card = f'''
            <div class="summary-card" style="border-bottom: 4px solid #8b5cf6;">
                <div class="label" style="color:#8b5cf6;">📤 总出款</div>
                <div class="value" style="color:#8b5cf6;">{total_daifu_cny:.2f} 元</div>
                <div class="value" style="font-size: 18px; color:#8b5cf6;">≈ {total_daifu_usdt:.2f} USDT</div>
            </div>
'''
    else:
        daifu_summary_card = ""

    # 生成 HTML
    html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>账单导出 - {group_name}</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh; padding: 20px;
        }}
        .container {{ max-width: 1200px; margin: 0 auto; }}
        .header {{
            background: white; border-radius: 16px; padding: 24px 32px;
            margin-bottom: 24px; box-shadow: 0 10px 40px rgba(0,0,0,0.1);
        }}
        .header h1 {{ color: #333; font-size: 28px; margin-bottom: 8px; }}
        .header .subtitle {{ color: #666; font-size: 14px; }}
        .summary {{
            display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 16px; margin-bottom: 24px;
        }}
        .summary-card {{
            background: white; border-radius: 12px; padding: 20px;
            text-align: center; box-shadow: 0 4px 15px rgba(0,0,0,0.1);
        }}
        .summary-card.income {{ border-bottom: 4px solid #10b981; }}
        .summary-card.expense {{ border-bottom: 4px solid #ef4444; }}
        .summary-card.pending {{ border-bottom: 4px solid #f59e0b; }}
        .summary-card .label {{ font-size: 14px; color: #666; margin-bottom: 8px; }}
        .summary-card .value {{ font-size: 28px; font-weight: bold; }}
        .summary-card.income .value {{ color: #10b981; }}
        .summary-card.expense .value {{ color: #ef4444; }}
        .summary-card.pending .value {{ color: #f59e0b; }}
        .config-card {{
            background: white; border-radius: 12px; padding: 16px 20px;
            margin-bottom: 24px; box-shadow: 0 4px 15px rgba(0,0,0,0.1);
            display: flex; justify-content: space-around; flex-wrap: wrap; gap: 16px;
        }}
        .config-item {{ text-align: center; }}
        .config-item .label {{ font-size: 12px; color: #666; margin-bottom: 4px; }}
        .config-item .value {{ font-size: 18px; font-weight: 600; color: #333; }}
        .date-group {{
            background: white; border-radius: 12px; margin-bottom: 20px;
            overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08);
        }}
        .operator-group {{
            border-left: 4px solid #f59e0b;
        }}
        .date-header {{
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white; padding: 12px 20px; font-size: 18px; font-weight: bold;
            cursor: pointer; display: flex; justify-content: space-between; align-items: center;
        }}
        .date-header:hover {{ opacity: 0.95; }}
        .date-header .toggle-icon {{ transition: transform 0.3s; }}
        .date-header.collapsed .toggle-icon {{ transform: rotate(-90deg); }}
        .date-content {{ padding: 20px; }}
        .date-content.collapsed {{ display: none; }}
        .section-title {{
            font-size: 16px; font-weight: 600; margin: 16px 0 12px 0;
            padding-left: 8px; border-left: 4px solid #10b981;
        }}
        .section-title.expense {{ border-left-color: #ef4444; }}
        table {{ width: 100%; border-collapse: collapse; margin-bottom: 16px; }}
        th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid #e5e7eb; }}
        th {{ background: #f9fafb; font-weight: 600; color: #374151; font-size: 13px; }}
        td {{ font-size: 14px; }}
        .record-time {{ color: #6b7280; font-family: monospace; font-size: 12px; }}
        .record-amount {{ font-weight: 600; }}
        .record-amount.income {{ color: #10b981; }}
        .record-fee {{ color: #8b5cf6; font-family: monospace; font-size: 12px; }}
        .subtotal {{
            text-align: right; padding: 8px 12px; background: #f9fafb;
            border-radius: 8px; font-size: 14px; font-weight: 500;
        }}
        .footer {{ text-align: center; padding: 24px; color: rgba(255,255,255,0.8); font-size: 12px; }}
        @media (max-width: 768px) {{
            .summary-card .value {{ font-size: 20px; }}
            th, td {{ padding: 6px 8px; font-size: 12px; }}
            .config-item .value {{ font-size: 14px; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>📊 {group_name} 账单导出</h1>
            <div class="subtitle">日期范围：{start_date} 至 {end_date} | 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</div>
        </div>

        <div class="config-card">
            <div class="config-item">
                <div class="label">💰 手续费率</div>
                <div class="value">{fee_rate}%</div>
            </div>
            <div class="config-item">
                <div class="label">💱 汇率</div>
                <div class="value">{exchange_rate}</div>
            </div>
            <div class="config-item">
                <div class="label">📝 单笔费用</div>
                <div class="value">{per_transaction_fee} 元</div>
            </div>
        </div>

        <div class="summary">
            <div class="summary-card income">
                <div class="label">💰 总入款</div>
                <div class="value">{total_income_cny:.2f} 元</div>
                <div class="value" style="font-size: 18px;">≈ {total_income_usdt:.2f} USDT</div>
            </div>
            {daifu_summary_card}
            <div class="summary-card expense">
                <div class="label">📤 已下发</div>
                <div class="value">{total_expense_usdt:.2f} USDT</div>
            </div>
            <div class="summary-card pending">
                <div class="label">⏳ 待下发</div>
                <div class="value">{total_pending:.2f} USDT</div>
            </div>
        </div>
'''

    # 按日期显示详细账单
    for date, data in sorted(records_by_date.items()):
        date_obj = datetime.strptime(date, '%Y-%m-%d')
        date_display = date_obj.strftime('%Y年%m月%d日')
        income_count = len(data['income'])
        daifu_count = len(data['daifu'])
        expense_count = len(data['expense'])
        income_usdt = data['stats']['income_usdt']
        daifu_usdt = data['stats']['daifu_usdt']
        expense_usdt = data['stats']['expense_usdt']
        day_pending = income_usdt + daifu_usdt - expense_usdt

        header_parts = []
        if income_count:
            header_parts.append(f"{income_count}笔入款")
        if daifu_count:
            header_parts.append(f"{daifu_count}笔代付")
        if expense_count:
            header_parts.append(f"{expense_count}笔出款")
        header_text = " / ".join(header_parts)

        html += f'''
        <div class="date-group">
            <div class="date-header" onclick="toggleSection(this)">
                <span>📅 {date_display} ({header_text})</span>
                <span class="toggle-icon">▼</span>
            </div>
            <div class="date-content">
'''

        if data['income']:
            html += f'''
                <div class="section-title">📈 入款记录</div>
                <table>
                    <thead>
                        <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th><th>操作人</th></tr>
                    </thead>
                    <tbody>
'''
            for r in data['income']:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                fee_rate_r = r.get('fee_rate', 0)
                rate_r = r.get('rate', 0)
                per_fee = r.get('per_transaction_fee', 0)
                fee_display = f"{fmt(fee_rate_r)}%" if fee_rate_r == int(fee_rate_r) else f"{fee_rate_r}%"
                rate_display = fmt(rate_r) if rate_r == int(rate_r) else f"{rate_r:.2f}"
                per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                category = get_category_with_flag(r.get('category', '')) or '无'
                operator = r.get('display_name', '未知')

                html += f'''
                        <tr>
                            <td class="record-time">{time_str}</td>
                            <td class="record-amount income">+{fmt(r['amount'])}</td>
                            <td class="record-fee">{fee_display}</td>
                            <td>{rate_display}</td>
                            <td>{per_fee_display}</td>
                            <td>{fmt(r['amount_usdt'])}</td>
                            <td>{category}</td>
                            <td>{operator}</td>
                        </tr>
'''
            day_income_cny = sum(r['amount'] for r in data['income'])
            html += f'''
                    </tbody>
                    <tfoot>
                        <tr style="background:#10b981;color:white;font-weight:600;">
                            <td>📊 本日入款</td>
                            <td>{fmt(day_income_cny)} 元</td>
                            <td colspan="4"></td>
                            <td colspan="2">≈ {fmt(income_usdt)} USDT</td>
                        </tr>
                    </tfoot>
                </table>
'''

        if data['daifu']:
            html += f'''
                <div class="section-title" style="border-left-color:#8b5cf6; color:#8b5cf6;">📤 代付出款记录</div>
                <table>
                    <thead>
                        <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th><th>操作人</th></tr>
                    </thead>
                    <tbody>
'''
            for r in data['daifu']:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                fee_rate_r = r.get('fee_rate', 0)
                rate_r = r.get('rate', 0)
                per_fee = r.get('per_transaction_fee', 0)
                fee_display = f"{fmt(fee_rate_r)}%" if fee_rate_r == int(fee_rate_r) else f"{fee_rate_r}%"
                rate_display = fmt(rate_r) if rate_r == int(rate_r) else f"{rate_r:.2f}"
                per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                category = get_category_with_flag(r.get('category', '')) or '无'
                operator = r.get('display_name', '未知')

                html += f'''
                        <tr>
                            <td class="record-time">{time_str}</td>
                            <td class="record-amount" style="color:#8b5cf6;">-{fmt(r['amount'])}</td>
                            <td class="record-fee">{fee_display}</td>
                            <td>{rate_display}</td>
                            <td>{per_fee_display}</td>
                            <td style="color:#8b5cf6;">{fmt(r['amount_usdt'])}</td>
                            <td>{category}</td>
                            <td>{operator}</td>
                        </tr>
'''
            day_daifu_cny = sum(r['amount'] for r in data['daifu'])
            html += f'''
                    </tbody>
                    <tfoot>
                        <tr style="background:#8b5cf6;color:white;font-weight:600;">
                            <td>📤 本日代付</td>
                            <td>{fmt(day_daifu_cny)} 元</td>
                            <td colspan="4"></td>
                            <td colspan="2">≈ {fmt(daifu_usdt)} USDT</td>
                        </tr>
                    </tfoot>
                </table>
'''

        if data['expense']:
            html += f'''
                <div class="section-title expense">📉 出款记录</div>
                <table>
                    <thead>
                        <tr><th>日期时间</th><th>USDT</th><th>操作人</th></tr>
                    </thead>
                    <tbody>
'''
            for r in data['expense']:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                operator = r.get('display_name', '未知')
                html += f'''
                        <tr>
                            <td class="record-time">{time_str}</td>
                            <td class="record-amount" style="color:#ef4444;">-{fmt(r['amount_usdt'])}</td>
                            <td>{operator}</td>
                        </tr>
'''
            html += f'''
                    </tbody>
                    <tfoot>
                        <tr style="background:#ef4444;color:white;font-weight:600;">
                            <td>📤 本日出款</td>
                            <td>{fmt(expense_usdt)} USDT</td>
                            <td></td>
                        </tr>
                    </tfoot>
                </table>
'''

        subtotal_parts = [f"入款 {income_usdt:.2f} USDT"]
        if daifu_count > 0:
            subtotal_parts.append(f"代付 {daifu_usdt:.2f} USDT")
        subtotal_parts.append(f"已下发 {expense_usdt:.2f} USDT")
        if day_pending != 0:
            subtotal_parts.append(f"结余 {day_pending:.2f} USDT")

        html += f'''
                <div class="subtotal">
                    本日小计：{' / '.join(subtotal_parts)}
                </div>
            </div>
        </div>
'''

    # ========== 各操作人详细记录 ==========
    if operator_sections:
        html += f'''
        <h2 style="color:white; margin: 24px 0 16px 0; font-size: 20px;">👤 各操作人详细记录</h2>
        {operator_sections}
'''

    html += f'''
        <div class="footer">
            本账单由 Telegram 记账机器人自动生成 | 共 {len(records)} 条记录
        </div>
    </div>
    <script>
        function toggleSection(element) {{
            element.classList.toggle('collapsed');
            var content = element.nextElementSibling;
            if (content) {{
                content.classList.toggle('collapsed');
            }}
        }}
    </script>
</body>
</html>
'''
    return html

class AccountingManager:
    """记账管理器"""

    def __init__(self, db_path: str):
        self.db_path = db_path

    @contextmanager
    def _get_conn(self):
        """获取数据库连接（上下文管理器）"""
        conn = sqlite3.connect(self.db_path, timeout=DB_TIMEOUT)
        try:
            yield conn
        finally:
            conn.close()

    def init_tables(self):
        """初始化记账相关的表"""
        with self._get_conn() as conn:
            c = conn.cursor()

            # 群组配置表
            c.execute("""
                CREATE TABLE IF NOT EXISTS group_accounting_config (
                    group_id TEXT PRIMARY KEY,
                    fee_rate REAL DEFAULT 0.0,
                    exchange_rate REAL DEFAULT 1.0,
                    per_transaction_fee REAL DEFAULT 0.0,
                    session_id TEXT,
                    session_start_time INTEGER DEFAULT 0,
                    session_end_time INTEGER DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    updated_at INTEGER DEFAULT 0
                )
            """)

            # 代付/代收独立配置表（群组级，跨会话保留）
            c.execute("""
                CREATE TABLE IF NOT EXISTS accounting_category_config (
                    group_id TEXT,
                    config_type TEXT,
                    fee_rate REAL DEFAULT 0,
                    exchange_rate REAL DEFAULT 0,
                    per_transaction_fee REAL DEFAULT 0,
                    updated_at INTEGER DEFAULT 0,
                    PRIMARY KEY (group_id, config_type)
                )
            """)

            # 记账记录表（添加 category 字段）
            c.execute("""
                CREATE TABLE IF NOT EXISTS accounting_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    record_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    amount_usdt REAL NOT NULL,
                    description TEXT,
                    category TEXT DEFAULT '',
                    created_at INTEGER NOT NULL,
                    date TEXT NOT NULL
                )
            """)
            # ========== 数据库迁移 ==========
            # 1. 添加 category 字段
            try:
                c.execute("SELECT category FROM accounting_records LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE accounting_records ADD COLUMN category TEXT DEFAULT ''")
                logger.info("已添加 category 字段到 accounting_records 表")

            # 2. 添加 rate 字段（放在这里！）
            try:
                c.execute("SELECT rate FROM accounting_records LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE accounting_records ADD COLUMN rate REAL DEFAULT 0")
                logger.info("已添加 rate 字段到 accounting_records 表")

            # 3. 🔥 添加 fee_rate 字段（保存当时的手续费率）
            try:
                c.execute("SELECT fee_rate FROM accounting_records LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE accounting_records ADD COLUMN fee_rate REAL DEFAULT 0")
                logger.info("已添加 fee_rate 字段到 accounting_records 表")

            # 🔥 在这里添加第4个字段
            # 4. 🔥 添加 per_transaction_fee 字段（保存当时的单笔费用）
            try:
                c.execute("SELECT per_transaction_fee FROM accounting_records LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE accounting_records ADD COLUMN per_transaction_fee REAL DEFAULT 0")
                logger.info("已添加 per_transaction_fee 字段到 accounting_records 表")

            # 5. 🔥 添加 message_id 字段（记录记账消息的ID，用于撤销功能）
            try:
                c.execute("SELECT message_id FROM accounting_records LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE accounting_records ADD COLUMN message_id INTEGER DEFAULT 0")
                logger.info("已添加 message_id 字段到 accounting_records 表")

            # 2. 添加索引（如果不存在）
            c.execute("CREATE INDEX IF NOT EXISTS idx_records_group_id ON accounting_records(group_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_records_session_id ON accounting_records(session_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_records_date ON accounting_records(date)")

            logger.info("数据库表结构检查完成")

            # 已结束的会话表
            c.execute("""
                CREATE TABLE IF NOT EXISTS accounting_sessions (
                    session_id TEXT PRIMARY KEY,
                    group_id TEXT NOT NULL,
                    start_time INTEGER NOT NULL,
                    end_time INTEGER NOT NULL,
                    date TEXT NOT NULL,
                    fee_rate REAL DEFAULT 0.0,
                    exchange_rate REAL DEFAULT 1.0,
                    per_transaction_fee REAL DEFAULT 0.0
                )
            """)

            # 如果表已存在但没有 per_transaction_fee 字段，添加它
            try:
                c.execute("SELECT per_transaction_fee FROM accounting_sessions LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE accounting_sessions ADD COLUMN per_transaction_fee REAL DEFAULT 0")
                logger.info("已添加 per_transaction_fee 字段到 accounting_sessions 表")

            # 添加用户追踪表
            c.execute("""
                CREATE TABLE IF NOT EXISTS group_users (
                    group_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    last_seen INTEGER NOT NULL,
                    PRIMARY KEY (group_id, user_id)
                )
            """)

            # ========== ✅ 新增：用户个性化配置表 ==========
            c.execute("""
                CREATE TABLE IF NOT EXISTS user_config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    fee_rate REAL,
                    exchange_rate REAL,
                    per_transaction_fee REAL,
                    updated_at INTEGER DEFAULT 0,
                    UNIQUE(group_id, user_id)
                )
            """)

            # ========== ✅ 新增：日切配置表（独立于会话，持久保存） ==========
            c.execute("""
                CREATE TABLE IF NOT EXISTS group_daily_cutoff_config (
                    group_id TEXT PRIMARY KEY,
                    enabled INTEGER DEFAULT 0,
                    cutoff_hour INTEGER DEFAULT 4,
                    last_cutoff_date TEXT DEFAULT '',
                    updated_at INTEGER DEFAULT 0
                )
            """)

            # ========== 群下发地址表 ==========
            c.execute("""
                CREATE TABLE IF NOT EXISTS group_withdrawal_address (
                    group_id TEXT PRIMARY KEY,
                    address TEXT NOT NULL,
                    chain_type TEXT NOT NULL,
                    set_by INTEGER NOT NULL,
                    set_by_name TEXT,
                    confirmed_by1 INTEGER,
                    confirmed_by1_name TEXT,
                    confirmed_by2 INTEGER,
                    confirmed_by2_name TEXT,
                    confirmed_at INTEGER DEFAULT 0,
                    command_message_id INTEGER DEFAULT 0,
                    source_message_id INTEGER DEFAULT 0,
                    updated_at INTEGER DEFAULT 0
                )
            """)

            # ========== 待确认下发地址请求表（每群仅保留一条） ==========
            c.execute("""
                CREATE TABLE IF NOT EXISTS group_withdrawal_address_pending (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL UNIQUE,
                    address TEXT NOT NULL,
                    chain_type TEXT NOT NULL,
                    source_message_id INTEGER DEFAULT 0,
                    request_message_id INTEGER DEFAULT 0,
                    requested_by INTEGER NOT NULL,
                    requested_by_name TEXT,
                    sender_id INTEGER DEFAULT 0,
                    sender_name TEXT DEFAULT '',
                    command_message_id INTEGER DEFAULT 0,
                    required_confirmations INTEGER DEFAULT 1,
                    confirmed_by1 INTEGER,
                    confirmed_by1_name TEXT,
                    confirmed_by1_at INTEGER DEFAULT 0,
                    confirmed_by2 INTEGER,
                    confirmed_by2_name TEXT,
                    confirmed_by2_at INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'pending',
                    created_at INTEGER DEFAULT 0
                )
            """)

            # 迁移：为待确认表补充客户发送人字段
            for col_name, col_def in [("sender_id", "INTEGER DEFAULT 0"), ("sender_name", "TEXT DEFAULT ''")]:
                try:
                    c.execute(f"SELECT {col_name} FROM group_withdrawal_address_pending LIMIT 1")
                except sqlite3.OperationalError:
                    c.execute(f"ALTER TABLE group_withdrawal_address_pending ADD COLUMN {col_name} {col_def}")
                    logger.info(f"已为 group_withdrawal_address_pending 表添加 {col_name} 字段")

            # 迁移：记录“添加下发地址”命令消息ID
            for table_name in ('group_withdrawal_address', 'group_withdrawal_address_pending'):
                try:
                    c.execute(f"SELECT command_message_id FROM {table_name} LIMIT 1")
                except sqlite3.OperationalError:
                    c.execute(f"ALTER TABLE {table_name} ADD COLUMN command_message_id INTEGER DEFAULT 0")
                    logger.info(f"已为 {table_name} 表添加 command_message_id 字段")

            # 迁移：记录客户地址消息ID
            try:
                c.execute("SELECT source_message_id FROM group_withdrawal_address LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE group_withdrawal_address ADD COLUMN source_message_id INTEGER DEFAULT 0")
                logger.info("已为 group_withdrawal_address 表添加 source_message_id 字段")

            conn.commit()

    def init_query_tables(self):
        """初始化地址查询记录表"""
        with self._get_conn() as conn:
            c = conn.cursor()
            c.execute("""
                CREATE TABLE IF NOT EXISTS address_queries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    address TEXT NOT NULL,
                    chain_type TEXT NOT NULL,
                    query_time INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    balance REAL,
                    UNIQUE(group_id, address)
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS address_query_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    address TEXT NOT NULL,
                    query_time INTEGER NOT NULL,
                    balance REAL
                )
            """)
            conn.commit()
            logger.info("地址查询表初始化完成")

    def get_or_create_session(self, group_id: str) -> Dict:
        """获取或创建当前会话"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()

                c.execute("""
                    SELECT fee_rate, exchange_rate, per_transaction_fee, session_id, session_start_time, is_active
                    FROM group_accounting_config 
                    WHERE group_id = ? AND is_active = 1
                """, (group_id,))
                row = c.fetchone()

                if row:
                    return {
                        'session_id': row[3],
                        'fee_rate': row[0],
                        'exchange_rate': row[1],
                        'per_transaction_fee': row[2] if row[2] is not None else 0.0,
                        'start_time': row[4],
                        'is_active': True
                    }

                now = int(time.time())
                session_id = f"{group_id}_{now}"

                c.execute("DELETE FROM group_accounting_config WHERE group_id = ?", (group_id,))

                c.execute("""
                    INSERT INTO group_accounting_config 
                    (group_id, fee_rate, exchange_rate, per_transaction_fee, session_id, session_start_time, is_active, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """, (group_id, 0.0, 1.0, 0.0, session_id, now, now))

                conn.commit()

                return {
                    'session_id': session_id,
                    'fee_rate': 0.0,
                    'exchange_rate': 1.0,
                    'start_time': now,
                    'is_active': True
                }
        except Exception as e:
            logger.error(f"获取/创建会话失败: {e}")
            return {
                'session_id': f"{group_id}_{int(time.time())}",
                'fee_rate': 0.0,
                'exchange_rate': 1.0,
                'start_time': int(time.time()),
                'is_active': True
            }

    def end_session(self, group_id: str) -> Optional[Dict]:
        """结束当前会话，并按自然日分割账单"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())

                c.execute("""
                    SELECT session_id, fee_rate, exchange_rate, per_transaction_fee, session_start_time
                    FROM group_accounting_config 
                    WHERE group_id = ? AND is_active = 1
                """, (group_id,))
                row = c.fetchone()

                if not row:
                    return None

                old_session_id, fee_rate, exchange_rate, per_transaction_fee, start_time = row

                # 获取所有记录，按日期分组
                c.execute("""
                    SELECT date, COUNT(*), 
                           SUM(CASE WHEN record_type = 'income' THEN amount_usdt ELSE 0 END) as income_usdt,
                           SUM(CASE WHEN record_type = 'expense' THEN amount_usdt ELSE 0 END) as expense_usdt
                    FROM accounting_records
                    WHERE group_id = ? AND session_id = ?
                    GROUP BY date
                    ORDER BY date
                """, (group_id, old_session_id))
                date_groups = c.fetchall()

                # 如果没有记录，直接结束
                if not date_groups:
                    c.execute("""
                        UPDATE group_accounting_config 
                        SET is_active = 0, session_end_time = ?, updated_at = ?
                        WHERE group_id = ? AND is_active = 1
                    """, (now, now, group_id))
                    conn.commit()
                    return None

                # 为每个日期创建独立的会话记录
                for date_group in date_groups:
                    date_str = date_group[0]
                    income_usdt = date_group[2] or 0
                    expense_usdt = date_group[3] or 0

                    # 为该日期的记录创建新的 session_id
                    new_session_id = f"{old_session_id}_{date_str}"

                    # 获取该日期的开始和结束时间
                    c.execute("""
                        SELECT MIN(created_at), MAX(created_at)
                        FROM accounting_records
                        WHERE group_id = ? AND session_id = ? AND date = ?
                    """, (group_id, old_session_id, date_str))
                    time_range = c.fetchone()
                    day_start = time_range[0] or start_time
                    day_end = time_range[1] or now

                    # 插入该日期的会话记录
                    c.execute("""
                        INSERT INTO accounting_sessions 
                        (session_id, group_id, start_time, end_time, date, fee_rate, exchange_rate, per_transaction_fee)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (new_session_id, group_id, day_start, day_end, date_str, fee_rate, exchange_rate, per_transaction_fee))

                # 更新原会话为已结束（但实际数据已按日期拆分）
                c.execute("""
                    UPDATE group_accounting_config 
                    SET is_active = 0, session_end_time = ?, updated_at = ?
                    WHERE group_id = ? AND is_active = 1
                """, (now, now, group_id))

                conn.commit()

                # 计算总的统计（所有日期的总和）
                total_income_usdt = sum(g[2] for g in date_groups)
                total_expense_usdt = sum(g[3] for g in date_groups)

                return {
                    'session_id': old_session_id,
                    'fee_rate': fee_rate,
                    'exchange_rate': exchange_rate,
                    'income_usdt': total_income_usdt,
                    'expense_usdt': total_expense_usdt
                }
        except Exception as e:
            logger.error(f"结束会话失败: {e}")
            return None

    def get_current_records(self, group_id: str) -> List[Dict]:
        """获取当前会话记录"""
        session = self.get_or_create_session(group_id)
        return self._get_records_by_condition(group_id, session_id=session['session_id'])

    def get_records_by_date_range(self, group_id: str, start_date: str, end_date: str) -> List[Dict]:
        """获取指定日期范围内的所有记录"""
        return self._get_records_by_condition(group_id, date_range=(start_date, end_date))

    def _get_records_by_condition(self, group_id: str, session_id: str = None, 
                                    date: str = None, date_range: tuple = None) -> List[Dict]:
        """通用记录查询方法（支持日期范围）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()

                # 关联查询 group_users 表获取用户昵称
                query = """
                    SELECT r.record_type, r.amount, r.amount_usdt, r.description, r.created_at, 
                           r.username, r.category, r.user_id, u.first_name, r.rate, r.fee_rate, r.date, r.per_transaction_fee, r.message_id
                    FROM accounting_records r
                    LEFT JOIN group_users u ON r.group_id = u.group_id AND r.user_id = u.user_id
                    WHERE r.group_id = ?
                """
                params = [group_id]

                if session_id:
                    query += " AND r.session_id = ?"
                    params.append(session_id)
                if date:
                    query += " AND r.date = ?"
                    params.append(date)
                if date_range:
                    start_date, end_date = date_range
                    query += " AND r.date >= ? AND r.date <= ?"
                    params.extend([start_date, end_date])

                query += " ORDER BY r.date ASC, r.created_at ASC"
                c.execute(query, params)
                rows = c.fetchall()

                records = []
                for row in rows:
                    record = {
                        'type': row[0],
                        'amount': row[1],
                        'amount_usdt': row[2],
                        'description': row[3],
                        'created_at': row[4],
                        'username': row[5],
                        'category': row[6],
                        'user_id': row[7],
                        'rate': row[9] if len(row) > 9 else 0,
                        'fee_rate': row[10] if len(row) > 10 else 0,
                        'date': row[11] if len(row) > 11 else '',
                        'per_transaction_fee': row[12] if len(row) > 12 else 0,
                        'message_id': row[13] if len(row) > 13 else 0,
                    }
                    first_name = row[8] if len(row) > 8 else None
                    if first_name:
                        record['display_name'] = first_name
                    elif row[5]:
                        record['display_name'] = row[5]
                    else:
                        record['display_name'] = f"用户{row[7]}"
                    records.append(record)
                return records
        except Exception as e:
            logger.error(f"获取记录失败: {e}")
            return []

    def get_available_dates(self, group_id: str) -> List[str]:
        """获取所有有账单的日期"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT DISTINCT date FROM accounting_records
                    WHERE group_id = ?
                    ORDER BY date ASC
                """, (group_id,))
                rows = c.fetchall()
                return [row[0] for row in rows]
        except Exception as e:
            logger.error(f"获取可用日期失败: {e}")
            return []

    def get_today_records(self, group_id: str) -> List[Dict]:
        """获取今日所有记录"""
        today = get_today_beijing()
        return self._get_records_by_condition(group_id, date=today)

    def get_total_records(self, group_id: str) -> List[Dict]:
        """获取所有记录"""
        return self._get_records_by_condition(group_id)

    def get_records_by_date(self, group_id: str, date_str: str) -> List[Dict]:
        """获取指定日期的所有记录"""
        return self._get_records_by_condition(group_id, date=date_str)

    def get_total_pending_stats(self, group_id: str) -> Dict:
        """获取群组所有历史账单的待下发总额（用于「是否有未下发」查询）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT 
                        SUM(CASE WHEN record_type = 'income' THEN amount_usdt ELSE 0 END) as total_income,
                        SUM(CASE WHEN record_type = 'expense' THEN amount_usdt ELSE 0 END) as total_expense
                    FROM accounting_records
                    WHERE group_id = ?
                """, (group_id,))
                row = c.fetchone()

                total_income_usdt = row[0] or 0
                total_expense_usdt = row[1] or 0
                pending_usdt = total_income_usdt - total_expense_usdt

                return {
                    'income_usdt': total_income_usdt,
                    'expense_usdt': total_expense_usdt,
                    'pending_usdt': pending_usdt if pending_usdt > 0 else 0
                }
        except Exception as e:
            logger.error(f"获取总待下发统计失败: {e}")
            return {'income_usdt': 0, 'expense_usdt': 0, 'pending_usdt': 0}

    def get_current_stats(self, group_id: str) -> Dict:
        """获取当前会话统计（代付记录 fee_rate<0 单独统计为出款）"""
        try:
            session = self.get_or_create_session(group_id)

            with self._get_conn() as conn:
                c = conn.cursor()
                # 用 CASE 把 fee_rate<0 的 income 记录归为 'daifu'，从入款中分离
                c.execute("""
                    SELECT 
                        CASE WHEN record_type = 'income' AND fee_rate < 0 THEN 'daifu'
                             ELSE record_type END as calc_type,
                        SUM(amount), SUM(amount_usdt), COUNT(*)
                    FROM accounting_records
                    WHERE group_id = ? AND session_id = ?
                    GROUP BY calc_type
                """, (group_id, session['session_id']))
                rows = c.fetchall()

            income_total = 0
            income_usdt = 0
            income_count = 0
            expense_total = 0
            expense_usdt = 0
            expense_count = 0
            daifu_total = 0
            daifu_usdt = 0
            daifu_count = 0

            for row in rows:
                calc_type = row[0]
                if calc_type == 'income':
                    income_total = row[1] or 0
                    income_usdt = row[2] or 0
                    income_count = row[3] or 0
                elif calc_type == 'daifu':
                    daifu_total = row[1] or 0
                    daifu_usdt = row[2] or 0
                    daifu_count = row[3] or 0
                else:
                    expense_total = row[1] or 0
                    expense_usdt = row[2] or 0
                    expense_count = row[3] or 0

            # 待下发 = 总入款 + 代付(负数) - 已下发
            pending_usdt = income_usdt + daifu_usdt - expense_usdt

            return {
                'fee_rate': session['fee_rate'],
                'exchange_rate': session['exchange_rate'],
                'per_transaction_fee': session.get('per_transaction_fee', 0),
                'income_total': income_total,
                'income_usdt': income_usdt,
                'income_count': income_count,
                'expense_total': expense_total,
                'expense_usdt': expense_usdt,
                'expense_count': expense_count,
                'daifu_total': daifu_total,
                'daifu_usdt': daifu_usdt,
                'daifu_count': daifu_count,
                'pending_usdt': pending_usdt
            }
        except Exception as e:
            logger.error(f"获取当前统计失败: {e}")
            return {
                'fee_rate': 0,
                'exchange_rate': 1,
                'income_total': 0,
                'income_usdt': 0,
                'income_count': 0,
                'expense_total': 0,
                'expense_usdt': 0,
                'expense_count': 0,
                'daifu_total': 0,
                'daifu_usdt': 0,
                'daifu_count': 0,
                'pending_usdt': 0
            }

    def add_record(self, group_id: str, user_id: int, username: str, 
                   record_type: str, amount: float, description: str = "",
                   category: str = "", temp_rate: float = None, 
                   message_id: int = 0, temp_fee: float = None) -> Tuple[bool, int]:  # 🔥 新增 temp_fee
        """添加记账记录，返回 (是否成功, 记录ID)"""
        try:
            session = self.get_or_create_session(group_id)

            if record_type == 'income':
                # ✅ 获取用户的有效配置（优先使用个性化配置）
                effective_config = self.get_effective_config(group_id, user_id)

                # ✅ 添加调试日志
                logger.info(f"[add_record] effective_config = {effective_config}")

                # 使用临时汇率或有效配置中的汇率
                actual_rate = temp_rate if temp_rate is not None else effective_config['exchange_rate']
                # 使用临时手续费或有效配置中的手续费
                actual_fee_rate = temp_fee if temp_fee is not None else effective_config['fee_rate']
                # 使用有效配置中的单笔费用
                actual_per_fee = effective_config['per_transaction_fee']

                # ✅ 添加调试日志
                logger.info(f"[add_record] actual_rate={actual_rate}, actual_fee_rate={actual_fee_rate}, actual_per_fee={actual_per_fee}")

                # 1. 先扣除手续费
                after_fee = amount * (1 - actual_fee_rate / 100)
                # 2. 加上单笔费用
                with_fee = after_fee + actual_per_fee  # ✅ 使用 actual_per_fee
                # 3. 除以汇率
                amount_usdt = with_fee / actual_rate

                # 🔥 手续费为负数时，默认分配到"代付"分组，USDT 取负值
                if actual_fee_rate < 0:
                    if not category:
                        category = "代付"
                    amount_usdt = -abs(amount_usdt)

                # 保存当前手续费率到记录中
                current_fee_rate = actual_fee_rate
                current_per_fee = actual_per_fee  # ✅ 使用 actual_per_fee

                # 调试日志
                logger.info(f"[记账计算] 金额: {amount}, 手续费率: {actual_fee_rate}%, "
                       f"单笔费用: {actual_per_fee}, 汇率: {actual_rate}, 结果: {amount_usdt:.4f} USDT"
                       + (f" (个性化配置)" if effective_config.get('is_personalized') else ""))
            else:
                amount_usdt = amount
                actual_rate = 0
                current_fee_rate = 0
                current_per_fee = 0
                logger.info(f"[记账计算] 出款: {amount} USDT")

            now = int(time.time())
            date_str = beijing_time(now).strftime('%Y-%m-%d')

            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    INSERT INTO accounting_records 
                    (group_id, session_id, user_id, username, record_type, amount, amount_usdt, 
                     description, category, rate, fee_rate, per_transaction_fee, message_id, created_at, date)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (group_id, session['session_id'], user_id, username, record_type, amount, 
                      amount_usdt, description, category, actual_rate, current_fee_rate, 
                      current_per_fee, message_id, now, date_str))
                record_id = c.lastrowid
                conn.commit()
            return True, record_id
        except Exception as e:
            logger.error(f"添加记录失败: {e}")
            return False, 0

    def set_fee_rate(self, group_id: str, rate: float) -> bool:
        """设置手续费率"""
        try:
            # 确保会话存在
            self.get_or_create_session(group_id)

            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                c.execute("""
                    UPDATE group_accounting_config 
                    SET fee_rate = ?, updated_at = ?
                    WHERE group_id = ? AND is_active = 1
                """, (rate, now, group_id))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置费率失败: {e}")
            return False

    def set_exchange_rate(self, group_id: str, rate: float) -> bool:
        """设置汇率"""
        try:
            # 确保会话存在
            self.get_or_create_session(group_id)

            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                c.execute("""
                    UPDATE group_accounting_config 
                    SET exchange_rate = ?, updated_at = ?
                    WHERE group_id = ? AND is_active = 1
                """, (rate, now, group_id))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置汇率失败: {e}")
            return False

    def set_per_transaction_fee(self, group_id: str, fee: float) -> bool:
        """设置单笔费用"""
        try:
            self.get_or_create_session(group_id)
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                c.execute("""
                    UPDATE group_accounting_config
                    SET per_transaction_fee = ?, updated_at = ?
                    WHERE group_id = ? AND is_active = 1
                """, (fee, now, group_id))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置单笔费用失败: {e}")
            return False

    # ========== 代付/代收独立配置 ==========
    def set_category_config(self, group_id: str, config_type: str,
                            fee_rate=None, exchange_rate=None,
                            per_transaction_fee=None) -> bool:
        """设置代付/代收配置（None 表示不修改该字段）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                # 先查是否已有记录
                c.execute(
                    "SELECT fee_rate, exchange_rate, per_transaction_fee FROM accounting_category_config WHERE group_id = ? AND config_type = ?",
                    (group_id, config_type)
                )
                row = c.fetchone()
                if row:
                    new_fee = fee_rate if fee_rate is not None else row[0]
                    new_rate = exchange_rate if exchange_rate is not None else row[1]
                    new_per = per_transaction_fee if per_transaction_fee is not None else row[2]
                    c.execute("""
                        UPDATE accounting_category_config
                        SET fee_rate = ?, exchange_rate = ?, per_transaction_fee = ?, updated_at = ?
                        WHERE group_id = ? AND config_type = ?
                    """, (new_fee, new_rate, new_per, now, group_id, config_type))
                else:
                    new_fee = fee_rate if fee_rate is not None else 0
                    new_rate = exchange_rate if exchange_rate is not None else 0
                    new_per = per_transaction_fee if per_transaction_fee is not None else 0
                    c.execute("""
                        INSERT INTO accounting_category_config
                        (group_id, config_type, fee_rate, exchange_rate, per_transaction_fee, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (group_id, config_type, new_fee, new_rate, new_per, now))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置代付/代收配置失败: {e}")
            return False

    def get_category_config(self, group_id: str, config_type: str) -> dict:
        """获取代付/代收配置，没有则返回 None"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT fee_rate, exchange_rate, per_transaction_fee FROM accounting_category_config WHERE group_id = ? AND config_type = ?",
                    (group_id, config_type)
                )
                row = c.fetchone()
            if row:
                return {
                    'fee_rate': row[0],
                    'exchange_rate': row[1],
                    'per_transaction_fee': row[2],
                    'has_config': True
                }
            return None
        except Exception as e:
            logger.error(f"获取代付/代收配置失败: {e}")
            return None

    def get_all_category_configs(self, group_id: str) -> dict:
        """获取该群所有分组配置（含代付与自定义分组），返回 {config_type: {...}}"""
        result = {}
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT config_type, fee_rate, exchange_rate, per_transaction_fee "
                    "FROM accounting_category_config WHERE group_id = ? "
                    "ORDER BY updated_at DESC",
                    (group_id,)
                )
                for row in c.fetchall():
                    result[row[0]] = {
                        'fee_rate': row[1],
                        'exchange_rate': row[2],
                        'per_transaction_fee': row[3],
                        'has_config': True
                    }
        except Exception as e:
            logger.error(f"获取分组配置列表失败: {e}")
        return result

    def delete_category_config(self, group_id: str, config_type: str) -> bool:
        """删除代付配置"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "DELETE FROM accounting_category_config WHERE group_id = ? AND config_type = ?",
                    (group_id, config_type)
                )
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"删除代付配置失败: {e}")
            return False


    # ========== 日切功能 ==========

    def get_daily_cutoff_config(self, group_id: str) -> Dict:
        """获取群组的日切配置"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT enabled, cutoff_hour, last_cutoff_date
                    FROM group_daily_cutoff_config
                    WHERE group_id = ?
                """, (group_id,))
                row = c.fetchone()
                if row:
                    return {
                        'enabled': bool(row[0]),
                        'cutoff_hour': row[1],
                        'last_cutoff_date': row[2] or ''
                    }
            return {'enabled': False, 'cutoff_hour': 4, 'last_cutoff_date': ''}
        except Exception as e:
            logger.error(f"获取日切配置失败: {e}")
            return {'enabled': False, 'cutoff_hour': 4, 'last_cutoff_date': ''}

    def set_daily_cutoff_enabled(self, group_id: str, enabled: bool, hour: int = 4) -> bool:
        """开启/关闭日切功能。开启时设置日切时间并记录今日（避免立即触发）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                today = beijing_time(now).strftime('%Y-%m-%d')
                last_cutoff = today if enabled else ''
                c.execute("""
                    INSERT INTO group_daily_cutoff_config (group_id, enabled, cutoff_hour, last_cutoff_date, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        cutoff_hour = excluded.cutoff_hour,
                        last_cutoff_date = excluded.last_cutoff_date,
                        updated_at = excluded.updated_at
                """, (group_id, 1 if enabled else 0, hour, last_cutoff, now))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置日切开关失败: {e}")
            return False

    def set_daily_cutoff_hour(self, group_id: str, hour: int) -> bool:
        """设置日切时间点（1-24），同时自动开启日切并记录今日（避免立即触发）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                today = beijing_time(now).strftime('%Y-%m-%d')
                c.execute("""
                    INSERT INTO group_daily_cutoff_config (group_id, enabled, cutoff_hour, last_cutoff_date, updated_at)
                    VALUES (?, 1, ?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        enabled = 1,
                        cutoff_hour = excluded.cutoff_hour,
                        last_cutoff_date = excluded.last_cutoff_date,
                        updated_at = excluded.updated_at
                """, (group_id, hour, today, now))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置日切时间失败: {e}")
            return False

    def update_last_cutoff_date(self, group_id: str, date_str: str) -> bool:
        """更新上次日切日期"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                c.execute("""
                    UPDATE group_daily_cutoff_config
                    SET last_cutoff_date = ?, updated_at = ?
                    WHERE group_id = ?
                """, (date_str, now, group_id))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"更新日切日期失败: {e}")
            return False

    def get_all_daily_cutoff_groups(self) -> List[Dict]:
        """获取所有已开启日切的群组"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT group_id, cutoff_hour, last_cutoff_date
                    FROM group_daily_cutoff_config
                    WHERE enabled = 1
                """)
                rows = c.fetchall()
                return [
                    {
                        'group_id': row[0],
                        'cutoff_hour': row[1],
                        'last_cutoff_date': row[2] or ''
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error(f"获取日切群组列表失败: {e}")
            return []

    def do_daily_cutoff(self, group_id: str) -> Optional[Dict]:
        """执行日切：结束当前会话并开始新会话（保留费率/汇率配置）"""
        try:
            # 保存当前配置
            session = self.get_or_create_session(group_id)
            saved_fee_rate = session['fee_rate']
            saved_exchange_rate = session['exchange_rate']
            saved_per_fee = session.get('per_transaction_fee', 0)

            # 结束当前会话（按日期分割保存历史）
            result = self.end_session(group_id)

            # 创建新会话（恢复费率/汇率配置）
            self.get_or_create_session(group_id)
            self.set_fee_rate(group_id, saved_fee_rate)
            self.set_exchange_rate(group_id, saved_exchange_rate)
            self.set_per_transaction_fee(group_id, saved_per_fee)

            logger.info(f"群组 {group_id} 日切完成，费率/汇率已保留")
            return result
        except Exception as e:
            logger.error(f"日切失败: {e}")
            return None

    # ========== 用户个性化配置管理 ==========

    def set_user_config(self, group_id: str, user_id: int, fee_rate: float = None, 
                        exchange_rate: float = None, per_transaction_fee: float = None) -> bool:
        """设置用户在指定群组的个性化配置"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())

                c.execute(
                    "SELECT id FROM user_config WHERE group_id = ? AND user_id = ?",
                    (group_id, user_id)
                )
                existing = c.fetchone()

                if existing:
                    updates = []
                    params = []
                    # ✅ 使用 is not None 判断，因为 0 也是有效值
                    if fee_rate is not None:
                        updates.append("fee_rate = ?")
                        params.append(fee_rate)
                    if exchange_rate is not None:
                        updates.append("exchange_rate = ?")
                        params.append(exchange_rate)
                    if per_transaction_fee is not None:
                        updates.append("per_transaction_fee = ?")
                        params.append(per_transaction_fee)

                    if updates:
                        updates.append("updated_at = ?")
                        params.append(now)
                        params.extend([group_id, user_id])
                        c.execute(
                            f"UPDATE user_config SET {', '.join(updates)} WHERE group_id = ? AND user_id = ?",
                            params
                        )
                else:
                    c.execute("""
                        INSERT INTO user_config (group_id, user_id, fee_rate, exchange_rate, per_transaction_fee, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (group_id, user_id, fee_rate, exchange_rate, per_transaction_fee, now))

                conn.commit()
            return True
        except Exception as e:
            logger.error(f"设置用户配置失败: {e}")
            return False

    def get_user_config(self, group_id: str, user_id: int) -> dict:
        """获取用户在指定群组的个性化配置"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_config'")
                if not c.fetchone():
                    return {"has_config": False}
                c.execute(
                    "SELECT fee_rate, exchange_rate, per_transaction_fee FROM user_config WHERE group_id = ? AND user_id = ?",
                    (group_id, user_id)
                )
                row = c.fetchone()
                if row:
                    return {
                        "fee_rate": row[0],
                        "exchange_rate": row[1],
                        "per_transaction_fee": row[2],
                        "has_config": True
                    }
                return {"has_config": False}
        except Exception as e:
            logger.error(f"获取用户配置失败: {e}")
            return {"has_config": False}

    def delete_user_config(self, group_id: str, user_id: int) -> bool:
        """删除用户在指定群组的个性化配置"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "DELETE FROM user_config WHERE group_id = ? AND user_id = ?",
                    (group_id, user_id)
                )
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"删除用户配置失败: {e}")
            return False

    def clear_all_user_configs(self, group_id: str) -> int:
        """删除该群所有用户的个性化配置，返回删除条数"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("DELETE FROM user_config WHERE group_id = ?", (group_id,))
                deleted = c.rowcount
                conn.commit()
            return deleted
        except Exception as e:
            logger.error(f"清理群组个性化配置失败: {e}")
            return 0

    def get_all_user_configs(self, group_id: str) -> list:
        """获取群组中所有用户的个性化配置"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_config'")
                if not c.fetchone():
                    return []
                c.execute("""
                    SELECT uc.user_id, uc.fee_rate, uc.exchange_rate, uc.per_transaction_fee, 
                           gu.first_name, gu.username
                    FROM user_config uc
                    LEFT JOIN group_users gu ON uc.group_id = gu.group_id AND uc.user_id = gu.user_id
                    WHERE uc.group_id = ?
                    ORDER BY uc.updated_at DESC
                """, (group_id,))
                rows = c.fetchall()
                result = []
                for r in rows:
                    result.append({
                        "user_id": r[0],
                        "fee_rate": r[1],
                        "exchange_rate": r[2],
                        "per_transaction_fee": r[3],
                        "first_name": r[4],
                        "username": r[5],
                    })
                return result
        except Exception as e:
            logger.error(f"获取所有用户配置失败: {e}")
            return []

    def get_effective_config(self, group_id: str, user_id: int) -> dict:
        """
        获取用户的有效配置（优先使用个性化配置，否则使用群组默认配置）
        """
        session = self.get_or_create_session(group_id)

        user_config = self.get_user_config(group_id, user_id)

        if user_config.get("has_config"):
            # ✅ 判断是否为 None（而不是判断真假），因为 0 也是有效值
            fee_rate = user_config["fee_rate"] if user_config["fee_rate"] is not None else session["fee_rate"]
            exchange_rate = user_config["exchange_rate"] if user_config["exchange_rate"] is not None else session["exchange_rate"]
            per_transaction_fee = user_config["per_transaction_fee"] if user_config["per_transaction_fee"] is not None else session.get("per_transaction_fee", 0)

            return {
                "fee_rate": fee_rate,
                "exchange_rate": exchange_rate,
                "per_transaction_fee": per_transaction_fee,
                "is_personalized": True
            }

        return {
            "fee_rate": session["fee_rate"],
            "exchange_rate": session["exchange_rate"],
            "per_transaction_fee": session.get("per_transaction_fee", 0),
            "is_personalized": False
        }

    def get_today_stats(self, group_id: str) -> Dict:
        """获取今日统计（代付记录 fee_rate<0 单独统计为出款）"""
        today = get_today_beijing()

        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT 
                        CASE WHEN record_type = 'income' AND fee_rate < 0 THEN 'daifu'
                             ELSE record_type END as calc_type,
                        SUM(amount), SUM(amount_usdt), COUNT(*)
                    FROM accounting_records
                    WHERE group_id = ? AND date = ?
                    GROUP BY calc_type
                """, (group_id, today))
                rows = c.fetchall()

            income_total = 0
            income_usdt = 0
            income_count = 0
            expense_total = 0
            expense_usdt = 0
            expense_count = 0
            daifu_total = 0
            daifu_usdt = 0
            daifu_count = 0

            for row in rows:
                calc_type = row[0]
                if calc_type == 'income':
                    income_total = row[1] or 0
                    income_usdt = row[2] or 0
                    income_count = row[3] or 0
                elif calc_type == 'daifu':
                    daifu_total = row[1] or 0
                    daifu_usdt = row[2] or 0
                    daifu_count = row[3] or 0
                else:
                    expense_total = row[1] or 0
                    expense_usdt = row[2] or 0
                    expense_count = row[3] or 0

            session = self.get_or_create_session(group_id)

            pending_usdt = income_usdt + daifu_usdt - expense_usdt

            return {
                'fee_rate': session['fee_rate'],
                'exchange_rate': session['exchange_rate'],
                'per_transaction_fee': session.get('per_transaction_fee', 0),
                'income_total': income_total,
                'income_usdt': income_usdt,
                'income_count': income_count,
                'expense_total': expense_total,
                'expense_usdt': expense_usdt,
                'expense_count': expense_count,
                'daifu_total': daifu_total,
                'daifu_usdt': daifu_usdt,
                'daifu_count': daifu_count,
                'pending_usdt': pending_usdt
            }
        except Exception as e:
            logger.error(f"获取今日统计失败: {e}")
            return self.get_current_stats(group_id)

    def get_total_stats(self, group_id: str) -> Dict:
        """获取总计统计（代付记录 fee_rate<0 单独统计为出款）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT 
                        CASE WHEN record_type = 'income' AND fee_rate < 0 THEN 'daifu'
                             ELSE record_type END as calc_type,
                        SUM(amount), SUM(amount_usdt), COUNT(*)
                    FROM accounting_records
                    WHERE group_id = ?
                    GROUP BY calc_type
                """, (group_id,))
                rows = c.fetchall()

            income_total = 0
            income_usdt = 0
            income_count = 0
            expense_total = 0
            expense_usdt = 0
            expense_count = 0
            daifu_total = 0
            daifu_usdt = 0
            daifu_count = 0

            for row in rows:
                calc_type = row[0]
                if calc_type == 'income':
                    income_total = row[1] or 0
                    income_usdt = row[2] or 0
                    income_count = row[3] or 0
                elif calc_type == 'daifu':
                    daifu_total = row[1] or 0
                    daifu_usdt = row[2] or 0
                    daifu_count = row[3] or 0
                else:
                    expense_total = row[1] or 0
                    expense_usdt = row[2] or 0
                    expense_count = row[3] or 0

            session = self.get_or_create_session(group_id)

            pending_usdt = income_usdt + daifu_usdt - expense_usdt

            return {
                'fee_rate': session['fee_rate'],
                'exchange_rate': session['exchange_rate'],
                'per_transaction_fee': session.get('per_transaction_fee', 0),
                'income_total': income_total,
                'income_usdt': income_usdt,
                'income_count': income_count,
                'expense_total': expense_total,
                'expense_usdt': expense_usdt,
                'expense_count': expense_count,
                'daifu_total': daifu_total,
                'daifu_usdt': daifu_usdt,
                'daifu_count': daifu_count,
                'pending_usdt': pending_usdt
            }
        except Exception as e:
            logger.error(f"获取总计统计失败: {e}")
            return self.get_current_stats(group_id)

    def get_sessions_by_date(self, group_id: str) -> List[Dict]:
        """获取按日期分组的历史会话"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT DISTINCT date
                    FROM accounting_sessions
                    WHERE group_id = ?
                    ORDER BY date DESC
                    LIMIT 30
                """, (group_id,))
                rows = c.fetchall()

            return [{'date': row[0]} for row in rows]
        except Exception as e:
            logger.error(f"获取历史日期失败: {e}")
            return []

    def get_stats_by_date(self, group_id: str, date_str: str) -> Dict:
        """获取指定日期的统计（包含费率和汇率，代付记录 fee_rate<0 单独统计）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT 
                        CASE WHEN record_type = 'income' AND fee_rate < 0 THEN 'daifu'
                             ELSE record_type END as calc_type,
                        SUM(amount), SUM(amount_usdt), COUNT(*)
                    FROM accounting_records
                    WHERE group_id = ? AND date = ?
                    GROUP BY calc_type
                """, (group_id, date_str))
                rows = c.fetchall()

            income_total = 0
            income_usdt = 0
            income_count = 0
            expense_total = 0
            expense_usdt = 0
            expense_count = 0
            daifu_total = 0
            daifu_usdt = 0
            daifu_count = 0

            for row in rows:
                calc_type = row[0]
                if calc_type == 'income':
                    income_total = row[1] or 0
                    income_usdt = row[2] or 0
                    income_count = row[3] or 0
                elif calc_type == 'daifu':
                    daifu_total = row[1] or 0
                    daifu_usdt = row[2] or 0
                    daifu_count = row[3] or 0
                else:
                    expense_total = row[1] or 0
                    expense_usdt = row[2] or 0
                    expense_count = row[3] or 0

            pending_usdt = income_usdt + daifu_usdt - expense_usdt

            # 🔥 获取该日期的费率和汇率（从第一条入款记录中获取）
            fee_rate = 0
            exchange_rate = 1
            per_transaction_fee = 0

            with self._get_conn() as conn:
                c = conn.cursor()
                # 获取该日期的费率和汇率
                c.execute("""
                    SELECT rate, fee_rate FROM accounting_records
                    WHERE group_id = ? AND date = ? AND record_type = 'income'
                    LIMIT 1
                """, (group_id, date_str))
                row = c.fetchone()
                if row:
                    exchange_rate = row[0] if row[0] else 1
                    fee_rate = row[1] if row[1] else 0

                # 🔥 获取该日期的单笔费用（从历史会话中查找）
                c.execute("""
                    SELECT per_transaction_fee FROM accounting_sessions
                    WHERE group_id = ? AND date = ?
                    LIMIT 1
                """, (group_id, date_str))
                row = c.fetchone()
                if row:
                    per_transaction_fee = row[0] if row[0] else 0

            return {
                'income_total': income_total,
                'income_usdt': income_usdt,
                'income_count': income_count,
                'expense_total': expense_total,
                'expense_usdt': expense_usdt,
                'expense_count': expense_count,
                'daifu_total': daifu_total,
                'daifu_usdt': daifu_usdt,
                'daifu_count': daifu_count,
                'pending_usdt': pending_usdt,
                'fee_rate': fee_rate,
                'exchange_rate': exchange_rate,
                'per_transaction_fee': per_transaction_fee
            }
        except Exception as e:
            logger.error(f"获取日期统计失败: {e}")
            return {
                'income_total': 0,
                'income_usdt': 0,
                'income_count': 0,
                'expense_total': 0,
                'expense_usdt': 0,
                'expense_count': 0,
                'daifu_total': 0,
                'daifu_usdt': 0,
                'daifu_count': 0,
                'pending_usdt': 0,
                'fee_rate': 0,
                'exchange_rate': 1,
                'per_transaction_fee': 0
            }

    def clear_current_session(self, group_id: str) -> bool:
        """清空当前会话"""
        try:
            session = self.get_or_create_session(group_id)
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("DELETE FROM accounting_records WHERE group_id = ? AND session_id = ?", 
                          (group_id, session['session_id']))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"清空记录失败: {e}")
            return False

    def clear_all_records(self, group_id: str) -> bool:
        """清空群组的所有账单记录（包括当前会话和历史会话）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("DELETE FROM accounting_records WHERE group_id = ?", (group_id,))
                c.execute("DELETE FROM accounting_sessions WHERE group_id = ?", (group_id,))
                # 🔥 修改：同时重置费率、汇率、单笔费用
                c.execute("""
                    UPDATE group_accounting_config 
                    SET fee_rate = 0, exchange_rate = 1, per_transaction_fee = 0, updated_at = ?
                    WHERE group_id = ?
                """, (int(time.time()), group_id))
                conn.commit()
            return True
        except Exception as e:
            logger.error(f"清空所有记录失败: {e}")
            return False

    def update_user_info(self, group_id: str, user_id: int, username: str, 
                         first_name: str, last_name: str = "") -> Tuple[bool, str, str, str]:
        """
        更新或添加用户信息
        返回: (是否有变更, 旧显示名称, 新显示名称, 变更类型)
        """
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())

                c.execute("""
                    SELECT username, first_name, last_name
                    FROM group_users
                    WHERE group_id = ? AND user_id = ?
                """, (group_id, user_id))
                old = c.fetchone()

                old_display_name = None
                change_type = None

                if old:
                    old_username = old[0] or ""
                    old_first_name = old[1] or ""
                    if old_username:
                        old_display_name = f"{old_first_name} (@{old_username})"
                    else:
                        old_display_name = old_first_name

                if username:
                    new_display_name = f"{first_name} (@{username})"
                else:
                    new_display_name = first_name

                c.execute("""
                    INSERT OR REPLACE INTO group_users 
                    (group_id, user_id, username, first_name, last_name, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (group_id, user_id, username or "", first_name or "", last_name or "", now))

                conn.commit()

                if old:
                    old_username = old[0] or ""
                    old_first_name = old[1] or ""
                    if old_username != (username or "") and old_first_name != (first_name or ""):
                        change_type = "昵称和用户名"
                    elif old_username != (username or ""):
                        change_type = "用户名"
                    elif old_first_name != (first_name or ""):
                        change_type = "昵称"

                if change_type:
                    return True, old_display_name or first_name, new_display_name, change_type

                return False, "", "", ""
        except Exception as e:
            logger.error(f"更新用户信息失败: {e}")
            return False, "", "", ""

    def get_record_by_message_id(self, group_id: str, message_id: int) -> Optional[Dict]:
        """根据消息ID获取记录"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    SELECT id, record_type, amount, amount_usdt, description, category, rate, fee_rate, per_transaction_fee, created_at, username, user_id
                    FROM accounting_records
                    WHERE group_id = ? AND message_id = ?
                """, (group_id, message_id))
                row = c.fetchone()
                if row:
                    return {
                        'id': row[0],
                        'type': row[1],
                        'amount': row[2],
                        'amount_usdt': row[3],
                        'description': row[4],
                        'category': row[5],
                        'rate': row[6],
                        'fee_rate': row[7],
                        'per_transaction_fee': row[8],
                        'created_at': row[9],
                        'username': row[10],
                        'user_id': row[11]
                    }
                return None
        except Exception as e:
            logger.error(f"根据消息ID获取记录失败: {e}")
            return None

    def delete_record_by_id(self, record_id: int) -> bool:
        """根据ID删除记录"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("DELETE FROM accounting_records WHERE id = ?", (record_id,))
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"删除记录失败: {e}")
            return False

    def cleanup_expired_groups(self, days: int = 7):
        """清理过期群组数据（超过指定天数没有活动的群组）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                # 计算过期时间戳
                expire_time = int(time.time()) - (days * 24 * 3600)

                # 获取过期群组
                c.execute("""
                    SELECT group_id FROM group_accounting_config 
                    WHERE updated_at < ? AND is_active = 0
                """, (expire_time,))
                expired_groups = c.fetchall()

                for group in expired_groups:
                    group_id = group[0]
                    # 删除相关记录
                    c.execute("DELETE FROM accounting_records WHERE group_id = ?", (group_id,))
                    c.execute("DELETE FROM accounting_sessions WHERE group_id = ?", (group_id,))
                    c.execute("DELETE FROM group_accounting_config WHERE group_id = ?", (group_id,))
                    c.execute("DELETE FROM group_users WHERE group_id = ?", (group_id,))

                conn.commit()
                logger.info(f"清理了 {len(expired_groups)} 个过期群组的数据")
                return len(expired_groups)
        except Exception as e:
            logger.error(f"清理过期群组失败: {e}")
            return 0

    def remove_last_record(self, group_id: str) -> Tuple[bool, Dict]:
        """移除当前会话中的最后一条记录
        返回: (是否成功, 被移除的记录信息)
        """
        try:
            session = self.get_or_create_session(group_id)

            with self._get_conn() as conn:
                c = conn.cursor()

                # 获取当前会话中的最后一条记录
                c.execute("""
                    SELECT id, record_type, amount, amount_usdt, description, category, rate, created_at, username, user_id
                    FROM accounting_records
                    WHERE group_id = ? AND session_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                """, (group_id, session['session_id']))

                row = c.fetchone()

                if not row:
                    return False, {"error": "没有可以移除的记录"}

                # 保存记录信息用于返回
                removed_record = {
                    'id': row[0],
                    'type': row[1],
                    'amount': row[2],
                    'amount_usdt': row[3],
                    'description': row[4],
                    'category': row[5],
                    'rate': row[6],
                    'created_at': row[7],
                    'username': row[8],
                    'user_id': row[9]
                }

                # 删除记录
                c.execute("DELETE FROM accounting_records WHERE id = ?", (row[0],))
                conn.commit()

                return True, removed_record
        except Exception as e:
            logger.error(f"移除最后记录失败: {e}")
            return False, {"error": str(e)}

    # ========== USDT 地址查询相关方法 ==========

    def record_address_query(self, group_id: str, address: str, chain_type: str, 
                              user_id: int, username: str, balance: float):
        """记录地址查询次数"""
        try:
            now = int(time.time())
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("""
                    INSERT INTO address_queries (group_id, address, chain_type, query_time, user_id, username, balance)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, address) DO UPDATE SET
                        query_time = excluded.query_time,
                        user_id = excluded.user_id,
                        username = excluded.username,
                        balance = excluded.balance
                """, (group_id, address, chain_type, now, user_id, username, balance))
                c.execute("""
                    INSERT INTO address_query_log (address, query_time, balance)
                    VALUES (?, ?, ?)
                """, (address, now, balance))
                conn.commit()
        except Exception as e:
            logger.error(f"记录地址查询失败: {e}")

    def get_records_page_by_condition(self, group_id: str, page: int, page_size: int,
                                       date: str = None, session_id: str = None) -> tuple:
        """
        分页获取记账记录
        返回: (记录列表, 总记录数)
        """
        # 明确使用表别名 r 来避免列名歧义
        where = "WHERE r.group_id = ?"
        params = [group_id]

        if date:
            where += " AND r.date = ?"
            params.append(date)
        if session_id:
            where += " AND r.session_id = ?"
            params.append(session_id)

        # 查询总数（使用表别名 r）
        count_sql = f"SELECT COUNT(*) FROM accounting_records r {where}"
        with self._get_conn() as conn:
            c = conn.cursor()
            total = c.execute(count_sql, params).fetchone()[0]

            # 分页查询记录（关联用户表获取显示名称）
            offset = page * page_size
            sql = f"""
                SELECT r.record_type, r.amount, r.amount_usdt, r.description, r.created_at,
                       r.username, r.category, r.user_id, u.first_name, r.rate, r.fee_rate, r.date, r.per_transaction_fee
                FROM accounting_records r
                LEFT JOIN group_users u ON r.group_id = u.group_id AND r.user_id = u.user_id
                {where}
                ORDER BY r.date DESC, r.created_at DESC
                LIMIT ? OFFSET ?
            """
            params_ext = params + [page_size, offset]
            rows = c.execute(sql, params_ext).fetchall()

            records = []
            for row in rows:
                record = {
                    'type': row[0],
                    'amount': row[1],
                    'amount_usdt': row[2],
                    'description': row[3],
                    'created_at': row[4],
                    'username': row[5],
                    'category': row[6],
                    'user_id': row[7],
                    'rate': row[9] if len(row) > 9 else 0,
                    'fee_rate': row[10] if len(row) > 10 else 0,
                    'date': row[11] if len(row) > 11 else '',
                    'per_transaction_fee': row[12] if len(row) > 12 else 0,
                }
                first_name = row[8] if len(row) > 8 else None
                if first_name:
                    record['display_name'] = first_name
                elif row[5]:
                    record['display_name'] = row[5]
                else:
                    record['display_name'] = f"用户{row[7]}"
                records.append(record)
            return records, total


    def get_address_stats(self, address: str) -> dict:
        """获取地址被查询的统计信息"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute("SELECT COUNT(*) FROM address_query_log WHERE address = ?", (address,))
                total_queries = c.fetchone()[0]
                c.execute("SELECT MIN(query_time) FROM address_query_log WHERE address = ?", (address,))
                first_query = c.fetchone()[0]
                c.execute("SELECT MAX(query_time) FROM address_query_log WHERE address = ?", (address,))
                last_query = c.fetchone()[0]
                return {
                    'total_queries': total_queries,
                    'first_query': first_query,
                    'last_query': last_query
                }
        except Exception as e:
            logger.error(f"获取地址统计失败: {e}")
            return {'total_queries': 0, 'first_query': None, 'last_query': None}

    # ==================== 群下发地址 ====================

    def get_group_users(self, group_id: str) -> List[Dict]:
        """获取群内已记录的用户列表"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT user_id, username, first_name, last_name FROM group_users WHERE group_id = ?",
                    (group_id,)
                )
                rows = c.fetchall()
            return [{
                'user_id': row[0],
                'username': row[1] or '',
                'first_name': row[2] or '',
                'last_name': row[3] or ''
            } for row in rows]
        except Exception as e:
            logger.error(f"获取群用户列表失败: {e}")
            return []

    def get_withdrawal_address(self, group_id: str) -> Optional[Dict]:
        """获取群当前生效的下发地址"""
        try:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute("SELECT * FROM group_withdrawal_address WHERE group_id = ?", (group_id,))
                row = c.fetchone()
                return dict(row) if row else None
        except Exception as e:
            logger.error(f"获取群下发地址失败: {e}")
            return None

    def get_pending_withdrawal(self, group_id: str) -> Optional[Dict]:
        """获取群当前待确认的下发地址请求"""
        try:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute(
                    "SELECT * FROM group_withdrawal_address_pending WHERE group_id = ? AND status = 'pending'",
                    (group_id,)
                )
                row = c.fetchone()
                return dict(row) if row else None
        except Exception as e:
            logger.error(f"获取待确认下发地址失败: {e}")
            return None

    def get_pending_withdrawal_by_id(self, pending_id: int) -> Optional[Dict]:
        """按ID获取待确认下发地址请求"""
        try:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute("SELECT * FROM group_withdrawal_address_pending WHERE id = ?", (pending_id,))
                row = c.fetchone()
                return dict(row) if row else None
        except Exception as e:
            logger.error(f"获取待确认下发地址失败: {e}")
            return None

    def create_pending_withdrawal(self, group_id: str, address: str, chain_type: str,
                                  source_message_id: int, requested_by: int,
                                  requested_by_name: str, required_confirmations: int,
                                  sender_id: int = 0, sender_name: str = '',
                                  command_message_id: int = 0) -> Optional[int]:
        """创建待确认下发地址请求（覆盖该群旧请求）"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                now = int(time.time())
                c.execute("DELETE FROM group_withdrawal_address_pending WHERE group_id = ?", (group_id,))
                c.execute("""
                    INSERT INTO group_withdrawal_address_pending
                    (group_id, address, chain_type, source_message_id, requested_by,
                     requested_by_name, sender_id, sender_name, command_message_id,
                     required_confirmations, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """, (group_id, address, chain_type, source_message_id, requested_by,
                      requested_by_name, sender_id, sender_name, command_message_id,
                      required_confirmations, now))
                pending_id = c.lastrowid
                conn.commit()
                return pending_id
        except Exception as e:
            logger.error(f"创建待确认下发地址失败: {e}")
            return None

    def set_pending_request_message(self, pending_id: int, message_id: int) -> bool:
        """保存机器人确认消息ID"""
        try:
            with self._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "UPDATE group_withdrawal_address_pending SET request_message_id = ? WHERE id = ?",
                    (message_id, pending_id)
                )
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"更新待确认消息ID失败: {e}")
            return False

    def confirm_pending_withdrawal(self, pending_id: int, slot: int, user_id: int, user_name: str) -> Dict:
        """客户确认下发地址（事务处理，同一人只能确认一次）"""
        try:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute("BEGIN IMMEDIATE")
                c.execute("SELECT * FROM group_withdrawal_address_pending WHERE id = ?", (pending_id,))
                row = c.fetchone()
                if not row or row['status'] != 'pending':
                    conn.rollback()
                    return {'status': 'invalid'}
                pending = dict(row)
                if user_id == pending['requested_by']:
                    conn.rollback()
                    return {'status': 'requester'}
                if user_id in [pending.get('confirmed_by1'), pending.get('confirmed_by2')]:
                    conn.rollback()
                    return {'status': 'already_confirmed'}
                slot_field = 'confirmed_by1' if slot == 1 else 'confirmed_by2'
                if pending.get(slot_field):
                    conn.rollback()
                    return {'status': 'slot_taken'}

                now = int(time.time())
                c.execute(
                    f"UPDATE group_withdrawal_address_pending SET {slot_field} = ?, {slot_field}_name = ?, {slot_field}_at = ? WHERE id = ?",
                    (user_id, user_name, now, pending_id)
                )
                pending[slot_field] = user_id
                pending[f"{slot_field}_name"] = user_name
                pending[f"{slot_field}_at"] = now
                confirmed_count = sum(1 for k in ('confirmed_by1', 'confirmed_by2') if pending.get(k))
                if confirmed_count < pending['required_confirmations']:
                    conn.commit()
                    return {'status': 'pending', 'pending': pending}

                c.execute("SELECT * FROM group_withdrawal_address WHERE group_id = ?", (pending['group_id'],))
                old_row = c.fetchone()
                old_address = dict(old_row) if old_row else None
                c.execute("""
                    INSERT OR REPLACE INTO group_withdrawal_address
                    (group_id, address, chain_type, set_by, set_by_name,
                     confirmed_by1, confirmed_by1_name, confirmed_by2, confirmed_by2_name,
                     confirmed_at, command_message_id, source_message_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    pending['group_id'], pending['address'], pending['chain_type'],
                    pending.get('sender_id') or pending['requested_by'],
                    pending.get('sender_name') or pending['requested_by_name'],
                    pending.get('confirmed_by1'), pending.get('confirmed_by1_name'),
                    pending.get('confirmed_by2'), pending.get('confirmed_by2_name'),
                    now, pending.get('command_message_id') or 0,
                    pending.get('source_message_id') or 0, now
                ))
                c.execute("DELETE FROM group_withdrawal_address_pending WHERE id = ?", (pending_id,))
                conn.commit()
                return {'status': 'approved', 'pending': pending, 'old_address': old_address}
        except Exception as e:
            logger.error(f"确认下发地址失败: {e}")
            return {'status': 'error'}


# 全局实例
accounting_manager = None

def init_accounting(db_path: str):
    """初始化记账模块"""
    global accounting_manager
    accounting_manager = AccountingManager(db_path)
    accounting_manager.init_tables()
    accounting_manager.init_query_tables()  # 新增

# ==================== USDT 地址查询函数 ====================
async def query_trc20_balance(address: str) -> dict:
    """
    查询 TRC20 USDT 余额和 TRX 余额
    """
    # TronGrid API Key
    TRONGRID_API_KEY = "b7f1c9fa-a622-49ad-972e-9ce838faccbe"
    headers = {"TRON-PRO-API-KEY": TRONGRID_API_KEY}

    try:
        async with aiohttp.ClientSession() as session:
            # ========== 查询账户信息（TRX 和 USDT 余额） ==========
            account_url = f"{TRONGRID_API}/v1/accounts/{address}"
            async with session.get(account_url, headers=headers) as resp:
                if resp.status != 200:
                    logger.error(f"账户查询失败: {resp.status}")
                    return {'balance': 0, 'success': False, 'error': f'API返回{resp.status}'}
                account_data = await resp.json()

            trx_balance = 0
            usdt_balance = 0

            if account_data.get('data') and len(account_data['data']) > 0:
                account = account_data['data'][0]
                if 'balance' in account:
                    trx_balance = int(account['balance']) / 10**6

                trc20_tokens = account.get('trc20', [])
                for token in trc20_tokens:
                    if USDT_CONTRACT_ADDR in token:
                        usdt_balance = int(token[USDT_CONTRACT_ADDR]) / 10**6
                        break

            # 返回结果
            result = {
                'balance': usdt_balance,
                'trx_balance': trx_balance,
                'success': True,
                'chain': 'TRC20'
            }

            logger.info(f"查询结果: USDT={usdt_balance}, TRX={trx_balance}")
            return result

    except aiohttp.ClientError as e:
        logger.error(f"网络请求失败: {e}")
        return {'balance': 0, 'success': False, 'error': f'网络错误: {str(e)}'}
    except Exception as e:
        logger.error(f"TRC20 查询失败: {e}", exc_info=True)
        return {'balance': 0, 'success': False, 'error': str(e)}

async def query_erc20_balance(address: str) -> dict:
    """查询 ERC20 USDT 余额"""
    try:
        params = {
            'module': 'account',
            'action': 'tokenbalance',
            'contractaddress': USDT_CONTRACTS['ERC20'],
            'address': address,
            'tag': 'latest',
            'apikey': ETHERSCAN_API_KEY
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(ETHERSCAN_API, params=params) as resp:
                data = await resp.json()

            if data.get('status') == '1':
                balance = int(data.get('result', 0)) / 10**6
                return {'balance': balance, 'success': True, 'chain': 'ERC20'}
            return {'balance': 0, 'success': True, 'chain': 'ERC20'}
    except Exception as e:
        logger.error(f"ERC20 查询失败: {e}")
        return {'balance': None, 'success': False, 'error': str(e)}

def is_valid_address(text: str) -> tuple:
    """检测文本中的 USDT 地址，返回 (是否匹配, 地址, 链类型)"""
    if not text:
        return False, None, None

    trc20_pattern = r'T[0-9A-Za-z]{33}'
    erc20_pattern = r'0x[0-9a-fA-F]{40}'

    trc20_match = re.search(trc20_pattern, text)
    if trc20_match:
        return True, trc20_match.group(), 'TRC20'

    erc20_match = re.search(erc20_pattern, text)
    if erc20_match:
        return True, erc20_match.group(), 'ERC20'

    return False, None, None


def _format_record_line(record: Dict) -> str:
    """格式化单条记录"""
    dt = beijing_time(record['created_at'])
    time_str = dt.strftime('%m-%d %H:%M')
    amount = record['amount']
    amount_usdt = record['amount_usdt']
    rate = record.get('rate', 0)
    record_type = record.get('type', '')

    # 只有入款才显示汇率（不加粗）
    rate_info = ""
    if record_type == 'income' and rate > 0:
        if rate == int(rate):
            rate_info = f" /{int(rate)}"
        else:
            rate_info = f" /{rate:.2f}"

    display_name = record.get('display_name', '未知用户')
    user_id = record.get('user_id')

    if user_id:
        mention = f" [{display_name}](tg://user?id={user_id})"
    else:
        mention = f" {display_name}"

    if amount < 0:
        return f"`{time_str} {amount:.2f}{rate_info} = {amount_usdt:.2f} USDT`{mention}"
    else:
        return f"`{time_str} +{amount:.2f}{rate_info} = {amount_usdt:.2f} USDT`{mention}"

# --- 格式化账单函数 ---
def format_bill_message(stats: Dict, records: List[Dict], title: str = "当前账单", group_id: str = None) -> str:
    """格式化账单消息"""
    message = ""

    # 分离入款、代付出款(fee_rate<0)和出款记录
    income_records = [r for r in records if r['type'] == 'income' and r.get('fee_rate', 0) >= 0]
    daifu_records = [r for r in records if r['type'] == 'income' and r.get('fee_rate', 0) < 0]
    expense_records = [r for r in records if r['type'] == 'expense']

    # ==================== 入款记录 ====================
    if income_records:
        # 按时间倒序排序
        income_records_sorted = sorted(income_records, key=lambda x: x['created_at'], reverse=True)

        # 按备注分组（排除"无备注"）
        categories = {}
        no_category_records = []  # 无备注的记录单独存放

        for r in income_records_sorted:
            category = r.get('category', '') or ''
            if category:
                if category not in categories:
                    categories[category] = []
                categories[category].append(r)
            else:
                no_category_records.append(r)

        total_income_count = len(income_records)
        message += f"<blockquote>入款 {total_income_count} 笔</blockquote>\n"

        # 先显示无备注的记录（直接显示，不分组）
        if no_category_records:
            for r in no_category_records[:MAX_DISPLAY_RECORDS]:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                amount = r['amount']
                amount_usdt = r['amount_usdt']

                # 🔥 使用新的格式：手续费上标 + 汇率
                fee_rate = r.get('fee_rate', 0)  # 而不是 stats.get('fee_rate', 0)
                rate = r.get('rate', 0)
                fee_info = format_fee_info(fee_rate, rate)

                operator = r.get('display_name', '未知用户')
                safe_operator = safe_escape_markdown(operator)
                user_id = r.get('user_id')

                if user_id:
                    mention = f' <a href="tg://user?id={user_id}">{safe_operator}</a>'
                else:
                    mention = f" {safe_operator}"

                # ✅ 日期可点击跳转 - 使用 t.me 链接格式
                message_id = r.get('message_id', 0)
                if group_id and message_id:
                    # 转换 group_id: -1001234567890 -> 1234567890
                    chat_id_num = abs(int(group_id)) - 1000000000000
                    time_link = f'<a href="https://t.me/c/{chat_id_num}/{message_id}">{time_str}</a>'
                else:
                    time_link = time_str

                amount_str = f"{amount:+.2f}"
                message += f"  {time_link} {amount_str} {fee_info} = {amount_usdt:.2f} USDT{mention}\n"

            if len(no_category_records) > MAX_DISPLAY_RECORDS:
                message += f"  `... 还有 {len(no_category_records) - MAX_DISPLAY_RECORDS} 条记录`\n"

        # 再显示有备注的分组
        for category, group_records in categories.items():
            group_sorted = sorted(group_records, key=lambda x: x['created_at'], reverse=True)

            # 显示分组标题
            display_category = get_category_with_flag(category)
            message += f"\n<blockquote>{display_category} ({len(group_records)} 笔)</blockquote>\n"

            # 显示该分组下的具体记录
            for r in group_sorted[:MAX_DISPLAY_RECORDS]:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                amount = r['amount']
                amount_usdt = r['amount_usdt']

                # 🔥 使用新的格式：手续费上标 + 汇率
                fee_rate = r.get('fee_rate', 0)  # 而不是 stats.get('fee_rate', 0)
                rate = r.get('rate', 0)
                fee_info = format_fee_info(fee_rate, rate)

                operator = r.get('display_name', '未知用户')
                safe_operator = safe_escape_markdown(operator)
                user_id = r.get('user_id')

                if user_id:
                    mention = f' <a href="tg://user?id={user_id}">{safe_operator}</a>'
                else:
                    mention = f" {safe_operator}"

                # ✅ 日期可点击跳转 - 使用 t.me 链接格式
                message_id = r.get('message_id', 0)
                if group_id and message_id:
                    # 转换 group_id: -1001234567890 -> 1234567890
                    chat_id_num = abs(int(group_id)) - 1000000000000
                    time_link = f'<a href="https://t.me/c/{chat_id_num}/{message_id}">{time_str}</a>'
                else:
                    time_link = time_str

                amount_str = f"{amount:+.2f}"
                message += f"  {time_link} {amount_str} {fee_info} = {amount_usdt:.2f} USDT{mention}\n"

            # 显示该组小计
            group_total_cny = sum(r['amount'] for r in group_records)
            group_total_usdt = sum(r['amount_usdt'] for r in group_records)
            message += f"  小计：{group_total_cny:.2f} = {group_total_usdt:.2f} USDT\n"

            if len(group_records) > MAX_DISPLAY_RECORDS:
                message += f"  `... 还有 {len(group_records) - MAX_DISPLAY_RECORDS} 条记录`\n"

        message += "\n"
    else:
        message += "入款 0 笔\n\n"

    # ==================== 代付出款记录（fee_rate<0）====================
    if daifu_records:
        daifu_sorted = sorted(daifu_records, key=lambda x: x['created_at'], reverse=True)
        message += f"<blockquote>代付出款 {len(daifu_records)} 笔</blockquote>\n"

        for r in daifu_sorted[:MAX_DISPLAY_RECORDS]:
            dt = beijing_time(r['created_at'])
            time_str = dt.strftime('%m-%d %H:%M')
            amount = r['amount']
            amount_usdt = r['amount_usdt']

            fee_rate = r.get('fee_rate', 0)
            rate = r.get('rate', 0)
            fee_info = format_fee_info(fee_rate, rate)

            operator = r.get('display_name', '未知用户')
            safe_operator = safe_escape_markdown(operator)
            user_id = r.get('user_id')

            if user_id:
                mention = f' <a href="tg://user?id={user_id}">{safe_operator}</a>'
            else:
                mention = f" {safe_operator}"

            message_id = r.get('message_id', 0)
            if group_id and message_id:
                chat_id_num = abs(int(group_id)) - 1000000000000
                time_link = f'<a href="https://t.me/c/{chat_id_num}/{message_id}">{time_str}</a>'
            else:
                time_link = time_str

            amount_str = f"{amount:+.2f}"
            message += f"  {time_link} {amount_str} {fee_info} = {amount_usdt:.2f} USDT{mention}\n"

        if len(daifu_records) > MAX_DISPLAY_RECORDS:
            message += f"  `... 还有 {len(daifu_records) - MAX_DISPLAY_RECORDS} 条记录`\n"
        message += "\n"

    # ==================== 出款记录 ====================
    if expense_records:
        expense_records_sorted = sorted(expense_records, key=lambda x: x['created_at'], reverse=True)
        display_expense = expense_records_sorted[:MAX_DISPLAY_RECORDS]
        total_expense_count = len(expense_records)

        message += f"<blockquote>出款 {total_expense_count} 笔</blockquote>\n"
        if total_expense_count > MAX_DISPLAY_RECORDS:
            message += f" (显示最新{MAX_DISPLAY_RECORDS}条)\n"

        for r in display_expense:
            dt = beijing_time(r['created_at'])
            time_str = dt.strftime('%m-%d %H:%M')
            amount = r['amount']
            amount_usdt = r['amount_usdt']
            operator = r.get('display_name', '未知用户')
            safe_operator = safe_escape_markdown(operator)
            user_id = r.get('user_id')

            if user_id:
                mention = f' <a href="tg://user?id={user_id}">{safe_operator}</a>'
            else:
                mention = f" {safe_operator}"

            # ✅ 日期可点击跳转 - 使用 t.me 链接格式
            message_id = r.get('message_id', 0)
            if group_id and message_id:
                # 转换 group_id: -1001234567890 -> 1234567890
                chat_id_num = abs(int(group_id)) - 1000000000000
                time_link = f'<a href="https://t.me/c/{chat_id_num}/{message_id}">{time_str}</a>'
            else:
                time_link = time_str

            # ✅ 出款记录只显示 USDT 金额，不显示 CNY 金额
            message += f"  {time_link} {amount_usdt:.2f} USDT{mention}\n"

        if total_expense_count > MAX_DISPLAY_RECORDS:
            message += f"  `... 还有 {total_expense_count - MAX_DISPLAY_RECORDS} 条记录`\n"
        message += "\n"
    else:
        message += "出款 0 笔\n\n"

    # ==================== 入款分组统计（只显示有备注的）====================
    if income_records:
        categories = {}
        for r in income_records:
            category = r.get('category', '') or ''
            if category:
                if category not in categories:
                    categories[category] = {'cny': 0, 'usdt': 0, 'count': 0}
                categories[category]['cny'] += r['amount']
                categories[category]['usdt'] += r['amount_usdt']
                categories[category]['count'] += 1

        if categories:
            message += f"<blockquote>入款分组统计</blockquote>\n"
            for category, data in categories.items():
                display_category = get_category_with_flag(category)
                message += f"{display_category}：{data['cny']:.2f} = {data['usdt']:.2f} USDT ({data['count']}笔)\n"
            message += "\n"

    # ==================== 统计信息 ====================
    fee_rate = stats['fee_rate']
    exchange_rate = stats['exchange_rate']
    per_transaction_fee = stats.get('per_transaction_fee', 0)
    total_income_cny = stats['income_total']
    total_income_usdt = stats['income_usdt']
    total_expense_usdt = stats['expense_usdt']
    daifu_usdt = stats.get('daifu_usdt', 0)
    daifu_count = stats.get('daifu_count', 0)
    pending_usdt = stats.get('pending_usdt', total_income_usdt - total_expense_usdt)

    message += f"费率：{fee_rate}%\n"
    message += f"汇率：{exchange_rate}\n"
    message += f"单笔费用：{per_transaction_fee} 元\n\n"
    message += f"总入款：{total_income_cny:.2f} = {total_income_usdt:.2f} USDT\n"
    # 仅有代付记录时才显示总出款，USDT 默认显示负数
    if daifu_count > 0:
        daifu_total_cny = stats.get('daifu_total', 0)
        message += f"总出款：{daifu_total_cny:.2f} = {daifu_usdt:.2f} USDT\n"
    message += f"已下发：{total_expense_usdt:.2f} USDT\n"

    if title == "总计账单":
        message += f"总待出款：{pending_usdt:.2f} USDT"
    else:
        message += f"待下发：{pending_usdt:.2f} USDT"

    return message


# --- 辅助函数 ---
def _is_authorized_in_group(update: Update, full_access: bool = False) -> bool:
    """检查群组中的用户权限（完整权限或记账权限）"""
    user = update.effective_user
    chat = update.effective_chat
    if not user or chat.type not in ['group', 'supergroup']:
        return False
    # 直接调用统一后的 is_authorized，第二个参数由调用方传入
    return is_authorized(user.id, require_full_access=full_access)

# --- 指令处理函数 ---
async def handle_end_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """结束当前账单"""
    chat = update.effective_chat
    user = update.effective_user

    # 记账权限即可（允许临时操作人）
    if not is_authorized(user.id, require_full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    stats = accounting_manager.get_current_stats(group_id)
    records = accounting_manager.get_current_records(group_id)

    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 当前没有账单记录，无需结束")
        return

    final_bill = format_bill_message(stats, records, "结束账单", group_id)

    result = accounting_manager.end_session(group_id)

    if result:
        # 清理所有个性化配置和代付配置
        cleared_users = accounting_manager.clear_all_user_configs(group_id)
        accounting_manager.delete_category_config(group_id, 'daifu')

        await update.message.reply_text(
            f"✅ <b>账单已结束并保存！</b>\n\n{final_bill}\n\n"
            f"💡 提示：费率已重置为0%，汇率已重置为1 = 1 USDT\n"
            f"🧹 已清理{cleared_users}人个性化配置及代付配置\n"
            f"可使用「设置手续费」和「设置汇率」重新配置",
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text("❌ 结束账单失败")


async def handle_set_fee(update: Update, context: ContextTypes.DEFAULT_TYPE, rate: float):
    """设置手续费率"""
    if not _is_authorized_in_group(update, full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    group_id = str(update.effective_chat.id)

    if accounting_manager.set_fee_rate(group_id, rate):
        # ✅ 只输出成功提示，不输出账单
        try:
            await update.message.reply_text(f"✅ 手续费率已设置为 {rate}%")
        except Exception as e:
            error_msg = str(e)
            if "ConnectError" in error_msg or "Timeout" in error_msg:
                await update.message.reply_text(f"✅ 手续费率已设置为 {rate}%（网络问题无法确认，请稍后查看）")
            else:
                raise e
    else:
        try:
            await update.message.reply_text("❌ 设置失败，请稍后重试")
        except Exception as e:
            error_msg = str(e)
            if "ConnectError" in error_msg or "Timeout" in error_msg:
                await update.message.reply_text("⚠️ 设置可能已失败，网络问题无法确认，请稍后重试")
            else:
                raise e


async def handle_set_exchange(update: Update, context: ContextTypes.DEFAULT_TYPE, rate: float):
    """设置汇率"""
    if not _is_authorized_in_group(update, full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    group_id = str(update.effective_chat.id)

    if accounting_manager.set_exchange_rate(group_id, rate):
        try:
            await update.message.reply_text(f"✅ 汇率已设置为 {rate}")
        except Exception as e:
            error_msg = str(e)
            if "ConnectError" in error_msg or "Timeout" in error_msg:
                await update.message.reply_text(f"✅ 汇率已设置为 {rate}（网络问题无法确认，请稍后查看）")
            else:
                raise e
    else:
        try:
            await update.message.reply_text("❌ 设置失败，请稍后重试")
        except Exception as e:
            error_msg = str(e)
            if "ConnectError" in error_msg or "Timeout" in error_msg:
                await update.message.reply_text("⚠️ 设置可能已失败，网络问题无法确认，请稍后重试")
            else:
                raise e

async def handle_set_per_transaction_fee(update: Update, context: ContextTypes.DEFAULT_TYPE, fee: float):
    """设置单笔费用"""
    if not _is_authorized_in_group(update, full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    group_id = str(update.effective_chat.id)

    if accounting_manager.set_per_transaction_fee(group_id, fee):
        try:
            await update.message.reply_text(f"✅ 单笔费用已设置为 {fee} 元")
        except Exception as e:
            error_msg = str(e)
            if "ConnectError" in error_msg or "Timeout" in error_msg:
                await update.message.reply_text(f"✅ 单笔费用已设置为 {fee} 元（网络问题无法确认，请稍后查看）")
            else:
                raise e
    else:
        try:
            await update.message.reply_text("❌ 设置失败，请稍后重试")
        except Exception as e:
            error_msg = str(e)
            if "ConnectError" in error_msg or "Timeout" in error_msg:
                await update.message.reply_text("⚠️ 设置可能已失败，网络问题无法确认，请稍后重试")
            else:
                raise e


# accounting.py - handle_add_income 函数

async def handle_add_income(update: Update, context: ContextTypes.DEFAULT_TYPE, 
                            amount: float, is_correction: bool = False,
                            category: str = "", temp_rate: float = None,
                            temp_fee: float = None, temp_per_fee: float = None):  # 🔥 新增参数
    """添加入款记录（支持修正、备注、临时汇率、临时手续费、临时单笔费用）"""
    if not _is_authorized_in_group(update, full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    chat = update.effective_chat
    user = update.effective_user
    group_id = str(chat.id)
    username = user.username or user.first_name or str(user.id)

    record_amount = -abs(amount) if is_correction else abs(amount)
    desc = "修正入款" if is_correction else "入款"

    message_id = update.message.message_id

    # 🔥 如果有临时单笔费用，需要临时修改会话的单笔费用
    original_per_fee = None
    if temp_per_fee is not None:
        session = accounting_manager.get_or_create_session(group_id)
        original_per_fee = session.get('per_transaction_fee', 0)
        accounting_manager.set_per_transaction_fee(group_id, temp_per_fee)

    # 🔥 如果有临时手续费，需要临时修改会话的手续费率
    original_fee = None
    if temp_fee is not None:
        session = accounting_manager.get_or_create_session(group_id)
        original_fee = session.get('fee_rate', 0)
        accounting_manager.set_fee_rate(group_id, temp_fee)

    # 🔥 传递临时手续费到 add_record
    success, record_id = accounting_manager.add_record(
        group_id, user.id, username, 'income', 
        record_amount, desc, category, temp_rate, message_id, temp_fee
    )

    # 🔥 恢复原始费率和单笔费用
    if original_fee is not None:
        accounting_manager.set_fee_rate(group_id, original_fee)
    if original_per_fee is not None:
        accounting_manager.set_per_transaction_fee(group_id, original_per_fee)

    if success:
        stats = accounting_manager.get_current_stats(group_id)
        records = accounting_manager.get_current_records(group_id)
        message = format_bill_message(stats, records, "当前账单", group_id)

        prefix = f"✅ 已记录修正入款：-{abs(amount):.2f}" if is_correction else f"✅ 已记录入款：{amount:.2f}"
        if category:
            prefix += f" (分类：{category})"

        # 🔥 在提示中显示临时参数
        temp_info = []
        if temp_fee is not None:
            temp_info.append(f"临时手续费：{temp_fee}%")
        if temp_rate is not None:
            temp_info.append(f"临时汇率：{temp_rate}")
        if temp_per_fee is not None:
            temp_info.append(f"临时单笔费用：{temp_per_fee}元")
        if temp_info:
            prefix += f" ({', '.join(temp_info)})"

        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        # 构建内联按钮
        view_button = InlineKeyboardButton("📊 查看当前账单", callback_data="view_current_bill")
        reply_markup = InlineKeyboardMarkup([[view_button]])

        result = await safe_reply_text(
            update.message,
            f"{prefix} \n\n{message}",
            parse_mode='HTML',
            reply_markup=reply_markup
        )
        if result is None:
            # 重试失败，至少确认记账成功
            await safe_reply_text(update.message, f"{prefix}\n\n⚠️ 记账成功，但账单显示失败（网络问题），请手动查看")
    else:
        await update.message.reply_text("❌ 记录失败，请稍后重试")


async def handle_add_expense(update: Update, context: ContextTypes.DEFAULT_TYPE, 
                             amount: float, is_correction: bool = False):
    """添加出款记录（支持修正）"""
    if not _is_authorized_in_group(update, full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    chat = update.effective_chat
    user = update.effective_user
    group_id = str(chat.id)
    username = user.username or user.first_name or str(user.id)

    # 🔥 修正出款用负数，正常出款用正数
    if is_correction:
        record_amount = -abs(amount)  # 修正出款：负数
        desc = "修正出款"
    else:
        record_amount = abs(amount)   # 正常出款：正数
        desc = "出款"

    # 🔥 获取当前消息的ID，用于撤销功能
    message_id = update.message.message_id

    # 🔥 修正：出款记录不应该有 category 和 temp_rate
    success, record_id = accounting_manager.add_record(
        group_id, user.id, username, 'expense', record_amount, desc, "", None, message_id
    )

    if success:
        stats = accounting_manager.get_current_stats(group_id)
        records = accounting_manager.get_current_records(group_id)
        message = format_bill_message(stats, records, "当前账单", group_id)

        prefix = f"✅ 已记录修正出款：-{abs(amount):.2f} USDT" if is_correction else f"✅ 已记录出款：{amount:.2f} USDT"

        # ===== 修改后 =====
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        view_button = InlineKeyboardButton("📊 查看当前账单", callback_data="view_current_bill")
        reply_markup = InlineKeyboardMarkup([[view_button]])

        result = await safe_reply_text(
            update.message,
            f"{prefix}\n\n{message}",
            parse_mode='HTML',
            reply_markup=reply_markup
        )
        if result is None:
            await safe_reply_text(update.message, f"{prefix}\n\n⚠️ 记账成功，但账单显示失败（网络问题），请手动查看")
    else:
        await update.message.reply_text("❌ 记录失败，请稍后重试")


async def handle_total_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """查看总计账单 - 支持分页（真实分页）"""
    chat = update.effective_chat
    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)
    stats = accounting_manager.get_total_stats(group_id)

    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 暂无账单记录")
        return

    # 存储查询参数（总计账单没有日期限制，bill_type 设为 "total"）
    context.user_data["bill_group_id"] = group_id
    context.user_data["bill_stats"] = stats
    context.user_data["bill_page"] = 0
    context.user_data["bill_type"] = "total"
    context.user_data["bill_title"] = "总计账单"
    context.user_data["bill_page_size"] = PAGE_SIZE

    await send_bill_page(update, context)


async def handle_today_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """查看今日账单 - 支持分页（真实分页）"""
    chat = update.effective_chat
    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)
    today = get_today_beijing()
    stats = accounting_manager.get_today_stats(group_id)

    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 今日暂无账单记录")
        return

    # 存储查询参数，不再存储记录列表
    context.user_data["bill_group_id"] = group_id
    context.user_data["bill_stats"] = stats
    context.user_data["bill_page"] = 0
    context.user_data["bill_type"] = "date"
    context.user_data["bill_title"] = "今日账单"
    context.user_data["bill_date"] = today
    context.user_data["bill_page_size"] = PAGE_SIZE

    await send_bill_page(update, context)


async def handle_current_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return
    group_id = str(chat.id)
    stats = accounting_manager.get_current_stats(group_id)
    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 当前账单为空")
        return
    # 获取当前会话ID
    session = accounting_manager.get_or_create_session(group_id)
    # 存储查询参数，不再存储记录列表
    context.user_data["bill_group_id"] = group_id
    context.user_data["bill_stats"] = stats
    context.user_data["bill_page"] = 0
    context.user_data["bill_type"] = "current"
    context.user_data["bill_title"] = "当前账单"
    context.user_data["bill_session_id"] = session['session_id']   # 新增
    context.user_data["bill_page_size"] = PAGE_SIZE               # 可选
    await send_bill_page(update, context)

async def handle_query_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """查询历史账单 - 先选择年份"""
    chat = update.effective_chat
    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    # 获取所有有记录的年份
    records = accounting_manager.get_total_records(group_id)
    years = set()
    for r in records:
        if r.get('created_at'):
            year = datetime.fromtimestamp(r['created_at'], tz=BEIJING_TZ).year
            years.add(year)

    if not years:
        await update.message.reply_text("📭 暂无历史账单记录")
        return

    # 按年份倒序排序
    years = sorted(list(years), reverse=True)
    context.user_data["bill_years"] = years
    context.user_data["query_group_id"] = group_id

    # 显示年份选择
    keyboard = []
    row = []
    for i, year in enumerate(years):
        row.append(InlineKeyboardButton(f"{year}年", callback_data=f"bill_year_{year}"))
        if len(row) == 3:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="acct_cancel")])

    await update.message.reply_text(
        "📅 请选择年份：",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )
    return ACCOUNTING_YEAR_SELECT

async def handle_year_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理年份选择"""
    query = update.callback_query
    await query.answer()

    year = int(query.data.replace("bill_year_", ""))
    group_id = context.user_data.get("query_group_id")

    # 获取该年份有记录的月份
    records = accounting_manager.get_total_records(group_id)
    months = set()
    for r in records:
        if r.get('created_at'):
            dt = datetime.fromtimestamp(r['created_at'], tz=BEIJING_TZ)
            if dt.year == year:
                months.add(dt.month)

    months = sorted(list(months))
    context.user_data["selected_year"] = year
    context.user_data["bill_months"] = months

    # 显示月份选择
    keyboard = []
    row = []
    for i, month in enumerate(months):
        row.append(InlineKeyboardButton(f"{month}月", callback_data=f"bill_month_{month}"))
        if len(row) == 4:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("◀️ 返回", callback_data="bill_back_to_years")])

    await query.message.edit_text(
        f"📅 {year}年 - 请选择月份：",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )
    return ACCOUNTING_MONTH_SELECT

async def handle_month_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理月份选择"""
    query = update.callback_query
    await query.answer()

    month = int(query.data.replace("bill_month_", ""))
    year = context.user_data.get("selected_year")
    group_id = context.user_data.get("query_group_id")

    # 获取该月份有记录的日期
    records = accounting_manager.get_total_records(group_id)
    days = set()
    for r in records:
        if r.get('created_at'):
            dt = datetime.fromtimestamp(r['created_at'], tz=BEIJING_TZ)
            if dt.year == year and dt.month == month:
                days.add(dt.day)

    days = sorted(list(days))
    context.user_data["selected_month"] = month
    context.user_data["bill_days"] = days
    context.user_data["bill_days_page"] = 0

    await send_days_page(update, context)
    return ACCOUNTING_DATE_SELECT_PAGE

async def send_days_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """发送日期选择页面"""
    days = context.user_data.get("bill_days", [])
    page = context.user_data.get("bill_days_page", 0)
    year = context.user_data.get("selected_year")
    month = context.user_data.get("selected_month")

    if not days:
        await update.callback_query.message.edit_text(f"📭 {year}年{month}月 没有账单记录")
        return

    page_size = DAYS_PER_PAGE
    total_pages = (len(days) + page_size - 1) // page_size
    start = page * page_size
    end = min(start + page_size, len(days))
    page_days = days[start:end]

    # 构建日期按钮
    keyboard = []
    row = []
    for i, day in enumerate(page_days):
        row.append(InlineKeyboardButton(f"{day}日", callback_data=f"bill_day_{day}"))
        if len(row) == 5:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    # 分页按钮
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ 上一页", callback_data="bill_days_prev"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("下一页 ➡️", callback_data="bill_days_next"))
    if nav_buttons:
        keyboard.append(nav_buttons)

    keyboard.append([InlineKeyboardButton("◀️ 返回月份", callback_data="bill_back_to_months")])

    await update.callback_query.message.edit_text(
        f"📅 {year}年{month}月 - 请选择日期：\n第 {page+1}/{total_pages} 页",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )

async def handle_day_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理日期选择，显示账单（真实分页）"""
    query = update.callback_query
    await query.answer()

    day = int(query.data.replace("bill_day_", ""))
    year = context.user_data.get("selected_year")
    month = context.user_data.get("selected_month")
    group_id = context.user_data.get("query_group_id")

    date_str = f"{year}-{month:02d}-{day:02d}"

    stats = accounting_manager.get_stats_by_date(group_id, date_str)
    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await query.message.edit_text(f"📭 {date_str} 暂无账单记录")
        return

    # 存储查询参数
    context.user_data["bill_group_id"] = group_id
    context.user_data["bill_stats"] = stats
    context.user_data["bill_page"] = 0
    context.user_data["bill_type"] = "date"
    context.user_data["bill_title"] = f"{date_str} 账单"
    context.user_data["bill_date"] = date_str
    context.user_data["bill_page_size"] = PAGE_SIZE

    await send_bill_page(update, context)

async def handle_bill_navigation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理账单导航（返回年份/月份/日期分页）"""
    query = update.callback_query
    await query.answer()

    data = query.data

    if data == "bill_back_to_years":
        # 返回年份选择
        years = context.user_data.get("bill_years", [])
        keyboard = []
        row = []
        for i, year in enumerate(years):
            row.append(InlineKeyboardButton(f"{year}年", callback_data=f"bill_year_{year}"))
            if len(row) == 3:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="acct_cancel")])
        await query.message.edit_text(
            "📅 请选择年份：",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return ACCOUNTING_YEAR_SELECT

    elif data == "bill_back_to_months":
        # 返回月份选择
        months = context.user_data.get("bill_months", [])
        year = context.user_data.get("selected_year")
        keyboard = []
        row = []
        for i, month in enumerate(months):
            row.append(InlineKeyboardButton(f"{month}月", callback_data=f"bill_month_{month}"))
            if len(row) == 4:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        keyboard.append([InlineKeyboardButton("◀️ 返回年份", callback_data="bill_back_to_years")])
        await query.message.edit_text(
            f"📅 {year}年 - 请选择月份：",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return ACCOUNTING_MONTH_SELECT

    elif data == "bill_days_prev":
        page = context.user_data.get("bill_days_page", 0)
        context.user_data["bill_days_page"] = max(0, page - 1)
        await send_days_page(update, context)
        return ACCOUNTING_DATE_SELECT_PAGE

    elif data == "bill_days_next":
        page = context.user_data.get("bill_days_page", 0)
        context.user_data["bill_days_page"] = page + 1
        await send_days_page(update, context)
        return ACCOUNTING_DATE_SELECT_PAGE


async def handle_date_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理日期选择 - 支持分页"""
    query = update.callback_query
    await query.answer()

    date_str = query.data.replace("acct_date_", "")
    group_id = str(query.message.chat.id)

    stats = accounting_manager.get_stats_by_date(group_id, date_str)
    records = accounting_manager.get_records_by_date(group_id, date_str)

    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await query.message.edit_text(f"📭 {date_str} 暂无账单记录")
        return ConversationHandler.END

    # 存储到上下文
    context.user_data["bill_records"] = records
    context.user_data["bill_stats"] = stats
    context.user_data["bill_date"] = date_str
    context.user_data["bill_page"] = 0
    context.user_data["bill_type"] = "date"
    context.user_data["bill_title"] = f"{date_str} 账单"

    await send_bill_page(update, context)
    return ACCOUNTING_VIEW_PAGE


async def handle_clear_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """清空当前账单（弹出确认）"""
    if not _is_authorized_in_group(update, full_access=True):
        await update.message.reply_text("❌ 此操作需要管理员或正式操作员权限")
        return

    chat = update.effective_chat
    group_id = str(chat.id)

    stats = accounting_manager.get_current_stats(group_id)

    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 当前账单为空，无需清理")
        return

    keyboard = [
        [InlineKeyboardButton("✅ 确认清理", callback_data="clear_current_confirm")],
        [InlineKeyboardButton("❌ 取消", callback_data="clear_current_cancel")]
    ]

    await update.message.reply_text(
        f"⚠️ 警告：此操作将清空当前账单！\n\n"
        f"📊 当前账单统计：\n"
        f"  总入款：{stats['income_total']:.2f} = {stats['income_usdt']:.2f} USDT\n"
        f"  已下发：{stats['expense_usdt']:.2f} USDT\n"
        f"  记录总数：{stats['income_count'] + stats['expense_count']} 笔\n\n"
        f"⚠️ 注意：当前账单未结束，清理后所有数据将永久丢失！\n\n"
        f"确认要继续吗？",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='Markdown'
    )
    return ACCOUNTING_CONFIRM_CLEAR


async def handle_clear_current_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """确认清空当前账单"""
    query = update.callback_query
    await query.answer()

    group_id = str(query.message.chat.id)

    if accounting_manager.clear_current_session(group_id):
        await query.message.edit_text("✅ 已清空当前账单")

        stats = accounting_manager.get_current_stats(group_id)
        records = accounting_manager.get_current_records(group_id)
        message = format_bill_message(stats, records, "当前账单", group_id)
        await query.message.reply_text(message, parse_mode='HTML')
    else:
        await query.message.edit_text("❌ 清空失败，请稍后重试")

    return ConversationHandler.END


async def handle_clear_current_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """取消清空当前账单"""
    query = update.callback_query
    await query.answer()
    await query.message.edit_text("✅ 已取消清空操作")
    return ConversationHandler.END


async def handle_clear_all_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """清空所有账单（包括历史记录）"""
    if not _is_authorized_in_group(update, full_access=True):
        await update.message.reply_text("❌ 此操作需要管理员或正式操作员权限")
        return

    chat = update.effective_chat
    group_id = str(chat.id)
    total_stats = accounting_manager.get_total_stats(group_id)

    if total_stats['income_count'] == 0 and total_stats['expense_count'] == 0 and total_stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 暂无任何账单记录")
        return

    keyboard = [
        [InlineKeyboardButton("✅ 确认清空所有账单", callback_data="clear_all_confirm")],
        [InlineKeyboardButton("❌ 取消", callback_data="clear_all_cancel")]
    ]

    await update.message.reply_text(
        f"⚠️ 警告：此操作将清空本群的所有账单记录！\n\n"
        f"📊 当前统计：\n"
        f"  总入款：{total_stats['income_total']:.2f} = {total_stats['income_usdt']:.2f} USDT\n"
        f"  总下发：{total_stats['expense_usdt']:.2f} USDT\n"
        f"  记录总数：{total_stats['income_count'] + total_stats['expense_count']} 笔\n\n"
        f"确认要继续吗？此操作不可恢复！",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='Markdown'
    )
    return ACCOUNTING_CONFIRM_CLEAR_ALL


async def handle_clear_all_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """确认清空所有账单"""
    query = update.callback_query
    await query.answer()

    group_id = str(query.message.chat.id)

    if accounting_manager.clear_all_records(group_id):
        await query.message.edit_text("✅ 已清空本群所有账单记录（包括历史记录）")

        stats = accounting_manager.get_current_stats(group_id)
        records = accounting_manager.get_current_records(group_id)
        message = format_bill_message(stats, records, "当前账单", group_id)
        await query.message.reply_text(message, parse_mode='HTML')
    else:
        await query.message.edit_text("❌ 清空失败，请稍后重试")

    return ConversationHandler.END


async def handle_clear_all_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """取消清空所有账单"""
    query = update.callback_query
    await query.answer()
    await query.message.edit_text("✅ 已取消清空操作")
    return ConversationHandler.END

async def handle_remove_last_record(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """移除上一笔记账记录"""
    if not _is_authorized_in_group(update, full_access=True):
        await update.message.reply_text("❌ 此操作需要管理员或正式操作员权限")
        return

    chat = update.effective_chat
    group_id = str(chat.id)

    success, result = accounting_manager.remove_last_record(group_id)

    if not success:
        await update.message.reply_text(f"❌ {result.get('error', '移除失败')}")
        return

    # 构建移除记录的信息
    record = result
    record_type = "入款" if record['type'] == 'income' else "出款"

    if record['type'] == 'income':
        amount_info = f"{record['amount']:.2f} 元 = {record['amount_usdt']:.2f} USDT"
        if record.get('category'):
            amount_info += f" (分类：{record['category']})"
    else:
        amount_info = f"{record['amount_usdt']:.2f} USDT"

    # 时间格式化
    dt = beijing_time(record['created_at'])
    time_str = dt.strftime('%H:%M:%S')

    # 操作人
    operator = record.get('username') or f"用户{record.get('user_id', '未知')}"

    await update.message.reply_text(
        f"✅ 已移除上一笔记账\n\n"
        f"📝 记录信息：\n"
        f"  • 类型：{record_type}\n"
        f"  • 金额：{amount_info}\n"
        f"  • 时间：{time_str}\n"
        f"  • 操作人：{operator}\n\n"
        f"💡 使用「当前账单」查看最新账单"
    )

    # 可选：显示更新后的账单
    stats = accounting_manager.get_current_stats(group_id)
    records = accounting_manager.get_current_records(group_id)
    message = format_bill_message(stats, records, "当前账单", group_id)
    await update.message.reply_text(message, parse_mode='HTML')

async def handle_revoke_record(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """撤销账单 - 回复记账消息后调用"""
    message = update.message
    chat = update.effective_chat
    user = update.effective_user

    # 权限检查
    if not is_authorized(user.id, require_full_access=True):
        await message.reply_text("❌ 此操作需要管理员或正式操作员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await message.reply_text("❌ 此功能仅在群组中可用")
        return

    # 检查是否回复了一条消息
    if not message.reply_to_message:
        await message.reply_text("❌ 请回复要撤销的记账消息\n\n使用方法：回复记账消息，然后发送「撤销账单」")
        return

    replied_msg = message.reply_to_message
    replied_msg_id = replied_msg.message_id

    group_id = str(chat.id)

    # 查找该消息ID对应的记录
    record = accounting_manager.get_record_by_message_id(group_id, replied_msg_id)

    if not record:
        await message.reply_text("❌ 未找到对应的记账记录，可能已被撤销或不是记账消息")
        return

    # 删除记录
    success = accounting_manager.delete_record_by_id(record['id'])

    if success:
        record_type_name = "入款" if record['type'] == 'income' else "出款"

        if record['type'] == 'income':
            amount_info = f"{record['amount']:.2f} 元"
            # 🔥 添加入款的详细信息
            fee_rate = record.get('fee_rate', 0)
            rate = record.get('rate', 0)
            per_fee = record.get('per_transaction_fee', 0)
            amount_usdt = record.get('amount_usdt', 0)

            detail_info = f"""
📝 撤销的入款记录详情：
• 金额：{record['amount']:.2f} 元
• 手续费率：{fee_rate}%
• 汇率：{rate}
• 单笔费用：{per_fee} 元
• 到账 USDT：{amount_usdt:.2f} USDT
• 时间：{beijing_time(record['created_at']).strftime('%Y-%m-%d %H:%M:%S')}
"""
        else:
            amount_info = f"{record['amount_usdt']:.2f} USDT"
            detail_info = f"""
📝 撤销的出款记录详情：
• 金额：{record['amount_usdt']:.2f} USDT
• 时间：{beijing_time(record['created_at']).strftime('%Y-%m-%d %H:%M:%S')}
"""

        await safe_reply_text(
            message,
            f"✅ 已撤销{record_type_name}记录\n{detail_info}",
            parse_mode='Markdown'
        )

        # 显示更新后的账单
        stats = accounting_manager.get_current_stats(group_id)
        records = accounting_manager.get_current_records(group_id)
        bill_message = format_bill_message(stats, records, "当前账单", group_id)
        await message.reply_text(bill_message, parse_mode='HTML')
    else:
        await message.reply_text("❌ 撤销失败，请稍后重试")

async def safe_reply_text(message, text: str, parse_mode: str = None, max_retries: int = 3, **kwargs):
    """
    安全的消息回复函数，自动处理限流和超时

    Args:
        message: Telegram Message 对象
        text: 要发送的文本
        parse_mode: 解析模式（Markdown/HTML）
        max_retries: 最大重试次数
        **kwargs: 其他传递给 reply_text 的参数

    Returns:
        Message 对象或 None
    """
    last_error = None

    for attempt in range(max_retries):
        try:
            return await message.reply_text(text, parse_mode=parse_mode, **kwargs)

        except RetryAfter as e:
            wait = e.retry_after + 0.5
            logger.warning(
                f"safe_reply 触发限流 | 等待 {wait:.1f}秒 | "
                f"重试 {attempt + 1}/{max_retries}"
            )
            await _asyncio.sleep(wait)
            last_error = e

        except TimedOut:
            wait = 1 * (2 ** attempt)  # 指数退避: 1, 2, 4 秒
            logger.warning(
                f"safe_reply 超时 | 等待 {wait}秒 | "
                f"重试 {attempt + 1}/{max_retries}"
            )
            await _asyncio.sleep(wait)
            last_error = TimedOut()

        except NetworkError as e:
            wait = 1 * (2 ** attempt)
            logger.warning(
                f"safe_reply 网络错误: {e} | 等待 {wait}秒 | "
                f"重试 {attempt + 1}/{max_retries}"
            )
            await _asyncio.sleep(wait)
            last_error = e

        except Exception as e:
            # 其他错误不重试，直接抛出
            logger.error(f"safe_reply 不可重试的错误: {e}")
            raise e

    # 所有重试都失败
    logger.error(f"safe_reply 所有重试均失败 | 最后错误: {last_error}")
    return None


# ==================== 自定义分组配置 ====================

# 自定义分组名称不可使用的保留前缀（避免与现有命令冲突）
_RESERVED_CONFIG_NAME_PREFIXES = ('@', '手续费', '汇率', '单笔费用', '日切', '代付', '代收')


def parse_custom_category_setting(text: str):
    """
    解析「设置<分组名> 手续费x 汇率y 单笔费用z」
    返回 (name, fee_rate, exchange_rate, per_transaction_fee)，不匹配返回 None
    """
    if not text.startswith('设置'):
        return None

    rest = text[2:].strip()
    parts = rest.split(None, 1)
    if len(parts) != 2:
        return None

    name, param_text = parts[0].strip(), parts[1]
    if not name or '+' in name or name.startswith(_RESERVED_CONFIG_NAME_PREFIXES):
        return None

    fee_match = re.search(r'手续费\s*(-?\d+(?:\.\d+)?)', param_text)
    rate_match = re.search(r'汇率\s*(\d+(?:\.\d+)?)', param_text)
    per_match = re.search(r'单笔费用\s*(\d+(?:\.\d+)?)', param_text)

    if not (fee_match or rate_match or per_match):
        return None

    return (
        name,
        float(fee_match.group(1)) if fee_match else None,
        float(rate_match.group(1)) if rate_match else None,
        float(per_match.group(1)) if per_match else None,
    )


async def handle_custom_category_settings(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    """设置自定义分组配置，如：设置换汇杀 手续费12 汇率2670"""
    message = update.message
    chat = update.effective_chat

    if chat.type not in ['group', 'supergroup']:
        await message.reply_text("❌ 此功能仅在群组中可用")
        return

    if not _is_authorized_in_group(update, full_access=True):
        await message.reply_text("❌ 此操作需要管理员权限")
        return

    parsed = parse_custom_category_setting(text)
    if not parsed:
        return

    name, fee_val, rate_val, per_val = parsed
    group_id = str(chat.id)

    if not accounting_manager.set_category_config(
        group_id, name,
        fee_rate=fee_val, exchange_rate=rate_val, per_transaction_fee=per_val
    ):
        await message.reply_text("❌ 设置失败，请稍后重试")
        return

    cfg = accounting_manager.get_category_config(group_id, name)
    reply = f"✅ {name}配置已更新\n\n"
    reply += f"💰 手续费：{cfg['fee_rate']}%\n"
    reply += f"💱 汇率：{cfg['exchange_rate']}\n"
    reply += f"📝 单笔费用：{cfg['per_transaction_fee']} 元\n\n"
    reply += f"💡 记账时输入 `{name}+金额` 即可使用此配置，并自动归入「{name}」分组"
    await message.reply_text(reply, parse_mode="Markdown")


async def handle_category_income(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                 type_name: str, cfg: dict, text: str,
                                 default_category: str = ""):
    """
    使用指定分组配置处理「<分组名>+金额」记账
    代付与自定义分组共用同一套解析逻辑
    """
    message = update.message
    group_id = str(update.effective_chat.id)

    # 获取当前会话默认配置，用于回退未设置的字段
    session = accounting_manager.get_or_create_session(group_id)
    default_rate = session['exchange_rate'] or 1.0
    default_per_fee = session.get('per_transaction_fee', 0)

    # 去掉分组名前缀，变成 "+金额..." 复用现有解析
    new_text = text[len(type_name):]

    try:
        content = new_text[1:].strip() if new_text.startswith('+') else new_text.strip()
        # 汇率为 None/0 时回退到会话默认值，防止除零
        temp_rate = cfg['exchange_rate'] if cfg['exchange_rate'] else default_rate
        temp_fee = cfg['fee_rate']
        temp_per_fee = cfg['per_transaction_fee'] if cfg['per_transaction_fee'] is not None else default_per_fee
        category = ""
        amount_str = content

        if '#' in content:
            hash_index = content.index('#')
            before_hash = content[:hash_index]
            after_hash = content[hash_index + 1:]
            per_fee_match = re.match(r'^(\d+(?:\.\d+)?)', after_hash)
            if per_fee_match:
                temp_per_fee = float(per_fee_match.group(1))
                remaining = after_hash[per_fee_match.end():].strip()
                if remaining:
                    category = remaining
            else:
                await message.reply_text("❌ 单笔费用格式错误：#数字 或 #数字 备注")
                return
            content = before_hash.strip()
            if not content:
                await message.reply_text("❌ # 前面需要输入金额")
                return
            amount_str = content

        if '*' in content:
            star_parts = content.split('*', 1)
            amount_str = star_parts[0].strip()
            rest = star_parts[1].strip()
            if '/' in rest:
                fee_part, rate_part = rest.split('/', 1)
                temp_fee_str = fee_part.replace('%', '').strip()
                try:
                    temp_fee = float(temp_fee_str)
                except ValueError:
                    pass
                rate_part_clean = rate_part.split(' ', 1)[0].strip()
                try:
                    temp_rate = float(rate_part_clean)
                except ValueError:
                    pass
                if ' ' in rate_part and not category:
                    category = rate_part.split(' ', 1)[1].strip()
            else:
                fee_part = rest.split(' ', 1)[0].strip()
                temp_fee_str = fee_part.replace('%', '').strip()
                try:
                    temp_fee = float(temp_fee_str)
                except ValueError:
                    pass
                if ' ' in rest and not category:
                    category = rest.split(' ', 1)[1].strip()
        elif '/' in content:
            parts = content.split('/', 1)
            amount_str = parts[0].strip()
            rest = parts[1].strip()
            if ' ' in rest:
                rate_part, cat = rest.split(' ', 1)
                try:
                    temp_rate = float(rate_part)
                    if not category:
                        category = cat
                except ValueError:
                    if not category:
                        category = rest
                    temp_rate = cfg['exchange_rate'] or default_rate
            else:
                try:
                    temp_rate = float(rest)
                except ValueError:
                    if not category:
                        category = rest
                    temp_rate = cfg['exchange_rate'] or default_rate
        else:
            if ' ' in amount_str and not category:
                parts = amount_str.split(' ', 1)
                amount_str = parts[0]
                category = parts[1]

        if amount_str:
            amount = float(amount_str)
            # 未指定备注时，自动归入该配置对应的分组
            if not category:
                category = default_category
            await handle_add_income(update, context, amount, is_correction=False,
                                    category=category, temp_rate=temp_rate,
                                    temp_fee=temp_fee, temp_per_fee=temp_per_fee)
        else:
            await message.reply_text(f"❌ 格式错误：{type_name}+金额 或 {type_name}+金额 备注")
    except ValueError:
        await message.reply_text("❌ 金额格式错误，请输入数字")
    except Exception as e:
        logger.error(f"解析{type_name}记账失败: {e}")
        await message.reply_text("❌ 格式错误")


# ==================== 群下发地址处理 ====================

def _format_user_display(user) -> str:
    """格式化 Telegram 用户显示名称"""
    first_name = (getattr(user, 'first_name', None) or '').strip()
    username = getattr(user, 'username', None) or ''
    if username:
        return f"{first_name} (@{username})" if first_name else f"@{username}"
    return first_name or str(getattr(user, 'id', ''))


def _h(value) -> str:
    """HTML 转义，避免用户名等特殊字符导致 Telegram 解析失败"""
    return html.escape(str(value or ''))


def _withdrawal_address_equal(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a.lower().startswith('0x') and b.lower().startswith('0x'):
        return a.lower() == b.lower()
    return a == b


async def handle_add_withdrawal_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """回复客户 USDT 地址消息并发送：添加下发地址"""
    message = update.message
    chat = update.effective_chat
    user = message.from_user
    group_id = str(chat.id)

    replied = message.reply_to_message
    if not replied:
        await message.reply_text("请回复客户发送的 USDT 地址消息，再发送：添加下发地址")
        return

    replied_text = (replied.text or replied.caption or "").strip()
    ok, address, chain_type = is_valid_address(replied_text)
    if not ok or not address:
        await message.reply_text("被回复的消息中未找到有效的 USDT 地址（支持 TRC20 / ERC20）")
        return

    # 记录被回复消息的发送人，确保该客户被计入群成员
    replied_user = replied.from_user
    if replied_user and not replied_user.is_bot:
        accounting_manager.update_user_info(
            group_id, replied_user.id, replied_user.username or "",
            replied_user.first_name or "", replied_user.last_name or ""
        )
    sender_id = replied_user.id if replied_user else 0
    sender_name = _format_user_display(replied_user) if replied_user else "未知用户"

    current = accounting_manager.get_withdrawal_address(group_id)
    if current and _withdrawal_address_equal(current['address'], address):
        await message.reply_text("该地址已是本群当前下发地址")
        return

    # 统计群内非操作员客户（排除发起人、所有操作员/管理员和机器人）
    customers = []
    seen = set()
    for gu in accounting_manager.get_group_users(group_id):
        uid = gu['user_id']
        if uid in seen or uid == user.id or uid == context.bot.id:
            continue
        if is_authorized(uid, require_full_access=False):
            continue
        seen.add(uid)
        customers.append(gu)

    if not customers:
        await message.reply_text("群内除操作人外暂无可确认的客户，无法添加下发地址")
        return

    required = 1 if len(customers) == 1 else 2

    # 覆盖旧的待确认请求，并让旧按钮失效
    old_pending = accounting_manager.get_pending_withdrawal(group_id)
    if old_pending and old_pending.get('request_message_id'):
        try:
            await context.bot.edit_message_text(
                chat_id=chat.id,
                message_id=old_pending['request_message_id'],
                text=f"该下发地址确认请求已失效\n\n地址：<code>{_h(old_pending['address'])}</code>",
                reply_markup=None,
                parse_mode='HTML'
            )
        except Exception:
            pass

    pending_id = accounting_manager.create_pending_withdrawal(
        group_id, address, chain_type, replied.message_id,
        user.id, _format_user_display(user), required,
        sender_id=sender_id, sender_name=sender_name,
        command_message_id=message.message_id
    )
    if not pending_id:
        await message.reply_text("创建待确认请求失败，请稍后重试")
        return

    if required == 1:
        hint = "需要 1 位群内客户确认"
        keyboard = [[InlineKeyboardButton("确认", callback_data=f"wa_confirm_{pending_id}_1")]]
    else:
        hint = "需要 2 位群内客户确认（两位不同的人各点击一次）"
        keyboard = [[
            InlineKeyboardButton("确认 1", callback_data=f"wa_confirm_{pending_id}_1"),
            InlineKeyboardButton("确认 2", callback_data=f"wa_confirm_{pending_id}_2")
        ]]

    confirm_text = (
        "待确认：添加本群下发地址\n\n"
        f"地址：<code>{_h(address)}</code>\n"
        f"网络：{_h(chain_type)}\n"
        f"发送人：{_h(sender_name)}\n\n"
        f"{hint}\n"
        "仅非操作员的群内客户可以点击确认"
    )
    sent = await replied.reply_text(
        confirm_text,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )
    accounting_manager.set_pending_request_message(pending_id, sent.message_id)


async def handle_show_withdrawal_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """发送：发送下发地址"""
    group_id = str(update.effective_chat.id)
    addr = accounting_manager.get_withdrawal_address(group_id)
    if not addr:
        await update.message.reply_text("本群尚未设置下发地址")
        return

    confirmers = [x for x in [addr.get('confirmed_by1_name'), addr.get('confirmed_by2_name')] if x]
    confirmed_at = (
        beijing_time(addr['confirmed_at']).strftime('%Y-%m-%d %H:%M:%S')
        if addr.get('confirmed_at') else '未知'
    )
    text = (
        "本群当前下发地址\n\n"
        f"地址：<code>{_h(addr['address'])}</code>\n"
        f"网络：{_h(addr['chain_type'])}\n"
        f"发送人：{_h(addr.get('set_by_name') or '未知')}\n"
        f"确认人：{_h('、'.join(confirmers)) if confirmers else '无'}\n"
        f"生效时间：{confirmed_at}"
    )
    command_message_id = addr.get('source_message_id') or 0
    if command_message_id:
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=text,
                parse_mode='HTML',
                reply_to_message_id=command_message_id,
                allow_sending_without_reply=True
            )
            return
        except Exception as e:
            logger.warning(f"[下发地址] 引用客户地址消息失败，改为普通回复: {e}")
    await update.message.reply_text(text, parse_mode='HTML')


async def handle_withdrawal_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理下发地址确认按钮回调"""
    query = update.callback_query
    data = query.data or ""
    match = re.match(r'^wa_confirm_(\d+)_([12])$', data)
    if not match:
        await query.answer()
        return

    pending_id = int(match.group(1))
    slot = int(match.group(2))
    clicker = query.from_user
    chat = query.message.chat if query.message else update.effective_chat
    if not chat:
        await query.answer("无法获取群组信息", show_alert=True)
        return
    group_id = str(chat.id)

    pending = accounting_manager.get_pending_withdrawal_by_id(pending_id)
    if not pending or pending['group_id'] != group_id or pending['status'] != 'pending':
        await query.answer("该确认请求已失效", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if clicker.id == pending['requested_by']:
        await query.answer("操作人不能确认自己添加的地址", show_alert=True)
        return

    if is_authorized(clicker.id, require_full_access=False):
        await query.answer("只有非操作员的客户可以确认", show_alert=True)
        return

    # 校验点击人属于本群
    member_ok = any(gu['user_id'] == clicker.id for gu in accounting_manager.get_group_users(group_id))
    if not member_ok:
        try:
            member = await context.bot.get_chat_member(chat.id, clicker.id)
            member_ok = member.status in ['member', 'administrator', 'creator', 'restricted']
        except Exception:
            member_ok = False
    if not member_ok:
        await query.answer("只有本群成员可以确认", show_alert=True)
        return

    clicker_name = _format_user_display(clicker)
    result = accounting_manager.confirm_pending_withdrawal(pending_id, slot, clicker.id, clicker_name)
    status = result.get('status')

    if status == 'invalid':
        await query.answer("该确认请求已失效", show_alert=True)
        return
    if status == 'requester':
        await query.answer("操作人不能确认自己添加的地址", show_alert=True)
        return
    if status == 'already_confirmed':
        await query.answer("你已确认过", show_alert=True)
        return
    if status == 'slot_taken':
        await query.answer("该按钮已被其他人确认，请点击另一个按钮", show_alert=True)
        return
    if status == 'error':
        await query.answer("确认失败，请稍后重试", show_alert=True)
        return

    updated = result['pending']
    confirmers = [x for x in [updated.get('confirmed_by1_name'), updated.get('confirmed_by2_name')] if x]
    need = updated['required_confirmations']

    if status == 'pending':
        buttons = []
        if not updated.get('confirmed_by1'):
            buttons.append(InlineKeyboardButton(
                "确认 1" if need == 2 else "确认",
                callback_data=f"wa_confirm_{pending_id}_1"
            ))
        if need == 2 and not updated.get('confirmed_by2'):
            buttons.append(InlineKeyboardButton(
                "确认 2",
                callback_data=f"wa_confirm_{pending_id}_2"
            ))
        markup = InlineKeyboardMarkup([buttons]) if buttons else None
        sender_display = updated.get('sender_name') or updated.get('requested_by_name') or '未知'
        text = (
            "待确认：添加本群下发地址\n\n"
            f"地址：<code>{_h(updated['address'])}</code>\n"
            f"网络：{_h(updated['chain_type'])}\n"
            f"发送人：{_h(sender_display)}\n\n"
            f"已确认 {len(confirmers)}/{need}：{_h('、'.join(confirmers))}\n"
            "仅非操作员的群内客户可以点击确认"
        )
        await query.answer("确认成功，还需其他客户确认")
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')
        except Exception:
            pass
        return

    # 确认完成，地址已生效
    confirm_text = '、'.join(confirmers)
    now_str = datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')
    sender_display = updated.get('sender_name') or updated.get('requested_by_name') or '未知'
    final_original = (
        "本群下发地址已确认\n\n"
        f"地址：<code>{_h(updated['address'])}</code>\n"
        f"网络：{_h(updated['chain_type'])}\n"
        f"发送人：{_h(sender_display)}\n"
        f"确认人：{_h(confirm_text)}"
    )
    await query.answer("确认成功，下发地址已生效")
    try:
        await query.edit_message_text(final_original, parse_mode='HTML')
    except Exception:
        pass

    old = result.get('old_address')
    if old and not _withdrawal_address_equal(old['address'], updated['address']):
        change_text = (
            "本群下发地址已更换\n\n"
            f"旧地址：<code>{_h(old['address'])}</code>\n"
            f"新地址：<code>{_h(updated['address'])}</code>（{_h(updated['chain_type'])}）\n"
            f"发送人：{_h(sender_display)}\n"
            f"确认人：{_h(confirm_text)}\n"
            f"更换时间：{now_str}"
        )
    else:
        change_text = (
            "本群下发地址已生效\n\n"
            f"地址：<code>{_h(updated['address'])}</code>（{_h(updated['chain_type'])}）\n"
            f"发送人：{_h(sender_display)}\n"
            f"确认人：{_h(confirm_text)}\n"
            f"生效时间：{now_str}"
        )
    source_message_id = updated.get('source_message_id') or 0
    try:
        if source_message_id:
            await context.bot.send_message(
                chat_id=chat.id,
                text=change_text,
                parse_mode='HTML',
                reply_to_message_id=source_message_id,
                allow_sending_without_reply=True
            )
        else:
            await context.bot.send_message(chat_id=chat.id, text=change_text, parse_mode='HTML')
    except Exception as e:
        logger.error(f"[下发地址] 发送生效消息失败: {e}")


async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理群组消息中的记账指令"""
    chat = update.effective_chat
    message = update.message

    if not message or chat.type not in ['group', 'supergroup']:
        return

    text = message.text.strip() if message.text else ""

    # ========== 1. 优先处理 USDT 地址查询 ==========
    # 🔥 修复：先定义变量，确保在任何分支中都有值
    is_addr = False
    address = None
    chain_type = None

    if text:
        is_addr, address, chain_type = is_valid_address(text)

    if is_addr and address and chain_type:
        user = message.from_user
        group_id = str(chat.id)

        status_msg = await message.reply_text(f"🔍 正在查询 {chain_type} 地址余额，请稍候...")

        if chain_type == 'TRC20':
            result = await query_trc20_balance(address)
        else:
            result = await query_erc20_balance(address)

        if result.get('success'):
            balance = result.get('balance', 0)

            # 记录查询统计
            if accounting_manager:
                accounting_manager.record_address_query(
                    group_id, address, chain_type, user.id,
                    user.username or user.first_name, balance
                )

            # 生成防伪图片
            image_bytes = None
            try:
                from handlers.address_image import generate_address_image
                image_bytes = generate_address_image(address=address, chain_type=chain_type)
            except Exception as e:
                logger.error(f"[地址查询] 图片生成失败: {e}")

            # 删除"查询中"的状态消息
            await status_msg.delete()

            # 构建文字标题
            caption = (
                f"💰 USDT 地址查询结果\n\n"
                f"📌 地址：`{address}`\n"
                f"⛓️ 网络：{chain_type}\n"
                f"💵 USDT余额：{balance:.2f} USDT"
            )

            # TRC20 地址额外显示 TRX 余额
            if chain_type == 'TRC20':
                trx_balance = result.get('trx_balance', 0)
                caption += f"\n"
                caption += f"⚡ TRX余额：**{trx_balance:.4f} TRX**"

            # 发送图片 + 文字标题（同一条消息）
            if image_bytes:
                await message.reply_photo(
                    photo=image_bytes,
                    caption=caption,
                    parse_mode='Markdown'
                )
            else:
                # 图片生成失败，只发文字
                await message.reply_text(caption, parse_mode='Markdown')
        else:
            error_msg = result.get('error', '未知错误')
            await status_msg.edit_text(f"❌ 查询失败：{error_msg}")
        return

    # ========== 2. 追踪用户信息 ==========
    await handle_user_info_tracking(update, context)

    if not text:
        return

    # ========== 2.5 拉停（回复某条消息发送"拉停"） ==========
    if text == '拉停' and message.reply_to_message:
        if not is_authorized(message.from_user.id, require_full_access=False):
            return
        now_str = datetime.now(BEIJING_TZ).strftime('%H:%M:%S')
        stop_text = (
            "‼️🈲卡 拉停‼️🈲拉停‼️🈲拉停‼️🈲\n\n"
            "          🚫私自入款一律不予处理🚫\n\n"
            "🈲🈲🈲  暂停暂停，停止入款  再入不算  ❌❌❌\n"
            "🈲🈲🈲  暂停暂停，停止入款  再入不算  ❌❌❌\n"
            "🈲🈲🈲  暂停暂停，停止入款  再入不算  ❌❌❌\n\n"
            "⚠️⚠️⚠️⚠️ 叫停以后，后入款一律不予处理  ⚠️⚠️\n\n"
            f"🕐 {now_str}  北京时间"
        )
        await message.reply_to_message.reply_text(stop_text)
        return

    # ========== 2.6 群下发地址 ==========
    if text in ['添加下发地址', '发送下发地址']:
        if not is_authorized(message.from_user.id, require_full_access=True):
            await message.reply_text("此操作仅限控制人或正式操作员")
            return
        if text == '发送下发地址':
            await handle_show_withdrawal_address(update, context)
        else:
            await handle_add_withdrawal_address(update, context)
        return

    # ========== 3. 操作人管理（需要完整权限） ==========
    # 回复消息方式添加/删除操作人
    if message.reply_to_message and text in ['添加操作人', '删除操作人']:
        if not is_authorized(message.from_user.id, require_full_access=True):
            await message.reply_text("❌ 只有控制人或正式操作员才能管理操作人")
            return

        replied_user = message.reply_to_message.from_user

        if text == '添加操作人':
            result = await add_temp_operator(replied_user.id, message.from_user.id, context)
            if result:
                display_name = replied_user.first_name or replied_user.username or str(replied_user.id)
                await message.reply_text(f"✅ 已添加临时操作人：{display_name}\n💡 临时操作人只能使用记账功能")
            else:
                await message.reply_text("❌ 添加失败，该用户可能已是操作人")
        elif text == '删除操作人':
            result = remove_temp_operator(replied_user.id)
            if result:
                display_name = replied_user.first_name or replied_user.username or str(replied_user.id)
                await message.reply_text(f"✅ 已删除临时操作人：{display_name}")
            else:
                await message.reply_text("❌ 该用户不是临时操作人")
        return

    # @ 方式添加/删除操作人
    if text.startswith('添加操作人') or text.startswith('删除操作人'):
        await handle_operator_mention(update, context)
        return

    # ========== 4. 计算器（不需要权限） ==========
    await handle_calculator(update, context)

    # ========== 规则查询（需要在 AI 对话之前） ==========
    if text and text.startswith('发送') and text.endswith('规则') and len(text) >= 6:
        if not is_authorized(message.from_user.id, require_full_access=False):
            return  # 无权限静默处理

        # 检查全局规则开关
        from db import get_rule_global_status
        if not get_rule_global_status():  # ← 不传 user_id
            return  # 功能关闭，静默处理

        rule_name = text[2:-2].strip()

        if rule_name:
            from db import search_rule
            rule_content = search_rule(rule_name)
            if rule_content:
                await message.reply_text(
                    f"📋 **{rule_name}规则**\n\n{rule_content}",
                    parse_mode='Markdown'
                )
            return  # ← 关键：无论是否找到规则，都 return，不交给AI处理

    # ========== 5. 权限检查（以下功能需要记账权限） ==========
    if not is_authorized(message.from_user.id, require_full_access=False):
        return

    # ========== 5.5 自定义分组配置（如：设置换汇杀 手续费12 汇率2670） ==========
    if parse_custom_category_setting(text):
        await handle_custom_category_settings(update, context, text)
        return

    # ========== 6. 用户个性化配置（需要完整权限） ==========
    if is_authorized(message.from_user.id, require_full_access=True):
        if '设置' in text and ('手续费' in text or '汇率' in text or '单笔费用' in text) and ('@' in text or message.reply_to_message):
            await handle_user_config_settings(update, context, text)
            return

        if text.startswith('删除') and '配置' in text and ('@' in text or message.reply_to_message):
            await handle_delete_user_config(update, context, text)
            return

    # ========== 7. 查看配置 ==========
    if text == '查看配置' or text == '查看设置':
        await handle_view_config(update, context)
        return

    # ========== 7.5 自定义分组记账（如：换汇杀+100000） ==========
    if '+' in text and not text.startswith('+'):
        custom_name = text.split('+', 1)[0].strip()
        if custom_name and ' ' not in custom_name:
            custom_cfg = accounting_manager.get_category_config(str(chat.id), custom_name)
            if custom_cfg:
                await handle_category_income(
                    update, context, custom_name, custom_cfg, text,
                    default_category=custom_name
                )
                return

    # ========== 8. 组合设置检测（必须在单独设置之前） ==========
    settings_with_prefix = sum([
        text.count('设置手续费'),
        text.count('设置汇率'),
        text.count('设置单笔费用')
    ])
    params_count = sum([1 for k in ['手续费', '汇率', '单笔费用'] if k in text])

    if not text.startswith('设置代付') and (settings_with_prefix >= 2 or (text.startswith('设置') and params_count >= 2)):
        await handle_batch_settings(update, context, text)
        return

    # 额外检查：单独设置命令中如果包含其他参数关键字，转批量设置
    if text.startswith('设置手续费') and ('汇率' in text or '单笔费用' in text):
        await handle_batch_settings(update, context, text)
        return
    if text.startswith('设置汇率') and ('手续费' in text or '单笔费用' in text):
        await handle_batch_settings(update, context, text)
        return
    if text.startswith('设置单笔费用') and ('手续费' in text or '汇率' in text):
        await handle_batch_settings(update, context, text)
        return

    # ========== 9. 单独设置命令 ==========
    if text.startswith('设置手续费'):
        try:
            rate_str = text.replace('设置手续费', '').strip()
            if rate_str:
                rate = float(rate_str)
                await handle_set_fee(update, context, rate)
        except:
            await message.reply_text("❌ 格式错误：设置手续费 数字（如：设置手续费5）")
        return

    elif text.startswith('设置汇率'):
        try:
            rate_str = text.replace('设置汇率', '').strip()
            if rate_str:
                rate = float(rate_str)
                await handle_set_exchange(update, context, rate)
        except:
            await message.reply_text("❌ 格式错误：设置汇率 数字（如：设置汇率7.2）")
        return

    elif text.startswith('设置单笔费用'):
        try:
            fee_str = text.replace('设置单笔费用', '').strip()
            if not fee_str:
                await message.reply_text("❌ 格式错误：设置单笔费用 数字（如：设置单笔费用10）")
                return
            fee = float(fee_str)
            await handle_set_per_transaction_fee(update, context, fee)
        except ValueError:
            await message.reply_text("❌ 金额格式错误，请输入数字")
        except Exception as e:
            await message.reply_text(f"❌ 设置失败：{str(e)[:50]}")
        return

    # ========== 9.5 日切命令 ==========
    elif text.startswith('设置日切'):
        try:
            hour_str = text.replace('设置日切', '').strip()
            if not hour_str:
                await message.reply_text("❌ 格式错误：设置日切 数字（如：设置日切4，范围1-24）")
                return
            hour = int(hour_str)
            await handle_daily_cutoff_set(update, context, hour)
        except ValueError:
            await message.reply_text("❌ 日切时间必须为整数（1-24）")
        except Exception as e:
            await message.reply_text(f"❌ 设置失败：{str(e)[:50]}")
        return
    elif text == '开启日切':
        await handle_daily_cutoff_on(update, context)
        return
    elif text == '关闭日切':
        await handle_daily_cutoff_off(update, context)
        return
    elif text == '日切当前':
        await handle_daily_cutoff_now(update, context)
        return

    # ========== 9.6 代付配置 ==========
    elif text.startswith('设置代付'):
        if not _is_authorized_in_group(update, full_access=True):
            await message.reply_text("❌ 此操作需要管理员权限")
            return
        group_id = str(chat.id)
        config_type = 'daifu'
        type_name = '代付'
        rest = text[4:]  # 去掉"设置代付"

        # 正则提取各字段（支持任意组合）
        fee_match = re.search(r'手续费\s*(-?\d+(?:\.\d+)?)', rest)
        rate_match = re.search(r'汇率\s*(\d+(?:\.\d+)?)', rest)
        per_match = re.search(r'单笔费用\s*(\d+(?:\.\d+)?)', rest)

        if not (fee_match or rate_match or per_match):
            await message.reply_text(
                f"❌ 格式错误\n"
                f"用法：\n"
                f"`设置{type_name} 手续费-6`\n"
                f"`设置{type_name} 汇率12`\n"
                f"`设置{type_name} 单笔费用10`\n"
                f"`设置{type_name} 手续费-6 汇率12 单笔费用10`",
                parse_mode="Markdown"
            )
            return

        fee_val = float(fee_match.group(1)) if fee_match else None
        rate_val = float(rate_match.group(1)) if rate_match else None
        per_val = float(per_match.group(1)) if per_match else None

        accounting_manager.set_category_config(
            group_id, config_type,
            fee_rate=fee_val, exchange_rate=rate_val, per_transaction_fee=per_val
        )

        # 读取更新后的完整配置
        cfg = accounting_manager.get_category_config(group_id, config_type)
        reply = f"✅ {type_name}配置已更新\n\n"
        reply += f"💰 手续费：{cfg['fee_rate']}%\n"
        reply += f"💱 汇率：{cfg['exchange_rate']}\n"
        reply += f"📝 单笔费用：{cfg['per_transaction_fee']} 元\n\n"
        reply += f"💡 记账时输入 `{type_name}+金额` 即可使用此配置"
        await message.reply_text(reply, parse_mode="Markdown")
        return
    elif text == '删除代付配置':
        if not _is_authorized_in_group(update, full_access=True):
            await message.reply_text("❌ 此操作需要管理员权限")
            return
        group_id = str(chat.id)
        accounting_manager.delete_category_config(group_id, 'daifu')
        await message.reply_text("✅ 代付配置已删除")
        return
    elif text.startswith('删除') and text.endswith('配置'):
        # 删除自定义分组配置，如：删除换汇杀配置
        if not _is_authorized_in_group(update, full_access=True):
            await message.reply_text("❌ 此操作需要管理员权限")
            return
        name = text[2:-2].strip()
        if not name or name.startswith('@'):
            await message.reply_text(
                "❌ 格式错误\n用法：`删除分组名配置`（如：删除换汇杀配置）",
                parse_mode="Markdown"
            )
            return
        group_id = str(chat.id)
        if not accounting_manager.get_category_config(group_id, name):
            await message.reply_text(f"❌ 未找到「{name}」配置")
            return
        accounting_manager.delete_category_config(group_id, name)
        await message.reply_text(f"✅ {name}配置已删除")
        return

    # ========== 10. 账单命令 ==========
    elif text == '结束账单':
        await handle_end_bill(update, context)
        return
    elif text == '今日总':
        await handle_today_stats(update, context)
        return
    elif text == '总':
        await handle_total_stats(update, context)
        return
    elif text == '当前账单':
        await handle_current_bill(update, context)
        return
    elif text == '查询账单':
        await handle_query_bill(update, context)
        return
    elif text == '导出账单':
        await handle_export_bill(update, context)
        return
    elif text in ['清理账单', '清空账单']:
        await handle_clear_bill(update, context)
        return
    elif text in ['清理总账单', '清空总账单', '清空所有账单']:
        await handle_clear_all_bill(update, context)
        return
    elif text == '移除上一笔' or text == '删除上一笔':
        await handle_remove_last_record(update, context)
        return
    elif text == '撤销账单':
        await handle_revoke_record(update, context)
        return

    # ========== 10.5 代付记账 ==========
    elif text.startswith('代付+'):
        if not _is_authorized_in_group(update, full_access=False):
            await message.reply_text("❌ 此操作需要记账权限")
            return
        group_id = str(chat.id)
        type_name = '代付'

        # 读取代付配置
        cfg = accounting_manager.get_category_config(group_id, 'daifu')
        if not cfg:
            await message.reply_text(
                f"❌ 尚未设置{type_name}配置\n"
                f"请先使用：`设置{type_name} 手续费-6 汇率12`",
                parse_mode="Markdown"
            )
            return

        await handle_category_income(update, context, type_name, cfg, text)
        return

    # ========== 11. 入款 +金额 ==========
    elif text.startswith('+'):
        try:
            content = text[1:].strip()
            temp_rate = None
            temp_fee = None
            temp_per_fee = None
            category = ""
            amount_str = content

            if '#' in content:
                hash_index = content.index('#')
                before_hash = content[:hash_index]
                after_hash = content[hash_index + 1:]
                per_fee_match = re.match(r'^(\d+(?:\.\d+)?)', after_hash)
                if per_fee_match:
                    temp_per_fee = float(per_fee_match.group(1))
                    remaining = after_hash[per_fee_match.end():].strip()
                    if remaining:
                        category = remaining
                else:
                    await update.message.reply_text("❌ 单笔费用格式错误：#数字 或 #数字 备注")
                    return
                content = before_hash.strip()
                if not content:
                    await update.message.reply_text("❌ # 前面需要输入金额")
                    return
                amount_str = content

            if '*' in content:
                star_parts = content.split('*', 1)
                amount_str = star_parts[0].strip()
                rest = star_parts[1].strip()
                if '/' in rest:
                    fee_part, rate_part = rest.split('/', 1)
                    temp_fee_str = fee_part.replace('%', '').strip()
                    try:
                        temp_fee = float(temp_fee_str)
                    except ValueError:
                        pass
                    rate_part_clean = rate_part.split(' ', 1)[0].strip()
                    try:
                        temp_rate = float(rate_part_clean)
                    except ValueError:
                        pass
                    if ' ' in rate_part and not category:
                        category = rate_part.split(' ', 1)[1].strip()
                else:
                    fee_part = rest.split(' ', 1)[0].strip()
                    temp_fee_str = fee_part.replace('%', '').strip()
                    try:
                        temp_fee = float(temp_fee_str)
                    except ValueError:
                        pass
                    if ' ' in rest and not category:
                        category = rest.split(' ', 1)[1].strip()
            elif '/' in content:
                parts = content.split('/', 1)
                amount_str = parts[0].strip()
                rest = parts[1].strip()
                if ' ' in rest:
                    rate_part, cat = rest.split(' ', 1)
                    try:
                        temp_rate = float(rate_part)
                        if not category:
                            category = cat
                    except ValueError:
                        if not category:
                            category = rest
                        temp_rate = None
                else:
                    try:
                        temp_rate = float(rest)
                    except ValueError:
                        if not category:
                            category = rest
                        temp_rate = None
            else:
                if ' ' in amount_str and not category:
                    parts = amount_str.split(' ', 1)
                    amount_str = parts[0]
                    category = parts[1]

            if amount_str:
                amount = float(amount_str)
                await handle_add_income(update, context, amount, is_correction=False, 
                                       category=category, temp_rate=temp_rate, 
                                       temp_fee=temp_fee, temp_per_fee=temp_per_fee)
            else:
                await update.message.reply_text("❌ 格式错误：+金额 或 +金额#单笔费用 备注")
        except ValueError:
            await update.message.reply_text("❌ 金额格式错误，请输入数字")
        except Exception as e:
            logger.error(f"解析入款失败: {e}")
            await update.message.reply_text("❌ 格式错误")
        return

    # ========== 12. 修正入款 -金额 ==========
    elif text.startswith('-') and len(text) > 1:
        try:
            content = text[1:].strip()
            temp_rate = None
            temp_fee = None
            temp_per_fee = None
            category = ""
            amount_str = content

            if '#' in content:
                hash_index = content.index('#')
                before_hash = content[:hash_index]
                after_hash = content[hash_index + 1:]
                per_fee_match = re.match(r'^(\d+(?:\.\d+)?)', after_hash)
                if per_fee_match:
                    temp_per_fee = float(per_fee_match.group(1))
                    remaining = after_hash[per_fee_match.end():].strip()
                    if remaining:
                        category = remaining
                else:
                    await update.message.reply_text("❌ 单笔费用格式错误：#数字 或 #数字 备注")
                    return
                content = before_hash.strip()
                if not content:
                    await update.message.reply_text("❌ # 前面需要输入金额")
                    return
                amount_str = content

            if '*' in content:
                star_parts = content.split('*', 1)
                amount_str = star_parts[0].strip()
                rest = star_parts[1].strip()
                if '/' in rest:
                    fee_part, rate_part = rest.split('/', 1)
                    temp_fee_str = fee_part.replace('%', '').strip()
                    try:
                        temp_fee = float(temp_fee_str)
                    except ValueError:
                        temp_fee = None
                    rate_part_clean = rate_part.split(' ', 1)[0].strip()
                    try:
                        temp_rate = float(rate_part_clean)
                    except ValueError:
                        temp_rate = None
                    if ' ' in rate_part and not category:
                        category = rate_part.split(' ', 1)[1].strip()
                else:
                    fee_part = rest.split(' ', 1)[0].strip()
                    temp_fee_str = fee_part.replace('%', '').strip()
                    try:
                        temp_fee = float(temp_fee_str)
                    except ValueError:
                        temp_fee = None
                    if ' ' in rest and not category:
                        category = rest.split(' ', 1)[1].strip()
            elif '/' in content:
                parts = content.split('/', 1)
                amount_str = parts[0].strip()
                rest = parts[1].strip()
                if ' ' in rest:
                    rate_part, cat = rest.split(' ', 1)
                    try:
                        temp_rate = float(rate_part)
                        if not category:
                            category = cat
                    except ValueError:
                        if not category:
                            category = rest
                        temp_rate = None
                else:
                    try:
                        temp_rate = float(rest)
                    except ValueError:
                        if not category:
                            category = rest
                        temp_rate = None
            else:
                if ' ' in amount_str and not category:
                    parts = amount_str.split(' ', 1)
                    amount_str = parts[0]
                    category = parts[1]

            if amount_str:
                amount = float(amount_str)
                await handle_add_income(update, context, amount, is_correction=True, 
                                       category=category, temp_rate=temp_rate, 
                                       temp_fee=temp_fee, temp_per_fee=temp_per_fee)
            else:
                await update.message.reply_text("❌ 格式错误：-金额 或 -金额#单笔费用 备注")
        except ValueError:
            await update.message.reply_text("❌ 金额格式错误，请输入数字")
        except Exception as e:
            logger.error(f"解析修正入款失败: {e}")
            await update.message.reply_text("❌ 格式错误")
        return

    # ========== 13. 出款 下发金额u ==========
    elif text.startswith('下发') and 'u' in text.lower() and not text.startswith('下发-'):
        try:
            amount_str = text.replace('下发', '').replace('u', '').replace('U', '').strip()
            if amount_str:
                amount = float(amount_str)
                await handle_add_expense(update, context, amount, is_correction=False)
            else:
                await message.reply_text("❌ 格式错误：下发金额u（如：下发100u）")
        except:
            await message.reply_text("❌ 格式错误：下发金额u（如：下发100u）")
        return

    # ========== 14. 修正出款 下发-金额u ==========
    elif text.startswith('下发-') and 'u' in text.lower():
        try:
            amount_str = text.replace('下发-', '').replace('u', '').replace('U', '').strip()
            if amount_str:
                amount = float(amount_str)
                await handle_add_expense(update, context, amount, is_correction=True)
            else:
                await message.reply_text("❌ 格式错误：下发-金额u（如：下发-50u）")
        except:
            await message.reply_text("❌ 格式错误：下发-金额u（如：下发-50u）")
        return

    # ========== 15. AI 对话 ==========
    bot_username = context.bot.username
    is_at_bot = text.startswith(f"@{bot_username}") or f"@{bot_username}" in text

    if is_at_bot:
        question = text.replace(f"@{bot_username}", "").strip()
        if not question:
            return

        if not is_authorized(message.from_user.id):
            try:
                await context.bot.send_message(
                    chat_id=message.chat_id,
                    text="❌ AI 对话功能仅限管理员和操作员使用",
                    reply_to_message_id=message.message_id
                )
            except Exception as e:
                logger.info(f"[ERROR] 发送权限提示失败: {e}")
                await message.reply_text("❌ 无权限使用 AI 对话")
            return

        thinking_msg = await message.reply_text("🤔 思考中...")
        from handlers.ai_client import get_ai_client
        ai_client = get_ai_client()
        reply = await ai_client.chat_with_data(
            prompt=question,
            group_id=str(chat.id),
            user_id=message.from_user.id
        )
        if len(reply) > 4000:
            reply = reply[:4000] + "...\n\n(回复过长已截断)"
        await thinking_msg.edit_text(reply)
        return

async def send_bill_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """发送分页账单（真正分页）"""
    # 从上下文中获取分页参数
    group_id = context.user_data.get("bill_group_id")
    page = context.user_data.get("bill_page", 0)
    page_size = context.user_data.get("bill_page_size", PAGE_SIZE)
    bill_type = context.user_data.get("bill_type", "")
    title = context.user_data.get("bill_title", "账单")
    date_str = context.user_data.get("bill_date", "")
    session_id = context.user_data.get("bill_session_id")

    if not group_id:
        if update.callback_query:
            await update.callback_query.message.reply_text("❌ 查询参数丢失，请重新查询")
        else:
            await update.message.reply_text("❌ 查询参数丢失，请重新查询")
        return

    # 根据类型构建查询条件
    if bill_type == "date" and date_str:
        records, total = accounting_manager.get_records_page_by_condition(
            group_id, page, page_size, date=date_str
        )
    elif bill_type == "current" and session_id:
        records, total = accounting_manager.get_records_page_by_condition(
            group_id, page, page_size, session_id=session_id
        )
    else:
        # 总计或今日等，将所有记录视为一个整体（不加日期或session限制）
        records, total = accounting_manager.get_records_page_by_condition(
            group_id, page, page_size, date=None
        )

    total_pages = (total + page_size - 1) // page_size if total > 0 else 1

    # 分离入款、代付出款(fee_rate<0)和出款（仅当前页）
    income_records = [r for r in records if r['type'] == 'income' and r.get('fee_rate', 0) >= 0]
    daifu_records = [r for r in records if r['type'] == 'income' and r.get('fee_rate', 0) < 0]
    expense_records = [r for r in records if r['type'] == 'expense']

    # 开始构建消息（HTML 格式，和 format_bill_message 一致）
    if bill_type == "date":
        message = f"📅 <b>{title}</b> (第 {page+1}/{total_pages} 页)\n\n"
    else:
        message = f"📊 <b>{title}</b> (第 {page+1}/{total_pages} 页)\n\n"

    # ========== 入款记录（按备注分组） ==========
    if income_records:
        # 按备注分组
        categories = {}
        no_category_records = []
        for r in income_records:
            category = r.get('category', '') or ''
            if category:
                if category not in categories:
                    categories[category] = []
                categories[category].append(r)
            else:
                no_category_records.append(r)

        total_income_count = len(income_records)
        message += f"<blockquote>入款 {total_income_count} 笔</blockquote>\n"

        # 先显示无备注的记录
        if no_category_records:
            for r in no_category_records:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                fee_rate = r.get('fee_rate', 0)
                rate = r.get('rate', 0)
                fee_info = format_fee_info(fee_rate, rate)
                display_name = r.get('display_name', '未知用户')
                safe_op = safe_escape_markdown(display_name)
                user_id = r.get('user_id')
                mention = f' <a href="tg://user?id={user_id}">{safe_op}</a>' if user_id else f" {safe_op}"
                msg_id = r.get('message_id', 0)
                if group_id and msg_id:
                    chat_id_num = abs(int(group_id)) - 1000000000000
                    time_link = f'<a href="https://t.me/c/{chat_id_num}/{msg_id}">{time_str}</a>'
                else:
                    time_link = time_str
                amount_str = f"{r['amount']:+.2f}"
                message += f"  {time_link} {amount_str} {fee_info} = {r['amount_usdt']:.2f} USDT{mention}\n"
            message += "\n"

        # 再显示有备注的分组
        for category, group_records in categories.items():
            display_category = get_category_with_flag(category)
            message += f"\n<blockquote>{display_category} ({len(group_records)} 笔)</blockquote>\n"
            for r in group_records:
                dt = beijing_time(r['created_at'])
                time_str = dt.strftime('%m-%d %H:%M')
                fee_rate = r.get('fee_rate', 0)
                rate = r.get('rate', 0)
                fee_info = format_fee_info(fee_rate, rate)
                display_name = r.get('display_name', '未知用户')
                safe_op = safe_escape_markdown(display_name)
                user_id = r.get('user_id')
                mention = f' <a href="tg://user?id={user_id}">{safe_op}</a>' if user_id else f" {safe_op}"
                msg_id = r.get('message_id', 0)
                if group_id and msg_id:
                    chat_id_num = abs(int(group_id)) - 1000000000000
                    time_link = f'<a href="https://t.me/c/{chat_id_num}/{msg_id}">{time_str}</a>'
                else:
                    time_link = time_str
                amount_str = f"{r['amount']:+.2f}"
                message += f"  {time_link} {amount_str} {fee_info} = {r['amount_usdt']:.2f} USDT{mention}\n"
            # 显示该组小计
            group_total_cny = sum(r['amount'] for r in group_records)
            group_total_usdt = sum(r['amount_usdt'] for r in group_records)
            message += f"  小计：{group_total_cny:.2f} = {group_total_usdt:.2f} USDT\n\n"
    else:
        message += "入款 0 笔\n\n"

    # ========== 代付出款记录（fee_rate<0）==========
    if daifu_records:
        message += f"<blockquote>代付出款 {len(daifu_records)} 笔</blockquote>\n"
        for r in daifu_records:
            dt = beijing_time(r['created_at'])
            time_str = dt.strftime('%m-%d %H:%M')
            fee_rate = r.get('fee_rate', 0)
            rate = r.get('rate', 0)
            fee_info = format_fee_info(fee_rate, rate)
            display_name = r.get('display_name', '未知用户')
            safe_op = safe_escape_markdown(display_name)
            user_id = r.get('user_id')
            mention = f' <a href="tg://user?id={user_id}">{safe_op}</a>' if user_id else f" {safe_op}"
            msg_id = r.get('message_id', 0)
            if group_id and msg_id:
                chat_id_num = abs(int(group_id)) - 1000000000000
                time_link = f'<a href="https://t.me/c/{chat_id_num}/{msg_id}">{time_str}</a>'
            else:
                time_link = time_str
            amount_str = f"{r['amount']:+.2f}"
            message += f"  {time_link} {amount_str} {fee_info} = {r['amount_usdt']:.2f} USDT{mention}\n"
        message += "\n"

    # ========== 出款记录 ==========
    if expense_records:
        message += f"<blockquote>出款 {len(expense_records)} 笔</blockquote>\n"
        for r in expense_records:
            dt = beijing_time(r['created_at'])
            time_str = dt.strftime('%m-%d %H:%M')
            amount_usdt = r['amount_usdt']
            display_name = r.get('display_name', '未知用户')
            safe_op = safe_escape_markdown(display_name)
            user_id = r.get('user_id')
            mention = f' <a href="tg://user?id={user_id}">{safe_op}</a>' if user_id else f" {safe_op}"
            msg_id = r.get('message_id', 0)
            if group_id and msg_id:
                chat_id_num = abs(int(group_id)) - 1000000000000
                time_link = f'<a href="https://t.me/c/{chat_id_num}/{msg_id}">{time_str}</a>'
            else:
                time_link = time_str
            message += f"  {time_link} {amount_usdt:.2f} USDT{mention}\n"
        message += "\n"
    else:
        message += "出款 0 笔\n\n"

    # ========== 统计信息（和 format_bill_message 一致）==========
    stats = context.user_data.get("bill_stats", {})
    fee_rate = stats.get('fee_rate', 0)
    exchange_rate = stats.get('exchange_rate', 1)
    per_transaction_fee = stats.get('per_transaction_fee', 0)
    total_income_cny = stats.get('income_total', 0)
    total_income_usdt = stats.get('income_usdt', 0)
    daifu_total_cny = stats.get('daifu_total', 0)
    daifu_usdt = stats.get('daifu_usdt', 0)
    daifu_count = stats.get('daifu_count', 0)
    total_expense_usdt = stats.get('expense_usdt', 0)
    pending_usdt = stats.get('pending_usdt', total_income_usdt + daifu_usdt - total_expense_usdt)

    message += f"费率：{fee_rate}%\n"
    message += f"汇率：{exchange_rate}\n"
    message += f"单笔费用：{per_transaction_fee} 元\n\n"
    message += f"总入款：{total_income_cny:.2f} = {total_income_usdt:.2f} USDT\n"
    if daifu_count > 0:
        message += f"总出款：{daifu_total_cny:.2f} = {daifu_usdt:.2f} USDT\n"
    message += f"已下发：{total_expense_usdt:.2f} USDT\n"
    if title == "总计账单":
        message += f"总待出款：{pending_usdt:.2f} USDT"
    else:
        message += f"待下发：{pending_usdt:.2f} USDT"

    # 分页按钮
    keyboard = []
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ 上一页", callback_data="bill_page_prev"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("下一页 ➡️", callback_data="bill_page_next"))
    if nav_buttons:
        keyboard.append(nav_buttons)
    keyboard.append([InlineKeyboardButton("❌ 关闭", callback_data="bill_close")])

    # 编辑或发送消息
    if update.callback_query:
        await update.callback_query.edit_message_text(
            message,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="HTML",
            disable_web_page_preview=True
        )
    else:
        await update.message.reply_text(
            message,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="HTML",
            disable_web_page_preview=True
        )

async def handle_bill_pagination(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理账单分页按钮"""
    query = update.callback_query
    await query.answer()
    data = query.data
    current_page = context.user_data.get("bill_page", 0)
    if data == "bill_page_prev":
        context.user_data["bill_page"] = max(0, current_page - 1)
    elif data == "bill_page_next":
        context.user_data["bill_page"] = current_page + 1
    elif data == "bill_close":
        # 清除所有账单相关数据
        keys = ["bill_records", "bill_stats", "bill_date", "bill_page", "bill_type", "bill_title",
                "bill_group_id", "bill_session_id", "bill_page_size"]
        for k in keys:
            context.user_data.pop(k, None)
        await query.message.delete()
        return
    await send_bill_page(update, context)

async def handle_export_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """导出账单 - 先选择年份"""
    chat = update.effective_chat
    user = update.effective_user

    # 🔥 添加权限检查（临时操作人可用）
    if not is_authorized(user.id, require_full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员或操作员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)
    context.user_data["export_group_id"] = group_id
    context.user_data["export_group_name"] = chat.title or chat.first_name or "群组"

    # 获取所有有记录的年份
    dates = accounting_manager.get_available_dates(group_id)
    years = set()
    for d in dates:
        year = d.split('-')[0]
        years.add(year)

    if not years:
        await update.message.reply_text("📭 暂无账单记录可导出")
        return

    years = sorted(list(years), reverse=True)
    context.user_data["export_years"] = years

    keyboard = []
    row = []
    for i, year in enumerate(years):
        row.append(InlineKeyboardButton(f"{year}年", callback_data=f"export_year_{year}"))
        if len(row) == 3:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="export_cancel")])

    await update.message.reply_text(
        "📅 请选择要导出的年份：\n\n"
        "选择后可以选择具体月份或导出整年",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )

async def handle_export_year_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理导出年份选择"""
    query = update.callback_query
    user = query.from_user  # callback query 的用户应该从 query.from_user 获取
    if not user:
        user = update.effective_user

    # 🔥 添加权限检查
    if not is_authorized(user.id, require_full_access=False):
        await query.answer("❌ 无权限", show_alert=True)
        return

    await query.answer()

    year = int(query.data.replace("export_year_", ""))
    group_id = context.user_data.get("export_group_id")

    # 获取该年份有记录的月份
    dates = accounting_manager.get_available_dates(group_id)
    months = set()
    for d in dates:
        y, m, _ = d.split('-')
        if int(y) == year:
            months.add(int(m))

    months = sorted(list(months))
    context.user_data["export_year"] = year
    context.user_data["export_months"] = months

    # 显示选项：导出整年 或 选择月份
    keyboard = []
    keyboard.append([InlineKeyboardButton("📅 导出全年", callback_data=f"export_full_year_{year}")])

    row = []
    for i, month in enumerate(months):
        row.append(InlineKeyboardButton(f"{month}月", callback_data=f"export_month_{year}_{month}"))
        if len(row) == 4:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    keyboard.append([InlineKeyboardButton("◀️ 返回", callback_data="export_back_to_years")])
    keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="export_cancel")])

    await query.message.edit_text(
        f"📅 {year}年 - 选择导出范围：\n\n"
        f"• 点击「导出全年」导出该年所有账单\n"
        f"• 或选择具体月份导出该月账单",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )

async def send_export_days_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """发送导出日期选择页面"""
    query = update.callback_query
    days = context.user_data.get("export_days", [])
    page = context.user_data.get("export_days_page", 0)
    year = context.user_data.get("export_selected_year")
    month = context.user_data.get("export_selected_month")

    if not days:
        await query.message.edit_text(f"📭 {year}年{month}月 没有账单记录")
        return

    page_size = 10  # 每页显示10天
    total_pages = (len(days) + page_size - 1) // page_size
    start = page * page_size
    end = min(start + page_size, len(days))
    page_days = days[start:end]

    # 构建日期按钮
    keyboard = []
    row = []
    for i, day in enumerate(page_days):
        row.append(InlineKeyboardButton(f"{day}日", callback_data=f"export_day_{year}_{month}_{day}"))
        if len(row) == 5:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    # 分页按钮
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ 上一页", callback_data="export_days_prev"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("下一页 ➡️", callback_data="export_days_next"))
    if nav_buttons:
        keyboard.append(nav_buttons)

    # 添加选项
    keyboard.append([InlineKeyboardButton("📅 导出整月", callback_data=f"export_full_month_{year}_{month}")])
    keyboard.append([InlineKeyboardButton("◀️ 返回月份", callback_data="export_back_to_months")])
    keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="export_cancel")])

    await query.message.edit_text(
        f"📅 {year}年{month}月 - 请选择要导出的日期：\n第 {page+1}/{total_pages} 页\n\n"
        f"💡 提示：\n"
        f"• 点击具体日期可导出该日账单\n"
        f"• 点击「导出整月」可导出整个月账单",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )

async def handle_export_day_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理导出具体日期的选择"""
    query = update.callback_query
    user = query.from_user
    if not user:
        user = update.effective_user

    # 权限检查
    if not is_authorized(user.id, require_full_access=False):
        await query.answer("❌ 无权限", show_alert=True)
        return

    await query.answer()

    data = query.data

    if data.startswith("export_day_"):
        parts = data.split("_")
        year = int(parts[2])
        month = int(parts[3])
        day = int(parts[4])
        date_str = f"{year}-{month:02d}-{day:02d}"
        await generate_and_send_export(update, context, date_str, date_str, f"{year}年{month}月{day}日")
        return

    elif data.startswith("export_full_month_"):
        parts = data.split("_")
        year = int(parts[3])
        month = int(parts[4])
        start_date = f"{year}-{month:02d}-01"
        # 计算月份最后一天
        if month == 12:
            end_date = f"{year}-12-31"
        else:
            end_date = f"{year}-{month+1:02d}-01"
            end_date = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        await generate_and_send_export(update, context, start_date, end_date, f"{year}年{month}月")
        return

    elif data == "export_days_prev":
        page = context.user_data.get("export_days_page", 0)
        context.user_data["export_days_page"] = max(0, page - 1)
        await send_export_days_page(update, context)
        return

    elif data == "export_days_next":
        page = context.user_data.get("export_days_page", 0)
        context.user_data["export_days_page"] = page + 1
        await send_export_days_page(update, context)
        return

    elif data == "export_back_to_months":
        # 返回月份选择
        year = context.user_data.get("export_selected_year")
        group_id = context.user_data.get("export_group_id")

        dates = accounting_manager.get_available_dates(group_id)
        months = set()
        for d in dates:
            y, m, _ = d.split('-')
            if int(y) == year:
                months.add(int(m))

        months = sorted(list(months))
        context.user_data["export_months"] = months

        keyboard = []
        keyboard.append([InlineKeyboardButton("📅 导出全年", callback_data=f"export_full_year_{year}")])

        row = []
        for i, month in enumerate(months):
            row.append(InlineKeyboardButton(f"{month}月", callback_data=f"export_month_{year}_{month}"))
            if len(row) == 4:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

        keyboard.append([InlineKeyboardButton("◀️ 返回", callback_data="export_back_to_years")])
        keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="export_cancel")])

        await query.message.edit_text(
            f"📅 {year}年 - 选择导出范围：\n\n"
            f"• 点击「导出全年」导出该年所有账单\n"
            f"• 点击月份可查看该月具体日期",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return

async def handle_export_month_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理导出月份选择"""
    query = update.callback_query
    user = query.from_user
    if not user:
        user = update.effective_user

    # 🔥 添加权限检查
    if not is_authorized(user.id, require_full_access=False):
        await query.answer("❌ 无权限", show_alert=True)
        return

    await query.answer()

    data = query.data

    if data.startswith("export_full_year_"):
        year = int(data.replace("export_full_year_", ""))
        start_date = f"{year}-01-01"
        end_date = f"{year}-12-31"
        await generate_and_send_export(update, context, start_date, end_date, f"{year}年全年")
        return

    elif data.startswith("export_month_"):
        parts = data.split("_")
        year = int(parts[2])
        month = int(parts[3])

        # 保存选择的年份和月份
        context.user_data["export_selected_year"] = year
        context.user_data["export_selected_month"] = month

        # 获取该月份有记录的具体日期
        group_id = context.user_data.get("export_group_id")
        records = accounting_manager.get_total_records(group_id)
        days = set()
        for r in records:
            if r.get('date'):
                y, m, d = r['date'].split('-')
                if int(y) == year and int(m) == month:
                    days.add(int(d))

        if not days:
            await query.message.edit_text(f"📭 {year}年{month}月 没有账单记录")
            return

        days = sorted(list(days))
        context.user_data["export_days"] = days
        context.user_data["export_days_page"] = 0

        # 显示日期选择页面
        await send_export_days_page(update, context)
        return

    elif data == "export_back_to_years":
        years = context.user_data.get("export_years", [])
        keyboard = []
        row = []
        for i, year in enumerate(years):
            row.append(InlineKeyboardButton(f"{year}年", callback_data=f"export_year_{year}"))
            if len(row) == 3:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        keyboard.append([InlineKeyboardButton("❌ 取消", callback_data="export_cancel")])

        await query.message.edit_text(
            "📅 请选择要导出的年份：",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return

    elif data == "export_cancel":
        await query.message.edit_text("✅ 已取消导出操作")
        # 清理上下文
        context.user_data.pop("export_group_id", None)
        context.user_data.pop("export_group_name", None)
        context.user_data.pop("export_years", None)
        context.user_data.pop("export_year", None)
        context.user_data.pop("export_months", None)
        context.user_data.pop("export_selected_year", None)
        context.user_data.pop("export_selected_month", None)
        context.user_data.pop("export_days", None)
        context.user_data.pop("export_days_page", None)
        return

async def generate_and_send_export(update: Update, context: ContextTypes.DEFAULT_TYPE, 
                                    start_date: str, end_date: str, title: str):
    """生成并发送导出文件"""
    query = update.callback_query
    # 🔥 确保正确获取用户
    user = query.from_user
    if not user:
        user = update.effective_user

    # 🔥 添加权限检查
    if not is_authorized(user.id, require_full_access=False):
        await query.answer("❌ 无权限", show_alert=True)
        return

    group_id = context.user_data.get("export_group_id")
    group_name = context.user_data.get("export_group_name", "群组")

    # 🔥 添加调试日志
    logger.debug(f"[DEBUG] 导出查询 - group_id: {group_id}")
    logger.debug(f"[DEBUG] 导出查询 - start_date: {start_date}, end_date: {end_date}")

    # 获取所有记录（不加日期限制）看看有什么数据
    all_records = accounting_manager.get_total_records(group_id)
    logger.debug(f"[DEBUG] 数据库总记录数: {len(all_records)}")
    if all_records:
        dates_in_db = set(r.get('date') for r in all_records)
        logger.debug(f"[DEBUG] 数据库中的日期: {sorted(dates_in_db)}")

    # 发送处理中提示
    await query.message.edit_text(f"📊 正在生成 {title} 账单导出文件，请稍候...")

    # 获取记录
    records = accounting_manager.get_records_by_date_range(group_id, start_date, end_date)

    if not records:
        await query.message.edit_text(f"📭 {title} 暂无账单记录")
        return

    # 生成 HTML
    html_content = generate_export_html(records, group_name, start_date, end_date)

    # 保存为临时文件
    import tempfile
    import os

    with tempfile.NamedTemporaryFile(mode='w', suffix='.html', encoding='utf-8', delete=False) as f:
        f.write(html_content)
        temp_path = f.name

    # 发送文件（合并提示信息到 caption）
    try:
        with open(temp_path, 'rb') as f:
            await query.message.reply_document(
                document=f,
                filename=f"账单_{group_name}_{start_date}_至_{end_date}.html",
                caption=f"✅ 账单已导出！\n\n"
                        f"📊 {title} 账单导出\n"
                        f"📅 日期范围：{start_date} 至 {end_date}\n"
                        f"📝 共 {len(records)} 条记录\n\n"
                        f"💡 **提示：**\n"
                        f"• 点击文件即可在浏览器中查看\n"
                        f"• 支持手机和电脑查看\n"
                        f"• 可保存为网页文件或打印为PDF"
            )
        # 删除单独的 reply_text 调用
    except Exception as e:
        logger.error(f"发送导出文件失败: {e}")
        await query.message.reply_text(f"❌ 导出失败：{str(e)}")
    finally:
        # 删除临时文件
        try:
            os.unlink(temp_path)
        except:
            pass

    # 清理上下文
    context.user_data.pop("export_group_id", None)
    context.user_data.pop("export_group_name", None)
    context.user_data.pop("export_years", None)
    context.user_data.pop("export_year", None)
    context.user_data.pop("export_months", None)
    context.user_data.pop("export_selected_year", None)
    context.user_data.pop("export_selected_month", None)
    context.user_data.pop("export_days", None)
    context.user_data.pop("export_days_page", None)

async def handle_calculator(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理计算器功能（只识别完整的计算表达式，不匹配时静默处理）"""
    chat = update.effective_chat
    if chat.type not in ['group', 'supergroup']:
        return

    text = update.message.text.strip()

    # 🔥 添加调试
    logger.info(f"[计算器] 收到消息: '{text}'")

    # 将中文符号替换为英文符号
    text = text.replace('（', '(').replace('）', ')')
    logger.info(f"[计算器] 替换后: '{text}'")

    # 🔥 排除记账命令和其他功能命令
    exclude_prefixes = [
        '设置手续费', '设置汇率', '设置单笔费用', '结束账单', 
        '今日总', '总', '当前账单', '查询账单', '清理账单', 
        '清空账单', '清理总账单', '清空总账单', '清空所有账单', 
        '下发', '添加规则', '设置规则', '删除规则', '规则列表', '所有规则',
        '添加操作人', '删除操作人', '查看配置', '导出账单', '移除上一笔', '删除上一笔',
        '撤销账单',
        '发送',  # ← 添加这个，防止规则查询被计算器误判
    ]

    for prefix in exclude_prefixes:
        if text.startswith(prefix):
            logger.info(f"[计算器] 被前缀 '{prefix}' 拦截")
            return

    logger.info(f"[计算器] 通过前缀检查")

    # 🔥 不以 + 或 - 开头（这些是记账命令）
    if text.startswith('+') or text.startswith('-'):
        return
    logger.info(f"[计算器] 通过记账命令检查")

    # 🔥 只识别完整的计算表达式
    # 规则：必须以数字或 ( 开头，且必须包含运算符
    def is_valid_expression(expr: str) -> bool:
        logger.info(f"[计算器] is_valid_expression 检查: '{expr}'")
        expr = expr.replace(' ', '')
        if not expr:
            return False

        # 必须以数字、小数点、(、-、+ 或函数名开头
        valid_starts = ('0', '1', '2', '3', '4', '5', '6', '7', '8', '9', 
                       '(', '-', '+', '.',
                       'sqrt', 'sin', 'cos', 'tan', 'log', 'abs', 'round', 
                       'floor', 'ceil', 'pi', 'e')
        if not any(expr.startswith(s) for s in valid_starts):
            return False

        # 必须以数字、) 结尾
        if not (expr[-1].isdigit() or expr[-1] == ')'):
            return False

        # 必须包含运算符（+ - * / % ^）或纯函数调用
        operators = ['+', '-', '*', '/', '%', '^']
        has_operator = any(op in expr for op in operators)

        # 或者包含数学函数
        math_functions = ['sqrt', 'sin', 'cos', 'tan', 'log', 'abs', 'round', 'floor', 'ceil']
        has_function = any(fn in expr for fn in math_functions)

        if not has_operator and not has_function:
            if expr.replace('.', '').replace('-', '').isdigit():
                return False
        return True

    if not is_valid_expression(text):
        logger.info(f"[计算器] is_valid_expression 返回 False")
        return  # 🔥 静默处理，不做任何提示
    logger.info(f"[计算器] is_valid_expression 返回 True，开始计算")

    # 简单算式：如 100+200
    simple_pattern = r'^(-?\d+(?:\.\d+)?)\s*([+\-*/%])\s*(-?\d+(?:\.\d+)?)$'
    simple_match = re.match(simple_pattern, text)

    if simple_match:
        # 简单计算直接处理
        a, op, b = simple_match.groups()
        a_num = float(a)
        b_num = float(b)

        try:
            if op == '+':
                result = a_num + b_num
            elif op == '-':
                result = a_num - b_num
            elif op == '*':
                result = a_num * b_num
            elif op == '/':
                if b_num == 0:
                    return  # 🔥 除零错误也静默处理
                result = a_num / b_num
            elif op == '%':
                result = a_num % b_num
            else:
                return  # 🔥 不支持的运算符静默处理

            result_str = str(int(result)) if result.is_integer() else f"{result:.2f}"
            await update.message.reply_text(f"🧮 {a}{op}{b} = {result_str}")
            return
        except Exception:
            return  # 🔥 计算错误静默处理

    # 复杂计算
    try:
        result = Calculator.safe_eval(text)

        if result is not None:
            result_str = Calculator.format_result(result)
            await update.message.reply_text(f"🧮 {text} = {result_str}")
        # 🔥 如果计算结果为 None，静默处理
    except Exception:
        # 🔥 任何异常都静默处理
        pass


async def handle_user_info_tracking(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """追踪用户信息变更"""
    chat = update.effective_chat
    user = update.effective_user

    if not user or chat.type not in ['group', 'supergroup']:
        return

    group_id = str(chat.id)
    username = user.username
    first_name = user.first_name
    last_name = user.last_name or ""

    has_change, old_name, new_name, change_type = accounting_manager.update_user_info(
        group_id, user.id, username, first_name, last_name
    )

    if has_change:
        if change_type:
            await update.message.reply_text(
                f"🚨🚨 **用户信息变更提醒**\n\n"
                f"用户 {old_name}\n"
                f"已更新{change_type}为：\n"
                f"{new_name}",
                parse_mode='Markdown'
            )
        else:
            await update.message.reply_text(
                f"🚨🚨 **用户信息变更提醒**\n\n"
                f"用户 {old_name} → {new_name}",
                parse_mode='Markdown'
            )

async def welcome_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理新成员加入事件"""
    # 获取 chat_member 更新
    chat_member = update.chat_member

    if not chat_member:
        logger.warning("没有 chat_member 数据")
        return

    # 获取新旧状态
    old_status = chat_member.old_chat_member.status if chat_member.old_chat_member else None
    new_status = chat_member.new_chat_member.status if chat_member.new_chat_member else None

    logger.debug(f"群组: {chat_member.chat.title}")
    logger.debug(f"旧状态: {old_status}")
    logger.debug(f"新状态: {new_status}")

    # 检测成员加入（从 left/kicked/restricted 变为 member）
    if new_status == 'member' and old_status in ['left', 'kicked', 'restricted']:
        logger.info("检测到新成员加入！")

        user = chat_member.new_chat_member.user
        chat = chat_member.chat

        # 获取用户信息
        first_name = user.first_name or ""
        username = user.username

        # 构建欢迎语
        if username:
            welcome_text = f"{first_name} @{username}\n欢迎加入本群"
        else:
            welcome_text = f"{first_name}\n欢迎加入本群"

        # 发送欢迎消息
        try:
            await context.bot.send_message(chat_id=chat.id, text=welcome_text)
            logger.info(f"欢迎消息已发送: {welcome_text}")
        except Exception as e:
            logger.error(f"发送欢迎消息失败: {e}")

    # 检测成员离开（从 member 变为 left/kicked）
    elif old_status == 'member' and new_status in ['left', 'kicked']:
        logger.info("检测到成员离开")
        user = chat_member.new_chat_member.user
        logger.info(f"离开的用户: {user.first_name}")

# ==================== 群组成员变化监听器（服务消息方式）====================

async def handle_group_service_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    处理群组的服务消息（成员加入/退出）
    这种方式更可靠，因为 Telegram 会在群组中发送服务消息
    """
    message = update.effective_message

    if not message:
        return

    chat = message.chat
    if chat.type not in ['group', 'supergroup']:
        return

    group_id = str(chat.id)

    # ========== 检测新成员加入 ==========
    if message.new_chat_members:
        for new_member in message.new_chat_members:
            # 跳过机器人自己
            if new_member.id == context.bot.id:
                logger.info(f"机器人加入群组 {chat.title}，跳过欢迎消息")
                continue

            user_name = new_member.full_name
            username = f"@{new_member.username}" if new_member.username else ""

            # 构建欢迎消息
            welcome_message = f"{user_name} {username}\n欢迎进入本群组"

            try:
                await message.reply_text(welcome_message)
                logger.info(f"已发送欢迎消息给 {user_name} (群组: {chat.title})")
            except Exception as e:
                logger.error(f"发送欢迎消息失败: {e}")

            # 更新用户信息到数据库
            try:
                if accounting_manager:
                    accounting_manager.update_user_info(
                        group_id,
                        new_member.id,
                        new_member.username or "",
                        new_member.first_name or "",
                        new_member.last_name or ""
                    )
            except Exception as e:
                logger.error(f"更新用户信息失败: {e}")

        return

    # ========== 检测成员退出 ==========
    if message.left_chat_member:
        left_member = message.left_chat_member

        # 跳过机器人自己
        if left_member.id == context.bot.id:
            logger.info(f"机器人退出群组 {chat.title}，跳过告别消息")
            return

        user_name = left_member.full_name
        username = f"@{left_member.username}" if left_member.username else ""

        # 构建退出消息
        leave_message = f"{user_name} {username}\n退出了本群组"

        try:
            await message.reply_text(leave_message)
            logger.info(f"已发送退出消息 (用户: {user_name}, 群组: {chat.title})")
        except Exception as e:
            logger.error(f"发送退出消息失败: {e}")

        return


def get_service_message_handler():
    """
    获取服务消息处理器，用于 main.py 中注册
    """
    from telegram.ext import MessageHandler, filters
    # 监听新成员加入和成员退出的事件
    return MessageHandler(
        filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER,
        handle_group_service_message
    )

def generate_beautiful_bill_html(stats: Dict, records: List[Dict], title: str = "当前账单") -> str:
    """
    生成美化版 HTML 账单
    """
    from datetime import datetime

    # 分离入款、代付出款(fee_rate<0)和出款
    income_records = [r for r in records if r['type'] == 'income' and r.get('fee_rate', 0) >= 0]
    daifu_records = [r for r in records if r['type'] == 'income' and r.get('fee_rate', 0) < 0]
    expense_records = [r for r in records if r['type'] == 'expense']

    # 按备注分组（仅正常入款）
    categories = {}
    no_category_records = []
    for r in income_records:
        category = r.get('category', '') or ''
        if category:
            if category not in categories:
                categories[category] = []
            categories[category].append(r)
        else:
            no_category_records.append(r)

    # 统计数据
    fee_rate = stats.get('fee_rate', 0)
    exchange_rate = stats.get('exchange_rate', 1)
    per_transaction_fee = stats.get('per_transaction_fee', 0)
    total_income_cny = stats.get('income_total', 0)
    total_income_usdt = stats.get('income_usdt', 0)
    total_daifu_cny = stats.get('daifu_total', 0)
    total_daifu_usdt = stats.get('daifu_usdt', 0)
    total_daifu_count = stats.get('daifu_count', 0)
    total_expense_usdt = stats.get('expense_usdt', 0)
    pending_usdt = stats.get('pending_usdt', total_income_usdt + total_daifu_usdt - total_expense_usdt)

    now = datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')

    def get_flag(cat):
        if not cat:
            return ''
        cat_lower = cat.lower().strip()
        if cat_lower in COUNTRY_FLAGS:
            return COUNTRY_FLAGS[cat_lower]
        for country, flag in COUNTRY_FLAGS.items():
            if country in cat_lower or cat_lower in country:
                return flag
        return ''

    def fmt(num, decimals=2):
        if num == int(num):
            return str(int(num))
        return f"{num:.{decimals}f}"

    # ========== 生成总体入款记录表格 ==========
    income_rows = ""
    for r in income_records:
        dt = beijing_time(r['created_at'])
        date_str = dt.strftime('%Y-%m-%d')
        time_str = dt.strftime('%H:%M')
        cat = r.get('category', '') or ''
        flag = get_flag(cat)
        cat_display = f"{flag} {cat}" if flag else (cat or '无')
        fr = r.get('fee_rate', 0)
        rate = r.get('rate', 0)
        per_fee = r.get('per_transaction_fee', 0)
        fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
        rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
        per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
        operator = r.get('display_name', r.get('username', '未知'))
        income_rows += f"""
        <tr>
            <td>{date_str} {time_str}</td>
            <td class="income-amount">+{fmt(r['amount'])}</td>
            <td>{fee_display}</td>
            <td>{rate_display}</td>
            <td>{per_fee_display}</td>
            <td class="usdt-amount">{fmt(r['amount_usdt'])} USDT</td>
            <td>{cat_display}</td>
            <td>{operator}</td>
        </tr>"""

    # ========== 生成总体代付出款记录表格（fee_rate<0）==========
    daifu_rows = ""
    for r in daifu_records:
        dt = beijing_time(r['created_at'])
        date_str = dt.strftime('%Y-%m-%d')
        time_str = dt.strftime('%H:%M')
        cat = r.get('category', '') or ''
        flag = get_flag(cat)
        cat_display = f"{flag} {cat}" if flag else (cat or '无')
        fr = r.get('fee_rate', 0)
        rate = r.get('rate', 0)
        per_fee = r.get('per_transaction_fee', 0)
        fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
        rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
        per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
        operator = r.get('display_name', r.get('username', '未知'))
        daifu_rows += f"""
        <tr>
            <td>{date_str} {time_str}</td>
            <td class="expense-amount">-{fmt(r['amount'])}</td>
            <td>{fee_display}</td>
            <td>{rate_display}</td>
            <td>{per_fee_display}</td>
            <td style="color:#8b5cf6;font-weight:600;">{fmt(r['amount_usdt'])} USDT</td>
            <td>{cat_display}</td>
            <td>{operator}</td>
        </tr>"""

    # ========== 生成总体出款记录表格 ==========
    expense_rows = ""
    for r in expense_records:
        dt = beijing_time(r['created_at'])
        date_str = dt.strftime('%Y-%m-%d')
        time_str = dt.strftime('%H:%M')
        operator = r.get('display_name', r.get('username', '未知'))
        expense_rows += f"""
        <tr>
            <td>{date_str} {time_str}</td>
            <td class="expense-amount">-{fmt(r['amount_usdt'])} USDT</td>
            <td>{operator}</td>
        </tr>"""

    # ========== 按操作人分组（分离代付） ==========
    operator_income = {}
    for r in income_records:
        operator = r.get('display_name', r.get('username', '未知'))
        user_id = r.get('user_id', 0)
        key = f"op_{user_id}_{hash(operator) % 10000}"
        if key not in operator_income:
            operator_income[key] = {
                'name': operator,
                'user_id': user_id,
                'records': [],
                'total_cny': 0.0,
                'total_usdt': 0.0,
            }
        operator_income[key]['records'].append(r)
        operator_income[key]['total_cny'] += r['amount']
        operator_income[key]['total_usdt'] += r['amount_usdt']

    operator_daifu = {}
    for r in daifu_records:
        operator = r.get('display_name', r.get('username', '未知'))
        user_id = r.get('user_id', 0)
        key = f"op_{user_id}_{hash(operator) % 10000}"
        if key not in operator_daifu:
            operator_daifu[key] = {
                'name': operator,
                'user_id': user_id,
                'records': [],
                'total_cny': 0.0,
                'total_usdt': 0.0,
            }
        operator_daifu[key]['records'].append(r)
        operator_daifu[key]['total_cny'] += r['amount']
        operator_daifu[key]['total_usdt'] += r['amount_usdt']

    operator_expense = {}
    for r in expense_records:
        operator = r.get('display_name', r.get('username', '未知'))
        user_id = r.get('user_id', 0)
        key = f"op_{user_id}_{hash(operator) % 10000}"
        if key not in operator_expense:
            operator_expense[key] = {
                'name': operator,
                'user_id': user_id,
                'records': [],
                'total_usdt': 0.0,
            }
        operator_expense[key]['records'].append(r)
        operator_expense[key]['total_usdt'] += r['amount_usdt']

    # ========== 生成每个操作人的可折叠记录 ==========
    operator_sections = ""
    all_operator_keys = set(list(operator_income.keys()) + list(operator_daifu.keys()) + list(operator_expense.keys()))

    if all_operator_keys:
        for idx, key in enumerate(sorted(all_operator_keys, key=lambda k: operator_income.get(k, {}).get('total_cny', 0), reverse=True)):
            safe_key = key.replace('.', '_').replace('-', '_')
            op_income = operator_income.get(key, {})
            op_daifu = operator_daifu.get(key, {})
            op_expense = operator_expense.get(key, {})

            name = op_income.get('name') or op_daifu.get('name') or op_expense.get('name', '未知')
            income_count = len(op_income.get('records', []))
            income_cny = op_income.get('total_cny', 0)
            income_usdt = op_income.get('total_usdt', 0)
            daifu_count = len(op_daifu.get('records', []))
            daifu_cny = op_daifu.get('total_cny', 0)
            daifu_usdt = op_daifu.get('total_usdt', 0)
            expense_count = len(op_expense.get('records', []))
            expense_usdt = op_expense.get('total_usdt', 0)

            # 头部拼接
            header_parts = [f"👤 {name}"]
            if income_count:
                header_parts.append(f"入款{income_count}笔 {fmt(income_cny)}元 ≈ {fmt(income_usdt)}USDT")
            if daifu_count:
                header_parts.append(f"代付{daifu_count}笔 {fmt(daifu_cny)}元 ≈ {fmt(daifu_usdt)}USDT")
            if expense_count:
                header_parts.append(f"出款{expense_count}笔 {fmt(expense_usdt)}USDT")
            header_text = " · ".join(header_parts)

            operator_sections += f"""
        <div class="card operator-card">
            <div class="operator-header" onclick="toggleSection('op_{safe_key}')">
                <span>{header_text}</span>
                <span class="toggle-icon" id="icon_op_{safe_key}">▼</span>
            </div>
            <div class="operator-content" id="op_{safe_key}">
"""
            if op_income.get('records'):
                operator_sections += f"""
                <div style="margin-bottom:12px;">
                    <div class="section-label">📈 入款明细（{income_count}笔）</div>
                    <div class="table-responsive">
                        <table>
                            <thead>
                                <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th></tr>
                            </thead>
                            <tbody>
"""
                for r in op_income['records']:
                    dt = beijing_time(r['created_at'])
                    date_str = dt.strftime('%Y-%m-%d')
                    time_str = dt.strftime('%H:%M')
                    cat = r.get('category', '') or ''
                    flag = get_flag(cat)
                    cat_display = f"{flag} {cat}" if flag else (cat or '无')
                    fr = r.get('fee_rate', 0)
                    rate = r.get('rate', 0)
                    per_fee = r.get('per_transaction_fee', 0)
                    fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
                    rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
                    per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                    operator_sections += f"""
                                <tr>
                                    <td>{date_str} {time_str}</td>
                                    <td class="income-amount">+{fmt(r['amount'])}</td>
                                    <td>{fee_display}</td>
                                    <td>{rate_display}</td>
                                    <td>{per_fee_display}</td>
                                    <td class="usdt-amount">{fmt(r['amount_usdt'])} USDT</td>
                                    <td>{cat_display}</td>
                                </tr>"""
                operator_sections += """
                            </tbody>
                        </table>
                    </div>
                </div>
"""
            if op_daifu.get('records'):
                operator_sections += f"""
                <div style="margin-bottom:12px;">
                    <div class="section-label" style="background:linear-gradient(135deg,#8b5cf6,#6d28d9);color:white;">📤 代付明细（{daifu_count}笔）</div>
                    <div class="table-responsive">
                        <table>
                            <thead>
                                <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th></tr>
                            </thead>
                            <tbody>
"""
                for r in op_daifu['records']:
                    dt = beijing_time(r['created_at'])
                    date_str = dt.strftime('%Y-%m-%d')
                    time_str = dt.strftime('%H:%M')
                    cat = r.get('category', '') or ''
                    flag = get_flag(cat)
                    cat_display = f"{flag} {cat}" if flag else (cat or '无')
                    fr = r.get('fee_rate', 0)
                    rate = r.get('rate', 0)
                    per_fee = r.get('per_transaction_fee', 0)
                    fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
                    rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
                    per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                    operator_sections += f"""
                                <tr>
                                    <td>{date_str} {time_str}</td>
                                    <td class="expense-amount">-{fmt(r['amount'])}</td>
                                    <td>{fee_display}</td>
                                    <td>{rate_display}</td>
                                    <td>{per_fee_display}</td>
                                    <td style="color:#8b5cf6;font-weight:600;">{fmt(r['amount_usdt'])} USDT</td>
                                    <td>{cat_display}</td>
                                </tr>"""
                operator_sections += """
                            </tbody>
                        </table>
                    </div>
                </div>
"""
            if op_expense.get('records'):
                operator_sections += f"""
                <div>
                    <div class="section-label">📉 出款明细（{expense_count}笔）</div>
                    <div class="table-responsive">
                        <table>
                            <thead>
                                <tr><th>日期时间</th><th>金额(USDT)</th></tr>
                            </thead>
                            <tbody>
"""
                for r in op_expense['records']:
                    dt = beijing_time(r['created_at'])
                    date_str = dt.strftime('%Y-%m-%d')
                    time_str = dt.strftime('%H:%M')
                    operator_sections += f"""
                                <tr>
                                    <td>{date_str} {time_str}</td>
                                    <td class="expense-amount">-{fmt(r['amount_usdt'])} USDT</td>
                                </tr>"""
                operator_sections += """
                            </tbody>
                        </table>
                    </div>
                </div>
"""
            operator_sections += """
            </div>
        </div>
"""

    # 分组统计 - 可折叠版（显示汇总+详细记录）
    category_section = ""
    if categories:
        category_section = """
        <h2 style="color:white; margin: 24px 0 16px 0; font-size: 20px;">📊 入款分组统计</h2>
"""
        for cat, group_records in categories.items():
            cat_cny = sum(r['amount'] for r in group_records)
            cat_usdt = sum(r['amount_usdt'] for r in group_records)
            flag = get_flag(cat)
            cat_display = f"{flag} {cat}" if flag else cat
            safe_cat = cat.replace('.', '_').replace('-', '_').replace(' ', '_')

            category_section += f"""
        <div class="card collapsible-card">
            <div class="collapsible-header" onclick="toggleSection('cat_{safe_cat}')">
                <span>📊 {cat_display} · {len(group_records)}笔 · {fmt(cat_cny)}元 ≈ {fmt(cat_usdt)}USDT</span>
                <span class="toggle-icon" id="icon_cat_{safe_cat}">▼</span>
            </div>
            <div class="collapsible-content" id="cat_{safe_cat}">
                <div class="table-responsive">
                    <table>
                        <thead>
                            <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>操作人</th></tr>
                        </thead>
                        <tbody>
    """
            for r in group_records:
                dt = beijing_time(r['created_at'])
                date_str = dt.strftime('%Y-%m-%d')
                time_str = dt.strftime('%H:%M')
                fr = r.get('fee_rate', 0)
                rate = r.get('rate', 0)
                per_fee = r.get('per_transaction_fee', 0)
                fee_display = f"{fmt(fr)}%" if fr == int(fr) else f"{fr}%"
                rate_display = fmt(rate) if rate == int(rate) else f"{rate:.2f}"
                per_fee_display = f"{fmt(per_fee)}元" if per_fee > 0 else "-"
                operator = r.get('display_name', r.get('username', '未知'))
                category_section += f"""
                            <tr>
                                <td>{date_str} {time_str}</td>
                                <td class="income-amount">+{fmt(r['amount'])}</td>
                                <td>{fee_display}</td>
                                <td>{rate_display}</td>
                                <td>{per_fee_display}</td>
                                <td class="usdt-amount">{fmt(r['amount_usdt'])} USDT</td>
                                <td>{operator}</td>
                            </tr>"""
            category_section += """
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
"""

    # 条件式的代付汇总卡片（避免嵌套 f-string）
    if total_daifu_count > 0:
        daifu_summary_card2 = f"""
            <div class="summary-card" style="border-bottom:4px solid #8b5cf6;">
                <div class="icon">📤</div>
                <div class="label" style="color:#8b5cf6;">总出款</div>
                <div class="value" style="color:#8b5cf6;">{fmt(total_daifu_cny)} 元</div>
                <div style="font-size:14px;color:#8b5cf6;">≈ {fmt(total_daifu_usdt)} USDT</div>
            </div>
"""
    else:
        daifu_summary_card2 = ""

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title} - 记账账单</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh;
            padding: 20px;
        }}
        .container {{ max-width: 1000px; margin: 0 auto; }}
        .header {{
            background: white;
            border-radius: 20px;
            padding: 28px 24px;
            margin-bottom: 20px;
            box-shadow: 0 10px 40px rgba(0,0,0,0.1);
            text-align: center;
        }}
        .header h1 {{
            font-size: 26px;
            background: linear-gradient(135deg, #667eea, #764ba2);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            margin-bottom: 8px;
        }}
        .header .time {{ color: #888; font-size: 13px; }}
        .summary-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 16px;
            margin-bottom: 20px;
        }}
        .summary-card {{
            background: white;
            border-radius: 16px;
            padding: 20px;
            text-align: center;
            box-shadow: 0 4px 15px rgba(0,0,0,0.08);
            transition: transform 0.2s;
        }}
        .summary-card:hover {{ transform: translateY(-2px); }}
        .summary-card .icon {{ font-size: 28px; margin-bottom: 8px; }}
        .summary-card .label {{ font-size: 12px; color: #888; margin-bottom: 8px; text-transform: uppercase; letter-spacing: 1px; }}
        .summary-card .value {{ font-size: 24px; font-weight: 700; }}
        .summary-card.income {{ border-bottom: 4px solid #10b981; }}
        .summary-card.income .value {{ color: #10b981; }}
        .summary-card.expense {{ border-bottom: 4px solid #ef4444; }}
        .summary-card.expense .value {{ color: #ef4444; }}
        .summary-card.pending {{ border-bottom: 4px solid #f59e0b; }}
        .summary-card.pending .value {{ color: #f59e0b; }}
        .config-bar {{
            background: white;
            border-radius: 16px;
            padding: 16px 24px;
            margin-bottom: 20px;
            box-shadow: 0 2px 10px rgba(0,0,0,0.05);
            display: flex;
            justify-content: space-around;
            flex-wrap: wrap;
            gap: 12px;
            text-align: center;
        }}
        .config-item .config-label {{ font-size: 11px; color: #888; margin-bottom: 4px; }}
        .config-item .config-value {{ font-size: 18px; font-weight: 600; color: #333; }}
        .card {{
            background: white;
            border-radius: 16px;
            padding: 20px;
            margin-bottom: 20px;
            box-shadow: 0 2px 10px rgba(0,0,0,0.05);
        }}
        .card h2 {{
            font-size: 16px;
            color: #1e293b;
            margin-bottom: 16px;
            padding-bottom: 12px;
            border-bottom: 2px solid #f1f5f9;
        }}
        /* ===== 可折叠区域 ===== */
        .collapsible-card {{
            padding: 0;
            overflow: hidden;
        }}
        .collapsible-header {{
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 14px 20px;
            cursor: pointer;
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-weight: 600;
            font-size: 15px;
            user-select: none;
            -webkit-tap-highlight-color: transparent;
        }}
        .collapsible-header:hover {{ opacity: 0.95; }}
        .collapsible-header .toggle-icon {{
            transition: transform 0.3s;
            font-size: 14px;
        }}
        .collapsible-header.collapsed .toggle-icon {{
            transform: rotate(-90deg);
        }}
        .collapsible-content {{
            padding: 20px;
        }}
        .collapsible-content.collapsed {{
            display: none;
        }}
        /* ===== 操作人卡片 ===== */
        .operator-card {{
            padding: 0;
            overflow: hidden;
        }}
        .operator-header {{
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 14px 20px;
            cursor: pointer;
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-weight: 600;
            font-size: 15px;
            user-select: none;
            -webkit-tap-highlight-color: transparent;
        }}
        .operator-header:hover {{ opacity: 0.95; }}
        .operator-header .toggle-icon {{
            transition: transform 0.3s;
            font-size: 14px;
        }}
        .operator-header.collapsed .toggle-icon {{
            transform: rotate(-90deg);
        }}
        .operator-content {{
            padding: 20px;
        }}
        .operator-content.collapsed {{
            display: none;
        }}
        .section-label {{
            font-size: 14px;
            font-weight: 600;
            color: #475569;
            margin-bottom: 8px;
            padding-left: 8px;
            border-left: 4px solid #667eea;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }}
        th {{
            background: #f8fafc;
            padding: 10px 12px;
            text-align: left;
            font-weight: 600;
            color: #475569;
            border-bottom: 2px solid #e2e8f0;
        }}
        td {{
            padding: 10px 12px;
            border-bottom: 1px solid #f1f5f9;
            color: #334155;
        }}
        tr:hover {{ background: #f8fafc; }}
        .income-amount {{ color: #10b981; font-weight: 600; }}
        .expense-amount {{ color: #ef4444; font-weight: 600; }}
        .usdt-amount {{ color: #6366f1; font-weight: 500; }}
        .table-responsive {{ overflow-x: auto; -webkit-overflow-scrolling: touch; }}
        .footer {{
            text-align: center;
            padding: 24px;
            color: rgba(255,255,255,0.8);
            font-size: 12px;
        }}
        @media (max-width: 640px) {{
            .header h1 {{ font-size: 20px; }}
            .summary-card .value {{ font-size: 18px; }}
            th, td {{ padding: 8px 6px; font-size: 11px; }}
            .collapsible-header, .operator-header {{ font-size: 13px; padding: 12px 14px; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>📋 {title}</h1>
            <div class="time">生成时间：{now}</div>
        </div>

        <div class="config-bar">
            <div class="config-item">
                <div class="config-label">💰 手续费率</div>
                <div class="config-value">{fee_rate}%</div>
            </div>
            <div class="config-item">
                <div class="config-label">💱 汇率</div>
                <div class="config-value">1 USDT = {exchange_rate} 元</div>
            </div>
            <div class="config-item">
                <div class="config-label">📝 单笔费用</div>
                <div class="config-value">{per_transaction_fee} 元</div>
            </div>
        </div>

        <div class="summary-grid">
            <div class="summary-card income">
                <div class="icon">💰</div>
                <div class="label">总入款</div>
                <div class="value">{fmt(total_income_cny)} 元</div>
                <div style="font-size:14px;color:#666;">≈ {fmt(total_income_usdt)} USDT</div>
            </div>
            {daifu_summary_card2}
            <div class="summary-card expense">
                <div class="icon">📤</div>
                <div class="label">已下发</div>
                <div class="value">{fmt(total_expense_usdt)} USDT</div>
            </div>
            <div class="summary-card pending">
                <div class="icon">⏳</div>
                <div class="label">待下发</div>
                <div class="value">{fmt(pending_usdt)} USDT</div>
            </div>
        </div>

        {category_section}

        <!-- ===== 所有入款记录（可折叠） ===== -->
        <div class="card collapsible-card">
            <div class="collapsible-header" onclick="toggleSection('all_income')">
                <span>📈 所有入款记录（{len(income_records)}笔）</span>
                <span class="toggle-icon" id="icon_all_income">▼</span>
            </div>
            <div class="collapsible-content" id="all_income">
                <div class="table-responsive">
                    <table>
                        <thead>
                            <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th><th>操作人</th></tr>
                        </thead>
                        <tbody>{income_rows if income_rows else '<tr><td colspan="8" style="text-align:center;color:#999;">暂无入款记录</td></tr>'}</tbody>
                        <tfoot>
                            <tr style="background:#10b981;color:white;font-weight:600;">
                                <td colspan="1">📊 总入款</td>
                                <td>{fmt(total_income_cny)} 元</td>
                                <td colspan="4"></td>
                                <td colspan="2">≈ {fmt(total_income_usdt)} USDT</td>
                            </tr>
                        </tfoot>
                    </table>
                </div>
            </div>
        </div>

        <!-- ===== 所有代付出款记录（可折叠） ===== -->
        {f'''
        <div class="card collapsible-card">
            <div class="collapsible-header" onclick="toggleSection('all_daifu')" style="background: linear-gradient(135deg, #8b5cf6 0%, #6d28d9 100%);">
                <span>📤 所有代付出款记录（{len(daifu_records)}笔）</span>
                <span class="toggle-icon" id="icon_all_daifu">▼</span>
            </div>
            <div class="collapsible-content" id="all_daifu">
                <div class="table-responsive">
                    <table>
                        <thead>
                            <tr><th>日期时间</th><th>金额(元)</th><th>手续费</th><th>汇率</th><th>单笔费用</th><th>USDT</th><th>分类</th><th>操作人</th></tr>
                        </thead>
                        <tbody>{daifu_rows if daifu_rows else '<tr><td colspan="8" style="text-align:center;color:#999;">暂无代付记录</td></tr>'}</tbody>
                        <tfoot>
                            <tr style="background:#8b5cf6;color:white;font-weight:600;">
                                <td colspan="1">📤 总出款</td>
                                <td>{fmt(total_daifu_cny)} 元</td>
                                <td colspan="4"></td>
                                <td colspan="2">≈ {fmt(total_daifu_usdt)} USDT</td>
                            </tr>
                        </tfoot>
                    </table>
                </div>
            </div>
        </div>
        ''' if daifu_records else ''}

        <!-- ===== 所有出款记录（可折叠） ===== -->
        <div class="card collapsible-card">
            <div class="collapsible-header" onclick="toggleSection('all_expense')">
                <span>📉 所有出款记录（{len(expense_records)}笔）</span>
                <span class="toggle-icon" id="icon_all_expense">▼</span>
            </div>
            <div class="collapsible-content" id="all_expense">
                <div class="table-responsive">
                    <table>
                        <thead>
                            <tr><th>日期时间</th><th>金额(USDT)</th><th>操作人</th></tr>
                        </thead>
                        <tbody>{expense_rows if expense_rows else '<tr><td colspan="3" style="text-align:center;color:#999;">暂无出款记录</td></tr>'}</tbody>
                        <tfoot>
                            <tr style="background:#ef4444;color:white;font-weight:600;">
                                <td>📤 总下发</td>
                                <td>{fmt(total_expense_usdt)} USDT</td>
                                <td></td>
                            </tr>
                        </tfoot>
                    </table>
                </div>
            </div>
        </div>

        <!-- ===== 各操作人详细记录 ===== -->
        <h2 style="color:white; margin: 24px 0 16px 0; font-size: 20px;">👤 各操作人详细记录</h2>
        {operator_sections}

        <div class="footer">
            由 Telegram 记账机器人自动生成
        </div>
    </div>

    <script>
        function toggleSection(id) {{
            var content = document.getElementById(id);
            if (!content) return;
            var header = content.previousElementSibling;
            var icon = document.getElementById('icon_' + id);

            if (content.classList.contains('collapsed')) {{
                content.classList.remove('collapsed');
                header.classList.remove('collapsed');
            }} else {{
                content.classList.add('collapsed');
                header.classList.add('collapsed');
            }}
        }}
    </script>
</body>
</html>"""

    return html

# ---------- 内联按钮回调处理 ----------
async def handle_view_current_bill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理「查看当前账单」按钮回调，生成 HTML 文件并发送"""
    query = update.callback_query
    await query.answer("正在生成账单...")

    chat = query.message.chat
    group_id = str(chat.id)

    # 获取当前账单数据
    stats = accounting_manager.get_current_stats(group_id)
    records = accounting_manager.get_current_records(group_id)

    if not records:
        await query.answer("当前没有账单记录", show_alert=True)
        return

    # ✅ 发送一个临时提示消息
    loading_msg = await query.message.reply_text("📊 正在生成美化账单，请稍候...")

    try:
        # 获取群组名称
        group_name = chat.title or chat.first_name or "当前群组"

        # 生成 HTML
        html_content = generate_beautiful_bill_html(stats, records, f"{group_name} - 当前账单")

        # 保存为临时文件
        import tempfile
        import os

        with tempfile.NamedTemporaryFile(mode='w', suffix='.html', encoding='utf-8', delete=False) as f:
            f.write(html_content)
            temp_path = f.name

        try:
            caption_lines = [
                f"{group_name} 当前账单\n",
                f"总入款：{stats['income_total']:.2f} 元 ≈ {stats['income_usdt']:.2f} USDT"
            ]
            daifu_count = stats.get('daifu_count', 0)
            if daifu_count > 0:
                caption_lines.append(
                    f"总出款：{stats['daifu_total']:.2f} 元 ≈ {stats['daifu_usdt']:.2f} USDT"
                )
            caption_lines.append(f"已下发：{stats['expense_usdt']:.2f} USDT")
            caption_lines.append(f"待下发：{stats['pending_usdt']:.2f} USDT")
            caption_lines.append(
                f"📝 共 {stats['income_count'] + stats.get('daifu_count', 0) + stats['expense_count']} 条记录"
            )

            # 发送文件
            with open(temp_path, 'rb') as f:
                await query.message.reply_document(
                    document=f,
                    filename=f"账单_{group_name}_当前.html",
                    caption="\n".join(caption_lines),
                    parse_mode='Markdown'
                )
        finally:
            try:
                os.unlink(temp_path)
            except:
                pass

        # ✅ 删除临时提示，保留原账单消息
        await loading_msg.delete()

    except Exception as e:
        logger.error(f"生成账单HTML失败: {e}")
        await loading_msg.edit_text(f"❌ 生成失败：{str(e)[:100]}")


def get_conversation_handler():
    """获取记账模块的对话处理器"""
    conv_handler = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(handle_date_selection, pattern="^acct_date_"),
            CallbackQueryHandler(handle_clear_current_confirm, pattern="^clear_current_confirm$"),
            CallbackQueryHandler(handle_clear_current_cancel, pattern="^clear_current_cancel$"),
            CallbackQueryHandler(handle_clear_all_confirm, pattern="^clear_all_confirm$"),
            CallbackQueryHandler(handle_clear_all_cancel, pattern="^clear_all_cancel$"),
        ],
        states={
            ACCOUNTING_DATE_SELECT: [
                CallbackQueryHandler(handle_date_selection, pattern="^acct_date_"),
                CallbackQueryHandler(lambda u, c: ConversationHandler.END, pattern="^acct_cancel$"),
            ],
            ACCOUNTING_CONFIRM_CLEAR: [
                CallbackQueryHandler(handle_clear_current_confirm, pattern="^clear_current_confirm$"),
                CallbackQueryHandler(handle_clear_current_cancel, pattern="^clear_current_cancel$"),
            ],
            ACCOUNTING_CONFIRM_CLEAR_ALL: [
                CallbackQueryHandler(handle_clear_all_confirm, pattern="^clear_all_confirm$"),
                CallbackQueryHandler(handle_clear_all_cancel, pattern="^clear_all_cancel$"),
            ],
            ACCOUNTING_VIEW_PAGE: [
                CallbackQueryHandler(handle_bill_pagination, pattern="^bill_page_"),
                CallbackQueryHandler(lambda u, c: ConversationHandler.END, pattern="^bill_close$"),
            ],
            ACCOUNTING_YEAR_SELECT: [
                CallbackQueryHandler(handle_year_selection, pattern="^bill_year_"),
                CallbackQueryHandler(lambda u, c: ConversationHandler.END, pattern="^acct_cancel$"),
            ],
            ACCOUNTING_MONTH_SELECT: [
                CallbackQueryHandler(handle_month_selection, pattern="^bill_month_"),
                CallbackQueryHandler(handle_bill_navigation, pattern="^bill_back_to_years$"),
            ],
            ACCOUNTING_DATE_SELECT_PAGE: [
                CallbackQueryHandler(handle_day_selection, pattern="^bill_day_"),
                CallbackQueryHandler(handle_bill_navigation, pattern="^bill_days_prev$"),
                CallbackQueryHandler(handle_bill_navigation, pattern="^bill_days_next$"),
                CallbackQueryHandler(handle_bill_navigation, pattern="^bill_back_to_months$"),
            ],
        },
        fallbacks=[],
        per_message=False,
        block=False,
    )
    return conv_handler

async def handle_keyboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """记账功能 - 键盘版"""
    from telegram import ReplyKeyboardMarkup, KeyboardButton

    user_id = update.effective_user.id

    # 🔥 两个普通键盘按钮
    keyboard = [
        [KeyboardButton("➕ 添加机器人到群组"), KeyboardButton("◀️ 返回主菜单")]
    ]

    message = (
        "📒 **记账功能说明**\n\n"
        "点击下方按钮添加机器人到群组\n\n"
        "💰 **入款操作**\n"
        "`+1000` 普通入款\n"
        "`+1000 德国` 带分类\n"
        "`+1000/7.2` 临时汇率\n"
        "`+1000*5` 临时费率\n"
        "`+1000#2` 临时单笔费用\n"              # 🔥 新增
        "`+1000*5/7.2#2 德国` 完整格式\n"       # 🔥 新增
        "`+1000*5/7.2 德国` 临时费率+汇率+分类\n"
        "`-500` 修正入款\n\n"

        "💸 **出款操作**\n"
        "`下发100u` 出款\n"
        "`下发-50u` 修正出款\n\n"

        "⚙️ **群组配置**\n"
        "`设置手续费 5` 手续费率\n"
        "`设置汇率 7.2` 汇率\n"
        "`设置单笔费用 2` 单笔费用\n\n"

        "📊 **查询账单**\n"
        "`今日总` / `总` / `当前账单`\n"
        "`查询账单` 按日期查询\n"
        "`导出账单` 导出HTML文件\n\n"

        "🗑️ **管理**\n"
        "`结束账单` 保存并结束\n"
        "`清理账单` 清空当前\n"
        "`清理总账单` 清空全部\n"
        "`移除上一笔` 撤销\n"
        "`撤销账单` 回复指定入款撤销\n\n"

        "🧮 **计算器**\n"
        "`100+200` `(10+5)*3` `sqrt(100)` `2^3`\n\n"

        "💡 **智能识别**\n"
        "• 发送USDT地址自动查余额\n"
        "• 分类备注自动显示国旗\n"
        "• `@机器人 问题` AI问答\n\n"

        "⚠️ **权限**\n"
        "• 记账/配置/AI需操作员权限\n"
        "• 地址查询/计算器所有人可用"
    )

    await update.message.reply_text(
        message,
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True),
        parse_mode='Markdown'
    )

# ==================== 解析函数 ====================

def parse_batch_settings(text: str):
    """
    解析组合设置文本，支持多种格式和任意顺序：
    - 设置手续费2 设置汇率20 设置单笔费用15
    - 设置汇率20 手续费3 单笔费用2
    - 设置 @xxx 手续费5 汇率10 单笔费用12
    """
    import re

    fee_rate = None
    exchange_rate = None
    per_transaction_fee = None

    clean_text = re.sub(r'@\S+', '', text)

    fee_match = re.search(r'(?:设置)?手续费\s*(-?\d+(?:\.\d+)?)', clean_text)
    if fee_match:
        fee_rate = float(fee_match.group(1))

    rate_match = re.search(r'(?:设置)?汇率\s*(\d+(?:\.\d+)?)', clean_text)
    if rate_match:
        exchange_rate = float(rate_match.group(1))

    fee_per_match = re.search(r'(?:设置)?单笔费用\s*(\d+(?:\.\d+)?)', clean_text)
    if fee_per_match:
        per_transaction_fee = float(fee_per_match.group(1))

    return fee_rate, exchange_rate, per_transaction_fee


# ==================== 批量设置 ====================

async def handle_batch_settings(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    """处理组合设置：同时设置手续费、汇率、单笔费用"""
    message = update.message
    chat = update.effective_chat

    if chat.type not in ['group', 'supergroup']:
        await message.reply_text("❌ 此功能仅在群组中可用")
        return

    fee_rate, exchange_rate, per_transaction_fee = parse_batch_settings(text)

    if fee_rate is None and exchange_rate is None and per_transaction_fee is None:
        await message.reply_text(
            "❌ 未识别到有效的设置参数\n\n"
            "💡 用法示例：\n"
            "`设置手续费2 设置汇率20 设置单笔费用15`\n"
            "`设置汇率20 手续费3 单笔费用2`",
            parse_mode="Markdown"
        )
        return

    group_id = str(chat.id)

    results = []

    if fee_rate is not None:
        success = accounting_manager.set_fee_rate(group_id, fee_rate)
        fee_display = int(fee_rate) if fee_rate == int(fee_rate) else fee_rate
        results.append(f"✅ 手续费率已设置为：{fee_display}%" if success else "❌ 手续费率设置失败")

    if exchange_rate is not None:
        success = accounting_manager.set_exchange_rate(group_id, exchange_rate)
        rate_display = int(exchange_rate) if exchange_rate == int(exchange_rate) else exchange_rate
        results.append(f"✅ 汇率已设置为：{rate_display}" if success else "❌ 汇率设置失败")

    if per_transaction_fee is not None:
        success = accounting_manager.set_per_transaction_fee(group_id, per_transaction_fee)
        fee_display = int(per_transaction_fee) if per_transaction_fee == int(per_transaction_fee) else per_transaction_fee
        results.append(f"✅ 单笔费用已设置为：{fee_display} 元" if success else "❌ 单笔费用设置失败")

    reply = "⚙️ **组合设置结果**\n\n" + "\n".join(results)

    if any("✅" in r for r in results):
        session = accounting_manager.get_or_create_session(group_id)
        reply += "\n\n📋 **当前默认配置**\n"
        fee_display = int(session['fee_rate']) if session['fee_rate'] == int(session['fee_rate']) else session['fee_rate']
        rate_display = int(session['exchange_rate']) if session['exchange_rate'] == int(session['exchange_rate']) else session['exchange_rate']
        per_fee_display = int(session.get('per_transaction_fee', 0)) if session.get('per_transaction_fee', 0) == int(session.get('per_transaction_fee', 0)) else session.get('per_transaction_fee', 0)
        reply += f"💰 手续费：{fee_display}%\n"
        reply += f"💱 汇率：{rate_display}\n"
        reply += f"📝 单笔费用：{per_fee_display} 元"

    await message.reply_text(reply, parse_mode="Markdown")


# ==================== 用户个性化配置 ====================

async def handle_user_config_settings(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    """处理设置指定人的手续费/汇率/单笔费用"""
    logger.info(f"[handle_user_config_settings] 被调用, text={text}")  # ✅ 添加这行
    message = update.message
    chat = update.effective_chat

    if chat.type not in ['group', 'supergroup']:
        await message.reply_text("❌ 此功能仅在群组中可用")
        return

    import re

    target_user = None
    target_username = None

    if message.reply_to_message:
        target_user = message.reply_to_message.from_user
    else:
        if message.entities:
            for entity in message.entities:
                if entity.type == "text_mention" and entity.user:
                    target_user = entity.user
                    break
                elif entity.type == "mention":
                    target_username = text[entity.offset:entity.offset + entity.length].lstrip('@')
                    break

    if not target_user and target_username:
        group_id = str(chat.id)
        try:
            with accounting_manager._get_conn() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT user_id, first_name, username FROM group_users WHERE username = ? LIMIT 1",
                    (target_username,)
                )
                row = c.fetchone()
                if row:
                    target_user = type('User', (), {
                        'id': row[0],
                        'first_name': row[1] or target_username,
                        'username': row[2] or target_username
                    })()
        except Exception as e:
            logger.error(f"查找用户失败: {e}")

    if not target_user:
        if target_username:
            await message.reply_text(f"❌ 未找到用户 @{target_username}\n\n💡 请确认该用户是否在群组中发过言")
        else:
            await message.reply_text("❌ 请使用 @用户名 指定用户，或回复用户消息来设置")
        return

    fee_rate, exchange_rate, per_transaction_fee = parse_batch_settings(text)

    if fee_rate is None and exchange_rate is None and per_transaction_fee is None:
        await message.reply_text(
            "❌ 未识别到有效的设置参数\n\n"
            "💡 用法示例：\n"
            "• `设置 @用户名 手续费5`\n"
            "• `设置 @用户名 手续费5 汇率10`\n"
            "• `设置 @用户名 手续费5 汇率10 单笔费用12`\n"
            "• 回复用户消息：`设置手续费5 汇率10`",
            parse_mode="Markdown"
        )
        return

    group_id = str(chat.id)

    accounting_manager.update_user_info(group_id, target_user.id, target_user.username or "", 
                        target_user.first_name or "", "")

    display_name = target_user.first_name or target_user.username or str(target_user.id)

    success = accounting_manager.set_user_config(
        group_id, target_user.id,
        fee_rate=fee_rate,
        exchange_rate=exchange_rate,
        per_transaction_fee=per_transaction_fee,
    )

    if success:
        config = accounting_manager.get_effective_config(group_id, target_user.id)

        reply = f"✅ 已为 {display_name} 设置个性化配置\n\n"
        reply += f"💰 手续费：{config['fee_rate']}%\n"
        reply += f"💱 汇率：{config['exchange_rate']}\n"
        reply += f"📝 单笔费用：{config['per_transaction_fee']} 元\n\n"
        reply += "💡 该用户记账时将自动使用以上配置"
    else:
        reply = f"❌ 为 {display_name} 设置配置失败"

    await message.reply_text(reply, parse_mode="Markdown")


async def handle_delete_user_config(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    """处理删除指定人的个性化配置"""
    message = update.message
    chat = update.effective_chat

    if chat.type not in ['group', 'supergroup']:
        await message.reply_text("❌ 此功能仅在群组中可用")
        return

    target_user = None

    if message.reply_to_message:
        target_user = message.reply_to_message.from_user
    else:
        if message.entities:
            for entity in message.entities:
                if entity.type == "text_mention" and entity.user:
                    target_user = entity.user
                    break
                elif entity.type == "mention":
                    username = text[entity.offset:entity.offset + entity.length].lstrip('@')
                    group_id = str(chat.id)
                    try:
                        with accounting_manager._get_conn() as conn:
                            c = conn.cursor()
                            c.execute(
                                "SELECT user_id, first_name, username FROM group_users WHERE username = ? LIMIT 1",
                                (username,)
                            )
                            row = c.fetchone()
                            if row:
                                target_user = type('User', (), {
                                    'id': row[0],
                                    'first_name': row[1] or username,
                                    'username': row[2] or username
                                })()
                    except Exception as e:
                        logger.error(f"查找用户失败: {e}")
                    break

    if not target_user:
        await message.reply_text("❌ 请使用 @用户名 或回复用户消息来指定要删除配置的用户")
        return

    group_id = str(chat.id)

    config = accounting_manager.get_user_config(group_id, target_user.id)

    if not config.get("has_config"):
        display_name = target_user.first_name or target_user.username or str(target_user.id)
        await message.reply_text(f"❌ {display_name} 没有个性化配置")
        return

    success = accounting_manager.delete_user_config(group_id, target_user.id)

    if success:
        display_name = target_user.first_name or target_user.username or str(target_user.id)
        await message.reply_text(f"✅ 已删除 {display_name} 的个性化配置\n\n💡 该用户将使用群组默认配置")
    else:
        await message.reply_text("❌ 删除失败，请稍后重试")


# ========== 日切命令处理 ==========

async def handle_daily_cutoff_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """日切当前：手动触发日切，账单重新计算（不清空历史）"""
    chat = update.effective_chat
    user = update.effective_user

    if not is_authorized(user.id, require_full_access=False):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    # 日切前先获取当前账单快照
    stats = accounting_manager.get_current_stats(group_id)
    records = accounting_manager.get_current_records(group_id)

    if stats['income_count'] == 0 and stats['expense_count'] == 0 and stats.get('daifu_count', 0) == 0:
        await update.message.reply_text("📭 当前没有账单记录，无需日切")
        return

    final_bill = format_bill_message(stats, records, "日切前账单", group_id)

    # 执行日切
    result = accounting_manager.do_daily_cutoff(group_id)

    if result is not None:
        await update.message.reply_text(
            f"🕐 <b>日切完成！</b>当前账单已重新开始计算\n\n"
            f"{final_bill}\n\n"
            f"💡 费率/汇率配置已保留，历史账单可通过「查询账单」查看",
            parse_mode='HTML'
        )
    else:
        # result 为 None 可能是会话无记录，也算成功（新会话已创建）
        await update.message.reply_text(
            f"🕐 <b>日切完成！</b>当前账单已重新开始计算\n\n"
            f"💡 费率/汇率配置已保留，历史账单可通过「查询账单」查看",
            parse_mode='HTML'
        )


async def handle_daily_cutoff_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """开启日切：默认4点日切"""
    chat = update.effective_chat
    user = update.effective_user

    if not is_authorized(user.id, require_full_access=True):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    if accounting_manager.set_daily_cutoff_enabled(group_id, enabled=True, hour=4):
        await update.message.reply_text(
            "✅ <b>日切功能已开启</b>\n\n"
            "⏰ 默认日切时间：每日凌晨 4:00\n"
            "💡 可使用「设置日切N」调整时间（N=1-24）\n"
            "📌 今日不会立即日切，明日开始生效",
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text("❌ 开启日切失败，请稍后重试")


async def handle_daily_cutoff_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """关闭日切"""
    chat = update.effective_chat
    user = update.effective_user

    if not is_authorized(user.id, require_full_access=True):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    if accounting_manager.set_daily_cutoff_enabled(group_id, enabled=False):
        await update.message.reply_text("✅ 日切功能已关闭，将使用默认记账模式")
    else:
        await update.message.reply_text("❌ 关闭日切失败，请稍后重试")


async def handle_daily_cutoff_set(update: Update, context: ContextTypes.DEFAULT_TYPE, hour: int):
    """设置日切时间（1-24）"""
    chat = update.effective_chat
    user = update.effective_user

    if not is_authorized(user.id, require_full_access=True):
        await update.message.reply_text("❌ 此操作需要管理员权限")
        return

    if chat.type not in ['group', 'supergroup']:
        await update.message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    if hour < 1 or hour > 24:
        await update.message.reply_text("❌ 日切时间范围为 1-24（代表凌晨1点-24点）")
        return

    # 设置日切时间（如未开启会自动开启）
    if accounting_manager.set_daily_cutoff_hour(group_id, hour):
        hour_display = "24:00（午夜）" if hour == 24 else f"{hour}:00"
        await update.message.reply_text(
            f"✅ <b>日切时间已设置为 {hour_display}</b>\n\n"
            f"💡 日切功能已自动开启，每日 {hour_display} 自动重置账单\n"
            f"📌 今日不会立即日切，明日开始生效",
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text("❌ 设置日切时间失败，请稍后重试")


async def check_daily_cutoff(context: ContextTypes.DEFAULT_TYPE):
    """后台检查：遍历所有开启日切的群组，到点自动日切"""
    try:
        groups = accounting_manager.get_all_daily_cutoff_groups()
        if not groups:
            return

        now_ts = int(time.time())
        now_beijing = beijing_time(now_ts)
        current_hour = now_beijing.hour
        today_str = now_beijing.strftime('%Y-%m-%d')

        for group in groups:
            group_id = group['group_id']
            cutoff_hour = group['cutoff_hour']
            last_cutoff_date = group.get('last_cutoff_date', '')

            # 24点映射为0点
            actual_hour = 0 if cutoff_hour == 24 else cutoff_hour

            # 当前时间已过日切时间且今天还没日切过
            if current_hour >= actual_hour and last_cutoff_date < today_str:
                try:
                    result = accounting_manager.do_daily_cutoff(group_id)
                    accounting_manager.update_last_cutoff_date(group_id, today_str)
                    logger.info(f"群组 {group_id} 自动日切完成")

                    # 通知群组
                    try:
                        await context.bot.send_message(
                            chat_id=group_id,
                            text="🕐 <b>自动日切完成</b>\n当前账单已重新开始计算\n💡 历史账单可通过「查询账单」查看",
                            parse_mode='HTML'
                        )
                    except Exception as e:
                        logger.warning(f"日切通知发送失败 ({group_id}): {e}")
                except Exception as e:
                    logger.error(f"群组 {group_id} 自动日切失败: {e}")
    except Exception as e:
        logger.error(f"日切后台检查失败: {e}")


async def handle_view_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """查看群组的配置信息（包括个性化配置）"""
    message = update.message
    chat = update.effective_chat

    if chat.type not in ['group', 'supergroup']:
        await message.reply_text("❌ 此功能仅在群组中可用")
        return

    group_id = str(chat.id)

    session = accounting_manager.get_or_create_session(group_id)

    reply = "⚙️ **群组配置信息**\n\n"
    reply += "📋 **默认配置**\n"
    reply += f"💰 手续费：{session['fee_rate']}%\n"
    reply += f"💱 汇率：{session['exchange_rate']}\n"
    reply += f"📝 单笔费用：{session.get('per_transaction_fee', 0)} 元\n"

    category_configs = accounting_manager.get_all_category_configs(group_id)

    # 代付配置（有设置才显示）
    daifu_cfg = category_configs.get('daifu')
    if daifu_cfg:
        reply += f"\n📤 **代付配置**\n"
        reply += f"💰 手续费：{daifu_cfg['fee_rate']}%\n"
        reply += f"💱 汇率：{daifu_cfg['exchange_rate']}\n"
        reply += f"📝 单笔费用：{daifu_cfg['per_transaction_fee']} 元\n"

    # 自定义分组配置（有设置才显示）
    custom_configs = {k: v for k, v in category_configs.items() if k != 'daifu'}
    if custom_configs:
        reply += f"\n📁 **自定义分组配置**（{len(custom_configs)}个）\n"
        for name, cfg in custom_configs.items():
            reply += f"\n📌 {name}\n"
            reply += f"   手续费：{cfg['fee_rate']}%\n"
            reply += f"   汇率：{cfg['exchange_rate']}\n"
            reply += f"   单笔费用：{cfg['per_transaction_fee']} 元\n"

    # 日切配置
    cutoff_config = accounting_manager.get_daily_cutoff_config(group_id)
    if cutoff_config['enabled']:
        cutoff_hour = cutoff_config['cutoff_hour']
        hour_display = "24:00（午夜）" if cutoff_hour == 24 else f"{cutoff_hour}:00"
        reply += f"🕐 日切：已开启（每日 {hour_display} 自动重置）\n"
    else:
        reply += f"🕐 日切：未开启\n"

    user_configs = accounting_manager.get_all_user_configs(group_id)

    if user_configs:
        reply += f"\n👥 **个性化配置**（{len(user_configs)}人）\n"
        for config in user_configs[:20]:
            display_name = config.get('first_name', '')
            username = config.get('username', '')
            if username and display_name:
                display_name = f"{display_name} (@{username})"
            elif username:
                display_name = f"@{username}"
            elif not display_name:
                display_name = f"用户{config['user_id']}"

            reply += f"\n👤 {display_name}\n"
            if config['fee_rate'] is not None:
                reply += f"   手续费：{config['fee_rate']}%\n"
            if config['exchange_rate'] is not None:
                reply += f"   汇率：{config['exchange_rate']}\n"
            if config['per_transaction_fee'] is not None:
                reply += f"   单笔费用：{config['per_transaction_fee']} 元\n"

        if len(user_configs) > 20:
            reply += f"\n... 还有 {len(user_configs) - 20} 人有配置"
    else:
        reply += "\n👥 **个性化配置**：暂无"

    await message.reply_text(reply, parse_mode="Markdown")


# ==================== 操作人管理 ====================

async def handle_operator_mention(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理群组内通过 @ 添加/删除临时操作人"""
    message = update.message
    user = message.from_user
    text = message.text.strip()
    chat = update.effective_chat

    if not is_authorized(user.id, require_full_access=True):
        await message.reply_text("❌ 只有控制人或正式操作员才能管理操作人")
        return

    is_add = text.startswith('添加操作人')
    is_remove = text.startswith('删除操作人')

    mentioned_users = []
    if message.entities:
        for entity in message.entities:
            if entity.type == "text_mention" and entity.user:
                mentioned_users.append(entity.user)
            elif entity.type == "mention":
                username = text[entity.offset:entity.offset + entity.length].lstrip('@')
                group_id = str(chat.id)
                found = False

                # ✅ 直接从 group_users 表查询
                try:
                    with accounting_manager._get_conn() as conn:
                        c = conn.cursor()
                        c.execute(
                            "SELECT user_id, first_name, username FROM group_users WHERE username = ? LIMIT 1",
                            (username,)
                        )
                        row = c.fetchone()
                        if row:
                            mentioned_users.append(type('User', (), {
                                'id': row[0],
                                'first_name': row[1] or username,
                                'username': row[2] or username
                            })())
                            found = True
                except Exception as e:
                    logger.error(f"查找用户失败: {e}")

                if not found:
                    mentioned_users.append(username)


    if not mentioned_users:
        await message.reply_text(
            f"❌ 请使用 @ 指定用户\n\n"
            f"用法示例：\n"
            f"`添加操作人 @username1 @username2`\n"
            f"`删除操作人 @username1 @username2`",
            parse_mode="Markdown"
        )
        return

    user_ids_to_process = []
    user_info_list = []

    for mentioned in mentioned_users:
        if isinstance(mentioned, str):
            user_info_list.append({
                "id": None,
                "name": f"@{mentioned}",
                "unknown": True
            })
        else:
            user_ids_to_process.append(mentioned.id)
            user_info_list.append({
                "id": mentioned.id,
                "name": mentioned.first_name or mentioned.username or str(mentioned.id)
            })

    valid_ids = [u["id"] for u in user_info_list if u["id"] is not None and not u.get("unknown")]
    unknown_users = [u for u in user_info_list if u.get("unknown")]

    if is_add:
        if not valid_ids:
            if unknown_users:
                await message.reply_text(
                    f"❌ 无法找到以下用户：\n" + "\n".join([f"• {u['name']}" for u in unknown_users]) +
                    "\n\n💡 该用户需要先在群组中发过言"
                )
            return

        from auth import batch_add_temp_operators
        results = await batch_add_temp_operators(valid_ids, user.id, context)

        reply_parts = []
        if results["success"]:
            success_names = [next((u["name"] for u in user_info_list if u["id"] == uid), str(uid)) for uid in results["success"]]
            reply_parts.append(f"✅ 已添加临时操作人：{', '.join(success_names)}")
        if results["already_exists"]:
            exists_names = [next((u["name"] for u in user_info_list if u["id"] == uid), str(uid)) for uid in results["already_exists"]]
            reply_parts.append(f"⚠️ 以下用户已是操作人：{', '.join(exists_names)}")
        if results["failed"]:
            failed_names = [next((u["name"] for u in user_info_list if u["id"] == uid), str(uid)) for uid in results["failed"]]
            reply_parts.append(f"❌ 添加失败：{', '.join(failed_names)}")
        if unknown_users:
            reply_parts.append(f"❓ 未找到：{', '.join([u['name'] for u in unknown_users])}")

        reply = "\n".join(reply_parts)
        reply += "\n\n💡 临时操作人只能使用记账功能"

    elif is_remove:
        if not valid_ids:
            if unknown_users:
                await message.reply_text(
                    f"❌ 无法找到以下用户：\n" + "\n".join([f"• {u['name']}" for u in unknown_users])
                )
            return

        from auth import batch_remove_temp_operators
        results = batch_remove_temp_operators(valid_ids)

        reply_parts = []
        if results["success"]:
            success_names = [next((u["name"] for u in user_info_list if u["id"] == uid), str(uid)) for uid in results["success"]]
            reply_parts.append(f"✅ 已删除临时操作人：{', '.join(success_names)}")
        if results["not_found"]:
            notfound_names = [next((u["name"] for u in user_info_list if u["id"] == uid), str(uid)) for uid in results["not_found"]]
            reply_parts.append(f"⚠️ 以下用户不是临时操作人：{', '.join(notfound_names)}")
        if results["failed"]:
            failed_names = [next((u["name"] for u in user_info_list if u["id"] == uid), str(uid)) for uid in results["failed"]]
            reply_parts.append(f"❌ 删除失败：{', '.join(failed_names)}")
        if unknown_users:
            reply_parts.append(f"❓ 未找到：{', '.join([u['name'] for u in unknown_users])}")

        reply = "\n".join(reply_parts)

    await message.reply_text(reply)
