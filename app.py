#!/usr/bin/env python3
"""
二手房成交数据查询 API
部署: gunicorn -w 2 -b 0.0.0.0:5002 app:app
"""

import os, re
import psycopg2
import psycopg2.extras
from flask import Flask, request, jsonify, g, send_from_directory
from datetime import datetime

app = Flask(__name__)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

# 简单内存缓存（进程重启失效，stats 很少变化，5 分钟够用）
_stats_cache = {"data": None, "ts": 0}
_stats_ttl = 300

DB_CONFIG = {
    "dbname": os.environ.get("DB_NAME", "property_clawer"),
    "user": os.environ.get("DB_USER", "sam"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": os.environ.get("DB_PORT", "5432"),
}


def get_db():
    if "db" not in g:
        conn = psycopg2.connect(**DB_CONFIG)
        conn.cursor_factory = psycopg2.extras.DictCursor
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()


def _extract_room_layout(row):
    """从 property_type 或 title 中提取 X室Y厅 户型"""
    pt = (row.get("property_type") or "").strip()
    m = re.search(r'\d+室\d+厅', pt)
    if m:
        return m.group(0)
    title = (row.get("title") or "").strip()
    m = re.search(r'\d+室\d+厅', title)
    if m:
        return m.group(0)
    return ""


def _extract_area(row):
    """返回 area，优先取 DB 字段，否则从 title 提取"""
    area = row.get("area")
    if area is not None:
        try:
            return float(area)
        except (ValueError, TypeError):
            pass
    title = (row.get("title") or "").strip()
    m = re.search(r'(\d+\.?\d*)平米', title)
    if m:
        return float(m.group(1))
    return None


@app.route("/resale/")
@app.route("/resale/index.html")
def serve_frontend():
    return send_from_directory(STATIC_DIR, "index.html")

@app.route("/resale/community.html")
def serve_community():
    return send_from_directory(STATIC_DIR, "community.html")


# ── API ────────────────────────────────────────────


SORT_WHITELIST = {
    "date": "transaction_date",
    "total_price": "total_price",
    "unit_price": "unit_price",
    "area": "area",
}


@app.route("/api/resale/search")
def search():
    """搜索成交记录
    ?community=xxx &district_id=5 &min_price=300 &max_price=800
     &min_area=50 &max_area=150 &min_date=2023-01 &max_date=2024-12
     &sort_by=date|total_price|unit_price|area &sort_order=asc|desc &page=1
    """
    db = get_db()
    cur = db.cursor()

    conditions = []
    params = []

    community = request.args.get("community", "").strip()
    if community:
        conditions.append("community_name ILIKE %s")
        params.append(f"%{community}%")

    district_id = request.args.get("district_id")
    if district_id:
        conditions.append("district_id = %s")
        params.append(int(district_id))

    min_price = request.args.get("min_price", type=float)
    if min_price:
        conditions.append("total_price >= %s")
        params.append(min_price)

    max_price = request.args.get("max_price", type=float)
    if max_price:
        conditions.append("total_price <= %s")
        params.append(max_price)

    min_area = request.args.get("min_area", type=float)
    if min_area:
        conditions.append("area >= %s")
        params.append(min_area)

    max_area = request.args.get("max_area", type=float)
    if max_area:
        conditions.append("area <= %s")
        params.append(max_area)

    min_date = request.args.get("min_date")
    if min_date:
        conditions.append("transaction_date >= %s")
        params.append(min_date)

    max_date = request.args.get("max_date")
    if max_date:
        conditions.append("transaction_date <= %s")
        params.append(max_date)

    layout = request.args.get("layout")
    if layout:
        conditions.append("(property_type ILIKE %s OR layout ILIKE %s)")
        params.extend([f"%{layout}%", f"%{layout}%"])

    where = " AND ".join(conditions) if conditions else "TRUE"

    # count
    cur.execute(f"SELECT COUNT(*) FROM resale_transactions WHERE {where}", params)
    total = cur.fetchone()[0]

    # sort (whitelist to prevent SQL injection)
    sort_by = request.args.get("sort_by", "date")
    sort_col = SORT_WHITELIST.get(sort_by, "transaction_date")
    sort_order = "ASC" if request.args.get("sort_order", "desc").upper() == "ASC" else "DESC"

    page = request.args.get("page", 1, type=int)
    limit = request.args.get("limit", 20, type=int)
    offset = (page - 1) * limit

    cur.execute(
        f"SELECT community_name, district_id, transaction_date, "
        f"total_price, unit_price, area, layout, orientation, "
        f"building_type, building_year, source, "
        f"property_type, title, floor_info "
        f"FROM resale_transactions "
        f"WHERE {where} "
        f"ORDER BY {sort_col} {sort_order} "
        f"LIMIT %s OFFSET %s",
        params + [limit, offset],
    )
    rows = cur.fetchall()

    results = []
    for r in rows:
        results.append({
            "community": r["community_name"],
            "district_id": r["district_id"],
            "date": str(r["transaction_date"]) if r["transaction_date"] else None,
            "total_price": float(r["total_price"]) if r["total_price"] else None,
            "unit_price": float(r["unit_price"]) if r["unit_price"] else None,
            "area": _extract_area(r),
            "layout": _extract_room_layout(r) or r["layout"] or "",
            "orientation": r["orientation"] or "",
            "building_type": r["building_type"] or "",
            "building_year": r["building_year"],
            "floor": r["floor_info"] or "",
            "source": r["source"] or "",
        })

    return jsonify({"data": results, "total": total, "page": page, "limit": limit})


@app.route("/api/resale/community/<name>")
def community_detail(name):
    """小区全景 — 基础信息 + 近12月价格 + 户型分布 + 成交列表"""
    db = get_db()
    cur = db.cursor()

    # 小区所在区域
    cur.execute(
        """SELECT d.name FROM resale_transactions t
        JOIN districts d ON d.id = t.district_id
        WHERE t.community_name = %s LIMIT 1""",
        (name,),
    )
    zone_row = cur.fetchone()
    zone_name = zone_row["name"] if zone_row else ""

    # 年份筛选（默认近1年）
    years = request.args.get("years", 1, type=int)
    if years not in (1, 3, 5, 10):
        years = 1
    date_filter = f"AND transaction_date >= (SELECT MAX(transaction_date) FROM resale_transactions WHERE community_name = %s) - INTERVAL '{years} years'"

    # 基础统计（限定年份）
    cur.execute(
        f"""SELECT
            COUNT(*) as total,
            ROUND(AVG(total_price)::numeric, 1) as avg_price,
            ROUND((SUM(total_price * 10000) / NULLIF(SUM(area), 0))::numeric, 0) as avg_unit,
            ROUND(AVG(area)::numeric, 1) as avg_area,
            MIN(transaction_date) as earliest,
            MAX(transaction_date) as latest,
            ROUND(MAX(unit_price)::numeric, 1) as max_price,
            ROUND(MIN(unit_price)::numeric, 1) as min_price
        FROM resale_transactions
        WHERE community_name = %s {date_filter}""",
        (name, name),
    )
    stats = dict(cur.fetchone())

    # 最高/最低单价及日期（一条 SQL UNION 合并）
    cur.execute(
        f"""(SELECT 'max' as kind, transaction_date, unit_price FROM resale_transactions
        WHERE community_name = %s AND unit_price IS NOT NULL {date_filter}
        ORDER BY unit_price DESC LIMIT 1)
        UNION ALL
        (SELECT 'min' as kind, transaction_date, unit_price FROM resale_transactions
        WHERE community_name = %s AND unit_price IS NOT NULL {date_filter}
        ORDER BY unit_price ASC LIMIT 1)""",
        (name, name, name, name),
    )
    stats["max_price_date"] = None
    stats["min_price_date"] = None
    for r in cur.fetchall():
        if r["kind"] == "max":
            stats["max_price_date"] = str(r["transaction_date"])
        else:
            stats["min_price_date"] = str(r["transaction_date"])

    # 价格趋势（每月均价 = 加权平均，同时返回月总价和总面积供前端分桶聚合）
    cur.execute(
        f"""SELECT
            TO_CHAR(transaction_date, 'YYYY-MM') as month,
            COUNT(*) as cnt,
            ROUND(SUM(total_price)::numeric, 1) as total_price_sum,
            ROUND(SUM(area)::numeric, 1) as total_area,
            ROUND((SUM(total_price * 10000) / NULLIF(SUM(area), 0))::numeric, 0) as avg_price
        FROM resale_transactions
        WHERE community_name = %s {date_filter}
        GROUP BY month
        ORDER BY month""",
        (name, name),
    )
    trend = [dict(r) for r in cur.fetchall()]

    # 户型分布（限定年份）
    cur.execute(
        f"""SELECT layout, COUNT(*) as cnt,
            ROUND(AVG(unit_price)::numeric, 0) as avg_price
        FROM resale_transactions
        WHERE community_name = %s AND layout != '' {date_filter}
        GROUP BY layout ORDER BY cnt DESC""",
        (name, name),
    )
    layouts = [dict(r) for r in cur.fetchall()]

    # 最近成交
    cur.execute(
        """SELECT transaction_date, total_price, unit_price, area,
            layout, orientation, source, property_type, title, floor_info
        FROM resale_transactions
        WHERE community_name = %s
        ORDER BY transaction_date DESC LIMIT 10""",
        (name,),
    )
    recent = []
    for r in cur.fetchall():
        recent.append({
            "date": str(r["transaction_date"]) if r["transaction_date"] else None,
            "total_price": float(r["total_price"]) if r["total_price"] else None,
            "unit_price": float(r["unit_price"]) if r["unit_price"] else None,
            "area": _extract_area(r),
            "layout": _extract_room_layout(r) or r["layout"] or "",
            "orientation": r["orientation"] or "",
            "floor": r["floor_info"] or "",
            "source": r["source"] or "",
        })

    return jsonify({
        "community": name,
        "zone": zone_name,
        "stats": stats,
        "trend": trend,
        "layouts": layouts,
        "recent": recent,
    })


@app.route("/api/resale/districts")
def list_districts():
    """区域列表"""
    db = get_db()
    cur = db.cursor()
    cur.execute(
        "SELECT d.id, d.name, COUNT(*) as cnt "
        "FROM resale_transactions rt "
        "JOIN districts d ON d.id = rt.district_id "
        "WHERE rt.city_id = 1 "
        "GROUP BY d.id, d.name ORDER BY cnt DESC"
    )
    return jsonify({"districts": [dict(r) for r in cur.fetchall()]})


@app.route("/api/resale/stats")
def global_stats():
    """全局统计（5 分钟内存缓存）"""
    import time
    now = time.time()
    if _stats_cache["data"] is not None and (now - _stats_cache["ts"]) < _stats_ttl:
        return jsonify(_stats_cache["data"])
    db = get_db()
    cur = db.cursor()
    cur.execute(
        "SELECT COUNT(*) as total, COUNT(DISTINCT community_name) as communities, "
        "ROUND(AVG(total_price)::numeric, 1) as avg_price "
        "FROM resale_transactions"
    )
    data = dict(cur.fetchone())
    _stats_cache["data"] = data
    _stats_cache["ts"] = now
    return jsonify(data)


@app.route("/api/resale/meta")
def search_meta():
    """搜索页初始数据：热门小区 + 区域浏览（10 分钟内存缓存）"""
    import time
    now = time.time()
    cache_key = "meta"
    if hasattr(search_meta, "_cache") and (now - search_meta._cache.get("ts", 0)) < 600:
        return jsonify(search_meta._cache["data"])
    db = get_db()
    cur = db.cursor()

    # 热门小区（物化视图，避免全表 GROUP BY + 4197 子查询）
    cur.execute(
        "SELECT h.community_name, h.cnt, h.avg_price, z.zone "
        "FROM mv_hot_communities h "
        "LEFT JOIN mv_community_zone z ON z.community_name = h.community_name "
        "ORDER BY h.cnt DESC LIMIT 8"
    )
    hot = [dict(r) for r in cur.fetchall()]

    # 区域统计（物化视图）
    cur.execute("SELECT * FROM mv_district_stats")
    zones = [dict(r) for r in cur.fetchall()]

    data = {"hot": hot, "zones": zones}
    search_meta._cache = {"data": data, "ts": now}
    return jsonify(data)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5002, debug=True)
