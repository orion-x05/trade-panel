#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI六角色模拟交易 - GitHub Actions后台自动运行版（优化版）
优化项：大盘择时 + 连续亏损熔断 + 同板块限制 + 收盘总结推送 + 数据源备份
"""
import json
import os
import re
import math
import requests
import time
from datetime import datetime, timedelta, timezone

# ==================== 配置 ====================
# ===== 时区修正 =====
# GitHub Actions runner 的 TZ 是 UTC，cn_now() 会比北京时间慢 8 小时，
# 导致交易时段(9:30-15:00)与收盘窗口(15:00+)判定全部错位 —— 后台引擎每次运行都秒退。
# 统一用北京时间取"现在"；返回 naive（不带 tzinfo），与 data.json 里历史时间戳
# （datetime.fromisoformat 解析出的同样是 naive）做算术时不会触发 TypeError。
CN_TZ = timezone(timedelta(hours=8))

def cn_now():
    """当前北京时间（naive datetime）"""
    return datetime.now(CN_TZ).replace(tzinfo=None)

# 手动强制发送每日收盘总结（workflow_dispatch 勾选 force_summary 时置 1）
FORCE_SUMMARY = os.environ.get("FORCE_SUMMARY", "").strip().lower() in ("1", "true", "yes", "on")

INIT_CASH = 100000
MAX_POS = 5
MAX_OVERLAP = 1  # 【复盘修正】原先允许 2 个角色同持一票，结果山西汾酒/招商银行/长江电力都出现
# 同价同秒买入、同时双亏——等于同一笔风险押两注。降为 1：一只票只准一个角色持有。

# 环境闸系数：1.0=正常，0.5=半仓，0=空仓。每轮由 build_env_gate 刷新，do_buy 读它压仓位。
_ENV_CAP = 1.0
_ENV_NOTE = ""

# 【只在多头环境出手】回测结论：同一套规则在多头环境全赚、空头全亏，且三个标的池一致。
# 这是唯一经得起交叉验证的结论，所以默认开启：market_trend 不是 bull 就不开新仓。
BULL_ONLY = True

# 当日涨停池快照：code → {fund 封单亿, zbc 炸板次数, fbt 首封时间}。用于判断“排队买得到吗”
_ZT_MAP = {}

# ===== WxPusher 推送配置（唯一推送通道）=====
# 在仓库 Settings → Secrets and variables → Actions 添加：
#   WXPUSHER_APP_TOKEN = AT_xxxxx
#   WXPUSHER_UID      = UID_xxxxx（多个用英文逗号分隔）
# 注：Server酱（WECHAT_PUSH_KEY）通道已按需求移除，全部消息只走 WxPusher
WXPUSHER_APP_TOKEN = os.environ.get("WXPUSHER_APP_TOKEN", "")
WXPUSHER_UID       = os.environ.get("WXPUSHER_UID", "")
WXPUSHER_TOPIC_ID  = os.environ.get("WXPUSHER_TOPIC_ID", "")

# 自适应优化边界（小幅度，防止乱调）
SL_MIN, SL_MAX, TP_MIN, TP_MAX = 3.0, 12.0, 5.0, 25.0
# ===== W1 止损与仓位（补丁_止损与信号降噪.md 第一周：只改止损参数+仓位公式）=====
# 止损距离 = sl_atr × ATR（纯ATR倍数制，前后端 atrParamsMap 对齐）：
#   固定百分比止损会被个股正常波动频繁触发、胜率被噪声吃掉；ATR反映真实波动幅度。
#   D3 从 1.0ATR 放宽到 2.0ATR——1ATR 是 D3 胜率 0% 的直接原因（补丁原文标注 ⚠️）。
# sl/tp 百分比不再决定止损距离，降级为：盈亏比 RR 来源 + 回测调参(bt_tune)通道。
RISK_PER_TRADE = 0.015  # 单笔风险预算：最多亏总权益 1.5%（要波动大一点：10万本金单笔风险 1500 元）
MAX_SINGLE_PCT = 0.25   # 单票硬顶：占总权益 25%
FUSE_PCT = 0.12
TURN_MAX = 15.0        # 【低吸池】换手率上限(%)：超过视为筹码涣散，不进低吸池         # 保险丝：浮亏 -12% 无条件全部清仓（防跳空，正常情况ATR止损先触发）
DEFAULT_ATR_PCT = 2.0   # 无ATR数据时的默认波动率（与前端 defAtr=买入价×2% 一致）
# ===== W2 两段式建仓（补丁_止损与信号降噪.md 第三章；设计原则来自 position_plan.py）=====
# 第 1 批：信号确认日尾盘试仓 1/3（整百股，至少 1 手）
# 第 2 批：次日 (a)不破前日收盘 → 补 2/3 (b)低开但快速翻红 → 补 2/3 (c)低开不翻红 → 放弃，仅留 1/3
# 为什么不一次买满：尾盘突破信号往往已是当日高位，次日低开是常态；
#   先买 1/3，用剩下的 2/3 换取「确认权」——判断错误时亏得少（position_plan.EntryPlan 原话）。
W2_FIRST_PCT = 1.0 / 2.0      # 第1批占计划总股数比例（1/3→1/2：用户要求仓位更实，别只有100股）
W2_STATS = {"fill": 0, "abandon": 0}   # 第2批补仓率统计（补丁验收项：记录第2批补仓率）

def first_tranche_shares(total):
    """按 position_plan.build_entry_plan 同口径取第1批股数：int(total*1/3/100)*100，
    小仓位保护（total<300 时公式给0）→ 至少1手且不超过总量。"""
    if total < 100:
        return 0
    first = int(total * W2_FIRST_PCT / 100) * 100
    return max(min(first, total), 100)

def process_second_tranche(player, hold, st, now=None):
    """W2 第2批处理。每轮对持仓调用一次，返回 "fill"/"abandon"/None（未到次日或已处理）。
    第1批成交日当天不处理；次日按 (a)不破前收/(b)低开翻红 补仓，(c)低开不翻红放弃。
    prev_close 优先取持仓回填值（第1批成交日收盘价），缺失时回退当日行情 st["prev_close"]。"""
    import datetime as _dt
    if not hold or hold.get("tranche") != 1 or hold.get("secondDone"):
        return None
    now = now or cn_now()
    try:
        buy_day = _dt.datetime.fromisoformat(str(hold.get("buyTime", ""))).date()
    except Exception:
        buy_day = now.date()
    if buy_day >= now.date():
        return None   # 第1批当日不处理，等次日
    if int(hold.get("planTotal", 0)) <= int(hold.get("qty", 0)):
        hold["secondDone"] = True   # 计划量已买足（小仓位首笔即全量），无需第2批
        return None
    hold["secondDone"] = True
    # 前日收盘价：优先次日行情 st["prev_close"]（即第1批成交日收盘价，最准），持仓回填值兜底
    pc = st.get("prev_close") or hold.get("prevClose") or 0
    px = st.get("price") or 0
    op = st.get("open") or px
    if pc <= 0 or px <= 0:
        W2_STATS["abandon"] += 1
        print(f"  ⏸️  {player['id']} {hold.get('name','')} 第2批放弃（无前收/价格数据，保守起见仅留第1批）")
        return "abandon"
    if px >= pc:
        action, why = "fill", "不破前收"
    elif px > op:
        action, why = "fill", "低开翻红"
    else:
        action, why = "abandon", "低开不翻红"
    if action == "abandon":
        W2_STATS["abandon"] += 1
        print(f"  ⏸️  {player['id']} {hold.get('name','')} 第2批放弃（{why}：收{px:.2f} vs 前收{pc:.2f}），仅留第1批{hold.get('qty',0)}股")
        return "abandon"
    qty = int(hold.get("planTotal", 0)) - int(hold.get("qty", 0))
    if qty < 100:
        W2_STATS["abandon"] += 1
        print(f"  ⏸️  {player['id']} {hold.get('name','')} 第2批可补不足1手（{qty}股），按放弃处理")
        return "abandon"
    amount = qty * px
    fee = max(amount * 0.00025, 5)
    if amount + fee > player["cash"]:
        W2_STATS["abandon"] += 1
        print(f"  ⏸️  {player['id']} {hold.get('name','')} 第2批现金不足（需{amount+fee:.0f} 余{player['cash']:.0f}），放弃")
        return "abandon"
    player["cash"] -= (amount + fee)
    old_qty, old_cost = int(hold["qty"]), float(hold["buyPrice"])
    hold["qty"] = old_qty + qty
    hold["buyPrice"] = (old_cost * old_qty + ((amount + fee) / qty) * qty) / hold["qty"]
    hold["tranche"] = 2
    W2_STATS["fill"] += 1
    player["trades"].append({
        "type": "buy2", "code": hold["code"], "name": hold.get("name", ""),
        "qty": qty, "price": px, "fee": fee,
        "time": now.isoformat(), "reason": f"第2批补仓·{why}",
        "trend": "neutral"
    })
    print(f"  ✅ {player['id']} {hold.get('name','')} 第2批补仓 {qty}股 @{px:.2f}（{why}），累计{hold['qty']}股，新成本{hold['buyPrice']:.2f}")
    return "fill"

BT_TUNE_FILE = "bt_tune.json"

ROLES = {
    # weight：融合层投票权重；conviction：信念强度（越高越不易漂移、越敢自主否决）；
    # patience：耐心/择时严格度（越高越「宁可错过不做错」）；temperament：人格标签（拟人化推送）；
    # sl_atr：W1 止损倍数（D1锋2.5/D2衡2.0/D3镜2.0/D4啸2.0/D5渊2.5/D6焰3.0/D7沉2.5）
    "D1": {"name": "锋", "sl": 7, "tp": 12, "sl_atr": 2.5, "weight": 1.2, "temperament": "锐意进取", "conviction": 1.0, "patience": 0.8},
    "D2": {"name": "衡", "sl": 6, "tp": 8, "sl_atr": 2.0, "weight": 1.0, "temperament": "均衡稳健", "conviction": 1.0, "patience": 1.0},
    "D3": {"name": "镜", "sl": 5, "tp": 6, "sl_atr": 2.0, "weight": 0.9, "temperament": "辩证中立", "conviction": 0.9, "patience": 1.1},
    "D4": {"name": "啸", "sl": 7, "tp": 10, "sl_atr": 2.0, "weight": 1.1, "temperament": "趋势跟随", "conviction": 1.0, "patience": 0.9},
    "D5": {"name": "渊", "sl": 6, "tp": 9, "sl_atr": 2.5, "weight": 1.0, "temperament": "逆向耐心", "conviction": 1.3, "patience": 1.4},
    "D6": {"name": "焰", "sl": 8, "tp": 15, "sl_atr": 3.0, "weight": 0.8, "temperament": "激进搏杀", "conviction": 0.7, "patience": 0.5},
    # D7 周线超卖反转（与前端 ROLE_PARAMS 对齐：sl10/tp25，atrParamsMap sl1.5→W1改2.5/tp3）
    "D7": {"name": "沉", "sl": 10, "tp": 25, "sl_atr": 2.5, "weight": 0.9, "temperament": "长线逆向", "conviction": 1.4, "patience": 1.5},
}

STOCK_POOL = [
    "600519", "000858", "601318", "600036", "000001",
    "601012", "002594", "300750", "600900", "601899",
    "000333", "000651", "600276", "300015", "603259",
    "600887", "000568", "000596", "600809", "002304",
    "601888", "600030", "601211", "000776", "600999",
    "601668", "601390", "601186", "600585", "000895",
    "600009", "601111", "600029", "601021", "002120",
    "300059", "601519", "002230", "300496", "600588",
]

STOCK_INDUSTRY = {
    "600519": "白酒", "000858": "白酒", "000568": "白酒", "000596": "白酒", "600809": "白酒", "002304": "白酒",
    "601318": "保险", "600036": "银行", "000001": "银行",
    "601012": "光伏", "300750": "新能源", "002594": "新能源",
    "600900": "电力", "601899": "有色",
    "000333": "家电", "000651": "家电",
    "600276": "医药", "300015": "医药", "603259": "医药",
    "600887": "食品", "000895": "食品", "601888": "免税",
    "600030": "券商", "601211": "券商", "000776": "券商", "600999": "券商", "300059": "券商",
    "601668": "建筑", "601390": "建筑", "601186": "建筑", "600585": "建材",
    "600009": "机场", "601111": "航空", "600029": "航空", "601021": "航空",
    "002120": "物流", "601519": "金融科技", "002230": "AI", "300496": "AI", "600588": "软件",
}

# ==================== 工具函数 ====================
def ensure_players(data):
    """对齐前端 ensurePlayerD7：data.json 历史快照缺新角色时幂等补齐，
       不动 D1-D6 的持仓/成交/历史。返回是否有新增。"""
    existing = {p.get("id") for p in data.get("players", [])}
    added = False
    for role_id, role in ROLES.items():
        if role_id in existing:
            continue
        data["players"].append({
            "id": role_id, "name": role["name"],
            "cash": INIT_CASH, "holdings": [], "trades": [],
            "asset_history": [INIT_CASH]
        })
        data.setdefault("consecutive_losses", {})[role_id] = 0
        added = True
        print(f"  ➕ 已补齐新角色 {role_id} {role['name']}（初始资金 {INIT_CASH}）")
    return added

def ensure_trade_profit(data):
    """旧交易数据自愈（幂等，对齐前端 ensureTradeProfit）：
    1) 旧版持仓字段名收敛：cost→buyPrice、buyDate→buyTime（旧引擎遗产）
    2) 旧版卖出记录补 profit：旧引擎不写 profit 字段，导致
       - 胜率统计 wins=[t for t in sells if t.get("profit",0)>0] 把盈利卖出计为非盈利
         （D4 胜率被拉低到 0，do_buy 单笔仓位系数从 25% 压到 15%，实盘影响）
       - 前端「已清仓」卡片盈亏显示 +0（误导"不亏不赚"）
       用同角色同 code 的买入记录反算：profit=(卖价-买价)*数量-手续费。"""
    fixed_hold = fixed_profit = 0
    for p in data.get("players", []):
        for h in p.get("holdings") or []:
            if h.get("code"):
                if (h.get("buyPrice") in (None, 0)) and h.get("cost"):
                    h["buyPrice"] = h["cost"]
                    fixed_hold += 1
                if not h.get("buyTime") and h.get("buyDate"):
                    h["buyTime"] = h["buyDate"]
                    fixed_hold += 1
        trades = p.get("trades") or []
        buy_price = {}
        for t in trades:
            if t.get("type") == "buy":
                c = t.get("code") or t.get("stock")
                pr = t.get("price") or 0
                if c and pr > 0 and c not in buy_price:
                    buy_price[c] = pr
        for t in trades:
            if t.get("type") == "sell" and t.get("profit") is None:
                c = t.get("code") or t.get("stock")
                bp = buy_price.get(c)
                if bp:
                    t["profit"] = round((t.get("price", 0) - bp) * (t.get("qty") or 0)
                                        - (t.get("fee") or 0), 2)
                    fixed_profit += 1
    if fixed_hold or fixed_profit:
        print(f"  🔧 交易数据自愈：持仓字段规整 {fixed_hold} 处、卖出记录补 profit {fixed_profit} 笔")
    return data

def record_daily_asset(data, player, total_value, new_day):
    """把当日资产快照记入 assetHistory：每个交易日只记一条（与前端「每日收盘记录一次」同口径）。
    此前每次运行都 append——盘内 9 个 cron（9:35~15:00）会让曲线每日 +9 条、
    x 轴标签重复，日报表失真。new_day=False 时刷新今日槽位（更晚行情更接近收盘价）。"""
    ah = player.get("assetHistory") or player.get("asset_history")
    if ah is None:
        ah = [INIT_CASH]
    if new_day or not ah:
        ah.append(total_value)
        if len(ah) > 252:
            del ah[:-252]
    else:
        ah[-1] = total_value
    player["assetHistory"] = ah
    player["asset_history"] = ah

def backfill_weekday_labels(count, last_update):
    """按 last_update 起每个工作日倒推 count 个日期标签（与前端 ensureDayLabels 同算法）。
    后台旧数据没有 day_labels 时一次性补齐，避免整条曲线共用同一个 x 轴标签。"""
    base = None
    if last_update:
        try:
            base = datetime.fromisoformat(str(last_update).replace("Z", ""))
        except Exception:
            base = None
    if base is None:
        base = cn_now()
    out, d, guard = [], base, 0
    while len(out) < count and guard < count * 3 + 10:
        if d.weekday() < 5:
            out.insert(0, d.strftime("%m-%d"))
        d -= timedelta(days=1)
        guard += 1
    return out[:count]

def align_day_labels(data):
    """日期标签与资产快照序列等长（前端收益曲线/本月收益图的 x 轴用）。
    对齐口径：与 players[0]（前端图表基准角色）的 assetHistory 等长；
    长度不匹配（新增记录/旧数据缺标签/历史按 max_len 补齐过）时按 last_update
    工作日倒推重建——而非今天日期重复填充，那会让整条曲线共用同一个 x 轴标签。"""
    ref = data["players"][0] if data.get("players") else None
    ref_len = len((ref.get("assetHistory") or ref.get("asset_history") or [])) if ref else 0
    day_labels = data.setdefault("day_labels", [])
    if len(day_labels) != ref_len:
        day_labels[:] = backfill_weekday_labels(ref_len, data.get("last_update"))
    return day_labels

def load_data():
    if os.path.exists("data.json"):
        with open("data.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        ensure_players(data)
        ensure_trade_profit(data)
        return data
    data = {"players": [], "last_update": cn_now().isoformat(),
            "consecutive_losses": {}, "market_trend": "neutral",
            "role_stats": {}, "role_trend_stats": {}, "tuned_weights": {}}
    for role_id, role in ROLES.items():
        data["players"].append({
            "id": role_id, "name": role["name"],
            "cash": INIT_CASH, "holdings": [], "trades": [],
            "asset_history": [INIT_CASH]
        })
        data["consecutive_losses"][role_id] = 0

    # 应用历史自适应参数（上次调优后的止损/止盈）
    for r, v in (data.get("tuned_roles") or {}).items():
        if r in ROLES:
            ROLES[r]["sl"] = v.get("sl", ROLES[r]["sl"])
            ROLES[r]["tp"] = v.get("tp", ROLES[r]["tp"])
    return data

def load_bt_tune():
    """读取前端回测调参文件 bt_tune.json（面板「复制 bt_tune.json」→ 放到仓库根目录）。
    这是"历史回测 → 实盘"的闭环通道：面板跑完六角色回测后，按回撤/盈亏比/胜率
    自动换算出的止损、止盈、单笔仓位上限、角色开关，会在这里作用到真实交易。
    文件不存在时静默跳过，行为与之前完全一致。"""
    if not os.path.exists(BT_TUNE_FILE):
        return []
    try:
        with open(BT_TUNE_FILE, "r", encoding="utf-8") as f:
            t = json.load(f)
    except Exception as e:
        print(f"  ⚠️  {BT_TUNE_FILE} 解析失败，忽略：{e}")
        return []
    notes = []
    for rid, v in (t.get("roles") or {}).items():
        if rid not in ROLES or not isinstance(v, dict):
            continue
        role = ROLES[rid]
        if isinstance(v.get("sl"), (int, float)):
            role["sl"] = round(min(max(float(v["sl"]), SL_MIN), SL_MAX), 1)
        if isinstance(v.get("tp"), (int, float)):
            role["tp"] = round(min(max(float(v["tp"]), TP_MIN), TP_MAX), 1)
        if isinstance(v.get("pos_cap"), (int, float)):
            role["pos_cap"] = round(min(max(float(v["pos_cap"]), 5.0), 30.0), 1) / 100.0
        if isinstance(v.get("weight"), (int, float)):   # 【T5 归因】回测略降权重抑制杂项亏损
            role["weight"] = round(min(max(float(v["weight"]), 0.3), 1.5), 2)
        if "enabled" in v:
            role["enabled"] = bool(v["enabled"])
        parts = [f"{rid}{role['name']} 止损{role['sl']}% / 止盈{role['tp']}% / 单笔≤{int((role.get('pos_cap') or 0.2)*100)}%"]
        if isinstance(v.get("weight"), (int, float)):
            parts.append(f"权重{role['weight']}")
        if v.get("tune_note"):
            parts.append(v["tune_note"])
        parts.append("" if role.get("enabled", True) else "（暂停开仓）")
        notes.append(" ".join(p for p in parts if p))
    if notes:
        print("  ⚙️  回测调参已生效（bt_tune.json）：" + "；".join(notes))
    return notes


def refresh_archive_and_hb(data):
    """【保存前定稿】用最终版 limit_decoded 覆盖当天归档，再重建高度宽度。

    为什么要放在 save_data 里：归档与 height_breadth 原先写在 limit_decoded 重建之前，
    读到的是上一轮留在 data.json 里的池子，导致「当日宽度」滞后一轮；11-19 更严重——
    盘中几次运行把 41 家/4 板写成 19 家/3 板，再被更早的 8 家盖住。
    放在落盘前这一刻，读到的一定是当轮最新池子。
    """
    ld = data.get("limit_decoded") or {}
    td = str(ld.get("trade_date") or "")[:10]
    rows = ld.get("zt_rows") or []
    if td and rows:
        arc = data.setdefault("zt_archive", {})
        _new = [{"c": str(x.get("code")), "n": x.get("name"),
                 "lb": int(x.get("lbc") or 0), "hy": x.get("hybk") or ""} for x in rows]
        _old = arc.get(td) or []
        closed = cn_now().hour >= 15
        new_peak = max((x["lb"] for x in _new), default=0)
        old_peak = max((x["lb"] for x in _old), default=0)
        if closed or not _old or len(_new) >= len(_old) or new_peak > old_peak:
            arc[td] = _new
        for k in sorted(arc.keys())[:-120]:
            arc.pop(k, None)
    try:
        hb = build_height_breadth(data)
        if hb:
            data["height_breadth"] = hb
    except Exception as e:
        print(f"  ⚠ 高度宽度重建失败：{e}")


def save_data(data):
    try:
        refresh_archive_and_hb(data)
    except Exception as e:
        print(f"  ⚠ 归档定稿失败：{e}")
    try:
        update_role_metrics(data)
    except Exception as e:
        print(f"  ⚠ 指标计算失败：{e}")
    data["last_update"] = cn_now().isoformat()
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def is_trade_time():
    now = cn_now()
    if now.weekday() >= 5: return False
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)

def is_close_time():
    now = cn_now()
    if now.weekday() >= 5: return False
    hm = now.hour * 100 + now.minute
    # 收盘总结窗口放宽到 15:00-15:55：GitHub Actions 定时任务排队延迟常见
    # （原 10 分钟窗口内跑晚就直接改走交易逻辑，每日小结被静默跳过）
    # 窗口 15:00-16:00：GitHub Actions cron 排队延迟常见（实测 14~46 分钟），
    # 原 10 分钟窗口一旦排晚就改走交易逻辑，每日小结被静默跳过。
    # 有 data.json 的 last_daily_push 去重标记，放宽不会重复推送。
    # 【放宽】原先 15:00-16:00 一小时窗口，GitHub 排队一延迟就整天跳过（2026-11-20 就是这样丢的）。
    # 改成「15:00 之后当天任意时间」——去重靠 last_daily_push，多跑几轮也不会重复推送。
    return hm >= 1500

def get_market_trend():
    """【大盘择时】上证指数趋势判断"""
    try:
        url = "https://qt.gtimg.cn/q=sh000001"
        resp = requests.get(url, timeout=10)
        resp.encoding = "gbk"
        arr = resp.text.split("~")
        if len(arr) < 40: return "neutral"
        price = float(arr[3])
        
        kline_url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000001,day,,,30,qfq"
        kresp = requests.get(kline_url, timeout=10)
        kdata = kresp.json()
        klines = kdata.get("data", {}).get("sh000001", {}).get("qfqday") or \
                 kdata.get("data", {}).get("sh000001", {}).get("day") or []
        closes = [float(k[2]) for k in klines[-30:]] if klines else []
        if len(closes) < 20: return "neutral"
        
        ma20 = sum(closes[-20:]) / 20
        ma5 = sum(closes[-5:]) / 5
        if price > ma20 and ma5 > ma20: return "bull"
        elif price < ma20 and ma5 < ma20: return "bear"
        else: return "neutral"
    except Exception as e:
        print(f"  大盘趋势获取失败: {e}")
        return "neutral"

def get_sector_strength(all_stock_data):
    """【板块轮动】计算各板块平均涨幅，返回强势板块排序"""
    sector_chg = {}
    for code, st in all_stock_data.items():
        industry = STOCK_INDUSTRY.get(code, "其他")
        if industry not in sector_chg:
            sector_chg[industry] = []
        sector_chg[industry].append(st["chg"])
    sector_avg = {}
    for industry, chgs in sector_chg.items():
        if len(chgs) >= 2:
            sector_avg[industry] = sum(chgs) / len(chgs)
    sorted_sectors = sorted(sector_avg.items(), key=lambda x: x[1], reverse=True)
    return [s[0] for s in sorted_sectors[:5]]

def get_margin_data(days=90):
    """【融资杠杆】抓取两市融资融券历史（东方财富），返回 {ok, rows, latest}。
    rows: [{date, rzye(万亿), rzyezb(占流通市值%), rjme(当日融资净买入亿)}...] 按日期升序。
    融资余额/占流通市值比是市场"杠杆温度计"：过高→杠杆过热(注意风险)，持续去化→恐慌出清(或可抄底)。"""
    try:
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
               "reportName=RPTA_RZRQ_LSHJ&columns=ALL&source=WEB"
               f"&sortColumns=dim_date&sortTypes=-1&pageNumber=1&pageSize={days}")
        resp = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
        result = resp.json().get("result") or {}
        raw = result.get("data") or []
        rows = []
        for r in raw:
            date = (r.get("DIM_DATE") or "")[:10]
            rzye = r.get("RZYE") or 0          # 融资余额(元)
            rzyezb = r.get("RZYEZB") or 0      # 占流通市值比(%)
            rjme = r.get("RZJME") or 0         # 当日融资净买入(元)
            if date:
                rows.append({"date": date,
                             "rzye": round(rzye / 1e12, 4),     # 万亿
                             "rzyezb": round(rzyezb, 3),        # %
                             "rjme": round(rjme / 1e8, 2)})     # 亿
        rows.reverse()   # 升序(旧→新)
        if len(rows) < 20:
            return {"ok": False}
        return {"ok": True, "rows": rows, "latest": rows[-1]}
    except Exception as e:
        print(f"  融资杠杆数据获取失败: {e}")
        return {"ok": False}

def margin_risk_signal(margin):
    """【融资杠杆信号】结合历史分位 + 杠杆去化/堆积趋势，给出风险/抄底提示。
    返回 dict: {level, emoji, title, advice, rzye, rzyezb, pct_zb, trend5, trend10, dd_from_peak}
      level: overheat(过热·注意风险)/watch(关注)/neutral(观望)/bottom(杠杆出清·或可抄底)/na"""
    if not margin or not margin.get("ok"):
        return {"level": "na"}
    rows = margin["rows"]
    latest = rows[-1]
    zb = latest["rzyezb"]                       # 当前占流通市值比(%)
    zb_hist = [r["rzyezb"] for r in rows]
    n = len(zb_hist)
    pct = sum(1 for v in zb_hist if v <= zb) / n * 100   # 历史分位 0-100
    trend5 = sum(r["rjme"] for r in rows[-5:])           # 近5日融资净买入(亿)
    trend10 = sum(r["rjme"] for r in rows[-10:])         # 近10日(亿)
    zmax = max(r["rzye"] for r in rows)
    dd_from_peak = (latest["rzye"] / zmax - 1) * 100 if zmax else 0
    sig = {"level": "neutral", "rzye": latest["rzye"], "rzyezb": zb,
           "pct_zb": round(pct), "trend5": round(trend5), "trend10": round(trend10),
           "dd_from_peak": round(dd_from_peak, 1), "window": n}
    # ①过热：占流通比历史高分位(≥75%) 或 杠杆快速堆积(10日大额净买入且绝对水平偏高)
    if pct >= 75 or (trend10 > 400 and zb >= 2.5):
        sig.update({"level": "overheat", "emoji": "🔴", "title": "杠杆过热 · 注意风险",
                    "advice": f"融资余额占流通市值 {zb:.2f}%（近{n}日 {pct:.0f}% 分位），近10日融资净买入 {trend10:+.0f} 亿。"
                              f"杠杆快速堆积，一旦回调容易踩踏，建议降低仓位、不追高、收紧止损。"})
    # ②抄底窗口：占流通比历史低分位(≤30%) 且 杠杆持续去化(净偿还)
    elif pct <= 30 and trend10 < 0:
        sig.update({"level": "bottom", "emoji": "🟢", "title": "杠杆出清 · 或可分批抄底",
                    "advice": f"融资余额占流通市值 {zb:.2f}%（近{n}日 {pct:.0f}% 分位），近10日融资净偿还 {abs(trend10):.0f} 亿，"
                              f"较阶段高点回落 {abs(dd_from_peak):.1f}%。杠杆去化充分、恐慌盘出清后往往是阶段底部，可小仓分批低吸。"})
    # ③关注：接近两端
    elif pct >= 60 or pct <= 40:
        sig.update({"level": "watch", "emoji": "🟡", "title": "杠杆中性 · 留意方向",
                    "advice": f"融资余额占流通市值 {zb:.2f}%（{pct:.0f}% 分位），近10日净买入 {trend10:+.0f} 亿。方向不明，轻仓观察。"})
    else:
        sig.update({"emoji": "⚪", "title": "杠杆平稳",
                    "advice": f"融资余额占流通市值 {zb:.2f}%（{pct:.0f}% 分位），近10日净买入 {trend10:+.0f} 亿，杠杆水平中性。"})
    return sig

def get_northbound_flow():
    """【北向资金监控】获取北向资金净流入，返回：bull(大幅流入)/bear(大幅流出)/neutral"""
    try:
        url = "https://push2.eastmoney.com/api/qt/kamt/get?fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55,f56&ut=b2884a393a59ad64002292a3e90d46a5"
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        data = resp.json().get("data", {})
        sh_in = data.get("hk2sh", {}).get("dayNetAmtIn", 0) or 0
        sz_in = data.get("hk2sz", {}).get("dayNetAmtIn", 0) or 0
        total = (sh_in + sz_in) / 100000000  # 转换为亿
        print(f"  🌍 北向资金净流入：{total:+.2f}亿")
        if total > 30:
            return "bull"  # 大幅流入>30亿，看多
        elif total < -30:
            return "bear"  # 大幅流出>30亿，看空
        else:
            return "neutral"
    except Exception as e:
        print(f"  北向资金获取失败: {e}")
        return "neutral"

# ==================== 涨跌解读 / 题材雷达 / 机构研报（东财多源采集） ====================

EM_API_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://data.eastmoney.com/",
}

def _em_json(url, params=None, timeout=15):
    """东财 JSON GET，统一异常保护，失败返回 None"""
    try:
        r = requests.get(url, params=params, timeout=timeout, headers=EM_API_HEADERS)
        return r.json()
    except Exception as e:
        print(f"  [warn] 东财接口失败: {e}")
        return None

def _fetch_pools_one_day(date_str, pagesize):
    """抓某一天涨停/跌停池（date_str=YYYYMMDD）。
    翻页拉全市场：接口单页最多 pagesize 条，按返回的 tc(全市场总数)逐页补齐，
    避免百股涨停的活跃日只拿到第一页（旧版 pagesize=80 单页，82家就会被砍2只）。"""
    out = {"ok": False, "date": date_str, "zt": [], "dt": [], "zt_tc": 0, "dt_tc": 0}

    def _fetch_pool(url, sort, max_pages=25):
        """翻页拉全某个池子，返回 (原始行列表, tc全市场总数)。按代码去重防翻页重叠。"""
        rows, seen, tc, qdate = [], set(), 0, None
        for page in range(max_pages):
            j = _em_json(url, params={
                "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
                "Pageindex": page, "pagesize": pagesize, "sort": sort, "date": date_str})
            if not (j and j.get("data")):
                break
            d = j["data"]
            tc = int(d.get("tc") or 0)
            qdate = d.get("qdate") or qdate
            pool = d.get("pool") or []
            fresh = 0
            for p in pool:
                code = p.get("c", "")
                if code and code in seen:
                    continue
                seen.add(code)
                rows.append(p)
                fresh += 1
            # 拉满 tc、或本页无新增/空页 → 收工
            if not pool or fresh == 0 or (tc and len(rows) >= tc):
                break
        return rows, tc, qdate

    zt_raw, out["zt_tc"], qdate = _fetch_pool("https://push2ex.eastmoney.com/getTopicZTPool", "fbt:asc")
    for p in zt_raw:
        fbt = p.get("fbt") or 0
        lbc = int(p.get("lbc") or 0)
        out["zt"].append({
            "code": p.get("c", ""), "name": p.get("n", ""),
            "zdp": round(float(p.get("zdp") or 0), 2),
            "lbc": lbc,                                               # 连板数
            "limit_type": "连板" if lbc >= 2 else "首板",              # 涨停类型（情绪梯队模块字段）
            "fund": round(float(p.get("fund") or 0) / 1e8, 2),          # 封单额(亿)
            "hs": round(float(p.get("hs") or 0), 1),                    # 换手率%
            "zbc": int(p.get("zbc") or 0),                              # 炸板次数
            "hybk": p.get("hybk") or "其他",
            "fbt": "%02d:%02d" % (fbt // 10000, (fbt // 100) % 100) if fbt else "--",
            "ltsz": round(float(p.get("ltsz") or 0) / 1e8, 1),          # 流通市值(亿)
        })
    dt_raw, out["dt_tc"], _ = _fetch_pool("https://push2ex.eastmoney.com/getTopicDTPool", "fund:asc")
    for p in dt_raw:
        out["dt"].append({
            "code": p.get("c", ""), "name": p.get("n", ""),
            "zdp": round(float(p.get("zdp") or 0), 2),
            "days": int(p.get("days") or 0),                            # 连续跌停天数
            "hs": round(float(p.get("hs") or 0), 1),
            "hybk": p.get("hybk") or "其他",
            "ltsz": round(float(p.get("ltsz") or 0) / 1e8, 1),
        })
    # 【关键校验】东财对无数据/未来日期会兜底返回最近一天，但 qdate 写明真实归属日。
    # 不校验就会把“昨天”的数据当成“今天”，导致昨日池与今日池自比、晋级率恒 0。
    out["qdate"] = str(qdate) if qdate else date_str
    # qdate 是「查询上下文日」，不是数据归属日：
    #   请求未来/无数据日 → 东财兜底返回最近一天，此时 qdate < 请求日（这才是拿旧数据顶包）
    #   请求历史日     → qdate 会等于当前日（> 请求日），数据本身仍是对应那天的
    # 所以只在 qdate 比请求日还早时才判无效。
    if qdate and str(qdate) < str(date_str):
        out["ok"] = False
        out["mismatch"] = True
        return out
    out["ok"] = bool(out["zt"] or out["dt"])
    out["trade_date"] = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    return out

def get_limit_pools(pagesize=80):
    """【涨跌解读】涨停/跌停池。当天无数据（节假日/盘后未生成）自动向前回退最多5天。
    返回带 pool_date：数据实际归属的交易日（YYYYMMDD）。
    关键：周末东财会兜底返回上个交易日的池（tc 非 0），若把周六当归属日，
    下游「昨日涨停表现」回退一天拿到的还是同一个池（晋级率恒 0、赚钱效应恒 100% 自比）。
    故周末直接跳过，只认工作日里第一个有数据的日期；节假日东财返回空，自然继续回退。"""
    last = {"ok": False, "zt": [], "dt": []}
    for k in range(6):
        ds = (cn_now() - timedelta(days=k)).strftime("%Y%m%d")
        d = datetime.strptime(ds, "%Y%m%d")
        if d.weekday() >= 5:
            continue  # 周末：东财兜底数据归属上一交易日，不当成池日期
        last = _fetch_pools_one_day(ds, pagesize)
        if last["ok"]:
            last["pool_date"] = str(last.get("qdate") or ds)
            return last
    return last

def _tx_prefix(code):
    """A股代码 → 腾讯行情前缀（6→sh，0/3→sz，4/8→bj）"""
    if code.startswith(("6", "9")):
        return "sh"
    if code.startswith(("0", "3", "2")):
        return "sz"
    if code.startswith(("4", "8")):
        return "bj"
    return "sh"

def build_yesterday_perf(zt_today, pool_date=None):
    """【情绪梯队数据层】昨日涨停股今日表现 + 真实晋级率。
    pool_date: 当前涨停池的实际交易日（YYYYMMDD，来自 get_limit_pools 的 pool_date）。
    回退从 pool_date 的前一天开始——周末/节假日时“昨天”是最近交易日的前一交易日，
    而不是今天往前一天（那会拿到同一个池自己比自己，晋级率恒 0）。
    拉昨日涨停池，用腾讯批量报价取今日涨跌幅：
      rows: [{code,name,yesterday_board_count,today_pct,is_zt_today,lbc_today}]
      promote: {base_1to2, hit_1to2, base_2to3, hit_2to3, basis}
        - 首板晋级 = 昨日1板股今日仍涨停且连板≥2；二进三 = 昨日2板股今日涨停且连板≥3
    验收标准4：任一数据源缺失 → ok=False + reason，前端返回 unknown，不用默认值糊弄。"""
    out = {"ok": False, "rows": [], "promote": None, "basis": "昨日池实绩", "reason": ""}
    base = datetime.strptime(pool_date, "%Y%m%d") if pool_date else (cn_now() - timedelta(days=1))
    prev_zt = None
    for k in range(1, 8):
        ds = (base - timedelta(days=k)).strftime("%Y%m%d")
        d = datetime.strptime(ds, "%Y%m%d")
        if d.weekday() >= 5:
            continue  # 周末无交易，跳过（东财对周末日期同样兜底返回上一交易日数据）
        prev = _fetch_pools_one_day(ds, 100)
        if prev.get("zt"):
            prev_zt = prev["zt"]
            break
    if not prev_zt:
        out["reason"] = "昨日涨停池不可得（回退5天均无数据）"
        return out
    # 【完整性校验】昨日池与今日池完全相同 → 说明取到了同一个交易日的数据，
    # 自比自会让晋级率恒 0，必须判为不可用，而不是给一个假数字。
    today_codes = {s["code"] for s in (zt_today or [])}
    prev_codes = {s["code"] for s in prev_zt}
    if today_codes and today_codes == prev_codes:
        out["reason"] = "昨日池与今日池完全相同（同一交易日），晋级率不可用"
        return out

    codes = [s["code"] for s in prev_zt]
    quotes = {}
    for i in range(0, len(codes), 50):  # 腾讯批量报价分批，防URL过长
        batch = codes[i:i + 50]
        quotes.update(_tx_quotes([_tx_prefix(c) + c for c in batch]))
    today_map = {s["code"]: s for s in (zt_today or [])}
    rows, got = [], 0
    for s in prev_zt:
        q = quotes.get(s["code"]) or {}
        pct = q.get("f3")
        if pct is None:
            continue  # 报价缺失 → 该行不计入（保持均值干净）
        got += 1
        t = today_map.get(s["code"])
        rows.append({"code": s["code"], "name": s["name"],
                     "yesterday_board_count": s["lbc"],
                     "today_pct": round(float(pct), 2),
                     "is_zt_today": bool(t), "lbc_today": (t or {}).get("lbc", 0)})
    if got < len(prev_zt) * 0.5:
        out["reason"] = f"腾讯报价缺失过多（{got}/{len(prev_zt)}）"
        return out
    base1 = [s for s in prev_zt if s["lbc"] == 1]
    base2 = [s for s in prev_zt if s["lbc"] == 2]
    def _upgraded(s, need):
        lb = (today_map.get(s["code"]) or {}).get("lbc") or 0
        return lb >= need and lb > (s.get("lbc") or 0)
    hit1 = sum(1 for s in base1 if _upgraded(s, 2))
    hit2 = sum(1 for s in base2 if _upgraded(s, 3))
    out.update({"ok": True, "rows": rows,
                "promote": {"base_1to2": len(base1), "hit_1to2": hit1,
                            "base_2to3": len(base2), "hit_2to3": hit2},
                "asof": cn_now().strftime("%Y-%m-%d %H:%M")})
    return out

def build_theme_radar(zt, dt=None, prev_snap=None, zt_tc=None, dt_tc=None):
    """【题材雷达·周期表】涨停池按行业板块聚合成题材：连板梯队/封单资金/阶段判断。
    stage: 启动🌱(新出现) 发酵🚀(家数/高度升) 高潮🔥(高度3+或家数6+) 退潮🌊(家数/高度降) 持续▶️
    prev_snap: data['theme_history'] 里最近一个交易日的 {题材: {n, max_lb}}，用于环比定阶段。
    zt_tc/dt_tc: 接口返回的全市场涨停/跌停总数（tc），用于面板展示与完整性核对。
    """
    themes = {}
    for s in zt:
        name = s["hybk"]
        t = themes.setdefault(name, {"name": name, "n": 0, "max_lb": 0, "lb_sum": 0,
                                     "seal": 0.0, "boom": 0, "stocks": [], "_members": []})
        t["n"] += 1
        t["max_lb"] = max(t["max_lb"], s["lbc"])
        t["lb_sum"] += s["lbc"]
        t["seal"] = round(t["seal"] + s["fund"], 2)
        t["boom"] += s["zbc"]
        t["_members"].append({"zdp": s.get("zdp", 0), "lbc": s["lbc"]})
        t["stocks"].append({"name": s["name"], "code": s["code"], "lbc": s["lbc"], "fund": s["fund"]})
    rows = []
    for t in themes.values():
        n, max_lb = t["n"], t["max_lb"]
        avg_lb = t["lb_sum"] / n if n else 0
        prev = (prev_snap or {}).get(t["name"]) or {}
        p_n, p_max = prev.get("n", 0), prev.get("max_lb", 0)
        if max_lb >= 4 or (max_lb >= 3 and n >= 6):
            stage, emoji = "高潮", "🔥"
        elif max_lb >= 2 and n >= p_n and max_lb >= p_max:
            stage, emoji = "发酵", "🚀"
        elif p_n == 0 and n <= 3 and max_lb <= 1:
            stage, emoji = "启动", "🌱"
        elif n < p_n or max_lb < p_max:
            stage, emoji = "退潮", "🌊"
        else:
            stage, emoji = "持续", "▶️"
        # 板块热度字段（情绪梯队/反包「板块扩散期」判定用）：
        # sector_pct = 成员股当日涨幅均值（无独立板块指数口径时的诚实近似，前端标注）
        sector_pct = round(sum(s.get("zdp", 0) for s in t["_members"]) / n, 2) if n else 0
        rows.append({**t, "avg_lb": round(avg_lb, 1), "stage": stage, "emoji": emoji,
                     "p_n": p_n, "delta_n": n - p_n,
                     "sector_pct": sector_pct, "sector_limit_count": n,
                     "stocks": sorted(t["stocks"], key=lambda x: -x["lbc"])[:6]})
        rows[-1].pop("_members", None)  # 内部聚合字段不输出
    rows.sort(key=lambda r: (-r["max_lb"], -r["n"], -r["seal"]))
    for i, r in enumerate(rows):  # 板块排名：按连板高度+家数+封单综合序的位次
        r["sector_rank"] = i + 1
    ladder = {"lb4": [], "lb3": [], "lb2": [], "lb1": []}
    for s in zt:
        lb = s["lbc"]
        key = "lb4" if lb >= 4 else ("lb3" if lb == 3 else ("lb2" if lb == 2 else "lb1"))
        ladder[key].append({"name": s["name"], "code": s["code"], "lbc": lb,
                            "hybk": s["hybk"], "fund": s["fund"]})
    return {"ok": bool(rows), "themes": rows[:14], "ladder": ladder,
            "zt_count": len(zt), "dt_count": len(dt or []),
            "zt_tc": int(zt_tc or len(zt)), "dt_tc": int(dt_tc or len(dt or [])),
            "asof": cn_now().strftime("%Y-%m-%d %H:%M")}

def _limit_decode_text(s):
    """单只涨停股异动归因（模板化，基于连板/封板时间/炸板/封单/换手）"""
    bits = []
    if s["lbc"] >= 4:
        bits.append(f"{s['hybk']}方向总龙头，{s['lbc']}连板，市场最高标，资金抱团+情绪标杆")
    elif s["lbc"] == 3:
        bits.append(f"{s['hybk']}方向3板高标，题材已进入主升，持股者盛宴、追高风险剧增")
    elif s["lbc"] == 2:
        bits.append(f"{s['hybk']}方向2板，题材发酵中段，明日是3进4的关键验证")
    else:
        bits.append(f"{s['hybk']}方向首板，题材扩散或新方向试探，关注次日能否连板确认")
    if s["fbt"] <= "09:35":
        bits.append("早盘快速封板，资金抢筹坚决，隔日溢价概率高")
    elif s["fbt"] >= "14:30":
        bits.append("尾盘偷袭封板，封板质量偏弱，谨防次日高开低走")
    if s["zbc"] >= 3:
        bits.append(f"盘中炸板{s['zbc']}次，多空分歧巨大，封板不牢")
    if s["fund"] >= 2:
        bits.append(f"封单{s['fund']}亿，封板结实")
    if s["hs"] >= 15:
        bits.append(f"换手率{s['hs']}%，筹码剧烈交换")
    return "；".join(bits) + "。"

def build_limit_decoded(zt, dt, zt_tc=None, dt_tc=None):
    """【涨跌解读】涨停明细+归因、统计摘要、跌停统计。zt/dt 为全市场涨停/跌停池（翻页拉全）。"""
    n_zt, n_dt = len(zt), len(dt)
    boom = sum(s["zbc"] for s in zt)
    max_lb = max([s["lbc"] for s in zt], default=0)
    early = sum(1 for s in zt if s["fbt"] <= "09:35")
    seal_sum = round(sum(s["fund"] for s in zt), 1)
    zt_rows = []
    for s in zt:
        zt_rows.append({**s, "decode": _limit_decode_text(s)})
    zt_rows.sort(key=lambda s: (-s["lbc"], s["fbt"]))
    dt_rows = sorted(dt, key=lambda s: (-s["days"], s["name"]))
    # 市场情绪定性
    if n_zt >= 80 and max_lb >= 5:
        mood, mood_emoji = "亢奋", "🔥"
    elif n_zt >= 50 and max_lb >= 3:
        mood, mood_emoji = "活跃", "📈"
    elif n_zt >= 30:
        mood, mood_emoji = "温和", "🌤"
    else:
        mood, mood_emoji = "低迷", "🧊"
    return {"ok": bool(zt or dt), "zt_rows": zt_rows[:500], "dt_rows": dt_rows[:200],
            "zt_count": n_zt, "dt_count": n_dt,
            "zt_tc": int(zt_tc or n_zt), "dt_tc": int(dt_tc or n_dt),
            "boom": boom, "max_lb": max_lb,
            "early": early, "seal_sum": seal_sum, "mood": mood, "mood_emoji": mood_emoji,
            "asof": cn_now().strftime("%Y-%m-%d %H:%M")}

def get_research_reports(days=7, pagesize=60):
    """【机构研报】东财研报中心个股研报流（标题/机构/评级/目标价/预测PE）"""
    end = cn_now().strftime("%Y-%m-%d")
    begin = (cn_now() - timedelta(days=days)).strftime("%Y-%m-%d")
    j = _em_json("https://reportapi.eastmoney.com/report/list", params={
        "pageSize": pagesize, "industry": "*", "rating": "", "ratingChange": "",
        "beginTime": begin, "endTime": end, "pageNo": 1, "qType": 0})
    rows = []
    for r in (j or {}).get("data", []) or []:
        aim = r.get("indvAimPriceT")
        pe = r.get("predictThisYearPe")
        rows.append({
            "title": r.get("title", ""), "code": r.get("stockCode", ""),
            "name": r.get("stockName", ""), "org": r.get("orgSName", ""),
            "rating": r.get("emRatingName", ""),
            "aim": round(float(aim), 2) if aim else None,
            "pe": round(float(pe), 1) if pe else None,
            "industry": r.get("industryName", ""),
            "date": (r.get("publishDate") or "")[:10],
            "url": f"https://data.eastmoney.com/report/zw_stock.jshtml?infocode={r.get('infoCode', '')}",
        })
    return rows

def get_org_surveys(days=3, pagesize=40):
    """【机构调研】东财机构调研动态（近期接受调研的股票+机构数）"""
    begin = (cn_now() - timedelta(days=days)).strftime("%Y-%m-%d")
    j = _em_json("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
        "sortColumns": "NOTICE_DATE,SECURITY_CODE", "sortTypes": "-1,1",
        "pageSize": pagesize, "pageNumber": 1, "reportName": "RPT_ORG_SURVEYNEW",
        "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,RECEIVE_START_DATE,RECEIVE_OBJECT,RECEIVE_WAY_EXPLAIN,NUM,SUM"})
    rows = []
    for r in ((j or {}).get("result") or {}).get("data", []) or []:
        rows.append({
            "code": r.get("SECURITY_CODE", ""), "name": r.get("SECURITY_NAME_ABBR", ""),
            "date": (r.get("RECEIVE_START_DATE") or r.get("NOTICE_DATE") or "")[:10],
            "orgs": r.get("RECEIVE_OBJECT", ""),
            "num": int(r.get("NUM") or 0),          # 本期调研机构家数
            "sum": int(r.get("SUM") or 0),          # 年内累计调研次数
            "way": r.get("RECEIVE_WAY_EXPLAIN", ""),
        })
    return rows

def build_research_block(reports, surveys):
    """【机构研报板块】研报流 + 高频共识雷达（多机构同期覆盖）+ 调研动态"""
    cons = {}
    for r in reports:
        c = cons.setdefault(r["code"], {"code": r["code"], "name": r["name"],
                                        "orgs": [], "n": 0, "rating": r["rating"],
                                        "aim": r.get("aim"), "pe": r.get("pe"),
                                        "industry": r.get("industry", ""), "date": r["date"]})
        if r["org"] and r["org"] not in c["orgs"]:
            c["orgs"].append(r["org"])
        c["n"] += 1
        if r.get("aim") and not c.get("aim"):
            c["aim"] = r["aim"]
    cons_rows = [c for c in cons.values() if len(c["orgs"]) >= 2]
    cons_rows.sort(key=lambda c: (-len(c["orgs"]), -c["n"]))
    return {"ok": bool(reports or surveys), "reports": reports[:40],
            "consensus": cons_rows[:12], "surveys": surveys[:25],
            "asof": cn_now().strftime("%Y-%m-%d %H:%M")}

def get_index_kline(index_code="sh000001", count=60):
    """【大盘K线走势】抓取指数日K（开收高低），用于判断趋势/形态，不只看收盘"""
    try:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={index_code},day,,,{count},qfq"
        kdata = requests.get(url, timeout=10).json()
        klines = kdata.get("data", {}).get(index_code, {}).get("qfqday") or \
                 kdata.get("data", {}).get(index_code, {}).get("day") or []
        rows = []
        for k in klines[-count:]:
            rows.append({"date": k[0], "open": float(k[1]), "close": float(k[2]),
                         "high": float(k[3]), "low": float(k[4]), "vol": float(k[5]) if len(k) > 5 else 0})
        return rows
    except Exception as e:
        print(f"  大盘K线获取失败: {e}")
        return []

def get_market_volume(count=20):
    """【大盘总体成交量】两市成交量（上证+深证日K成交量，单位亿手）。数据源：新浪（数据中心友好）"""
    def sina_vol(symbol):
        url = f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=5&datalen={count}"
        j = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}).json()
        # 新浪 volume 单位：股 → /1e10 得 亿手
        return [{"date": k["day"], "vol": float(k["volume"]) / 1e10} for k in (j or [])]
    try:
        sh = sina_vol("sh000001")
        sz = sina_vol("sz399001")
    except Exception as e:
        print(f"  大盘成交量获取失败: {e}")
        return None
    n = min(len(sh), len(sz))
    if n == 0:
        return None
    dates = [sh[-n + i]["date"] for i in range(n)]
    total = [sh[-n + i]["vol"] + sz[-n + i]["vol"] for i in range(n)]
    ma5 = [sum(total[max(0, i - 4):i + 1]) / min(5, i + 1) for i in range(n)]
    return {"dates": dates, "total": total, "ma5": ma5, "latest": total[-1] if total else 0,
            "ma5_latest": ma5[-1] if ma5 else 0, "vs_ma5": (total[-1] / ma5[-1] - 1) * 100 if ma5 and ma5[-1] else 0}

def _em_ulist(secids):
    """东方财富批量实时报价（数字字段）"""
    url = "https://push2.eastmoney.com/api/qt/ulist.np/get?secids=" + ",".join(secids) + \
          "&fields=f2,f3,f12,f14,f57,f62&fltt=2&invt=2&_=" + str(int(__import__("time").time() * 1000))
    try:
        j = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"}).json()
        return {it.get("f12"): it for it in (j.get("data", {}) or {}).get("diff", []) if it}
    except Exception as e:
        print(f"  ETF实时报价失败: {e}")
        return {}

def _tx_quotes(codes):
    """腾讯 qt.gtimg.cn 批量实时报价（codes 带交易所前缀，如 sh510300），东方财富不可用时的兜底"""
    import urllib.request
    try:
        url = "https://qt.gtimg.cn/q=" + ",".join(codes)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        text = raw.decode("gbk", "ignore")
        out = {}
        for line in text.split(";"):
            # 腾讯响应以 ";\n" 分隔：除首行外每行带 \n 前缀，re.match 锚定行首会漏掉
            # 后续所有代码（旧 bug：批量报价只解析出第一个代码，静默返回残缺数据）。
            m = re.search(r'v_(\w+)="(.+)"', line)
            if not m:
                continue
            arr = m.group(2).split("~")
            if len(arr) < 33:
                continue
            code = m.group(1)[2:]
            out[code] = {"f12": code, "f2": float(arr[3]),
                         "f3": float(arr[32]) if arr[32] else 0,
                         "f14": arr[1], "f57": float(arr[37]) if arr[37] else 0}
        return out
    except Exception as e:
        print(f"  腾讯报价兜底失败: {e}")
        return {}

def detect_national_team():
    """【国家队资金动向·最高优先级】探测宽基ETF异动+尾盘异动+沪深300/中证2000强弱，猜测并验证意图"""
    try:
        etf = {"510300": "沪深300ETF", "510050": "上证50ETF", "510500": "中证500ETF",
               "588000": "科创50ETF", "159915": "创业板ETF"}
        tx_codes = ["sh" + c for c in etf.keys()] + ["sh000300", "sh932000", "sh000001"]
        # 主源东方财富；不可用时兜底腾讯实时报价
        q = _em_ulist(["1." + c for c in etf.keys()] + ["1.000300", "1.932000", "1.000001"]) or _tx_quotes(tx_codes)
        etf_rows, score = [], 0
        for code, name in etf.items():
            d = q.get(code)
            if not d: continue
            chg = (d.get("f3") or 0) / 100
            active = chg > 0.25
            if active: score += 1
            etf_rows.append({"name": name, "chg": chg, "active": active})
        # 尾盘异动：腾讯分时
        tail_desc, gap_desc = "尾盘平稳", ""
        try:
            mr = requests.get("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh000001", timeout=10).json()
            m = (mr.get("data", {}).get("sh000001", {}).get("data", {}) or {}).get("data", []) or []
            if len(m) > 30:
                arr = [float(str(x).split(" ")[1]) for x in m]
                last = sum(arr[-30:]) / 30
                first = sum(arr[:-30]) / max(1, len(arr) - 30)
                tail_chg = (last - first) / first * 100
                if tail_chg > 0.25:
                    tail_desc = f"尾盘拉升 +{tail_chg:.2f}%"; score += 1
                elif tail_chg < -0.25:
                    tail_desc = f"尾盘跳水 {tail_chg:.2f}%"
                else:
                    tail_desc = f"尾盘平稳 {tail_chg:.2f}%"
        except Exception:
            pass
        h300 = q.get("000300"); z2k = q.get("932000")
        # 护盘特征更精准的代理：上证50ETF(权重) vs 中证500ETF(中盘) 强弱
        h50 = next((e["chg"] for e in etf_rows if e["name"] == "上证50ETF"), None)
        mid = next((e["chg"] for e in etf_rows if e["name"] == "中证500ETF"), None)
        if h50 is not None and mid is not None:
            gap = h50 - mid
            if gap > 0.4:
                gap_desc = f"上证50(权重)强于中证500(中盘) {gap:.2f}pct（护盘特征）"; score += 1
            else:
                gap_desc = f"上证50 vs 中证500 强弱差 {gap:.2f}pct"
        elif h300 and z2k:
            gap = (h300.get("f3") or 0) / 100 - (z2k.get("f3") or 0) / 100
            gap_desc = f"沪深300 vs 中证2000 强弱差 {gap:.2f}pct"
        if score >= 3:
            intent = "主动护盘/拉升：国家队明确进场，托底意图强"
            verify = "验证信号：观察未来1-3日是否放量企稳/反转，若沪深300持续强于中证2000则确认护盘成立"
        elif score >= 1:
            intent = "试探性托底：出现国家队异动迹象，力度待确认"
            verify = "验证信号：紧盯宽基ETF是否持续放量、尾盘是否再出现拉升，确认后再加仓"
        else:
            intent = "未见明显动作：宽基ETF平静，国家队暂未出手"
            verify = "持续观察宽基ETF放量是否延续、沪深300是否持续强于中证2000"
        return {"etfs": etf_rows, "tail": tail_desc, "gap": gap_desc,
                "intent": intent, "verify": verify, "score": score}
    except Exception as e:
        print(f"  国家队探测失败: {e}")
        return {"etfs": [], "tail": "--", "gap": "--", "intent": "探测失败", "verify": "--", "score": 0}

def national_team_factor():
    """【agent 领先指标】国家队异动强度 → 仓位系数（先于普通情绪反应）"""
    nt = detect_national_team()
    if nt["score"] >= 3:
        return 1.15   # 国家队明确进场，可适度领先加仓
    if nt["score"] >= 1:
        return 1.0    # 试探，维持中性
    return 0.9        # 未见动作，略偏防御

def build_national_team_block():
    """推送：国家队资金动向段"""
    nt = detect_national_team()
    etf_lines = " / ".join(f"{e['name']}{e['chg']:+.2f}%" + ("↑异动" if e["active"] else "") for e in nt["etfs"]) or "（无）"
    return (f"- 【国家队·最高优先级】意图：{nt['intent']}\n"
            f"  · 宽基ETF：{etf_lines}\n"
            f"  · {nt['tail']}；{nt['gap']}\n"
            f"  · 🔎 验证：{nt['verify']}（异动评分 {nt['score']}/5）")

def build_sentiment_block():
    """推送：大盘走势过程（K线形态 + 成交量），不只看收盘"""
    lines = []
    try:
        k = get_index_kline("sh000001", 20)
        if k and len(k) >= 2:
            last, prev = k[-1], k[-2]
            up = last["close"] >= last["open"]
            body = (last["close"] - last["open"]) / last["open"] * 100
            recent = sum(x["close"] for x in k[-5:]) / 5
            near_high = last["close"] >= recent * 1.005
            near_low = last["close"] <= recent * 0.995
            shape = "光头光脚阳线(强势)" if (up and last["close"] >= last["high"] * 0.998) else \
                    "光头光脚阴线(弱势)" if (not up and last["close"] <= last["low"] * 1.002) else \
                    "阳线" if up else "阴线"
            lines.append(f"- 上证日K：收 {last['close']:.2f}（{shape}，实体 {body:+.2f}%），"
                         f"{'逼近5日高点' if near_high else '逼近5日低点' if near_low else '居中'}（近20日{'震荡' if abs(body)<1.5 else '有趋势'}）")
            v = get_market_volume(20)
        if v:
            rng = "放量" if v["vs_ma5"] > 8 else "缩量" if v["vs_ma5"] < -8 else "持平"
            lines.append(f"- 大盘总体成交量：两市成交量 {v['latest']:.2f}亿手（{rng}，较MA5 {v['vs_ma5']:+.1f}%）")
    except Exception as e:
        lines.append(f"- 走势过程获取失败（{e}）")
    return "\n".join(lines) if lines else "- 走势过程数据暂不可用"

# ==================== 底部探测器：政策底 + 技术底 ====================
POLICY_DICT = {
    "降准": 3, "降息": 3, "印花税": 3, "汇金": 3, "中央汇金": 3, "平准基金": 2.5,
    "国家队": 2, "逆回购": 1, "MLF": 1.5, "LPR": 1.5, "流动性": 1,
    "政治局": 2, "国常会": 2, "证监会": 1.5, "央行": 1.5, "稳增长": 1.5,
    "活跃资本市场": 2, "限制减持": 2, "减持新规": 2, "暂停IPO": 2, "再融资": 1,
    "引导长期资金": 1.5, "中长线资金": 1.5,
    "回购": 1, "增持潮": 1.2, "破净": 1, "估值底": 1,
}
POLICY_STRONG = ["降准", "降息", "印花税", "汇金", "中央汇金", "平准基金",
                 "国家队", "逆回购", "MLF", "LPR", "流动性"]
POLICY_MID = ["政治局", "国常会", "证监会", "央行", "稳增长", "活跃资本市场",
              "限制减持", "减持新规", "暂停IPO", "再融资", "引导长期资金", "中长线资金"]
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}


def _strip_html(s):
    return re.sub(r"<[^>]*>", " ", s or "")


def fetch_policy_signals():
    """【专门政策源·多源】抓政策要闻，命中政策词库返回证据。
    源：①东财7×24快讯 ②央行公开市场操作 ③证监会要闻（不可达则自动降级，不影响运行）。"""
    texts, sources = [], []
    try:
        txt = requests.get("https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_1_.html",
                           headers=_UA, timeout=12).text
        items = re.findall(r'"(?:title|digest)":"((?:[^"\\]|\\.)*)"', txt)
        body = " ".join(_strip_html(i) for i in items)
        if len(body) > 50:
            texts.append(body)
            sources.append("东财7×24快讯")
    except Exception:
        pass
    for name, url in (("央行公开市场操作", "http://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125431/125475/index.html"),
                      ("证监会要闻", "http://www.csrc.gov.cn/csrc/c100028/common_list.shtml")):
        try:
            r = requests.get(url, headers=_UA, timeout=12, allow_redirects=True)
            if r.status_code != 200:
                continue
            r.encoding = r.apparent_encoding or "utf-8"
            body = re.sub(r"\s+", " ", _strip_html(r.text))
            if len(body) > 200:
                texts.append(body)
                sources.append(name)
        except Exception:
            continue
    if not texts:
        return {"score": 0, "level": "政策源不可达", "verdict": "政策面数据源暂不可达，请稍后重试",
                "hits": [], "sources": []}
    hits, seen = [], set()
    for t in texts:
        for w, wt in POLICY_DICT.items():
            if w in t and w not in seen:
                seen.add(w)
                cat = "强" if w in POLICY_STRONG else ("中" if w in POLICY_MID else "弱")
                hits.append({"word": w, "weight": wt, "cat": cat})
    total = sum(h["weight"] for h in hits)
    score = min(100, int(total * 4))
    if score >= 60:
        level, verdict = "政策底明确", "强政策信号密集出现，政策底大概率已现，关注市场底传导（常滞后1-3月）。"
    elif score >= 30:
        level, verdict = "政策底渐显", "出现政策托底信号，力度待积累，密切跟踪是否加码。"
    elif score >= 10:
        level, verdict = "政策暖风", "零星政策信号，尚未形成底部合力。"
    else:
        level, verdict = "政策平静", "消息面暂无明确政策托底信号。"
    return {"score": score, "level": level, "verdict": verdict, "hits": hits, "sources": sources}


def calc_tech_bottom(kline):
    """【技术底】上证日K 7维量价加权 0-100（与前端 calcTechBottom 同口径）"""
    if not kline or len(kline) < 25:
        return {"score": None, "level": "数据不足", "verdict": "上证日K数据不足，无法计算技术底", "details": {}}
    closes = [float(x["close"]) for x in kline]
    vols = [float(x.get("vol") or 0) for x in kline]
    last = closes[-1]

    def clamp(v, a, b):
        return max(a, min(b, v))

    def ma(a, n):
        return sum(a[-n:]) / n

    def rsi(n):
        g = l = 0.0
        st = max(1, len(closes) - n)
        for i in range(st, len(closes)):
            d = closes[i] - closes[i - 1]
            if d > 0:
                g += d
            else:
                l -= d
        cnt = max(1, len(closes) - st)
        rs = (g / cnt) / (l / cnt or 1)
        return 100 - 100 / (1 + rs)

    hh = max(closes)
    dd = (last - hh) / hh * 100
    dd_s = clamp(int((dd + 8) / (8 - 38) * 100), 0, 100)
    ma20, ma60 = ma(closes, 20), ma(closes, 60)
    d20, d60 = (last - ma20) / ma20 * 100, (last - ma60) / ma60 * 100
    d20_s = clamp(int((d20 + 8) / (8 - 18) * 100), 0, 100)
    d60_s = clamp(int((d60 + 5) / (5 - 25) * 100), 0, 100)
    r6, r14 = rsi(6), rsi(14)
    rsi_s = clamp(int((25 - (r14 + r6) / 2) / 25 * 100), 0, 100)
    streak = 0
    for i in range(len(closes) - 1, 0, -1):
        if closes[i] < closes[i - 1]:
            streak += 1
        else:
            break
    streak_s = clamp(int(streak / 7 * 100), 0, 100)
    v5, v20 = ma(vols[-5:], 5), ma(vols, 20)
    vr = v5 / (v20 or 1)
    vol_s = clamp(int((1.1 - vr) / 1.1 * 100), 0, 100)
    hammer = 0
    for x in kline[-3:]:
        o, c, h, l = float(x["open"]), float(x["close"]), float(x["high"]), float(x["low"])
        body, rng = abs(c - o), (h - l) or 1
        if body / rng < 0.3 and ((h - max(o, c)) / rng > 0.5 or (max(o, c) - l) / rng > 0.5):
            hammer += 1
    hammer_s = clamp(int(hammer / 3 * 100), 0, 100)
    m = ma(closes, 20)
    sd = (sum((v - m) ** 2 for v in closes[-20:]) / 20) ** 0.5
    lo, hi = m - 2 * sd, m + 2 * sd
    bp = clamp((last - lo) / ((hi - lo) or 1), 0, 1)
    boll_s = clamp(int((0.15 - bp) / 0.15 * 100), 0, 100)
    score = int(round(dd_s * 0.22 + d20_s * 0.15 + d60_s * 0.13 + rsi_s * 0.15 +
                      streak_s * 0.10 + vol_s * 0.12 + hammer_s * 0.05 + boll_s * 0.08))
    if score >= 70:
        level, verdict = "技术底确认", "量价超跌特征明显（深回撤+负乖离+超卖+缩量），配合政策底可左侧布局。"
    elif score >= 50:
        level, verdict = "接近技术底", "出现多项超跌信号，接近技术底，尚需缩量企稳确认。"
    elif score >= 30:
        level, verdict = "偏弱", "部分指标超跌，整体尚未见底，反弹易反复。"
    else:
        level, verdict = "未见技术底", "量价尚未进入超跌区，继续等待。"
    return {"score": score, "level": level, "verdict": verdict,
            "details": {"回撤": f"{dd:.1f}%", "MA20乖离": f"{d20:.1f}%", "MA60乖离": f"{d60:.1f}%",
                        "RSI14": f"{r14:.0f}", "连跌": f"{streak}日", "量比": f"{vr:.2f}"}}


def build_bottom_block():
    """推送：底部探测（政策底 + 技术底 + 阶段传导）"""
    try:
        tech = calc_tech_bottom(get_index_kline("sh000001", 120))
    except Exception as e:
        tech = {"score": None, "level": "数据不足", "verdict": f"技术底获取失败（{e}）", "details": {}}
    pol = fetch_policy_signals()
    ts, ps = tech.get("score"), pol.get("score", 0)
    p_on, t_on = ps >= 30, (ts is not None and ts >= 50)
    if p_on and t_on:
        phase = "政策底+技术底共振：底部区域，可左侧布局"
    elif p_on:
        phase = "政策底领先技术底：政策已出手，等待市场底（常滞后1-3月），左侧窗口"
    elif t_on:
        phase = "技术底先行：量价已超跌但缺政策确认，反弹易反复，等右侧信号"
    else:
        phase = "双弱：政策未出手、技术未超跌，未见底部"
    lines = [f"- 【政策底】{ps}/100 · {pol['level']}（来源：{'、'.join(pol['sources']) or '暂不可达'}）"]
    if pol.get("hits"):
        ev = " / ".join(f"{h['word']}({h['cat']}+{h['weight']})" for h in pol["hits"][:8])
        lines.append(f"  · 命中：{ev}")
    lines.append(f"- 【技术底】{'--' if ts is None else str(ts)}/100 · {tech['level']}")
    d = tech.get("details") or {}
    if d:
        lines.append(f"  · 距高点回撤{d.get('回撤', '--')} · MA20乖离{d.get('MA20乖离', '--')} · "
                     f"MA60乖离{d.get('MA60乖离', '--')} · RSI14 {d.get('RSI14', '--')} · "
                     f"连跌{d.get('连跌', '--')} · 量比(5/20){d.get('量比', '--')}")
    lines.append(f"- 【阶段】{phase}")
    lines.append("- 【验证】政策底需连续加码；技术底需地量+长下影企稳+不创新低；二者共振且放量收复MA20方为右侧加仓信号")
    return "\n".join(lines)


def get_stock_info_tx(code):
    """【数据源1】腾讯行情"""
    try:
        prefix = "sh" if code.startswith("6") else "sz"
        url = f"https://qt.gtimg.cn/q={prefix}{code}"
        resp = requests.get(url, timeout=8)
        resp.encoding = "gbk"
        arr = resp.text.split("~")
        if len(arr) < 40 or float(arr[3]) <= 0: return None
        return {"code": code, "name": arr[1], "price": float(arr[3]),
                "prev_close": float(arr[4]), "chg": float(arr[32]) or 0,
                "open": float(arr[5]), "high": float(arr[33]), "low": float(arr[34]),
                "volume": float(arr[6]), "turnover": float(arr[38]),
                "vol_ratio": float(arr[49]) if len(arr) > 49 and arr[49] else 1}
    except: return None

def get_stock_info_em(code):
    """【数据源2-备份】东方财富行情"""
    try:
        secid = f"1.{code}" if code.startswith("6") else f"0.{code}"
        url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f43,f44,f45,f46,f47,f48,f50,f51,f52,f55,f57,f58,f60,f168,f170"
        resp = requests.get(url, timeout=8)
        d = resp.json().get("data", {})
        if not d or not d.get("f43"): return None
        price = d["f43"] / 100
        prev_close = d["f60"] / 100
        return {"code": code, "name": d.get("f58", code), "price": price,
                "prev_close": prev_close, "chg": d.get("f170", 0) / 100,
                "open": d.get("f46", 0) / 100, "high": d.get("f44", 0) / 100,
                "low": d.get("f45", 0) / 100, "volume": d.get("f47", 0),
                "turnover": d.get("f168", 0), "vol_ratio": d.get("f50", 100) / 100}
    except: return None

def get_stock_info(code):
    """获取股票行情（主源腾讯，备份东方财富）+ 技术指标"""
    info = get_stock_info_tx(code) or get_stock_info_em(code)
    if not info: return None
    
    try:
        prefix = "sh" if code.startswith("6") else "sz"
        kline_url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={prefix}{code},day,,,60,qfq"
        kresp = requests.get(kline_url, timeout=8)
        kdata = kresp.json()
        klines = kdata.get("data", {}).get(f"{prefix}{code}", {}).get("qfqday") or \
                 kdata.get("data", {}).get(f"{prefix}{code}", {}).get("day") or []
        closes = [float(k[2]) for k in klines[-60:]] if klines else []
        price = info["price"]
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else price
        ma10 = sum(closes[-10:]) / 10 if len(closes) >= 10 else price
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else price
        # ===== v2 策略升级新增字段 =====
        ma60 = sum(closes[-60:]) / 60 if len(closes) >= 60 else ma20
        ma20_prev = sum(closes[-25:-5]) / 20 if len(closes) >= 25 else ma20  # 5日前的MA20→趋势方向
        highs20 = [float(k[3]) for k in klines[-20:]]
        hi20 = max(highs20) if highs20 else price                          # 前20日高点→突破确认
        lows20 = [float(k[4]) for k in klines[-20:]]
        lo20 = min(lows20) if lows20 else price                           # 前20日低点→反弹幅度/低位判断
        # ===== 波动率(ATR14) → 自适应止损止盈 =====
        # 固定百分比止损会被个股正常波动频繁触发、胜率被噪声吃掉；
        # ATR 反映真实波动幅度，sl_eff=max(出厂sl, atr_pct*2) 让止损落在噪声之外、盈亏比恒定。
        atr_pct = 0.0
        if len(klines) >= 15:
            trs = []
            for i in range(-14, 0):
                c0 = float(klines[i - 1][2]) if (i - 1) >= -len(klines) else (closes[i] if 0 <= i < len(closes) else price)
                hi = float(klines[i][3]); lo = float(klines[i][4]); cl = float(klines[i][2])
                tr = max(hi - lo, abs(hi - c0), abs(lo - c0))
                trs.append(tr)
            atr = sum(trs) / len(trs) if trs else 0
            atr_pct = atr / price * 100 if price else 0.0
        # 全局风控闸历史基准（与前端 liveGlobalGuard 同口径）
        close5 = closes[-6] if len(closes) >= 6 else 0                    # 5日前收盘→追涨拦截
        close10 = closes[-11] if len(closes) >= 11 else 0                 # 10日前收盘→追涨拦截
        up_days = 0                                                       # 截至昨日连续收阳天数
        for idx in range(len(closes) - 1, 0, -1):
            if closes[idx] > closes[idx - 1]: up_days += 1
            else: break
        has_zt5, zt_low, high5 = False, 0.0, price                          # 近5日涨停信息（D6用）
        if len(klines) >= 6:
            highs5 = [float(k[3]) for k in klines[-5:]]
            high5 = max(highs5) if highs5 else price
            for j in range(max(1, len(klines) - 5), len(klines)):
                day_chg = (float(klines[j][2]) / float(klines[j - 1][2]) - 1) * 100
                if day_chg >= 9.8:
                    has_zt5 = True
                    zt_low = float(klines[j][4])
                    break
        
        rsi6 = 50
        if len(closes) >= 7:
            gains, losses = [], []
            for i in range(-6, 0):
                diff = closes[i] - closes[i-1]
                if diff > 0: gains.append(diff)
                else: losses.append(abs(diff))
            avg_gain = sum(gains) / 6 if gains else 0
            avg_loss = sum(losses) / 6 if losses else 0.001
            rsi6 = 100 - 100 / (1 + avg_gain / avg_loss)
        
        k, d, j = 50, 50, 50
        if len(closes) >= 9:
            highs = [float(kline[3]) for kline in klines[-9:]]
            lows = [float(kline[4]) for kline in klines[-9:]]
            rsv = (price - min(lows)) / (max(highs) - min(lows) + 0.001) * 100
            k = 2/3 * 50 + 1/3 * rsv
            d = 2/3 * 50 + 1/3 * k
            j = 3 * k - 2 * d
        
        info.update({"ma5": ma5, "ma10": ma10, "ma20": ma20,
                     "ma60": ma60, "ma20_prev": ma20_prev, "hi20": hi20, "lo20": lo20,
                     "close5": close5, "close10": close10, "up_days": up_days,
                     "has_zt5": has_zt5, "zt_low": zt_low, "high5": high5,
                     "rsi6": rsi6, "kdj_k": k, "kdj_d": d, "kdj_j": j, "atr_pct": round(atr_pct, 3)})
    except:
        info.update({"ma5": info["price"], "ma10": info["price"], "ma20": info["price"],
                     "ma60": info["price"], "ma20_prev": info["price"], "hi20": info["price"],
                     "lo20": info["price"], "close5": 0, "close10": 0, "up_days": 0,
                     "has_zt5": False, "zt_low": 0.0, "high5": info["price"],
                     "rsi6": 50, "kdj_k": 50, "kdj_d": 50, "kdj_j": 50, "atr_pct": 0.0})
    return info

# ==================== 推送通道：WxPusher（唯一通道，Server酱已移除）====================
def send_wxpusher(title, content, content_type=3):
    """WxPusher 推送。contentType: 1=文本 2=HTML 3=Markdown"""
    if not WXPUSHER_APP_TOKEN:
        print("  [warn] 未配置 WXPUSHER_APP_TOKEN，跳过 WxPusher")
        return False
    payload = {"appToken": WXPUSHER_APP_TOKEN, "content": content,
               "summary": title[:100], "contentType": content_type}
    uids = [u.strip() for u in WXPUSHER_UID.split(",") if u.strip()]
    if uids:
        payload["uids"] = uids
    if WXPUSHER_TOPIC_ID:
        try:
            payload["topicIds"] = [int(WXPUSHER_TOPIC_ID)]
        except ValueError:
            pass
    try:
        r = requests.post("https://wxpusher.zjiecode.com/api/send/message",
                          json=payload, timeout=15)
        j = r.json()
        ok = (j.get("code") == 1000)
        print(f"  {'[OK]' if ok else '[FAIL]'} WxPusher: {title} -> {'成功' if ok else j}")
        return ok
    except Exception as e:
        print(f"  [FAIL] WxPusher 异常: {e}")
        return False

def push_report(title, content):
    """统一推送入口：仅 WxPusher（Server酱通道已按需求移除，不再兜底）。
    每笔成交（买入/卖出）各调用一次 → 每笔交易对应一条消息。
    未配置 token 或发送失败时打日志告警，不影响交易主流程。"""
    if send_wxpusher(title, content):
        return True
    print("  [warn] WxPusher 推送未成功（未配置 WXPUSHER_APP_TOKEN 或发送失败），本条消息未送达")
    return False

# ==================== 五行干支（日 / 月 / 年）====================
TIANGAN = "甲乙丙丁戊己庚辛壬癸"
DIZHI   = "子丑寅卯辰巳午未申酉戌亥"
GAN_WX = {"甲":"木","乙":"木","丙":"火","丁":"火","戊":"土",
          "己":"土","庚":"金","辛":"金","壬":"水","癸":"水"}
ZHI_WX = {"子":"水","丑":"土","寅":"木","卯":"木","辰":"土","巳":"火",
          "午":"火","未":"土","申":"金","酉":"金","戌":"土","亥":"水"}
# 节气月边界（公历近似）：(月,日) -> 月支索引（寅=2 ... 丑=1）
_JIEQI = [((1,6),0),((2,4),2),((3,6),3),((4,5),4),((5,6),5),((6,6),6),
          ((7,7),7),((8,7),8),((9,8),9),((10,8),10),((11,7),11),((12,7),1)]
_ZHI_SEQ = {2:1,3:2,4:3,5:4,6:5,7:6,8:7,9:8,10:9,11:10,0:11,1:12}

def wx_of_gz(gz):
    """干支 -> 五行（如 己未 -> 土土）"""
    return GAN_WX.get(gz[0], "?") + ZHI_WX.get(gz[1], "?")

def gz_year(y):
    return TIANGAN[(y - 4) % 10] + DIZHI[(y - 4) % 12]

def _month_zhi(now):
    zhi = 0
    for (m, d), z in _JIEQI:
        if (now.month, now.day) >= (m, d):
            zhi = z
    return zhi

def gz_month(now):
    """月柱（按节气月，五虎遁年起月）"""
    zhi = _month_zhi(now)
    ygi = (now.year - 4) % 10
    zheng_yue_gan = [2, 4, 6, 8, 0][ygi % 5]   # 五虎遁
    gan = (zheng_yue_gan + _ZHI_SEQ[zhi] - 1) % 10
    return TIANGAN[gan] + DIZHI[zhi]

def gz_day(d):
    """日柱：基准 1900-01-31 = 甲辰（干支序号 40）"""
    delta = (d - datetime(1900, 1, 31)).days
    idx = (40 + delta) % 60
    return TIANGAN[idx % 10] + DIZHI[idx % 12]

def wuxing_block(now):
    gy, gm, gd = gz_year(now.year), gz_month(now), gz_day(now)
    return (f"- 年柱：{gy}（{wx_of_gz(gy)}）\n"
            f"- 月柱：{gm}（{wx_of_gz(gm)}）\n"
            f"- 日柱：{gd}（{wx_of_gz(gd)}）")

# ==================== 外部监控汇总 ====================
def build_external_monitor():
    """汇总外部监控：以【大盘情绪·主参考】为首，北向/外围为辅助。失败自动降级"""
    lines = []
    # —— 大盘情绪（主参考）：以上证指数涨跌幅为核心，与前端情绪温度同算法 ——
    try:
        r = requests.get("https://qt.gtimg.cn/q=sh000001", timeout=10)
        r.encoding = "gbk"
        arr = r.text.split("~")
        if len(arr) > 32:
            price = arr[3]
            chg = float(arr[32])
            temp = max(-30, min(30, round(chg * 10)))
            level = ("情绪高涨·注意过热" if temp >= 20 else
                     "情绪偏暖·谨慎做多" if temp >= 10 else
                     "情绪温和·可逢低布局" if temp >= 3 else
                     "情绪中性·观望为主" if temp > -3 else
                     "情绪偏冷·控制仓位" if temp > -10 else
                     "情绪低迷·等待企稳" if temp > -20 else
                     "情绪冰点·恐慌性抛售")
            lines.append(f"【大盘情绪·主参考】上证 {price}（{chg:+.2f}%） 情绪温度 {temp}℃ · {level}")
    except Exception as e:
        lines.append(f"- 上证指数：获取失败（{e}）")
    # —— 辅助：北向资金 ——
    try:
        nb = get_northbound_flow()
        if nb == "bull":
            lines.append("- 北向资金（辅助）：净流入，偏多")
        elif nb == "bear":
            lines.append("- 北向资金（辅助）：净流出，偏空")
        else:
            lines.append("- 北向资金（辅助）：平稳")
    except Exception as e:
        lines.append(f"- 北向资金（辅助）：获取失败（{e}）")
    return "\n".join(lines) if lines else "- 外部监控数据暂不可用"

# ==================== 周期判断 ====================
def is_week_end(now):
    """本周最后交易日（周五收盘）"""
    return now.weekday() == 4

def is_month_end(now):
    """本月最后交易日：下一个交易日跨月"""
    nxt = now + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt.month != now.month

def build_rank_table(data):
    rows = ["| 角色 | 总资产 | 总收益 | 持仓 |", "|------|--------|--------|------|"]
    for i, p in enumerate(sorted(data["players"], key=lambda x: x.get("asset", INIT_CASH), reverse=True)):
        asset = asset_of(p)
        ret = (asset - INIT_CASH) / INIT_CASH * 100
        medal = "🥇" if i == 0 else "🥈" if i == 1 else "🥉" if i == 2 else ""
        rows.append(f"| {medal}{p['id']}{p.get('name','')} | {asset:.0f} | {ret:+.2f}% | {len(p.get('holdings',[]))} |")
    return "\n".join(rows)

def trades_between(data, d1, d2):
    s1, s2 = d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d")
    out = []
    for p in data["players"]:
        for t in p.get("trades", []):
            ds = trade_date(t)
            if s1 <= ds <= s2:
                out.append((p["id"], t))
    return out

# ==================== 自适应优化（小幅度）====================
def adaptive_tune(data):
    """根据近期成交表现，小幅微调止损/止盈（每次 ±0.5，受边界约束）"""
    notes = []
    for p in data["players"]:
        rid = p.get("id")
        if rid not in ROLES:
            continue
        sells = [t for t in p.get("trades", []) if t.get("type") == "sell"][-10:]
        if len(sells) < 4:
            continue
        wins = sum(1 for t in sells if t.get("profit", 0) > 0)
        wr = wins / len(sells)
        role = ROLES[rid]
        if wr < 0.4 and role["sl"] > SL_MIN:
            role["sl"] = round(role["sl"] - 0.5, 1)
            notes.append(f"{rid}{role['name']} 近{len(sells)}笔胜率{wr:.0%}偏低 → 止损收紧至 {role['sl']}%")
        elif wr > 0.6 and role["tp"] < TP_MAX:
            role["tp"] = round(role["tp"] + 0.5, 1)
            notes.append(f"{rid}{role['name']} 近{len(sells)}笔胜率{wr:.0%}较好 → 止盈放宽至 {role['tp']}%")
    data["tuned_roles"] = {r: {"sl": ROLES[r]["sl"], "tp": ROLES[r]["tp"]} for r in ROLES}
    return notes


# ==================== 角色表现记忆 + 在线自适应 ====================
# 运行时动态权重与市况表现统计（由 update_role_stats 填充，consensus_score / role_pick_score 读取）
_DYN_WEIGHT = {}
_ROLE_TREND_STATS = {}
_ROLE_STATS_MIN_SAMPLES = 8       # 角色整体样本下限，低于则用出厂基准权重
_TREND_STATS_MIN_SAMPLES = 5      # 市况×角色样本下限，低于则回退写死倍率
# 拟人化决策框架（运行时全局状态，由 update_role_stats 填充，打分/仓位函数实时读取）
_ROLE_MOOD = {}          # 角色情绪值 -1.0(恐惧) .. +1.0(亢奋)，带均值回归
_ROLE_DRAWDOWN = {}      # 角色近期最大回撤比例 0.0..1.0（本金保护本能）
_ROLE_REFLECT = {}       # 角色反思记忆：{"bad_sectors":{板块}, "bad_trends":{市况}}
_DRAWDOWN_GUARD = 0.12   # 角色近期回撤超 12% → 触发本金保护砍半仓
_GLOBAL_CONTAGION = 0.0    # 群体情绪传染系数 0-1（团队连亏恐慌在角色间传染），由 compute_sentiment_factor 填充，do_buy 读取

def update_role_stats(data):
    """【角色表现记忆】从各角色 trades 历史重算两类统计：
    - role_stats: 每角色近期净盈亏/样本/胜率（驱动「权重在线化」）
    - role_trend_stats: 角色×市况 的净盈亏/样本/胜率（驱动「状态自适应阈值」）
    结果写回 data（持久化跨运行）并填充模块级全局供打分函数实时读取。
    无网络/无外部历史K线依赖，完全基于实盘已发生交易。"""
    # 【拟人化·字段初始化】旧 data.json 兼容：缺失字段补默认，并由本函数重算写回
    for _k in ("role_mood", "role_drawdown", "role_reflect"):
        data.setdefault(_k, {})
    data.setdefault("market_sentiment", {"breadth": 0.5, "divergent": False})
    role_stats, trend_stats = {}, {}
    for p in data["players"]:
        rid = p.get("id")
        if rid not in ROLES:
            continue
        for t in p.get("trades", []):
            if t.get("type") != "sell" or "profit" not in t:
                continue
            profit = t.get("profit", 0) or 0
            win = 1 if profit > 0 else 0
            s = role_stats.setdefault(rid, {"net_pnl": 0.0, "n": 0, "wins": 0})
            s["net_pnl"] += profit; s["n"] += 1; s["wins"] += win
            tr = t.get("trend", "neutral")
            ts = trend_stats.setdefault(rid, {}).setdefault(tr, {"pnl": 0.0, "n": 0, "wins": 0})
            ts["pnl"] += profit; ts["n"] += 1; ts["wins"] += win
    data["role_stats"] = {
        r: {"net_pnl": round(v["net_pnl"], 2), "n": v["n"],
            "win_rate": round(v["wins"] / v["n"], 3) if v["n"] else 0.5}
        for r, v in role_stats.items()
    }
    data["role_trend_stats"] = {
        r: {tr: {"pnl": round(v["pnl"], 2), "n": v["n"],
                 "win_rate": round(v["wins"] / v["n"], 3) if v["n"] else 0.5}
             for tr, v in trs.items()}
        for r, trs in trend_stats.items()
    }
    # 【动态权重·信念守恒】基于角色近期单笔净盈亏漂移，但漂移幅度受信念强度反向调制：
    # 信念高(conviction>1，如渊/沉)更「坚持自我」，漂移慢、回归强；信念低(激进型焰)更易被业绩拉动。
    tuned = {}
    for rid in ROLES:
        base = ROLES[rid]["weight"]
        conv = ROLES[rid].get("conviction", 1.0)
        st = role_stats.get(rid)
        if st and st["n"] >= _ROLE_STATS_MIN_SAMPLES:
            per = st["net_pnl"] / st["n"]
            norm = max(-1.0, min(1.0, per / (INIT_CASH * 0.005)))
            adj = 0.3 / conv                       # 信念越强，加权系数越小 → 漂移越慢
            w = base * (1 + adj * norm)
            w = max(base * 0.6, min(base * 1.4, w))
        else:
            w = base
        tuned[rid] = round(w, 3)
    # ============ 【拟人化·情绪 / 回撤 / 反思记忆】 ============
    mood, drawdown, reflect = {}, {}, {}
    for p in data["players"]:
        rid = p.get("id")
        if rid not in ROLES:
            continue
        # —— 情绪 mood：连胜亢奋、连亏恐惧，带均值回归 ——
        streak = data.get("consecutive_losses", {}).get(rid, 0)
        sells = [t for t in p.get("trades", []) if t.get("type") == "sell"]
        recent = sells[-5:]
        recent_net = sum((t.get("profit") or 0) for t in recent)
        pnl_term = max(-1.0, min(1.0, recent_net / (INIT_CASH * 0.02)))   # 近期盈亏归一
        fear_term = 0.25 * min(3, streak) / 3.0                           # 连亏3笔 → -0.25
        mood[rid] = round(max(-1.0, min(1.0, pnl_term * 0.6 - fear_term)), 3)
        # —— 本金保护·近期最大回撤（资产曲线 peak-to-trough）——
        ah = p.get("asset_history") or [INIT_CASH]
        last = ah[-20:]
        peak = INIT_CASH
        max_dd = 0.0
        for v in last:
            peak = max(peak, v)
            if peak > 0:
                max_dd = max(max_dd, (peak - v) / peak)
        drawdown[rid] = round(max_dd, 3)
        # —— 反思记忆：记得自己在哪些板块/市况/亏损原因反复栽过（≥2次才记仇，避免单次过度回避）——
        bad_sectors, bad_trends, bad_reasons = {}, {}, {}
        for t in sells:
            if (t.get("profit") or 0) < 0:
                sec = STOCK_INDUSTRY.get(t.get("code", ""), "其他")
                bad_sectors[sec] = bad_sectors.get(sec, 0) + 1
                tr = t.get("trend", "neutral")
                bad_trends[tr] = bad_trends.get(tr, 0) + 1
                lr = t.get("loss_reason") or "其他"
                bad_reasons[lr] = bad_reasons.get(lr, 0) + 1
        # 用 list 而非 set（set 不可被 json.dump 序列化，曾是导致 data.json 回写失败的隐患）
        reflect[rid] = {
            "bad_sectors": sorted(s for s, c in bad_sectors.items() if c >= 2),
            "bad_trends": sorted(t_ for t_, c in bad_trends.items() if c >= 2),
            "bad_reasons": sorted(r for r, c in bad_reasons.items() if c >= 2),
        }
    data["role_mood"] = mood
    data["role_drawdown"] = drawdown
    data["role_reflect"] = reflect
    _ROLE_MOOD.clear(); _ROLE_MOOD.update(mood)
    _ROLE_DRAWDOWN.clear(); _ROLE_DRAWDOWN.update(drawdown)
    _ROLE_REFLECT.clear(); _ROLE_REFLECT.update(reflect)
    data["tuned_weights"] = tuned
    _DYN_WEIGHT.clear(); _DYN_WEIGHT.update(tuned)
    _ROLE_TREND_STATS.clear(); _ROLE_TREND_STATS.update(data["role_trend_stats"])
    # ============ 【拟人化·对外心理画像】供前端直接渲染（无需再算） ============
    psycho = {}
    for rid in ROLES:
        cfg = ROLES[rid]
        stt = role_stats.get(rid)
        rs = reflect.get(rid, {})
        m = mood.get(rid, 0); dd = drawdown.get(rid, 0)
        # 心理独白：融合情绪/回撤/反思/信念，生成真人化自述
        bits = []
        if m > 0.3: bits.append("最近手风顺，胆子大些")
        elif m < -0.3: bits.append("连亏几笔，今天收着点、少出手")
        if dd >= _DRAWDOWN_GUARD: bits.append(f"回撤{dd*100:.0f}%有点大，先保本金砍半仓")
        if rs.get("bad_sectors"): bits.append("在" + "、".join(rs["bad_sectors"][:2]) + "栽过，绕着走")
        if rs.get("bad_reasons"): bits.append("吃过" + "、".join(rs["bad_reasons"][:2]) + "的亏")
        if cfg.get("conviction", 1) >= 1.2: bits.append("风格不变，坚持自己的打法")
        mono = "；".join(bits) if bits else "状态平稳，按纪律执行"
        psycho[rid] = {
            "id": rid, "name": cfg["name"], "temperament": cfg.get("temperament", ""),
            "conviction": cfg.get("conviction", 1.0), "patience": cfg.get("patience", 1.0),
            "mood": m, "drawdown": dd, "reflect": rs,
            "tuned_weight": tuned.get(rid, cfg["weight"]),
            "base_weight": cfg["weight"],
            "recent_pnl": round(stt["net_pnl"], 2) if stt else 0.0,
            "win_rate": round(stt["wins"] / stt["n"], 3) if (stt and stt["n"]) else None,
            "samples": stt["n"] if stt else 0,
            "monologue": mono,
        }
    data["role_psychology"] = psycho
    build_dashboard_summary(data)
    # 【上证指数基准】与模拟盘同期的指数收益/回撤，供面板与七角色对比
    data["benchmark"] = build_benchmark(data) or data.get("benchmark")
    data["data_version"] = 3
    return tuned


def build_benchmark(data):
    """【上证指数基准】区间起点 = 模拟盘最早交易日期（与角色累计收益同口径），
    计算区间收益与最大回撤（收盘口径），作为七角色对比基准。
    返回 None 表示拉取失败（面板保留旧值或隐藏）。"""
    try:
        # 起点 = 全角色最早交易日期（角色收益自该日起累计，基准必须同区间才可比）
        all_dates = []
        for p in data.get("players", []):
            for t in p.get("trades", []):
                ds = (t.get("date") or t.get("time") or "").strip()
                if ds:
                    all_dates.append(ds[:10])
        start_s = min(all_dates) if all_dates else None
        kl = get_index_kline("sh000001", 60)
        if not kl:
            return None
        if start_s:
            kl = [k for k in kl if k["date"] >= start_s] or kl[-30:]
        closes = [k["close"] for k in kl]
        ret = (closes[-1] / closes[0] - 1) * 100
        peak = closes[0]
        mdd = 0.0
        for c in closes:
            peak = max(peak, c)
            mdd = min(mdd, (c / peak - 1) * 100)
        return {
            "code": "sh000001", "name": "上证指数",
            "start_date": kl[0]["date"], "end_date": kl[-1]["date"],
            "days": len(kl), "start": round(closes[0], 2), "cur": round(closes[-1], 2),
            "ret_pct": round(ret, 2), "max_drawdown": round(mdd, 2),
        }
    except Exception as e:
        print(f"  上证基准计算失败: {e}")
        return None


def build_dashboard_summary(data):
    """【仪表盘快照】预计算组合层面聚合指标写回 data['dashboard_summary']，
    供前端「总览」直接消费，避免浏览器端重复重算（更简洁、更快）。
    纯基于 data 内已落盘字段，无网络/K线依赖。"""
    players = data.get("players", [])
    total_assets = sum(float(p.get("asset") or INIT_CASH) for p in players)
    total_cost = len(players) * INIT_CASH
    total_pnl = total_assets - total_cost
    total_pnl_pct = (total_pnl / total_cost) if total_cost else 0.0
    psy = data.get("role_psychology", {})
    ranked = sorted(
        [r for r in psy.values() if (r.get("samples") or 0) > 0],
        key=lambda r: (r.get("recent_pnl") or 0), reverse=True,
    )
    best = ranked[0] if ranked else None
    worst = ranked[-1] if ranked else None
    active = sum(1 for p in players if (p.get("holdings") or []))
    n_trades = sum(r.get("samples", 0) for r in psy.values())
    data["dashboard_summary"] = {
        "total_assets": round(total_assets, 2),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_pct": round(total_pnl_pct, 4),
        "best_role": ({"id": best["id"], "name": best["name"],
                       "recent_pnl": best.get("recent_pnl")} if best else None),
        "worst_role": ({"id": worst["id"], "name": worst["name"],
                        "recent_pnl": worst.get("recent_pnl")} if worst else None),
        "active_roles": active,
        "total_trades": n_trades,
        "roles_count": len(players),
        "last_update": data.get("last_update"),
    }
    return data["dashboard_summary"]


def current_params_line():
    return "、".join(f"{r}{ROLES[r]['name']}(止损{ROLES[r]['sl']}%/止盈{ROLES[r]['tp']}%)" for r in ROLES)

# ==================== 周 / 月 总结 ====================
def send_period_summary(data, kind, market_trend):
    orig = data
    now0 = cn_now()
    push_key = f"last_{kind}_push"
    period = now0.strftime("%Y-W%V") if kind == "week" else now0.strftime("%Y-%m")
    if orig.get(push_key) == period:
        print(f"  ⏭️  {kind} 总结本周期已推送，跳过（防多 cron 重复）")
        return
    # 【数据源纠正】页面每 30 秒从 ./data.json 同步（syncFromServer），data.json 才是面板真源；
    # index.html 内联的 embeddedSimData 只是本地无数据时的冷启动种子（当前为 2026-09-23 快照），
    # 用它计算收益会与面板显示严重不符 —— 不再覆盖。
    data = refresh_assets(data)
    now = cn_now()
    if kind == "week":
        start = now - timedelta(days=6)
        title = f"📅 本周交易总结 {now.strftime('%Y-%m-%d')}"
    else:
        start = now - timedelta(days=29)
        title = f"🗓️ 本月交易总结 {now.strftime('%Y-%m')}"
    label = "本周" if kind == "week" else "本月"
    trades = trades_between(data, start, now)
    sells = [t for _, t in trades if t.get("type") == "sell"]
    wins = [t for t in sells if t.get("profit", 0) > 0]
    total_pnl = sum(t.get("profit", 0) for t in sells)
    wr = (len(wins) / len(sells) * 100) if sells else 0.0

    trend_txt = "多头📈" if market_trend == "bull" else "空头📉" if market_trend == "bear" else "震荡🔄"
    content = f"## {label}战绩（{start.strftime('%m-%d')} ~ {now.strftime('%m-%d')}）大盘{trend_txt}\n\n"
    content += build_rank_table(data) + "\n\n"
    content += (f"## {label}交易统计\n"
                f"- 区间成交：{len(trades)} 笔（卖出 {len(sells)} 笔）\n"
                f"- 胜率：{wr:.1f}%\n"
                f"- 已实现盈亏：{total_pnl:+.2f} 元\n\n")
    content += f"## 五行参考（年/月/日）\n{wuxing_block(now)}\n\n"
    content += f"## 外部监控\n{build_external_monitor()}\n\n"
    content += f"## 大盘走势过程（K线形态/当日分时/总体成交量）\n{build_sentiment_block()}\n\n"
    content += f"## 国家队资金动向（最高优先级）\n{build_national_team_block()}\n\n"
    content += f"## 底部探测（政策底/技术底）\n{build_bottom_block()}\n\n"
    content += f"## 当前策略参数\n{current_params_line()}\n"
    push_report(title, content)
    print(f"  ✅ {label}总结已推送")
    orig[push_key] = period

# ==================== 前端真实数据源 ====================
def load_frontend_simdata():
    """读取 index.html 内联的 embeddedSimData —— 页面显示的就是它，报告以此为准"""
    try:
        with open("index.html", encoding="utf-8") as f:
            html = f.read()
        m = re.search(r'id="embeddedSimData">([\s\S]*?)</script>', html)
        if m:
            d = json.loads(m.group(1))
            if d.get("players"):
                return d
    except Exception as e:
        print(f"  [warn] 读取前端数据失败: {e}")
    return None

def refresh_assets(data):
    """用实时行情重算各角色总资产（现金 + 持仓市值）——与前端页面算法一致"""
    codes = set()
    for p in data.get("players", []):
        for h in p.get("holdings", []):
            if h.get("code"):
                codes.add(h["code"])
    quotes = {}
    for c in codes:
        try:
            info = get_stock_info(c)
            if info and info.get("price"):
                quotes[c] = info["price"]
        except Exception:
            pass
    for p in data.get("players", []):
        total = p.get("cash", INIT_CASH)
        for h in p.get("holdings", []):
            px = quotes.get(h["code"])
            if px is None:                      # 行情取不到时用成本价兜底
                px = h.get("cost") or h.get("buyPrice") or 0
            total += px * h.get("qty", 0)
        p["asset"] = total
    return data

def asset_of(p):
    """总资产兼容取值：asset → assetHistory 末值 → 初始资金"""
    a = p.get("asset")
    if a is None:
        ah = p.get("assetHistory") or p.get("asset_history") or []
        a = ah[-1] if ah else INIT_CASH
    return a

def trade_date(t):
    """交易日期兼容：time / date"""
    return (t.get("time") or t.get("date") or "")[:10]

def fmt_trade_time(t):
    """交易时间 → 北京时间 'MM-DD HH:MM'。
    兼容两种格式：前端 JS 写的 UTC ISO（带 Z，如 2026-09-21T01:30:00.000Z）
    与引擎写的 naive 北京时间 ISO（如 2026-10-15T09:30:00）"""
    raw = (t.get("time") or t.get("date") or "").strip()
    if not raw:
        return "--:--"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:                      # 带时区（UTC）→ 转北京时间
            dt = dt.astimezone(CN_TZ).replace(tzinfo=None)
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return raw[5:16].replace("T", " ") if len(raw) >= 16 else raw

def send_daily_summary(data, market_trend):
    """【每日收盘总结推送】—— 数据以前端页面为准"""
    # 跨运行去重：15:00/15:05/15:30 多个 cron 都落在收盘窗口内，
    # 标记写进 data.json（工作流每次跑完都会上传），同一天只推一次
    orig = data
    today = cn_now().strftime("%Y-%m-%d")
    if orig.get("last_daily_push") == today:
        print("  ⏭️  每日收盘总结今日已推送，跳过（防多 cron 重复）")
        return
    # 【数据源纠正】页面每 30 秒从 ./data.json 同步（syncFromServer），data.json 才是面板真源；
    # index.html 内联的 embeddedSimData 只是本地无数据时的冷启动种子（当前为 2026-09-23 快照），
    # 用它计算收益会与面板显示严重不符 —— 不再覆盖。
    data = refresh_assets(data)   # 用实时行情重算，与页面显示一致
    now = cn_now()
    title = f"📊 每日收盘总结 {now.strftime('%m-%d')} 大盘:{('多头' if market_trend=='bull' else '空头' if market_trend=='bear' else '震荡')}"
    
    content = "## 各角色战绩\n\n| 角色 | 总资产 | 总收益 | 持仓数 |\n|------|--------|--------|--------|\n"
    sorted_players = sorted(data["players"], key=lambda p: p.get("asset", INIT_CASH), reverse=True)
    for i, player in enumerate(sorted_players):
        asset = player.get("asset", INIT_CASH)
        total_ret = (asset - INIT_CASH) / INIT_CASH * 100
        medal = "🥇" if i == 0 else "🥈" if i == 1 else "🥉" if i == 2 else "  "
        content += f"| {medal}{player['id']} {player['name']} | {asset:.0f} | {total_ret:+.2f}% | {len(player['holdings'])} |\n"
    
    today_str = now.strftime("%Y-%m-%d")
    today_trades = []
    for player in data["players"]:
        for t in player.get("trades", []):
            if trade_date(t) == today_str:
                today_trades.append((player["id"], t))
    
    if today_trades:
        content += "\n## 今日交易\n\n"
        for role_id, t in today_trades:
            if t["type"] == "buy":
                # 买入行带上买入时间 + 买入原因，便于复盘归因
                tm = fmt_trade_time(t)
                rs = (t.get("reason") or "").strip() or "综合评分达标"
                content += f"- 📈 {role_id} 买入 {t['name']} {t['qty']}股 @{t['price']:.2f}｜🕐{tm}｜💡{rs}\n"
            else:
                pnl = t.get("profit", 0)
                tm = fmt_trade_time(t)
                content += f"- 📉 {role_id} 卖出 {t['name']} {t['qty']}股 @{t['price']:.2f} 盈亏{pnl:+.2f}｜🕐{tm}\n"
    
    content += "\n## 明日计划\n\n"

    # 【重大事项提前一天提醒】与前端 FIN_EVENTS 同源同步（index.html 财经大事日历）。
    # 只列 lv>=2 的事件：明天(或下一交易日)的排最前，重大(lv3)加 ⚠️ 标注。
    MAJOR_EVENTS = [
        {"d": "2026-10-14", "t": "9月CPI/PPI", "v": "国家统计局发布（预计）", "lv": 2},
        {"d": "2026-10-15", "t": "9月国民经济数据", "v": "工业/固投/社零（预计）", "lv": 2},
        {"d": "2026-10-20", "t": "10月LPR报价", "v": "贷款市场报价利率", "lv": 2},
        {"d": "2026-10-29", "t": "美联储FOMC决议", "v": "10/27-28会议 · 决议公布（北京时间02:00）", "lv": 3},
        {"d": "2026-10-31", "t": "10月官方PMI", "v": "制造业/非制造业 9:30", "lv": 2},
        {"d": "2026-11-04", "t": "美国非农就业", "v": "10月非农（北京时间21:30，预计）", "lv": 2},
        {"d": "2026-11-10", "t": "10月CPI/PPI", "v": "国家统计局发布（预计）", "lv": 2},
        {"d": "2026-11-15", "t": "10月国民经济数据", "v": "工业/固投/社零（预计）", "lv": 2},
        {"d": "2026-11-20", "t": "11月LPR报价", "v": "贷款市场报价利率", "lv": 2},
        {"d": "2026-11-27", "t": "1-10月工业企业利润", "v": "国家统计局 9:30", "lv": 1},
        {"d": "2026-11-30", "t": "11月官方PMI", "v": "制造业/非制造业 9:30", "lv": 2},
    ]
    upcoming = [e for e in MAJOR_EVENTS if e["d"] > today]
    upcoming.sort(key=lambda e: e["d"])
    if upcoming:
        content += "\n## 📅 未来重大事项（提前预警）\n\n"
        for e in upcoming[:5]:
            star = "⚠️ **重大**" if e.get("lv") == 3 else "重要" if e.get("lv") == 2 else "参考"
            gap = ""
            try:
                dd = (datetime.strptime(e["d"], "%Y-%m-%d").date() - now.date()).days
                gap = "（明天）" if dd == 1 else f"（{dd}天后）"
            except Exception:
                pass
            content += f"- {star} {e['d'][5:]} {e['t']} · {e['v']}{gap}\n"

    if market_trend == "bear":
        content += "⚠️ 大盘空头趋势，明日建议降低仓位，谨慎操作\n"
    elif market_trend == "bull":
        content += "✅ 大盘多头趋势，明日可积极操作\n"
    else:
        content += "🔄 大盘震荡，明日建议高抛低吸，控制仓位\n"

    # 五行参考（年 / 月 / 日）
    content += f"\n## 五行参考（年/月/日）\n{wuxing_block(now)}\n"
    # 外部监控（北向资金 + 上证）
    content += f"\n## 外部监控\n{build_external_monitor()}\n"
    # 大盘走势过程（不只看收盘：K线形态 + 当日分时 + 总体成交量）
    content += f"\n## 大盘走势过程（K线形态/当日分时/总体成交量）\n{build_sentiment_block()}\n"
    # 国家队资金动向（最高优先级：先人一步探测资金异动）
    content += f"\n## 国家队资金动向（最高优先级）\n{build_national_team_block()}\n"
    # 底部探测：政策底（消息面）+ 技术底（量价）+ 阶段传导
    content += f"\n## 底部探测（政策底/技术底）\n{build_bottom_block()}\n"
    # 根据实际操作小幅优化策略（国家队异动作为领先指标）
    notes = adaptive_tune(data)
    ntf = national_team_factor()
    if ntf != 1.0:
        notes.append(f"国家队异动评分影响仓位系数 → {ntf:.2f}（异动确认则领先加仓，未确认则偏防御）")
    if notes:
        content += "\n## 策略微调（小幅）\n" + "\n".join(f"- {n}" for n in notes) + "\n"

    push_report(title, content)
    print("  ✅ 每日收盘总结已推送")
    orig["last_daily_push"] = today
    # 落库供前端展示：页面收盘时没打开也能看到最近一次收盘小结
    orig["last_summary"] = {"date": today, "title": title, "content": content[:6000]}

    # 周总结（周五收盘） / 月总结（月末最后交易日）
    if is_week_end(now):
        print("\n📅 周五收盘，追加每周总结...")
        send_period_summary(data, "week", market_trend)
    if is_month_end(now):
        print("\n🗓️ 月末最后交易日，追加每月总结...")
        send_period_summary(data, "month", market_trend)

# ==================== 交易逻辑 ====================
def can_sell_t1(hold):
    bt = hold.get("buyTime") or hold.get("buy_time") or hold.get("buyDate") or hold.get("time") or ""
    return bt[:10] != cn_now().strftime("%Y-%m-%d")

# ==================== D7 周线超卖反转（与前端 calcWeeklyKD/calcDailyKD 同口径） ====================
WEEKLY_KD_CACHE = {}  # code -> {t,kd,kdPrev,turnUp,ema21,ema21Up}，10分钟TTL（对齐前端 wkKDCache）

def _tx_kline(code, scale, count):
    """腾讯K线（与前端 txKline 同源）：scale=day/week，返回原始行列表（无数据返回 []）。
    行格式 [date, open, close, high, low, volume(, 分红dict)]，_hlc3_kd 取 close/high/low。
    ⚠️ param 必须是 code,scale,,,count,qfq（4 个逗号）：少一个逗号腾讯返回
    {"code":0,"msg":"param error","data":[]}（data 为 list），旧写法
    j.get("data", {}).get(key) 会在 list 上调 .get 抛 TypeError 被静默吞掉——
    2026-10-19 生产日志 D7 八个候选全部「'list' object has no attribute 'get'」即此因。
    解析容错对照前端 index.html 9477-9511：data 可为 dict/list，节点可为行数组或
    含 qfq{scale}/{scale} 子键的 dict；双 host 重试；全部失败抛出最后异常保留诊断。"""
    prefix = "sh" if code.startswith("6") else "sz"
    key = f"{prefix}{code}"
    last_err = None
    msgs = []
    for host in ("https://web.ifzq.gtimg.cn", "https://ifzq.gtimg.cn"):
        try:
            url = f"{host}/appstock/app/fqkline/get?param={key},{scale},,,{count},qfq"
            r = requests.get(url, timeout=8)
            j = r.json()
            data = j.get("data") if isinstance(j, dict) else j
            node = None
            if isinstance(data, dict):
                node = data.get(key)
            elif isinstance(data, list):
                node = next((n for n in data
                             if isinstance(n, dict) and (n.get(f"qfq{scale}") or n.get(scale))), None)
                if node is None and data and isinstance(data[0], list) and len(data[0]) >= 5:
                    node = data  # data 直接是行数组的罕见形态
            if isinstance(node, list) and node:
                return node
            if isinstance(node, dict):
                arr = node.get(f"qfq{scale}") or node.get(scale)
                if isinstance(arr, list) and arr:
                    return arr
            if isinstance(j, dict) and j.get("msg"):
                msgs.append(str(j.get("msg")))
        except Exception as e:
            last_err = e
    if last_err:
        raise last_err
    if msgs:
        print(f"  腾讯K线无数据 {key}/{scale}: {msgs[-1]!r}")
    return []

def _hlc3_kd(bars):
    """HLC3=(H+L+C)/3 典型价随机指标：%K(14)−50 居中，%D=%K的5周期SMA。
    turnUp=%K由降转升 或 %K上穿%D（与前端一致）。bars 需 ≥25 根。"""
    if not bars or len(bars) < 25:
        return None
    hlcs = [(float(b[3]) + float(b[4]) + float(b[2])) / 3 for b in bars]
    k_raw = []
    for i in range(13, len(hlcs)):
        win = hlcs[i - 13:i + 1]
        lo, hi = min(win), max(win)
        k = (hlcs[i] - lo) / (hi - lo) * 100 if hi > lo else 50
        k_raw.append(k - 50)
    if len(k_raw) < 7:
        return None
    d_last = sum(k_raw[-5:]) / 5
    d_prev = sum(k_raw[-6:-1]) / 5
    kd, kd_prev, kd_prev2 = k_raw[-1], k_raw[-2], k_raw[-3]
    turn_up = (kd > kd_prev and kd_prev <= kd_prev2) or (kd > d_last and kd_prev <= d_prev)
    return {"kd": kd, "kdPrev": kd_prev, "kdPrev2": kd_prev2,
            "dLast": d_last, "dPrev": d_prev, "turnUp": turn_up}

def get_weekly_kd(code):
    """D7 周线过滤器：腾讯周K 80根（≈1.5年，够14窗口+5平滑+EMA21）。
    返回 {t,kd,kdPrev,turnUp,ema21,ema21Up}；网络/数据异常返回 None。"""
    import time as _t
    now = _t.time()
    hit = WEEKLY_KD_CACHE.get(code)
    if hit and now - hit["t"] < 600:
        return hit
    try:
        bars = _tx_kline(code, "week", 80)
        kd = _hlc3_kd(bars)
        if not kd:
            return None
        closes = [float(b[2]) for b in bars]
        ema = closes[0]
        ema_prev = ema
        for c in closes[1:]:
            ema_prev = ema
            ema = c * (2 / 22) + ema * (20 / 22)
        rec = {"t": now, "kd": round(kd["kd"], 1), "kdPrev": round(kd["kdPrev"], 1),
               "turnUp": kd["turnUp"], "ema21": round(ema, 2), "ema21Up": ema > ema_prev}
        WEEKLY_KD_CACHE[code] = rec
        return rec
    except Exception as e:
        print(f"  周线KD获取失败 {code}: {e}")
        return None

def get_daily_kd(code):
    """日线同款过滤器（HLC3 KD14/5 −50，D7 另一半止盈：读数≥+40 超买离场）"""
    try:
        kd = _hlc3_kd(_tx_kline(code, "day", 30))
        if not kd:
            return None
        return {"kd": round(kd["kd"], 1), "d": round(kd["dLast"], 1)}
    except Exception:
        return None

def check_buy_d7(player, all_codes_data, market_trend, all_players=None):
    """D7 周线超卖反转·开仓（复刻前端 D7 分支口径）：
    ① 基础过滤（持仓/ST/涨跌停/跨角色重合/大盘择时）② 全局风控闸照过
    ③ 日线粗筛超卖形态（RSI6≤45 或 贴近20日低点）④ top8 拉周线KD：
       kd≤−40 且 %K 拐头向上才开仓。打分：base85 + EMA21向上8 + 当日未深跌5。"""
    if len(player["holdings"]) >= MAX_POS:
        return None
    if market_trend == "bear" and len(player["holdings"]) >= 2:
        return None
    shortlist = []
    for code, st in all_codes_data.items():
        # 基础过滤+风控闸与 check_buy_signals 去重共用
        ok, _ = _pass_basic_filter(code, st, player, all_players)
        if not ok:
            continue
        rsi = st.get("rsi6", 50)
        price = st["price"]
        lo20 = st.get("lo20") or price
        if rsi <= 45 or price <= lo20 * 1.06:
            heat = (50 - rsi) + max(0.0, (lo20 * 1.06 - price) / price * 100)
            shortlist.append((code, st, heat))
    shortlist.sort(key=lambda x: -x[2])
    best = None
    for code, st, _heat in shortlist[:8]:
        w = get_weekly_kd(code)
        if not w or w["kd"] > -40 or not w["turnUp"]:
            continue
        score = 85
        why = [f"周线超卖{w['kd']:.1f}且拐头向上"]
        if w["ema21Up"]:
            score += 8
            why.append("周线EMA21向上·趋势修复中")
        if 0 <= st["chg"] < 5:
            score += 5
            why.append("当日未深跌·反转初期")
        if best is None or score > best[2]:
            best = (code, st, score, " + ".join(why))
    if best:
        print(f"  🎯 D7 周线超卖反转候选：{best[1]['name']}({best[0]}) 评分{best[2]}（{best[3]}）")
    return (best[0], best[1], best[2], best[3], False) if best else None

def d7_sell_signal(hold, st):
    """D7 分批止盈（复刻前端）：未半仓时 周线EMA21触及 或 日线KD≥+40 → 减半；
    已半仓时 周线kd≥−30且拐头向下 或 日线KD≥+50 → 清仓；−10% 硬止损。
    返回 (hold, reason, ratio, 标记半仓) 或 None。"""
    bp = hold.get("buyPrice") or hold.get("cost") or 0
    price = st["price"]
    if bp <= 0:
        return None
    chg = (price - bp) / bp
    if chg <= -0.10:
        return (hold, f"周线超卖反转·跌破10%止损位·清仓（{chg*100:.1f}%）", 1.0, False)
    w = get_weekly_kd(hold["code"])
    d = get_daily_kd(hold["code"])
    if not hold.get("partialTaken"):
        ema_hit = bool(w) and price > 0 and price >= w["ema21"] * 0.995
        day_ob = bool(d) and d["kd"] >= 40
        if ema_hit or day_ob:
            why = "周线EMA21" if ema_hit else f"日线KD{d['kd']:.1f}超买"
            return (hold, f"周线超卖反转·第一止盈（{why}）减半落袋", 0.5, True)
    else:
        wk_rev = bool(w) and w["kd"] >= -30 and not w["turnUp"]
        day_deep = bool(d) and d["kd"] >= 50
        if wk_rev or day_deep:
            return (hold, "周线超卖反转·第二止盈（日线超买加深/周线反转）清仓剩余", 1.0, False)
    return None

def effective_sl_tp(role_id, st):
    """【W1·波动率自适应止损】止损距离 = sl_atr × ATR（补丁_止损与信号降噪.md 一）。
    固定百分比止损会被个股正常波动频繁触发、胜率被噪声吃掉；ATR 反映真实波动幅度，
    止损落在噪声之外。无ATR数据时按默认波动率 2%（与前端 defAtr 一致）。
    止盈暂维持 RR 结构 tp_eff = sl_eff × RR（RR=出厂tp/sl），W3 再换 R 倍数分批止盈。
    返回 (sl_eff, tp_eff, rr)，单位均为百分比。"""
    role = ROLES.get(role_id, {})
    base_sl = role.get("sl", 7)
    base_tp = role.get("tp", 12)
    sl_atr = role.get("sl_atr", 2.0)
    rr = (base_tp / base_sl) if base_sl else 1.5
    atr_pct = st.get("atr_pct") or 0.0
    if atr_pct <= 0:
        atr_pct = DEFAULT_ATR_PCT
    sl_eff = sl_atr * atr_pct
    tp_eff = sl_eff * rr
    return round(sl_eff, 2), round(tp_eff, 2), round(rr, 2)


# 【动态跟踪止损】止损线 = 持仓期最高价 - TRAIL_ATR×ATR。
# 与固定止损的区别：随价格上移而抬升，随波动放大而放宽，不会把浮盈还给市场。
TRAIL_ATR = {"D1": 2.0, "D2": 2.5, "D3": 2.5, "D4": 2.0, "D5": 2.5, "D6": 2.0, "D7": 3.0}

TREND_ROLES = {"D2", "D3", "D5"}   # 趋势波段组：分批减仓 + 移动止盈 + 时间止损


def _hold_days(hold):
    """持有自然日数（按买入时间算，缺时间返回 0）。"""
    try:
        bt = hold.get("buyTime")
        if not bt:
            return 0
        return max(0, (cn_now() - datetime.fromisoformat(bt)).days)
    except Exception:
        return 0


def check_sell_signals(player, stock_data):
    signals = []
    role = ROLES[player["id"]]
    for hold in player["holdings"]:
        if hold["code"] not in stock_data or not can_sell_t1(hold): continue
        st = stock_data[hold["code"]]
        # 【封板闸】跌停封死卖不掉，别在模拟里假装成交了
        if is_limit_down(st):
            continue
        # 【W2·第2批处理】两段式建仓的次日确认先于一切卖出判定——
        # 补仓/放弃是建仓计划的延续，与当日止盈止损信号互不干扰。
        process_second_tranche(player, hold, st)
        # D7 周线超卖反转：分批止盈/硬止损专属逻辑优先，未命中再走下方通用规则
        if player["id"] == "D7":
            sig = d7_sell_signal(hold, st)
            if sig:
                h, reason, ratio, mark_half = sig
                if mark_half:
                    h["partialTaken"] = True
                signals.append((h, reason, ratio))
                continue
        bp = hold.get("buyPrice") or hold.get("cost") or 0
        chg = (st["price"] - bp) / bp * 100
        # 【记录峰值】持仓期最高价，跟踪止损的基准
        _peak = max(float(hold.get("peak") or 0), float(st["price"]))
        hold["peak"] = round(_peak, 3)
        # 【W1·保险丝】浮亏 -12% 无条件全部清仓（补丁一：仅防跳空，正常情况ATR止损先触发；
        # 与 position_plan.py check_exits 的 fuse 语义一致——绝对硬顶，D6 3ATR 宽止损
        # 在高波动票上会被 12% 先截停，这是有意的风险封顶）
        if bp > 0 and chg <= -FUSE_PCT * 100:
            signals.append((hold, f"保险丝熔断{chg:+.1f}%", 1.0)); continue
        # 【波动率自适应】止损/止盈随个股真实波动放大，避免被噪声止损；盈亏比恒定
        sl_eff, tp_eff, rr = effective_sl_tp(player["id"], st)
        # 【移动止损·锁利】记录历史最大浮盈；曾达(自适应)目标一半则硬止损线上抬到成本-2%，永久锁利。
        # 关键：arm 阈值随 tp_eff 同步放大→高波动票不会被噪声冲到"半目标"就误锁，
        # 只有真正走出一段才 arm，正常回撤不再把盈利单锁成亏损（这是此前胜率被吃的主因）。
        max_chg = hold.get("maxChg", 0)
        if chg > max_chg:
            max_chg = chg
            hold["maxChg"] = round(chg, 2)
        if max_chg >= tp_eff * 0.5:
            if st["price"] <= bp * 0.98:   # 浮盈曾达半目标→跌破成本2%锁利（比价避免浮点边界漏判）
                signals.append((hold, f"移动止损锁利{chg:+.1f}%", 1.0)); continue
        else:
            # 【动态跟踪止损】初始线 = 成本 - sl_atr×ATR；跟踪线 = 峰值 - trail_atr×ATR；
            # 浮盈过 3% 才让跟踪线接管（否则刚建仓就被噪声扫掉）。
            _ap = float(st.get("atr_pct") or DEFAULT_ATR_PCT)
            _init_line = bp * (1 - sl_eff / 100)
            _trail_pct = TRAIL_ATR.get(player["id"], 2.5) * _ap
            _trail_line = _peak * (1 - _trail_pct / 100)
            _peak_chg = (_peak / bp - 1) * 100 if bp else 0
            _stop_line = max(_init_line, _trail_line) if _peak_chg >= 3 else _init_line
            hold["stopLine"] = round(_stop_line, 3)
            if st["price"] <= _stop_line:
                if _peak_chg >= 3 and _trail_line > _init_line:
                    signals.append((hold, f"跟踪止损{chg:+.1f}%（峰值{_peak_chg:+.1f}%，线{_stop_line:.2f}）", 1.0))
                else:
                    signals.append((hold, f"止损-{abs(chg):.1f}%(自适应·ATR)", 1.0))
                continue
        # 【趋势组·分批减仓】涨停封住不动，未封板才分批兑现
        if player["id"] in TREND_ROLES:
            sealed = st.get("chg", 0) >= 9.5 or st.get("sealed")
            _ma10 = st.get("ma10") or 0
            if chg >= 8 and not hold.get("t1_done") and not sealed:
                hold["t1_done"] = True
                signals.append((hold, f"首批止盈+{chg:.1f}%（涨8%未封板，卖出1/3）", 0.34)); continue
            if hold.get("t1_done") and not hold.get("t2_done"):
                if chg >= 15 or (_ma10 and st["price"] < _ma10):
                    hold["t2_done"] = True
                    signals.append((hold, f"二批止盈+{chg:.1f}%（破MA10或达15%，再卖1/3）", 0.34)); continue
            # 时间止损：持满 20 天仍无起色，腾位置
            if _hold_days(hold) >= 20 and chg < 3:
                signals.append((hold, f"时间止损：持有20天仅{chg:+.1f}%", 1.0)); continue

        if chg >= tp_eff: signals.append((hold, f"止盈+{chg:.1f}%(自适应·ATR)", 1.0)); continue
        if st["price"] < st["ma20"] and st["ma5"] < st["ma10"]:
            # 【噪声过滤】复盘发现 -0.21%/-1.37% 这类浅位止损多由均线信号触发，属噪声。
            # 要求亏损幅度至少达到 1 倍 ATR 才认这条离场，否则继续持有。
            _atr_pct = (st.get("atr_pct") or DEFAULT_ATR_PCT)
            if chg <= -_atr_pct:
                signals.append((hold, "跌破MA20+均线走弱", 1.0)); continue
            else:
                print(f"  🔇 {hold.get('name')} 均线走弱但仅{chg:+.2f}%（<1ATR {_atr_pct:.1f}%），视为噪声不离场")
                continue
        if st["kdj_k"] < st["kdj_d"] and st["kdj_k"] > 70: signals.append((hold, "KDJ高位死叉", 1.0)); continue
        if st["vol_ratio"] > 1.5 and st["chg"] < -2: signals.append((hold, "放量下跌主力出逃", 1.0)); continue
    return signals

def role_pick_score(role_id, st, market_trend="neutral"):
    """【v2策略升级】各角色核心逻辑打分（0-100，与前端实时引擎对齐）→ (score, reasons)"""
    price = st["price"]
    chg = st.get("chg", 0)
    vol = st.get("vol_ratio", 1) or 1
    ma5 = st.get("ma5") or price
    ma10 = st.get("ma10") or price
    ma20 = st.get("ma20") or price
    ma60 = st.get("ma60") or ma20
    ma20_prev = st.get("ma20_prev") or ma20
    rsi = st.get("rsi6", 50)
    hi20 = st.get("hi20") or price
    trend_up = ma20 > ma60 and ma20 > ma20_prev      # 中期趋势向上且MA20翘头
    ma_align = ma5 > ma20
    score, why = 0, []
    if role_id == "D1":
        # 趋势突破：大结构 + 放量突破前高 + 贴线不追高
        if trend_up: score += 25; why.append("MA20>MA60且向上")
        if ma_align: score += 10; why.append("MA5>MA20")
        if price >= ma20 and (price - ma20) / ma20 <= 0.03: score += 15; why.append("站稳MA20不追高")
        if hi20 > 0:
            # 干净突破带(前高±3%)给满分；冲过前高太多(>5%)是"追尖"，扣分而非加分
            if hi20 * 0.97 <= price <= hi20 * 1.03:
                score += 20; why.append("突破/贴近前20日高点")
            elif price > hi20 * 1.05:
                score -= 8; why.append("已远超前高·追涨风险")
        if 1.2 <= vol <= 3: score += 20; why.append("放量确认·量比%.1f" % vol)
        if vol > 3.5: score -= 6; why.append("量比过大·疑似出货")   # 暴量不接
        if 50 <= rsi <= 75: score += 5
        if rsi > 80: score -= 8; why.append("RSI超买·等回调")
    elif role_id == "D2":
        # 多因子共识：六因子满足数（≥4条才考虑）
        n = 0
        if 0.8 <= vol <= 2.5: n += 1; why.append("量能适中")
        if 45 <= rsi <= 70: n += 1; why.append("RSI健康")
        if ma5 > ma10 > ma20: n += 1; why.append("均线多头")
        if trend_up: n += 1; why.append("MA20向上")
        if 0.5 <= chg <= 5: n += 1; why.append("涨幅适中")
        if price > ma5: n += 1; why.append("收在MA5上方")
        # 【提升选股质量】至少5因子共振才给像样分；4因子仅弱分(需靠共识拉抬才进场)，
        # 并惩罚"日内已大涨才追"(追在行情尾巴)与弱势日接飞刀
        if n >= 5: score = 58 + (n - 5) * 8
        elif n == 4: score = 38
        else: score = n * 7
        if chg > 4: score -= 10; why.append("日内已大涨·不追尾巴")
        if chg < -1: score -= 5; why.append("弱势日·谨慎")
    elif role_id == "D3":
        # 多空辩论：逐条计票，多方须≥空方+2；大资金（放量方向）流出一票否决；追高不辩
        bull = bear = 0
        if ma5 > ma20: bull += 1
        else: bear += 1
        if price > ma20: bull += 1
        else: bear += 1
        if chg > 0: bull += 1
        else: bear += 1
        if vol >= 1: bull += 1
        else: bear += 1
        if 50 <= rsi <= 65: bull += 1
        else: bear += 1
        if chg > 2 and vol >= 1.3: bull += 1; why.append("大资金放量流入")
        elif chg < -2 and vol >= 1.3: bear += 1; why.append("大资金放量流出")
        if chg < -2 and vol >= 1.3: return 0, ["大资金流出·一票否决"]
        if chg > 4 or vol > 2: return 0, ["追高不辩·等回调"]
        margin = bull - bear
        if margin < 2: return 0, ["多空%d:%d·多方未占优" % (bull, bear)]
        score = round(margin / 6 * 80) + 10
        why.append("多空%d比%d" % (bull, bear))
    elif role_id == "D4":
        # 量价共振：MA20>MA60 + 触前20日高点 + 量比1.2-3 + RSI45-76，全过才70起步
        if not (ma20 > ma60 and price >= ma20 and hi20 > 0 and price >= hi20 * 0.995
                and 1.2 <= vol <= 3 and 45 <= rsi <= 76):
            return 0, []
        score = 70; why.append("量价共振突破确认")
        if vol <= 2.5: score += 10; why.append("量比健康")
        if 45 <= rsi <= 70: score += 5
    elif role_id == "D5":
        # 回踩低吸：趋势向上为前提 + 缩量回踩MA20/MA10企稳 + 收阳
        if not trend_up: return 0, ["MA20未向上·不接下跌反弹"]
        score = 20; why.append("MA20>MA60趋势向上")
        if ma_align: score += 5
        if price > ma20 and abs(price - ma20) / ma20 < 0.02: score += 25; why.append("回踩MA20")
        elif ma10 > 0 and price > ma10 and abs(price - ma10) / ma10 < 0.015: score += 20; why.append("回踩MA10企稳")
        else: return 0, ["未回踩到支撑位"]
        if vol < 0.9: score += 20; why.append("缩量·量比%.1f" % vol)
        if -1 < chg < 2: score += 10
    elif role_id == "D6":
        # 涨停敢死队：反包/强势涨停 或 涨停回调洗盘（不追普通上涨）
        if chg >= 9.5 and vol >= 1:
            score = 85; why.append("反包/强势涨停")
        elif st.get("has_zt5") and price > (st.get("zt_low") or 0) and vol < 1 and chg < 5:
            zt_low = st["zt_low"]
            near_low = (price - zt_low) / zt_low * 100
            high5 = st.get("high5") or price
            pb = (high5 - price) / high5 * 100 if high5 > 0 else 0
            if near_low > 8 or pb < 5 or pb > 25 or not ma_align:
                return 0, ["涨停回调条件不符"]
            score = 75; why.append("涨停回调洗盘")
            if 40 <= rsi <= 65: score += 5
        else:
            return 0, []
    # 【状态自适应阈值】优先用该角色在此市况下的真实历史胜率算倍率；
    # 样本不足(<5)回退写死出厂倍率（顺势 D1/D4 牛升熊降，逆势 D5/D7 反向）
    ts = _ROLE_TREND_STATS.get(role_id, {}).get(market_trend)
    if ts and ts["n"] >= _TREND_STATS_MIN_SAMPLES:
        # 胜率 0.4→0.85, 0.5→1.0, 0.6→1.15（线性映射），带边界防极端
        mult = 0.85 + (ts["win_rate"] - 0.4) / 0.2 * 0.3
        mult = max(0.8, min(1.25, mult))
    else:
        mult = 1.0
        if role_id in ("D1", "D4"):
            mult = 1.1 if market_trend == "bull" else 0.85 if market_trend == "bear" else 1.0
        elif role_id in ("D5", "D7"):
            mult = 0.95 if market_trend == "bull" else 1.15 if market_trend == "bear" else 1.0
    score = max(0, min(100, int(round(score * mult))))
    # 【人格气质·情绪与耐心】亢奋略放宽门槛、恐惧略收紧；耐心高的角色对边缘信号更挑剔
    pat = ROLES[role_id].get("patience", 1.0)
    mood = _ROLE_MOOD.get(role_id, 0.0)
    mood_mult = max(0.95, min(1.05, 1.0 + 0.02 * mood))   # 情绪对门槛的温和调制
    edge = (72 - score) if score < 72 else 0               # 仅边缘信号(60-72)受耐心影响
    score = score - (pat - 1.0) * edge * 0.8               # 耐心1.5→边缘减4；耐心0.5→边缘加4
    score = max(0, min(100, int(round(score * mood_mult))))
    return score, why


def consensus_score(code, all_codes_data, market_trend="neutral"):
    """【角色权重融合】对某只股票汇总七角色 role_pick_score，按 ROLES[rid]['weight'] 加权融合；
    返回 (融合分0-100, 同向角色数, 角色列表)。D7 用周线KD闸门替代日线打分。
    用于 check_buy_signals 的共识共振加成与跨角色排序。"""
    st = all_codes_data.get(code)
    if not st:
        return 0, 0, []
    roles_hit, wsum = [], 0.0
    for rid in ROLES:
        if rid == "D7":
            w = get_weekly_kd(code)
            if not w or w["kd"] > -40 or not w["turnUp"]:
                continue
            sc = 80
        else:
            sc, _ = role_pick_score(rid, st, market_trend)
            if sc < 55:
                continue
        wsum += sc * _DYN_WEIGHT.get(rid, ROLES[rid]["weight"])
        roles_hit.append(rid)
    if not roles_hit:
        return 0, 0, [], 0.0
    w_total = sum(_DYN_WEIGHT.get(r, ROLES[r]["weight"]) for r in roles_hit)
    fused = wsum / w_total if w_total else 0
    # 分歧度：看多角色占比越接近一半(多空势均力敌)越高(0-1)，体现"激烈辩论"；一边倒则分歧低
    divergence = 1.0 - abs(len(roles_hit) / len(ROLES) - 0.5) * 2
    return round(min(100, fused), 1), len(roles_hit), roles_hit, round(divergence, 2)


def _pass_basic_filter(code, st, player, all_players, allow_pullback=False):
    """基础过滤+风控闸（与 D7 分支去重）：持仓/涨跌停/ST/跨角色重合/全局风控闸。
    返回 (是否通过, 原因)；D5 回踩可放行'下跌中继'拦截。"""
    if any(h["code"] == code for h in player["holdings"]):
        return False, "已持有"
    _lim = limit_pct(code, st.get("name"))
    if st["chg"] >= _lim - 0.2:
        # 【涨停排单】涨停不是一律买不到：封单薄或当日炸过板的，排单大概率成交；
        # 强封（封单厚且没开过板）才视为买不到，避免把“板上排队”算成自由成交。
        info = _ZT_MAP.get(code) or {}
        fund = float(info.get("fund") or 0)
        zbc = int(info.get("zbc") or 0)
        if not info:
            return False, f"涨停({_lim:.0f}%板)·无封板数据，视为买不到"
        if fund > 0.3 and zbc == 0:
            return False, f"涨停强封（封单{fund:.2f}亿·未开板），买不到"
        # 弱封放行：按涨停价成交，仓位由环境闸与信号强度约束
    elif st["chg"] <= -(_lim - 0.2):
        return False, f"跌停({_lim:.0f}%)"
    if "ST" in st.get("name", ""):
        return False, "ST"
    if all_players:
        overlap = sum(1 for p in all_players if any(h["code"] == code for h in p["holdings"]))
        if overlap >= MAX_OVERLAP:
            return False, "跨角色重合超限"
    guard_ok, guard_why = global_guard(st, allow_pullback=allow_pullback)
    if not guard_ok:
        return False, f"风控闸:{guard_why}"
    return True, ""


def global_guard(st, allow_pullback=False):
    """全局风控闸（与前端 liveGlobalGuard / 回测 buySignal 同口径）：
    ① 近5日涨幅>20% ② 近10日>25% ③ 较20日低点反弹>30% ④ 连涨≥3天
    ⑤ 偏离MA5>4% ⑥ 高位放量长上影 ⑦ 高位放量十字星/双长影 ⑧ 高位放量大阳
    ⑨ 下跌中继拦截（距20日高点回撤>15%或近5日跌幅>12%）：仅企稳K线/低位十字星放行。
    任一字段缺失时该项自动跳过——宁可放行，绝不让缺数据变成恒拦截。
    返回 (是否放行, 拦截原因)。"""
    if not st or not st.get("price"):
        return True, ""
    price = st["price"]
    op = st.get("open") or price
    chg = st.get("chg") or 0
    v = st.get("vol_ratio") or 1
    ma5 = st.get("ma5") or 0
    hi20 = st.get("hi20") or 0
    lo20 = st.get("lo20") or 0
    day_high = st.get("high") or 0
    day_low = st.get("low") or 0
    body = abs(price - op)
    is_doji = body > 0 and price > 0 and (body / price) < 0.008
    upper = (day_high - max(price, op)) if day_high > 0 else 0
    lower = (min(price, op) - day_low) if day_low > 0 else 0
    is_high = hi20 > 0 and price >= hi20 * 0.95
    is_low = lo20 > 0 and price <= lo20 * 1.05
    c5 = st.get("close5") or 0
    c10 = st.get("close10") or 0
    if c5 > 0 and (price / c5 - 1) * 100 > 20:
        return False, f"近5日涨幅{(price/c5-1)*100:.0f}%·追高风险"
    if c10 > 0 and (price / c10 - 1) * 100 > 25:
        return False, f"近10日涨幅{(price/c10-1)*100:.0f}%·中期涨幅过大"
    if lo20 > 0 and (price / lo20 - 1) * 100 > 30:
        return False, f"较20日低点反弹{(price/lo20-1)*100:.0f}%·等回调"
    up_streak = (st.get("up_days") or 0) + (1 if chg > 0 else 0)
    if up_streak >= 3:
        return False, f"连涨{up_streak}天·情绪高点等回调"
    if ma5 > 0 and (price - ma5) / ma5 > 0.04:
        return False, f"偏离MA5 {(price-ma5)/ma5*100:.1f}%·等回均线"
    if is_high and v >= 1.5 and body > 0 and upper / body >= 1.5:
        return False, "高位放量长上影·见顶信号"
    if is_high and v >= 1.2 and is_doji:
        return False, "高位放量十字星·变盘信号"
    if is_high and v >= 1.3 and body > 0 and upper > body * 2 and lower > body * 2:
        return False, "高位放量双长影·变盘信号"
    if is_high and v >= 1.5 and chg > 3:
        return False, "高位放量大阳·不追高"
    is_deep_drop = (hi20 > 0 and (hi20 - price) / hi20 * 100 > 15) or \
                   (c5 > 0 and (price / c5 - 1) * 100 < -12)
    # 回踩低吸(D5)本就在回调中买，放行下跌中继拦截，避免误杀正常买点
    if is_deep_drop and not allow_pullback and not (is_low and is_doji and v < 1.3) and day_low > 0:
        is_stabilize = v < 0.8 and (lower > body * 2 or is_doji)
        if not is_stabilize:
            return False, "下跌中继反抽·需企稳K线（缩量+长下影）才买"
    return True, ""

def limit_pct(code, name=""):
    """A股涨跌停幅度（%）：ST 5、创业板/科创板 20、北交所 30、其余主板 10。"""
    n = str(name or "").upper().replace(" ", "")
    if "ST" in n:
        return 5.0
    c = str(code or "")
    if c.startswith(("30", "68")):
        return 20.0
    if c.startswith(("4", "8", "92")):
        return 30.0
    return 10.0


def is_limit_up(st):
    """是否已封涨停。留 0.2 个点容差：涨跌停价四舍五入到分，边界会差一点。"""
    return (st.get("chg") or 0) >= limit_pct(st.get("code"), st.get("name")) - 0.2


def is_limit_down(st):
    return (st.get("chg") or 0) <= -(limit_pct(st.get("code"), st.get("name")) - 0.2)


def check_buy_signals(player, stock_data, all_codes_data, market_trend, consecutive_losses, strong_sectors, all_players=None):
    role_id = player["id"]
    # 【连续亏损熔断】连续3笔亏损，冷却
    if consecutive_losses.get(role_id, 0) >= 3:
        print(f"  ⏸️  {role_id} 连续亏损{consecutive_losses[role_id]}笔，熔断冷却中")
        return None
    # 【大盘择时】空头市场，最多2只持仓（D6除外）
    if market_trend == "bear" and role_id != "D6" and len(player["holdings"]) >= 2:
        return None
    if len(player["holdings"]) >= MAX_POS: return None

    # 【D7 周线超卖反转】独立分支：反趋势角色，不走日线打分管线与六步门禁，
    # 由周线 KD（HLC3 随机指标 14/5 −50）≤−40 且拐头向上闸门单独裁决
    if role_id == "D7":
        return check_buy_d7(player, all_codes_data, market_trend, all_players)

    candidates = []
    for code, st in all_codes_data.items():
        # 【封板闸】涨停买不进：真实盘口要在板上排队，模拟盘若照价成交会让突破类策略收益虚高
        if is_limit_up(st):
            continue
        industry = STOCK_INDUSTRY.get(code, "其他")
        # 【反思记忆·回避】候选属该角色近期反复栽过的板块 → 跳过（除非恰是强势板块）
        refl = _ROLE_REFLECT.get(role_id, {})
        if industry in refl.get("bad_sectors", set()) and industry not in strong_sectors:
            continue
        # 先打分（自主否决决策需要 score）
        score, reason_parts = role_pick_score(role_id, st, market_trend)
        reason_parts = list(reason_parts)
        # 【去同质化】同一只票今日已被其他角色买入过 → 降权，逼出分化
        if all_players:
            _today = cn_now().strftime("%Y-%m-%d")
            _bought = any(
                any((t.get("type") == "buy") and (t.get("time") or "")[:10] == _today
                    for t in (p.get("trades") or []))
                for p in all_players if p.get("id") != role_id
            )
            if _bought:
                score -= 12
                reason_parts.append("今日已被其他角色买入·降权")
        # 【基础过滤+风控闸】与 D7 分支去重；D5 回踩放行下跌中继拦截，避免误杀正常买点
        ok, why = _pass_basic_filter(code, st, player, all_players, allow_pullback=(role_id == "D5"))
        override = False
        if not ok:
            if why.startswith("风控闸"):
                # 【自主否决权】高信念角色(conv≥1.2) + 极强信号(≥82) → 偶尔不听劝，但减半仓+交学费
                conv = ROLES[role_id].get("conviction", 1.0)
                if conv >= 1.2 and score >= 82:
                    override = True
                    reason_parts.append("自主否决风控·减半仓")
                    print(f"  🤔 {role_id} 自主否决风控闸 {st['name']}({code})：{why[4:]}（信念{conv}·信号{score}）")
                else:
                    print(f"  🛡️  {role_id} 风控闸拦截 {st['name']}({code})：{why[4:]}")
                    continue
            else:
                continue
        # 【同板块持仓】放开硬性同行业数量限制（用户要求），仅保留轻量提示
        same_count = sum(1 for h in player["holdings"] if STOCK_INDUSTRY.get(h["code"], "其他") == industry)
        if same_count >= 3:
            print(f"  ℹ️  {role_id} {industry}板块已持{same_count}只，注意行业集中度")
        # 【板块轮动】强势板块加分（前5名强势板块+10分）
        if industry in strong_sectors:
            score += 10
            reason_parts.append(f"{industry}板块强势")
        # 【反思记忆·市况】该角色在此市况反复栽过 → 减分
        if market_trend in refl.get("bad_trends", set()):
            score -= 12
            reason_parts.append(f"该角色{market_trend}市况常亏·减分")
        # 【多角色权重融合·共识共振】汇总七角色加权打分：≥3 角色同向给共振加成；
        # 衡(D2)作为共识聚合角色轻度加权(20，不再30)，其余角色共振亦加分（落实"角色权重与融合"）
        own_score = score   # 共识加成前的自身评分（用于 D2 选股质量闸门）
        fused, n_roles, _roles, divergence = consensus_score(code, all_codes_data, market_trend)
        if n_roles >= 3:
            bonus = 20 if role_id == "D2" else 15
            # 【角色间辩论】多空势均力敌(分歧激烈)时，辩证角色D3作为仲裁者额外加分
            # （群体智慧：让最擅长在分歧中找真相的人定调，而非盲目跟多数）
            if divergence >= 0.6 and role_id == "D3":
                bonus += 10
                reason_parts.append("多空辩论·镜仲裁")
            score += bonus
            reason_parts.append(f"多角色共振{n_roles}/7")
        # 【D2 选股质量闸门】共识再强，自身 setup 也要像样(≥55)才进，避免"别人看多我就盲跟"
        if role_id == "D2" and own_score < 55:
            continue
        if score >= 60:
            candidates.append((code, st, score, fused, " + ".join(reason_parts) or "综合评分达标", override))

    if not candidates: return None
    # 排序：①自身评分 ②七角色融合分（权重加权共识度），同分由融合度决出
    candidates.sort(key=lambda x: (x[2], x[3]), reverse=True)
    # 返回 5 元素 (code, st, score, reason, override)，与 D7 分支格式一致；fused 仅用于排序不返回
    b = candidates[0]
    return (b[0], b[1], b[2], b[4], b[5])

# 低吸位置 → 角色分工：每类位置只交给最对口的角色，避免七个角色抢同一个买点
DIP_ROLE = {
    "龙头首阴": "D7",   # 沉：反趋势，收阴后分批建仓
    "假阴真阳": "D4",   # 啸：假突破低吸，专吃骗线
    "龙头回踩": "D5",   # 渊：趋势回踩，耐心等支撑
    "中军回踩": "D2",   # 衡：多头共识，只碰资金认的中军
    "后排二波": "D6",   # 焰：涨停回调，做梯队后排补涨
}


def check_dip_buys(data, all_players, ntf=1.0, trend="neutral"):
    """把低吸池分给对口角色执行。硬条件：赔率≥2、异动还有余量、不重复持有。"""
    dp = data.get("dip_pool") or {}
    rows = dp.get("rows") or []
    if not rows:
        return 0
    by_role = {}
    for r in rows:
        rid = DIP_ROLE.get(r.get("type"))
        if not rid:
            continue
        rr = r.get("rr") or {}
        ab = r.get("abnormal") or {}
        if not rr.get("ok"):                       # 赔率不够，不做
            continue
        if ab.get("remain") is not None and ab.get("remain") <= 0:   # 异动已超限，不做
            continue
        if not r.get("price"):
            continue
        by_role.setdefault(rid, []).append(r)

    done = 0
    for p in all_players:
        rid = p.get("id")
        cand = by_role.get(rid) or []
        if not cand:
            continue
        if len(p.get("holdings") or []) >= MAX_POS:
            continue
        cand.sort(key=lambda x: -((x.get("rr") or {}).get("ratio") or 0))
        for r in cand[:2]:
            code = r["code"]
            if any(h["code"] == code for h in (p.get("holdings") or [])):
                continue
            held = sum(1 for q in all_players if any(h["code"] == code for h in (q.get("holdings") or [])))
            if held >= MAX_OVERLAP:
                continue
            st = {"code": code, "name": r.get("name"), "price": r.get("price"),
                  "atr_pct": ((r.get("rr") or {}).get("atr") or 0) / max(r.get("price") or 1, 0.01) * 100}
            score = min(100.0, 55 + ((r.get("rr") or {}).get("ratio") or 0) * 10)
            reason = f"低吸·{r.get('type')}：{r.get('why')}（赔率{(r.get('rr') or {}).get('ratio')}）"
            print(f"  🎣 {rid} 低吸 {r.get('name')}({code}) {r.get('type')} · 赔率{(r.get('rr') or {}).get('ratio')}")
            try:
                do_buy(p, code, st, score, reason, ntf, trend)
                done += 1
            except Exception as e:
                print(f"  ⚠ {rid} 低吸买入失败：{e}")
    return done


def do_buy(player, code, st, score, reason, ntf=1.0, trend="neutral", override=False):
    """执行买入（含仓位动态调整：胜率高的角色加仓，胜率低的减仓；ntf=国家队仓位系数）"""
    # 【只在多头环境出手】market_trend 由调用方传入；不是 bull 直接不开新仓
    if BULL_ONLY and trend != "bull":
        print(f"  🌥 非多头环境（{trend}）· BULL_ONLY 开关生效，跳过买入 {st.get('name')}")
        return

    # 【大模型闸】规则过了，再让角色模型判断要不要下手；模型不可用则跳过（降级为纯规则）
    _ctx = (f"标的：{st.get('name')}({code})\n"
            f"现价：{st.get('price')}  今日涨幅：{st.get('chg', 0):+.2f}%  量比：{st.get('vol_ratio') or '-'}\n"
            f"MA5：{st.get('ma5') or '-'}  MA20：{st.get('ma20') or '-'}  MA60：{st.get('ma60') or '-'}\n"
            f"连板数：{st.get('lbc') or 0}  换手：{st.get('turnover') or '-'}%\n"
            f"大盘环境：{trend}\n"
            f"规则给出的买入理由：{reason}")
    _dec = llm_decide(player["id"], _ctx)
    llm_log(None, player["id"], {"code": code, "name": st.get("name")}, _dec)
    if _dec and _dec["action"] == "pass":
        print(f"  🧠 {player['id']} 模型否决 {st.get('name')}：{_dec['reason']}（信心{_dec['confidence']}）")
        return
    # 【W1·仓位公式】风险由仓位控制，不由止损距离控制（补丁二）：
    #   单笔风险预算 = 权益 × 1%；止损距离 = sl_atr × ATR%（无ATR按默认2%波动率）
    #   预算 = min(权益×1% ÷ 止损距离, 权益×25%)；波动越大买越少，风险恒定 1%
    # 胜率档位从「基数」移除（原 0.15/0.20/0.25 三档即被替换的旧公式），
    # 信号强度/情绪/回撤/传染/否决/ntf 等既有乘数全部保留，叠加在风险预算之上。
    rid = player.get("id")
    # 【回测调参】该角色在面板回测中被判定偏弱 → 暂停开仓
    if rid in ROLES and ROLES[rid].get("enabled") is False:
        print(f"  ⏸️  {rid} 回测调参已暂停开仓，跳过 {st['name']}")
        return
    # 【回测调参】bt_tune.json 给出单笔仓位上限时作为硬顶（回测结论直接约束实盘仓位）
    cap = ROLES.get(rid, {}).get("pos_cap")
    atr_pct = st.get("atr_pct") or 0.0
    if atr_pct <= 0:
        atr_pct = DEFAULT_ATR_PCT
    sl_atr = ROLES.get(rid, {}).get("sl_atr", 2.0)
    stop_dist_pct = max(sl_atr * atr_pct, 0.5)  # 防ATR极小导致预算爆炸
    equity = player["cash"] + sum(
        (h.get("price") or h.get("buyPrice") or 0) * h.get("qty", 0)
        for h in player.get("holdings", []))
    # 【环境闸】大盘量能/广度不达标时，整个环境压仓位；0 直接不开新仓
    if _ENV_CAP <= 0:
        print(f"  🚧 环境闸：{_ENV_NOTE or '未达标'} → 空仓，跳过 {st['name']}")
        return
    budget_risk = equity * RISK_PER_TRADE / (stop_dist_pct / 100.0)
    budget_cap = equity * (cap if cap else MAX_SINGLE_PCT) * _ENV_CAP
    position_ratio = min(budget_risk, budget_cap) / max(player["cash"], 1)
    position_ratio = min(position_ratio, 1.0)
    # 【信号强度仓位】评分越高仓位越重（弱信号降仓控回撤）；回测调参 cap 优先时不叠加
    if cap is None:
        sig_k = 1.0 if score >= 80 else 0.85 if score >= 60 else 0.7
        position_ratio = position_ratio * sig_k
    # 【人格气质·情绪仓位】亢奋略增、恐惧略减（封顶±10%），防过度自信/过度恐惧
    mood = _ROLE_MOOD.get(rid, 0.0)
    position_ratio *= max(0.9, min(1.1, 1.0 + 0.1 * mood))
    # 【本金保护本能】角色近期回撤超阈值 → 砍半（亏怕了收手）
    dd = _ROLE_DRAWDOWN.get(rid, 0.0)
    if dd >= _DRAWDOWN_GUARD:
        position_ratio *= 0.5
    # 【群体情绪传染】团队连亏恐慌在角色间传染：激进型(焰)与高信念谨慎型(渊/沉)在传染强时进一步收手
    if _GLOBAL_CONTAGION > 0.3:
        conv = ROLES.get(rid, {}).get("conviction", 1.0)
        pat = ROLES.get(rid, {}).get("patience", 1.0)
        if conv < 1.0 or pat < 0.8:
            position_ratio *= (1 - 0.3 * _GLOBAL_CONTAGION)
        elif conv >= 1.2:
            position_ratio *= (1 - 0.15 * _GLOBAL_CONTAGION)
        print(f"  🛡️ {rid} 近期回撤{dd*100:.0f}%·本金保护砍半仓")
    # 【自主否决】override 风控闸 → 强制减半仓（敢赌但只敢小注）
    if override:
        position_ratio *= 0.5
    # 【国家队领先指标】明确进场适度领先加仓(×1.15)，未见动作略偏防御(×0.9)
    budget = player["cash"] * position_ratio * ntf
    plan_total = int(budget / st["price"] / 100) * 100   # W2：计划总股数（原一次性买入量）
    # 【W2·两段式建仓】第1批只买 1/3（补丁三）：尾盘突破信号往往已是当日高位、
    #   次日低开是常态；先买 1/3，用剩下的 2/3 换取「确认权」。第2批次日判定见
    #   process_second_tranche（不破前收/低开翻红补仓，低开不翻红放弃）。
    # 【最小单笔兜底】风险预算 × 信号强度 × 环境闸三重折扣叠加后，实际下单常只有 100 股
    # （几千元），远低于「最小单笔 1 万」的设计口径。不足 1 万时按 1 万执行（现金够的话）。
    if plan_total * st["price"] < 10000:
        _min_qty = int(10000 / st["price"] / 100) * 100
        if _min_qty * st["price"] <= player["cash"]:
            plan_total = _min_qty
    qty = first_tranche_shares(plan_total)
    if qty < 100:
        print(f"  {player['id']} 资金不足，跳过 {st['name']}")
        return
    amount = qty * st["price"]
    fee = max(amount * 0.00025, 5)
    cost_per = (amount + fee) / qty
    player["cash"] -= (amount + fee)
    player["holdings"].append({
        "code": code, "name": st["name"], "qty": qty,
        "buyPrice": cost_per, "buyTime": cn_now().isoformat(),
        "reason": reason, "score": score,
        # W2 两段式建仓状态：planTotal=计划总量；tranche=已建批次；secondDone=第2批已判定
        "planTotal": plan_total, "tranche": 1, "secondDone": False,
        "prevClose": st.get("price") or 0,   # 第1批成交日收盘价（日线口径=成交价），供次日判定
    })
    player["trades"].append({
        "type": "buy", "code": code, "name": st["name"],
        "qty": qty, "price": st["price"], "fee": fee,
        "time": cn_now().isoformat(), "reason": f"{reason}（第1批试仓1/2，计划{plan_total}股）",
        "trend": trend
    })
    # 【每笔买入都推送】去掉"同角色同股同日只推一次"的按日去重（.push_* 标记文件），
    # 只要真实成交就推；统一走 push_report（仅 WxPusher），消息含时间+原因
    push_report(
        f"📈 {player['id']} 建仓(第1批) {st['name']}",
        f"股票：{st['name']}({code})\n数量：{qty}股（计划{plan_total}股的1/2试仓）\n价格：{st['price']:.2f}元\n成本：{cost_per:.2f}元\n评分：{score}分\n原因：{reason}\n⏰ 第2批：次日不破前收/低开翻红补足，低开不翻红放弃\n时间：{cn_now().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    print(f"  ✅ {player['id']} 买入 {st['name']} {qty}股 @{st['price']:.2f}（第1批1/3，计划{plan_total}股）")

def do_sell(player, hold, st, reason, data, ratio=1.0):
    sell_qty = hold["qty"] if ratio >= 1 else int(hold["qty"] * ratio / 100) * 100
    sell_qty = min(sell_qty, hold["qty"])
    if sell_qty < 100: return
    money = sell_qty * st["price"]
    fee = max(money * 0.00025, 5)
    stamp = money * 0.001
    total_fee = fee + stamp
    player["cash"] += money - total_fee
    bp = hold.get("buyPrice") or hold.get("cost") or 0
    profit = money - bp * sell_qty - total_fee
    # 【亏损归因】记录这笔亏损为什么发生（供反思记忆与回测归因使用；只针对亏损单）
    loss_reason = ""
    if profit < 0:
        day_chg = st.get("chg", 0) or 0
        chg = (st["price"] - bp) / bp * 100 if bp > 0 else 0
        if day_chg <= -7:
            loss_reason = "黑天鹅"     # 个股突发暴跌，非技术面可控
        elif day_chg <= -3:
            loss_reason = "破位"       # 当日领跌，技术破位
        elif chg <= -6:
            loss_reason = "追高"       # 高位回落站岗（非当日暴跌，疑似追高）
        else:
            loss_reason = "其他"
    player["trades"].append({
        "type": "sell", "code": hold["code"], "name": hold["name"],
        "qty": sell_qty, "price": st["price"], "fee": total_fee,
        "profit": profit, "time": cn_now().isoformat(), "reason": reason,
        "loss_reason": loss_reason
    })
    # 【连续亏损熔断】更新计数
    if profit < 0:
        data["consecutive_losses"][player["id"]] = data["consecutive_losses"].get(player["id"], 0) + 1
    else:
        data["consecutive_losses"][player["id"]] = 0
    
    hold["qty"] -= sell_qty
    cleared = hold["qty"] <= 0
    if cleared:
        player["holdings"] = [h for h in player["holdings"] if h["code"] != hold["code"]]
    # 【每笔卖出都推送】与买入对称：
    # 1) 去掉"同角色同股同日只推一次"的按日去重（.push_* 标记文件），
    #    只要真实成交（含部分止盈分笔）就推
    # 2) 改走 push_report 统一入口（仅 WxPusher，Server酱通道已移除），
    #    此前只走 send_wechat 单通道，WxPusher 可用时收不到卖出消息
    # 3) 文案区分清仓/部分止盈，附剩余持仓；bp<=0 时收益率显示 -- 防除零
    action = "清仓" if cleared else f"部分止盈{int(ratio*100)}%"
    pnl_pct = f"{profit/(bp*sell_qty)*100:.2f}%" if bp > 0 and sell_qty > 0 else "--"
    # 【推送去重】同一天、同一角色、同一只票、同一原因，只推一条。
    # 2026-11-20 盘中两轮运行各推了一次「D1 清仓 海螺水泥」，文案里止损线还不一样
    # （峰值/ATR 每轮都有细微变化），看起来像卖了两笔。成交是对的，重复的是通知。
    _pk = f"SELL|{cn_now().strftime('%Y-%m-%d')}|{player['id']}|{hold['code']}|{reason[:12]}"
    _seen = data.setdefault("push_keys", [])
    if _pk in _seen:
        print(f"  ⏭️  卖出推送已发过，跳过：{player['id']} {hold['name']}")
    else:
        push_report(
        f"📉 {player['id']} {action} {hold['name']} {'盈利' if profit>=0 else '亏损'}{abs(profit):.2f}元",
            f"股票：{hold['name']}({hold['code']})\n数量：{sell_qty}股\n价格：{st['price']:.2f}元\n盈亏：{profit:.2f}元\n收益率：{pnl_pct}\n剩余：{max(0, hold['qty'])}股\n原因：{reason}\n时间：{cn_now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        _seen.append(_pk)
        data["push_keys"] = _seen[-200:]
    print(f"  ✅ {player['id']} {action} {hold['name']} {sell_qty}股 @{st['price']:.2f} 盈亏{profit:.2f}")

# ==================== 主函数 ====================
def compute_sentiment_factor(all_stock_data, data):
    """【分歧感知 + 群体情绪传染】全市场涨跌宽度 + 角色悲观度 → 全局仓位收敛系数（看不清就少做）；
    并统计团队连亏恐慌传染系数，供 do_buy 在激进/谨慎角色上做二次收手。"""
    ups = sum(1 for s in all_stock_data.values() if s.get("chg", 0) > 0)
    dns = sum(1 for s in all_stock_data.values() if s.get("chg", 0) < 0)
    tot = len(all_stock_data)
    breadth = ups / tot if tot else 0.5
    divergent = abs(breadth - 0.5) < 0.1                       # 接近五五开 = 看不清
    losing_roles = sum(1 for p in data["players"]
                       if data.get("consecutive_losses", {}).get(p["id"], 0) >= 2)
    pessimism = losing_roles / len(data["players"]) if data["players"] else 0
    # 【群体情绪传染】有角色当天单笔亏损(连亏≥1)的比例 → 恐慌在团队内传染（0-1）
    bleeding = sum(1 for p in data["players"]
                   if data.get("consecutive_losses", {}).get(p["id"], 0) >= 1)
    contagion = min(1.0, bleeding / len(data["players"])) if data["players"] else 0.0
    global _GLOBAL_CONTAGION
    _GLOBAL_CONTAGION = contagion
    data["market_sentiment"] = {"breadth": round(breadth, 2),
                               "divergent": divergent, "pessimism": round(pessimism, 2),
                               "contagion": round(contagion, 2)}
    # 宽度低(多数下跌)或分歧大(看不清)→收敛；多数角色近期连亏→进一步收敛；团队传染→再收敛
    factor = 0.7 if divergent else (0.8 if breadth < 0.4 else 1.0)
    factor *= (0.8 if pessimism >= 0.5 else 1.0)
    factor *= (1 - 0.25 * contagion)                           # 传染越强，全局越收手
    return factor



def _fetch_kline(code, n=140):
    """拉前复权日 K（腾讯 ifzq），返回 [[date, open, close, high, low, volume], ...]。失败返回 []。

    【口径确认 2026-11-10】腾讯 qfqday/day 列序为 [日期, 开盘, 收盘, 最高, 最低, 量]，
    与东财 kline 一致（已用 600229 2026-11-09 开7.06/收6.27 与实时"昨收6.27"三处交叉验证）。
    早前一度误判为 [日期,收盘,开盘] 并做了对调，已撤回——那会把开收倒过来。
    """
    sym = ("sh" if str(code).startswith("6") else "sz") + str(code)
    try:
        url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
               f"?param={sym},day,,,{n},qfq")
        j = requests.get(url, timeout=10).json()
        obj = (j.get("data") or {}).get(sym) or {}
        raw = obj.get("qfqday") or obj.get("day") or []
        out = []
        for r in raw:
            if not r or len(r) < 6:
                continue
            # 原始已是 [d, open, close, high, low, vol]，直接透传（勿再对调）
            out.append([r[0], r[1], r[2], r[3], r[4], r[5]])
        return out
    except Exception:
        return []


def _rsi(closes, period=6):
    if len(closes) <= period:
        return None
    gains = losses = 0.0
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return round(100 - 100 / (1 + rs), 1)


def _atr(rows, n=14):
    """ATR(n)：真实波幅均值，用于设止损与目标位。rows: [date,o,c,h,l,v]"""
    if len(rows) < n + 1:
        return None
    trs = []
    for i in range(len(rows) - n, len(rows)):
        h, l = float(rows[i][3]), float(rows[i][4])
        pc = float(rows[i - 1][2])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs)


def calc_rr(rows, price=None):
    """赔率 = (目标位 − 现价) / (现价 − 止损位)。

    目标位取「前 20 日最高收盘」与「现价 + 2×ATR」中较高者；
    止损位取「近 5 日最低」与「现价 − 1.5×ATR」中较低者。
    赔率 < 2 视为不值得动手（用赔率换容错，见低吸铁律）。
    """
    if not rows or len(rows) < 20:
        return None
    closes = [float(r[2]) for r in rows]
    lows = [float(r[4]) for r in rows]
    px = price or closes[-1]
    atr = _atr(rows)
    hi20 = max(closes[-20:])
    lo5 = min(lows[-5:])
    target = max(hi20, px + 2 * atr) if atr else hi20
    stop = min(lo5, px - 1.5 * atr) if atr else lo5
    if px - stop <= 0:
        return None
    ratio = round((target - px) / (px - stop), 2)
    return {"ratio": ratio, "target": round(target, 2), "stop": round(stop, 2),
            "atr": round(atr, 2) if atr else None,
            "upside": round((target / px - 1) * 100, 1),
            "downside": round((stop / px - 1) * 100, 1),
            "ok": ratio >= 2}


def eval_gates(code, name, ltsz, score, lbc=0):
    """六步门禁：每条按「优选 2 分 / 可接受 1 分 / 超出 0 分」打分，满分 12。

    不用死阈值：涨停股天然过热、天然放量，硬卡一刀切会全灭。
    拿不到数据的条目 level=None，不计入分母，也不假装通过。
    """
    rows = _fetch_kline(code)
    closes = [float(r[2]) for r in rows] if rows else []
    vols = [float(r[5]) for r in rows] if rows else []
    price = closes[-1] if closes else None
    items = []

    def add(k, nm, level, value, rule):
        items.append({"k": k, "name": nm, "level": level,
                      "pass": None if level is None else level != "no",
                      "value": value, "rule": rule})

    # 1 市值与状态
    st_ok = "ST" not in str(name).upper()
    if ltsz and st_ok:
        v = float(ltsz)
        lv = "ok" if 30 <= v <= 300 else ("warn" if 20 <= v <= 800 else "no")
    elif not st_ok:
        lv = "no"
    else:
        lv = None
    add("1", "市值与状态", lv, (f"{ltsz} 亿" if ltsz else "无数据") + ("" if st_ok else " · ST"),
        "优选 30~300 亿 / 可接受 20~800 亿 · 非 ST")

    # 2 流动性
    if len(closes) >= 5 and len(vols) >= 5:
        amt5 = sum(vols[i] * closes[i] * 100 for i in range(-5, 0)) / 5
        lv = "ok" if amt5 >= 2e8 else ("warn" if amt5 >= 8e7 else "no")
        add("2", "流动性", lv, f"5 日均额 {amt5/1e8:.2f} 亿", "优选 ≥2 亿 / 可接受 ≥0.8 亿")
    else:
        add("2", "流动性", None, "无数据", "优选 ≥2 亿 / 可接受 ≥0.8 亿")

    # 3 趋势
    if len(closes) >= 60:
        ma20 = sum(closes[-20:]) / 20
        ma60 = sum(closes[-60:]) / 60
        if ma20 > ma60 and price >= ma20 * 1.02:
            lv = "ok"
        elif price >= ma20:
            lv = "warn"
        else:
            lv = "no"
        add("3", "趋势过滤", lv, f"MA20 {ma20:.2f} / MA60 {ma60:.2f} · 收 {price:.2f}",
            "优选 MA20>MA60 且 收盘≥MA20×1.02 / 可接受 收盘≥MA20")
    elif len(closes) >= 20:
        ma20 = sum(closes[-20:]) / 20
        add("3", "趋势过滤", ("warn" if price >= ma20 else "no"),
            f"MA20 {ma20:.2f}（不足 60 日）", "可接受 收盘≥MA20")
    else:
        add("3", "趋势过滤", None, "K 线不足", "MA20>MA60")

    # 4 量价
    if len(closes) >= 21 and len(vols) >= 21:
        prev_high = max(closes[-21:-1])
        v5 = sum(vols[-6:-1]) / 5
        ratio = vols[-1] / max(v5, 1e-9)
        if closes[-1] >= prev_high and 1.2 <= ratio <= 3:
            lv = "ok"
        elif closes[-1] >= prev_high:
            lv = "warn"
        else:
            lv = "no"
        add("4", "量价触发", lv, f"收 {closes[-1]:.2f} / 前高 {prev_high:.2f} · 量 {ratio:.2f}×",
            "优选 放量 1.2~3 倍突破 / 可接受 突破但缩量")
    else:
        add("4", "量价触发", None, "K 线不足", "突破前高 + 放量 1.2~3 倍")

    # 5 过热（涨停股不用 RSI6）
    r6 = _rsi(closes, 6)
    if len(closes) >= 6:
        ret5 = (closes[-1] / closes[-6] - 1) * 100
        if ret5 <= 25 and (lbc or 0) <= 4:
            lv = "ok"
        elif ret5 <= 35 and (lbc or 0) <= 6:
            lv = "warn"
        else:
            lv = "no"
        add("5", "过热控制", lv, f"5日 {ret5:+.1f}% · {lbc or 0} 板",
            "优选 ≤25% 且 ≤4 板 / 可接受 ≤35% 且 ≤6 板")
    else:
        add("5", "过热控制", None, "K 线不足", "5日涨幅 + 连板高度")

    # 6 评分与风控
    lv = "ok" if score >= 60 else ("warn" if score >= 45 else "no")
    add("6", "评分与风控", lv, f"评分 {score}", "优选 ≥60 / 可接受 ≥45")

    pts = sum(2 if it["level"] == "ok" else (1 if it["level"] == "warn" else 0)
              for it in items if it["level"] is not None)
    known = sum(1 for it in items if it["level"] is not None)
    rr = calc_rr(rows, price)
    ab = calc_abnormal(rows, code, name, _index_dev(3)) if rows else None
    return {"items": items, "points": pts, "max_points": known * 2, "rr": rr, "abnormal": ab,
            "passed": sum(1 for it in items if it["level"] == "ok"),
            "known": known, "rsi6": r6, "price": price}


def build_ladder(zt):
    """连板梯队 + 后排二波候选。

    梯队：按连板高度分组（≥4 / 3 / 2 / 首板）。
    后排二波：同板块里有 ≥3 板龙头的，1~2 板的同板块票视为补涨候选（卡位/接力）。
    """
    tiers = {}
    for s in zt:
        lb = int(s.get("lbc") or 1)
        key = "4板+" if lb >= 4 else ("3板" if lb == 3 else ("2板" if lb == 2 else "首板"))
        tiers.setdefault(key, []).append({"code": s.get("code"), "name": s.get("name"),
                                          "lbc": lb, "hybk": s.get("hybk") or "",
                                          "fbt": s.get("fbt"), "zbc": s.get("zbc")})
    for k in tiers:
        tiers[k].sort(key=lambda x: (x["zbc"] or 0, x["fbt"] or "99:99"))

    # 板块龙头
    lead = {}
    for s in zt:
        hy = s.get("hybk") or "其他"
        lb = int(s.get("lbc") or 1)
        if hy not in lead or lb > lead[hy]["lbc"]:
            lead[hy] = {"code": s.get("code"), "name": s.get("name"), "lbc": lb}

    # 后排：龙头≥3 板，同板块 1~2 板
    back = []
    for s in zt:
        hy = s.get("hybk") or "其他"
        L = lead.get(hy)
        lb = int(s.get("lbc") or 1)
        if L and L["lbc"] >= 3 and 1 <= lb <= 2 and s.get("code") != L["code"]:
            gap = L["lbc"] - lb
            back.append({
                "code": s.get("code"), "name": s.get("name"), "hybk": hy,
                "lbc": lb, "leader": L["name"], "leader_lb": L["lbc"], "gap": gap,
                "hs": s.get("hs"), "zbc": s.get("zbc"), "fbt": s.get("fbt"),
            })
    # 越接近龙头、炸板越少、换手越健康，越优先
    back.sort(key=lambda x: (x["gap"], x["zbc"] or 0, abs((x["hs"] or 0) - 15)))
    return {"tiers": tiers, "lead": lead, "back": back[:15]}


def build_lhb(days_back=0, top_n=12):
    """【龙虎榜】东财每日榜：净买额排序，标注机构/游资席位。

    跨零点时“今天”还没有榜数据，自动往前回退最多 5 个交易日。
    接口自带 D1/D2/D5 后续涨跌，可回看“上榜后是否真有溢价”。
    """
    rows, ds = [], None
    for k in range(days_back, days_back + 6):
        d = cn_now() - timedelta(days=k)
        if d.weekday() >= 5:
            continue
        ds = d.strftime("%Y-%m-%d")
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
               "?reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL"
               "&pageNumber=1&pageSize=80"
               f"&filter=(TRADE_DATE%3D%27{ds}%27)")
        try:
            j = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12).json()
            rows = ((j.get("result") or {}).get("data")) or []
        except Exception as e:
            print(f"  ⚠ 龙虎榜拉取失败（{ds}）：{e}")
            rows = []
        if rows:
            break
    if not rows:
        return {"ok": False, "asof": ds, "rows": []}

    out = []
    for r in rows:
        seat = str(r.get("EXPLAIN") or "")
        buy_seat = str(r.get("BUY_SEAT") or "")
        out.append({
            "code": r.get("SECURITY_CODE"),
            "name": r.get("SECURITY_NAME_ABBR"),
            "chg": round(float(r.get("CHANGE_RATE") or 0), 2),
            "price": round(float(r.get("CLOSE_PRICE") or 0), 2),
            "net": round(float(r.get("BILLBOARD_NET_AMT") or 0) / 1e8, 2),
            "buy": round(float(r.get("BILLBOARD_BUY_AMT") or 0) / 1e8, 2),
            "sell": round(float(r.get("BILLBOARD_SELL_AMT") or 0) / 1e8, 2),
            "deal_amt": round(float(r.get("BILLBOARD_DEAL_AMT") or 0) / 1e8, 2),
            "explain": seat,
            "inst": ("机构" in seat) or ("机构专用" in buy_seat),
            "d1": r.get("D1_CLOSE_ADJCHRATE"),
            "d2": r.get("D2_CLOSE_ADJCHRATE"),
            "d5": r.get("D5_CLOSE_ADJCHRATE"),
        })
    out.sort(key=lambda x: -x["net"])
    return {"ok": bool(out), "asof": ds, "count": len(rows),
            "rows": out[:top_n], "top_net": out[:top_n]}


def build_overseas():
    """【外围市场闸】隔夜美股与恒指的真实涨跌。

    为什么要：A股开盘价受隔夜外盘直接影响，纳指大跌的日子高开概率极低，
    追高就是接盘。这条比任何技术指标都更早影响开盘决策。
    """
    url = "https://qt.gtimg.cn/q=usDJI,usIXIC,usINX,hkHSI"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        r.encoding = "gbk"
        txt = r.text
    except Exception as e:
        print(f"  ⚠ 外围市场取数失败：{e}")
        return None
    out = {}
    for line in txt.strip().split(";"):
        if "~" not in line:
            continue
        a = line.split("~")
        if len(a) < 33:
            continue
        try:
            name = a[1]
            chg = float(a[32] or 0)
            out[name] = {"px": float(a[3] or 0), "chg": round(chg, 2), "time": a[30]}
        except Exception:
            continue
    if not out:
        return None
    # 风险判定：纳指/标普任一跌幅 ≥2% → 高风险；≥1% → 中等
    nas = out.get("纳斯达克", {}).get("chg")
    spx = out.get("标普500", {}).get("chg")
    worst = min([x for x in (nas, spx) if x is not None], default=None)
    risk = "unknown"
    if worst is not None:
        risk = "高" if worst <= -2 else ("中" if worst <= -1 else "低")
    return {"ok": True, "asof": cn_now().strftime("%Y-%m-%d %H:%M"),
            "indexes": out, "worst": worst, "risk": risk}


def build_premium(data):
    """【打板溢价】昨日涨停股今日的实际表现，按板数分组。

    为什么重要：涨停家数只说明“有多少人在打板”，溢价说明“打了板赚不赚钱”。
    溢价为负的日子，接力盘会迅速消失，涨停家数再多也是虚火。
    """
    rows = (data.get("yesterday_perf") or {}).get("rows") or []
    if not rows:
        return None
    out = {}
    for label, fn in (("首板", lambda b: b == 1), ("2板", lambda b: b == 2), ("3板+", lambda b: b >= 3)):
        sel = [r for r in rows if fn(int(r.get("yesterday_board_count") or 0))]
        if not sel:
            continue
        rets = [float(r.get("today_pct") or 0) for r in sel]
        up = sum(1 for x in rets if x > 0)
        cont = sum(1 for r in sel if r.get("is_zt_today"))
        out[label] = {"n": len(sel),
                      "avg": round(sum(rets) / len(rets), 2),
                      "up_rate": round(up / len(sel), 3),
                      "zt_rate": round(cont / len(sel), 3)}
    if not out:
        return None
    # 综合溢价：按家数加权
    tot_n = sum(v["n"] for v in out.values())
    tot = sum(v["avg"] * v["n"] for v in out.values()) / tot_n if tot_n else 0
    out["_all"] = {"n": tot_n, "avg": round(tot, 2)}
    return out


def _batch_quotes_raw(codes):
    """批量取报价原始字段：今开、昨收、现价、成交量(手)、量比。"""
    out = {}
    codes = [c for c in codes if c][:60]
    if not codes:
        return out
    try:
        q = ",".join(("sh" if str(c).startswith("6") else "sz") + str(c) for c in codes)
        r = requests.get("https://qt.gtimg.cn/q=" + q, timeout=10)
        r.encoding = "gbk"
        for line in r.text.strip().split(";"):
            if "~" not in line:
                continue
            a = line.split("~")
            if len(a) < 50:
                continue
            try:
                code = str(a[2]).strip()          # a[2] 就是纯代码，别从 a[0] 里抠
                out[code] = {"name": a[1], "open": float(a[5] or 0), "prev": float(a[4] or 0),
                             "price": float(a[3] or 0), "vol": float(a[36] or 0),
                             "lb": float(a[49] or 0) if a[49] else None}
            except Exception:
                continue
    except Exception:
        pass
    if not out:                      # 兜底：gtimg 不通就换东财
        try:
            secids = ",".join(("1." if str(c).startswith("6") else "0.") + str(c) for c in codes)
            u = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
                 "&fields=f12,f14,f2,f17,f18,f5&secids=" + secids)
            j = requests.get(u, timeout=10).json()
            for x in ((j.get("data") or {}).get("diff") or []):
                try:
                    out[str(x["f12"])] = {"name": x["f14"], "open": float(x["f17"]),
                                          "prev": float(x["f18"]), "price": float(x["f2"]),
                                          "vol": float(x["f5"]) / 100.0, "lb": None}
                except Exception:
                    continue
        except Exception:
            pass
    return out


def build_auction_gap(data):
    """【竞价异动】集合竞价（9:25）刚结束时，谁的开盘竞价最强。

    口径与诚实边界：
      - 竞价涨幅 = 今开 / 昨收 − 1
      - 竞价量比 = 9:25 时成交量 ÷ 5 日均量（近似；若运行时间晚于 9:40，
        成交量已含早盘，只能标注为 estimated 而不是真实竞价量）
      - 只有 9:25–9:40 之间的运行才拿得到接近真实的竞价量，其余时段标 estimated
    """
    hour, minute = cn_now().hour, cn_now().minute
    in_window = (hour == 9 and 25 <= minute <= 40)
    codes = set(STOCK_POOL)
    for r in (data.get("score_pool") or {}).get("rows") or []:
        codes.add(str(r.get("code")))
    for s in (data.get("limit_decoded") or {}).get("zt_rows") or []:
        codes.add(str(s.get("code")))
    quotes = _batch_quotes_raw(list(codes))
    print(f"  · 竞价异动：请求 {len(codes)} 只，拿到 {len(quotes)} 只")
    if not quotes:
        print("  ⚠ 竞价异动：行情源返回空，本次跳过")
        return None
    rows = []
    for code, q in quotes.items():
        if not q["prev"] or q["open"] <= 0:
            continue
        gap = (q["open"] / q["prev"] - 1) * 100
        rows.append({"code": code, "name": q["name"], "prev": q["prev"], "open": q["open"],
                     "gap": round(gap, 2), "price": q["price"],
                     "chg": round((q["price"] / q["prev"] - 1) * 100, 2),
                     "vol": int(q["vol"])})
    rows.sort(key=lambda x: -x["gap"])
    return {
        "ok": True,
        "asof": cn_now().strftime("%Y-%m-%d %H:%M"),
        "status": "available" if in_window else "estimated",
        "note": "竞价量口径准确" if in_window else "已过竞价窗口，量为盘中累计，仅作参考",
        "top_gap": rows[:15],
        "top_low": sorted(rows, key=lambda x: x["gap"])[:10],
    }


def build_height_breadth(data, days=30):
    """【高度与宽度】情绪周期的两个维度，按日成系列。

    宽度 = 当日涨停家数（赚钱效应的广度）
    高度 = 当日最高连板数（情绪的高度 / 接力意愿）
    背离：
      "双升"   宽度、高度同时抬升 —— 进攻区
      "宽升高效" 宽度升、高度降或平 —— 有人做但不敢接力
      "宽降高效" 宽度降、高度升 —— 退潮前夜，个别票硬撑
      "双降"   两边都降 —— 休息区
    数据来自 zt_archive（每日涨停池归档），不额外请求。
    """
    arc = data.get("zt_archive") or {}
    if not arc:
        return None
    ds = sorted(arc.keys())[-days:]
    width, height = [], []
    for d in ds:
        rows = arc.get(d) or []
        width.append(len(rows))
        height.append(max((int(r.get("lb") or 0) for r in rows), default=0))
    phase = []
    for i in range(len(ds)):
        if i == 0:
            phase.append("-")
            continue
        dw = width[i] - width[i - 1]
        dh = height[i] - height[i - 1]
        if dw > 0 and dh > 0:
            phase.append("双升")
        elif dw > 0 and dh <= 0:
            phase.append("宽升高效")
        elif dw <= 0 and dh > 0:
            phase.append("宽降高效")
        else:
            phase.append("双降")
    return {"dates": ds, "width": width, "height": height, "phase": phase,
            "now": phase[-1] if phase else "-", "days": len(ds)}


def dip_type_winrate(k, typ, hold=5, target=3.0, min_n=3):
    """【同形态历史胜率】这只票过去出现同一种低吸形态后，5 日内最高涨幅 ≥3% 的比例。

    只用这只票自己的历史（不跨股票），所以样本通常很少——样本 < min_n 时返回 (None, n)，
    宁可不给数字，也不给一个凑出来的概率。
    """
    if not typ or len(k) < 60:
        return None, 0
    hit = tot = 0
    for j in range(40, len(k) - hold):
        sub = k[:j + 1]
        t, _ = classify_dip(sub, 0, "")
        if t != typ:
            continue
        tot += 1
        hi = max(x["c"] for x in k[j + 1:j + 1 + hold])
        if hi / k[j]["c"] - 1 >= target / 100.0:
            hit += 1
    if tot < min_n:
        return None, tot
    return round(hit / tot * 100, 1), tot


def _tx_index_amount(secid):
    """腾讯行情取单个指数当日成交额（元）。失败返回 None。

    为什么不只用东财：2026-12-17 起 push2.eastmoney.com 对部分出口 IP 稳定返回 503
    （upstream connect error），build_env_gate 三次重试全挂后按安全降级写
    "环境数据获取失败 → 禁止开仓"，面板从此长期显示 0% 仓位、机器人一笔都不做。
    qt.gtimg.cn 实测稳定可用，且无需鉴权，作为成交额的第二数据源。
    """
    try:
        r = requests.get(f"https://qt.gtimg.cn/q={secid}", timeout=8,
                         headers={"User-Agent": "Mozilla/5.0"})
        r.encoding = "gbk"
        for f in r.text.split("~"):
            if f.count("/") == 2:                 # 形如 "3603.06/409394689/644187405312"
                parts = f.split("/")
                try:
                    return float(parts[2])
                except Exception:
                    return None
    except Exception:
        return None
    return None


def _tx_market_amount():
    """两市成交额（亿）。上证指数=沪市全部，深证综指(sz399106)=深市全部。

    注意不能用 sz399001（深证成指）——它只含 500 只成分股，成交额会明显偏小。
    返回 (amt亿, 明细字符串) 或 (None, 原因)。
    """
    sh = _tx_index_amount("sh000001")
    sz = _tx_index_amount("sz399106")
    if sh is None and sz is None:
        return None, "腾讯两指数均取数失败"
    amt = ((sh or 0) + (sz or 0)) / 1e8
    if amt <= 0:
        return None, "腾讯成交额为零"
    return round(amt, 0), f"沪{(sh or 0)/1e8:.0f}亿+深{(sz or 0)/1e8:.0f}亿"


def _gate_refresh_window():
    """环境闸只在「当天 9:25–16:00」刷新，其它时段一律保留上一份有效值。

    背景（2026-12-17 复盘）：GitHub 自带 schedule 高峰期会把任务推迟 10–16 小时，
    12-16 全天的 11 个 cron 实际在 12-17 凌晨 01:28–02:10 才放行。凌晨两点既没有
    当日成交额、也没有涨跌家数，build_env_gate 三次重试全失败后按安全降级写成
    「环境数据获取失败 → 禁止开仓 · 仓位 0」——把当天本该正常的环境闸直接覆盖掉，
    白天即使有机会也被这个假信号锁死。同理，周末跑批拿到的是空数据，也会写成禁止开仓。

    现在：非该窗口不刷新，data.json 里的 env_gate 保持上一份有效判断；
    asof 字段能看出它是什么时候算的，不会假装是此刻的结论。
    """
    now = cn_now()
    if now.weekday() >= 5:            # 周末没有当日行情
        return False
    hm = now.hour * 100 + now.minute
    return 925 <= hm <= 1600          # 集合竞价结束后 ~ 收盘结算


def _gate_carry_over(data, reason):
    """取数彻底失败时的兜底：沿用上一份「成功」的环境闸，而不是写死禁止开仓。

    历史教训：2026-12-18 14:33 那一次东财 503，把 env_gate 写成
    {ok:false, pos_cap:0, flags:["环境数据获取失败 → 禁止开仓"]} 之后，
    因为 15:00 之后的跑批都走收盘分支不再刷新，这个"禁止开仓"就一路卡到 12-22，
    五个交易日机器人一笔没做。取数失败最多说明"此刻看不见"，不代表"市场不能做"。

    规则：
      1) 有 4 个自然日内的成功判断 → 直接沿用，标 stale 和原因；
      2) 没有 → 才退回零仓位（真正的第一次运行、或旧值过期太久）。
    """
    prev = data.get("env_gate") or {}
    if prev.get("ok") and prev.get("asof"):
        try:
            age = (cn_now() - datetime.strptime(str(prev["asof"])[:10], "%Y-%m-%d")).days
        except Exception:
            age = 99
        if age <= 4:
            out = dict(prev)
            out["stale"] = True
            out["stale_reason"] = reason
            out["flags"] = list(prev.get("flags") or []) + [
                f"本次取数失败，沿用 {prev['asof']} 的判断"]
            print(f"  ♻️ 环境闸：{reason}；沿用 {prev['asof']} 的有效判断"
                  f"（仓位 {int((prev.get('pos_cap') or 0)*100)}%，已 {age} 天）")
            return out
    print(f"  ⛔ 环境闸：{reason}，且没有可沿用的有效判断 → 零仓位")
    return {"ok": False, "asof": cn_now().strftime("%Y-%m-%d %H:%M"),
            "pos_cap": 0.0, "flags": [f"{reason} → 禁止开仓"], "pass": False,
            "up_ratio": None, "zt_count": None, "amt_used": 0, "source": "none"}


def build_env_gate(data, closed=False):
    """【环境闸】决定今天该不该出手，比选哪只票更重要。

    三条规则（来自实盘总结）：
      两市成交额 < 1.9 万亿 → 总仓压到 5 成内
      上涨家数占比 < 45%    → 总仓压到 5 成内
      涨停 < 40 家          → 直接空仓
    盘中成交额按已交易时间线性外推到全天再比较。
    """
    # 【时段闸】非当天 9:25–16:00 不刷新，避免凌晨/周末的空数据把有效判断覆盖成“禁止开仓”。
    # closed=True 表示明确按收盘口径刷新（调用方已在收盘分支里），不受该窗口限制：
    # GitHub 的 cron 实测几乎全被推迟到 15:00 之后，收盘那一轮才是当天唯一可靠的取数时点。
    if not closed and not _gate_refresh_window():
        print(f"  🕐 环境闸：{cn_now().strftime('%m-%d %H:%M')} 不在 9:25–16:00 取数窗口，保留上一份有效值")
        return None

    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2"
           "&secids=1.000001,0.399001&fields=f2,f3,f6,f104,f105,f106")
    # 【重试】2026-11-27：355 家涨停那天，14:37 一次超时就被判「禁止开仓」，
    # 全天空仓——而 GitHub 自己的 schedule 在 19:15/19:54/20:59 都跑成功了，
    # 说明接口是通的，只是那一刻没返回。把「暂时看不见」当成「真的看不见」，
    # 代价是错过整个启动日。这里先重试三次（间隔 1.5 秒），三次都失败才降级。
    diff, _err = [], None
    for _try in range(3):
        try:
            j = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8).json()
            diff = (j.get("data") or {}).get("diff") or []
            if len(diff) >= 2:
                if _try:
                    print(f"  ✅ 环境闸第 {_try + 1} 次重试成功")
                break
            _err = f"返回不完整(diff={len(diff)})"
        except Exception as e:
            _err = str(e)
            if _try < 2:
                print(f"  ↻ 环境闸取数失败（第 {_try + 1} 次）：{_err}，1.5 秒后重试")
                time.sleep(1.5)

    _tx_amt, _tx_detail = (None, "")
    if len(diff) < 2:
        e = _err or "空响应"
        print(f"  ⚠ 环境闸东财取数失败：{e}")
        # 【第二数据源】东财挂了不等于没有数据：成交额改走腾讯，涨停家数本地已有。
        # 只要这两项能拿到，就不该因为"东财看不见"而整天禁止开仓。
        _tx_amt, _tx_detail = _tx_market_amount()
        if _tx_amt:
            print(f"  ✅ 环境闸改用腾讯成交额兜底：{_tx_detail} = {_tx_amt:.0f} 亿")
        else:
            print(f"  ⚠ 腾讯兜底也失败：{_tx_detail}")
    if len(diff) < 2:
        if not _tx_amt:
            return _gate_carry_over(data, f"环境数据获取失败（东财 {_err or '空响应'}；腾讯 {_tx_detail or '失败'}）")
        # 腾讯兜底：成交额有、涨跌家数没有。缺的那条不参与判断，而不是拖垮整张闸。
        up = down = flat = tot = 0
        breadth = None
        amt = float(_tx_amt)
        _src, _src_note = "腾讯", f"东财不可用，成交额取自腾讯（{_tx_detail}）"
    else:
        up = sum(int(x.get("f104") or 0) for x in diff)
        down = sum(int(x.get("f105") or 0) for x in diff)
        flat = sum(int(x.get("f106") or 0) for x in diff)
        amt = sum(float(x.get("f6") or 0) for x in diff) / 1e8        # 亿
        tot = up + down + flat
        breadth = round(up / tot, 3) if tot else None
        _src, _src_note = "东财", None

    # 盘中成交额外推：9:30-11:30 + 13:00-15:00 = 240 分钟
    now = cn_now()
    m = now.hour * 60 + now.minute
    if closed:
        elapsed = 240                      # 收盘口径：全天已走完，不做外推
    elif m < 570:
        elapsed = 0
    elif m <= 690:
        elapsed = m - 570
    elif m < 780:
        elapsed = 120
    else:
        elapsed = 120 + min(m - 780, 120)
    # 【成交额外推】不能线性：开盘半小时的成交占比远高于平均（U 型分布）。
    # 用经验曲线（已交易分钟 → 占全天比例）插值，误差比线性小得多。
    CURVE = [(0, 0.0), (15, 0.13), (30, 0.24), (60, 0.35), (90, 0.43), (120, 0.50),
             (150, 0.60), (180, 0.70), (210, 0.82), (240, 1.0)]
    def _ratio(minutes):
        if minutes <= 0:
            return None
        for i in range(1, len(CURVE)):
            x0, y0 = CURVE[i - 1]
            x1, y1 = CURVE[i]
            if minutes <= x1:
                if x1 == x0:
                    return y1
                return y0 + (y1 - y0) * (minutes - x0) / (x1 - x0)
        return 1.0
    r_ = _ratio(elapsed)
    est = round(amt / r_, 0) if (r_ and r_ > 0.1 and elapsed < 240) else None
    amt_for_gate = est if est else amt

    zt = int((data.get("limit_decoded") or {}).get("zt_count") or 0)
    flags, cap = [], 1.0
    if amt_for_gate and amt_for_gate < 19000:
        flags.append(f"成交额 {amt_for_gate/10000:.2f} 万亿 < 1.9 万亿")
        cap = min(cap, 0.5)
    if breadth is not None and breadth < 0.45:
        flags.append(f"上涨家数占比 {breadth*100:.0f}% < 45%")
        cap = min(cap, 0.5)
    if zt and zt < 40:
        flags.append(f"涨停 {zt} 家 < 40 家")
        cap = 0.0
    # 【缺项处理】缺一条只让该条失效，不再整体归零。
    # 原逻辑是"三项缺一项就 cap=0"（宁可错过不要瞎做），在东财持续 503 时等于
    # 永久空仓——2026-12-18 到 12-22 五个交易日一笔没做就是这么来的。
    # 现在：缺的项单独说明、不参与判断；只有三项全缺才降到轻仓试探（仍不为零）。
    _info, _missing = [], []
    if breadth is None:
        _missing.append("上涨占比")
    if not zt:
        _missing.append("涨停家数")
    if not amt_for_gate:
        _missing.append("成交额")
    if _missing:
        _info.append("本次缺 " + "、".join(_missing) + "，该条不参与判断")
    if len(_missing) >= 3:
        _info.append("三项全缺 → 仅轻仓试探")
        cap = min(cap, 0.3)
    if flags and cap == 1.0:
        cap = 0.5
    flags = flags + _info

    return {"ok": True, "asof": cn_now().strftime("%Y-%m-%d %H:%M"),
            "amt": round(amt, 0), "amt_est": est, "amt_used": round(amt_for_gate or 0, 0),
            "up": up, "down": down, "flat": flat, "breadth": breadth,
            "zt": zt, "flags": flags, "pos_cap": cap,
            "pass": (cap >= 1.0),
            # 【字段对齐】面板读的是 up_ratio / zt_count，之前只产出 breadth / zt，
            # 面板那两格永远是 None，环境闸看起来"无告警"其实两项没检查。
            "up_ratio": breadth, "zt_count": zt,
            # 【来源可追溯】面板要能看出这份判断是从哪来的、按什么口径算的
            "source": _src, "source_note": _src_note, "closed": bool(closed),
            "stale": False}


def build_review_block(data):
    """收盘复盘 + 明日预期（规则式，可回测）。

    输出：
      ladder   连板梯队（含后排二波候选）
      mood     情绪指标（涨停数 / 最高板 / 炸板率 / 昨日晋级率）
      expect   明日预期：方向、关键观察、关注标的、失效条件
    """
    ld = data.get("limit_decoded") or {}
    zt = ld.get("zt_rows") or []
    yp = data.get("yesterday_perf") or {}
    ladder = build_ladder(zt) if zt else {"tiers": {}, "lead": {}, "back": []}

    n_zt = int(ld.get("zt_count") or len(zt) or 0)
    max_lb = int(ld.get("max_lb") or 0)
    boom = sum(int(s.get("zbc") or 0) for s in zt) if zt else 0
    zbc_rows = sum(1 for s in zt if int(s.get("zbc") or 0) > 0)
    boom_rate = round(zbc_rows / len(zt) * 100, 1) if zt else None

    pr = (yp.get("promote") or {})
    b1, h1 = int(pr.get("base_1to2") or 0), int(pr.get("hit_1to2") or 0)
    b2, h2 = int(pr.get("base_2to3") or 0), int(pr.get("hit_2to3") or 0)
    rate1 = round(h1 / b1 * 100, 1) if b1 else None
    rate2 = round(h2 / b2 * 100, 1) if b2 else None

    # 情绪档位
    if n_zt >= 80 and max_lb >= 5:
        stage, emoji = "亢奋", "🔥"
    elif n_zt >= 50:
        stage, emoji = "偏暖", "🌤"
    elif n_zt >= 30:
        stage, emoji = "分化", "⛅"
    else:
        stage, emoji = "退潮", "🌧"

    # 明日预期（规则）：只用当日可观测的量，写清楚失效条件
    expect = {"dir": "", "why": [], "watch": [], "invalid": ""}
    if rate1 is not None and rate1 < 25:
        expect["dir"] = "谨慎"
        expect["why"].append(f"首板晋级率 {rate1}%（<25%），接力效应弱")
    elif stage in ("亢奋",) and (boom_rate or 0) > 35:
        expect["dir"] = "高位分歧"
        expect["why"].append(f"涨停 {n_zt} 家但炸板率 {boom_rate}%，情绪透支")
    elif stage in ("偏暖", "分化") and rate1 is not None and rate1 >= 40:
        expect["dir"] = "偏强"
        expect["why"].append(f"首板晋级率 {rate1}%，接力有效")
    else:
        expect["dir"] = "观察"
        expect["why"].append(f"涨停 {n_zt} 家 · 最高 {max_lb} 板 · 晋级率 {rate1 if rate1 is not None else '无数据'}")

    if max_lb >= 5:
        expect["why"].append(f"最高标 {max_lb} 板，空间由它决定，断板则梯队塌")
    watch_items = []
    for b in (ladder["back"] or [])[:3]:
        expect["watch"].append(f"{b['name']}（{b['hybk']} 后排，龙头 {b['leader']} {b['leader_lb']} 板）")
        watch_items.append({"code": b["code"], "name": b["name"], "basis": "后排二波",
                            "ref": b.get("price") or None})
    expect["invalid"] = (f"若明日涨停数跌破 {max(20, n_zt // 2)} 家，或最高标断板，则本预期作废")

    # 板块聚集度：同板块涨停家数排名，前三才是主线，其余算扩散
    radar = data.get("theme_radar") or {}
    _th = sorted(radar.get("themes") or [], key=lambda t: (-(t.get("n") or 0), -(t.get("max_lb") or 0)))
    cluster = [{"name": t.get("name"), "n": t.get("n"), "max_lb": t.get("max_lb"),
                "stage": t.get("stage")} for t in _th[:5]]
    ovs = build_overseas()
    if ovs:
        data["overseas"] = ovs
        _w = ovs.get("worst")
        if _w is not None and _w <= -1:
            expect["why"].append(f"外围：纳指/标普最差 {_w:+.2f}%，开盘受压")

    prem = build_premium(data)
    if prem:
        data["premium"] = prem
        _a = prem.get("_all") or {}
        _t = prem.get("3板+") or prem.get("2板") or {}
        if _a.get("avg") is not None:
            expect["why"].append(f"打板溢价：昨日涨停股今日均 {_a['avg']:+.2f}%（{_a.get('n')} 只）")
        if _t.get("avg") is not None and _t["avg"] < 0:
            expect["why"].append(f"高位溢价为负（{_t['avg']:+.2f}%），接力盘在撤")

    if cluster:
        expect["why"].append(
            "主线：" + "、".join(f"{c['name']}{c['n']}家" for c in cluster[:3]))

    env = build_env_gate(data)
    if env:
        data["env_gate"] = env
        if env["flags"]:
            expect["why"].append("环境闸：" + "；".join(env["flags"]) + f" → 总仓 ≤{int(env['pos_cap']*100)}%")

    lhb = data.get("lhb") or build_lhb()
    if lhb.get("rows"):
        hot_lhb = [r for r in lhb["rows"][:6] if r["net"] > 0]
        for r in hot_lhb[:3]:
            tag = "（机构）" if r.get("inst") else ""
            expect["watch"].append(f"龙虎榜净买 {r['name']}{tag} +{r['net']} 亿")
            watch_items.append({"code": r["code"], "name": r["name"],
                                "basis": "龙虎榜净买", "ref": r.get("price") or None})

    return {
        "asof": ld.get("asof"),
        "cluster": cluster,
        "lhb": lhb,
        "ladder": ladder,
        "watch_items": watch_items,
        "mood": {"n_zt": n_zt, "max_lb": max_lb, "boom": boom,
                 "boom_rate": boom_rate, "rate_1to2": rate1, "rate_2to3": rate2,
                 "stage": stage, "emoji": emoji},
        "expect": expect,
    }


def update_review_verify(data):
    """次日验证：昨日写的预期，今天拿实际数据对照，累积命中率。"""
    hist = data.setdefault("review_history", {})
    today = cn_now().strftime("%Y-%m-%d")
    cur = data.get("review") or {}
    if not cur or not cur.get("asof"):
        return
    d0 = str(cur["asof"])[:10]
    if d0 >= today or d0 in hist:
        return
    # 昨日预期快照
    hist[d0] = {"expect": cur.get("expect"), "mood": cur.get("mood"),
                "watch": cur.get("watch_items") or []}
    # 用今天的数据回看
    today_mood = (data.get("review") or {}).get("mood") or {}
    rec = hist[d0]
    e = rec.get("expect") or {}
    m = rec.get("mood") or {}
    ok = None
    note = ""
    if e.get("dir") == "谨慎":
        ok = (today_mood.get("n_zt") or 0) <= (m.get("n_zt") or 0)
        note = f"预期谨慎 → 今日涨停 {today_mood.get('n_zt')}（昨 {m.get('n_zt')}）"
    elif e.get("dir") in ("偏强",):
        ok = (today_mood.get("n_zt") or 0) >= (m.get("n_zt") or 0) * 0.9
        note = f"预期偏强 → 今日涨停 {today_mood.get('n_zt')}（昨 {m.get('n_zt')}）"
    elif e.get("dir") == "高位分歧":
        ok = (today_mood.get("max_lb") or 0) < (m.get("max_lb") or 0)
        note = f"预期分歧 → 最高板 {today_mood.get('max_lb')}（昨 {m.get('max_lb')}）"
    # 【关注标的次日表现】按记录时的参考价 vs 现价算涨跌，累积命中
    items = [x for x in (rec.get("watch") or []) if x.get("code")]
    if items:
        quotes = _batch_quotes([x["code"] for x in items])
        wstats = data.setdefault("watch_stats", {"n": 0, "win": 0, "sum_ret": 0.0})
        for x in items:
            px = quotes.get(str(x["code"]))
            ref = x.get("ref")
            if not px or not ref:
                continue
            ret = (px / float(ref) - 1) * 100
            x["ret"] = round(ret, 2)
            wstats["n"] += 1
            wstats["win"] += 1 if ret > 0 else 0
            wstats["sum_ret"] = round(wstats["sum_ret"] + ret, 2)

    if ok is not None:
        rec["result"] = {"ok": bool(ok), "note": note}
        st = data.setdefault("review_stats", {"n": 0, "hit": 0})
        st["n"] += 1
        st["hit"] += 1 if ok else 0
    for k in sorted(hist.keys())[:-30]:
        hist.pop(k, None)
    return


def _kline_ohlc(code, n=60):
    """取前复权日 K 的 OHLCV 数值列，供低吸判定用。"""
    rows = _fetch_kline(code, n)
    if not rows:
        return []
    out = []
    for r in rows:
        try:
            out.append({"d": r[0], "o": float(r[1]), "c": float(r[2]),
                        "h": float(r[3]), "l": float(r[4]), "v": float(r[5])})
        except Exception:
            continue
    return out


def classify_dip(k, lbc=0, hybk=""):
    """五类低吸位置判定（全部用日 K 可算的量，不猜）。

    返回 (类型, 理由) 或 (None, "")。
      龙头首阴     连板≥4，今日首根真阴且缩量
      假阴真阳     收<开 但 涨幅>0，且放量
      龙头回踩     连板≥4，回踩 MA10/MA20 一带（±2.5%）
      中军回踩     非最高板但成交额靠前，回踩 MA10
      后排二波     1~2 板，回踩不破最近涨停日最低价
    """
    if len(k) < 25:
        return None, ""
    last, prev = k[-1], k[-2]
    closes = [x["c"] for x in k]
    vols = [x["v"] for x in k]
    ma10 = sum(closes[-10:]) / 10
    ma20 = sum(closes[-20:]) / 20
    v5 = sum(vols[-6:-1]) / 5 if len(vols) >= 6 else vols[-1]
    vr = last["v"] / max(v5, 1e-9)
    chg = (last["c"] / prev["c"] - 1) * 100
    is_yin = last["c"] < last["o"]
    is_real_yin = is_yin and chg < 0
    dist_ma20 = (last["c"] / ma20 - 1) * 100
    dist_ma10 = (last["c"] / ma10 - 1) * 100

    # 1 龙头首阴
    if lbc >= 4 and is_real_yin and vr < 1.5:
        return "龙头首阴", f"{lbc}板后首根阴线，缩量 {vr:.2f}×，等次日不破今低"
    # 2 假阴真阳
    if is_yin and chg > 0 and vr >= 1.5:
        return "假阴真阳", f"收 {last['c']:.2f} 低于开盘 {last['o']:.2f}，但涨幅 {chg:+.1f}%，放量 {vr:.2f}×"
    # 3 龙头回踩
    if lbc >= 4 and (-2.5 <= dist_ma10 <= 2.5 or -2.5 <= dist_ma20 <= 2.5):
        return "龙头回踩", f"{lbc}板龙头回踩均线（距MA10 {dist_ma10:+.1f}% / MA20 {dist_ma20:+.1f}%）"
    # 4 中军回踩
    if 2 <= lbc <= 3 and -2.5 <= dist_ma10 <= 2.5:
        return "中军回踩", f"{lbc}板回踩MA10（{dist_ma10:+.1f}%），板块内非最高标"
    # 5 后排二波
    if 1 <= lbc <= 2:
        # 最近一根涨停日的最低价
        zt_lows = [x["l"] for i, x in enumerate(k) if i > 0 and x["c"] / k[i - 1]["c"] - 1 >= 0.095]
        if zt_lows and last["l"] >= min(zt_lows) * 0.99:
            return "后排二波", f"{lbc}板，回踩未破最近涨停日最低 {min(zt_lows):.2f}"
    return None, ""


def _index_dev(days=3):
    """上证指数最近 N 日累计涨跌幅（%），用于算个股偏离值。"""
    rows = _fetch_kline("000001", 20)
    if not rows:
        return 0.0
    closes = [float(r[2]) for r in rows]
    if len(closes) <= days:
        return 0.0
    return round((closes[-1] / closes[-1 - days] - 1) * 100, 2)


def abnormal_rule(code, name=""):
    """异动阈值（%）：主板 20、创业板/科创板 30、ST 15、北交所 40。

    规则：连续 3 个交易日累计涨跌幅偏离大盘达到阈值，即触发「股票交易异常波动」，
    交易所要求披露核查公告，主力通常会主动卡住涨幅。所以这里给的是「还剩多少空间」。
    """
    n = str(name or "").upper().replace(" ", "")
    if "ST" in n:
        return 15.0, "连3日累计偏离 ≥15%（ST）"
    c = str(code or "")
    if c.startswith(("30", "68")):
        return 30.0, "连3日累计偏离 ≥30%（创业板/科创板）"
    if c.startswith(("4", "8", "92")):
        return 40.0, "连3日累计偏离 ≥40%（北交所）"
    return 20.0, "连3日累计偏离 ≥20%（主板）"


def abnormal_rule_10(code, name=""):
    """严重异常波动阈值（%）：连续 10 个交易日累计涨跌幅偏离值。

    主板/创业板/科创板一般按 100% 认定「严重异常波动」，ST 收紧到 50%，北交所 150%。
    触发后通常进入重点监控，且可能被要求停牌核查——比 3 日异动重得多。
    """
    n = str(name or "").upper().replace(" ", "")
    if "ST" in n:
        return 50.0, "连10日累计偏离 ≥50%（ST）"
    c = str(code or "")
    if c.startswith(("4", "8", "92")):
        return 150.0, "连10日累计偏离 ≥150%（北交所）"
    return 100.0, "连10日累计偏离 ≥100%"


def is_paozi(price):
    """豹子顶：价格去掉小数点后全是同一个数字（6.66 / 8.88 / 11.11 / 66.66）。

    高位出现这种整齐数字，常被视为多头把价位「做圆」的痕迹，追高要谨慎。
    """
    try:
        s = f"{float(price):.2f}".replace(".", "")
        return len(set(s)) == 1 and len(s) >= 3
    except Exception:
        return False


def calc_abnormal(rows, code, name="", idx_dev=0.0):
    """算 3 日累计偏离、阈值、剩余空间与风险等级。"""
    if not rows or len(rows) < 5:
        return None
    closes = [float(r[2]) for r in rows]
    dev3 = round((closes[-1] / closes[-4] - 1) * 100, 2)          # 个股 3 日累计
    dev = round(dev3 - idx_dev, 2)                                 # 减大盘同期 → 偏离值
    limit, rule = abnormal_rule(code, name)
    remain = round(limit - dev, 2)
    if remain <= 2:
        risk = "高"
    elif remain <= 6:
        risk = "中"
    else:
        risk = "低"
    # 豹子顶：高位（近 20 日涨幅 >30%）且收盘/最高价是整数字
    ret20 = round((closes[-1] / closes[-20] - 1) * 100, 1) if len(closes) >= 20 else 0.0
    high_pos = ret20 >= 30
    paozi = high_pos and (is_paozi(closes[-1]) or is_paozi(max(float(r[3]) for r in rows[-3:])))
    # 10 日口径（严重异常波动）
    if len(closes) >= 11:
        dev10 = round((closes[-1] / closes[-11] - 1) * 100 - idx_dev * 3, 2)
    else:
        dev10 = None
    limit10, rule10 = abnormal_rule_10(code, name)
    remain10 = round(limit10 - dev10, 2) if dev10 is not None else None
    if remain10 is None:
        risk10 = None
    elif remain10 <= 10:
        risk10 = "高"
    elif remain10 <= 30:
        risk10 = "中"
    else:
        risk10 = "低"
    return {"dev3": dev3, "idx3": idx_dev, "dev": dev, "limit": limit,
            "remain": remain, "risk": risk, "rule": rule,
            "dev10": dev10, "limit10": limit10, "remain10": remain10,
            "risk10": risk10, "rule10": rule10,
            "ret20": ret20, "paozi": bool(paozi)}




# ============ 筹码分布（自算，替代软件黑箱） ============
# 原理：把每根K线的成交量按成交均价分配到价格区间，累积成分布。
# 只用日K，不依赖任何付费数据。
# 【重要】这里算出的是「成交密集峰」，不是真实的「主力成本」。
# 真实成本不可观测：主力可对倒制造假换手、可锁仓让筹码不换、也可多账户分散建仓。
# 软件里写的“主力吸筹成本”用的是同一类推断，只是不标注误差。


def cost_anchors5(bars, float_shares, bins=40, decay=0.97):
    """【成本五锚】五种独立方法估成本，看是否互相印证。

    ① 低位密集区   只在价格区间下 40% 找成交密集峰
    ② 放量突破点   最近一次「量比>1.8 且创 20 日新高」当天的均价
    ③ MA120        长期均线，中线成本分水岭
    ④ 换手法       从最近往前累加换手率到 100%，这段区间的成交量加权均价
                    （对应「主力建仓需要时间，累计换手一轮≈换完一批筹码」）
    ⑤ 均线粘合     5/10/20/30/60 日均线的均值（粘合时才有意义）

    float_shares: 流通股本（股）。决定换手法能否使用。
    """
    if not bars or len(bars) < 120:
        return None
    n = len(bars)
    px = float(bars[-1]["c"])
    lo = min(float(x["l"]) for x in bars)
    hi = max(float(x["h"]) for x in bars)
    if hi <= lo:
        return None

    # ① 低位密集区
    step = (hi - lo) / bins
    low_cut = lo + (hi - lo) * 0.4
    vols = [0.0] * bins
    for i, x in enumerate(bars):
        p = (float(x["h"]) + float(x["l"]) + float(x["c"])) / 3.0
        if p > low_cut:
            continue
        w = decay ** (n - 1 - i)
        vols[max(0, min(bins - 1, int((p - lo) / step)))] += float(x["v"] or 0) * w
    a1 = round(lo + step * (max(range(bins), key=lambda i: vols[i]) + 0.5), 2) if sum(vols) > 0 else None

    # ② 放量突破点
    a2 = None
    for i in range(n - 1, 20, -1):
        seg = [float(b["c"]) for b in bars[i - 20:i]]
        base = sum(float(b["v"] or 0) for b in bars[i - 5:i]) / 5 or 1
        if float(bars[i]["v"] or 0) / base > 1.8 and float(bars[i]["c"]) >= max(seg):
            a2 = round((float(bars[i]["h"]) + float(bars[i]["l"]) + float(bars[i]["c"])) / 3.0, 2)
            break

    closes = [float(x["c"]) for x in bars]
    # ③ MA120
    a3 = round(sum(closes[-120:]) / 120, 2) if len(closes) >= 120 else None

    # ④ 换手法：累计换手 100% 的区间加权均价
    a4 = None
    if float_shares and float_shares > 0:
        acc_turn, acc_amt, acc_vol = 0.0, 0.0, 0.0
        for i in range(n - 1, -1, -1):
            v = float(bars[i]["v"] or 0)
            if v <= 0:
                continue
            turn = v * 100.0 / float_shares * 100  # v 单位是「手」，换算成股再算换手 %
            p = (float(bars[i]["h"]) + float(bars[i]["l"]) + float(bars[i]["c"])) / 3.0
            acc_amt += v * p
            acc_vol += v
            acc_turn += turn
            if acc_turn >= 100:
                break
        if acc_vol > 0 and acc_turn >= 60:          # 至少覆盖 60% 换手才算数
            a4 = round(acc_amt / acc_vol, 2)

    # ⑤ 均线粘合
    a5 = None
    if len(closes) >= 60:
        mas = [sum(closes[-k:]) / k for k in (5, 10, 20, 30, 60)]
        spread_ma = (max(mas) - min(mas)) / (sum(mas) / 5) * 100
        if spread_ma <= 6:                           # 粘合才取，不然没意义
            a5 = round(sum(mas) / 5, 2)

    anchors = {k: v for k, v in (("low", a1), ("breakout", a2), ("ma120", a3),
                                 ("turn", a4), ("ma_glue", a5)) if v}
    if not anchors:
        return None
    vals = list(anchors.values())
    avg = sum(vals) / len(vals)
    spread = (max(vals) - min(vals)) / avg * 100 if avg else None
    return {
        "px": round(px, 2),
        "anchors": anchors,                 # 各方法给出的成本
        "n": len(vals),
        "avg_anchor": round(avg, 2),
        "spread": round(spread, 1) if spread is not None else None,
        "dist_anchor": round((px / avg - 1) * 100, 1) if avg else None,
        "agree": (len(vals) >= 3 and spread is not None and spread <= 15),
    }


def build_auction(codes, top_n=20):
    """【竞价强度】9:25~9:35 采集集合竞价结果。

    指标：
      auc_chg   = 竞价价 / 昨收 − 1      （竞价涨幅）
      auc_share = 竞价量 / 昨日全天量 ×100（竞价量占昨日成交的百分比）
    两者都强 = 资金一开盘就要买。只记录、不下单，先攒两周统计。

    注意：竞价阶段成交量很小，噪音大，不要单独当信号用。
    """
    now = cn_now()
    if not (now.hour == 9 and 25 <= now.minute <= 35):
        return None
    codes = [str(c) for c in codes if c][:120]
    out = []
    for i in range(0, len(codes), 50):
        part = codes[i:i + 50]
        q = ",".join(("sh" if c.startswith("6") else "sz") + c for c in part)
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + q, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
            r.encoding = "gbk"
            txt = r.text
        except Exception as e:
            print(f"  ⚠ 竞价取数失败：{e}")
            continue
        for line in txt.strip().split(";"):
            if "~" not in line:
                continue
            a = line.split("~")
            if len(a) < 49:
                continue
            try:
                name, code = a[1], a[2]
                px, prev = float(a[3] or 0), float(a[4] or 0)
                if px <= 0 or prev <= 0:
                    continue
                auc_vol = float(a[36] or 0)          # 手（竞价阶段就是竞价量）
                yday_vol = float(a[47] or 0)         # 昨日成交量（手）
                out.append({
                    "code": code, "name": name,
                    "auc_chg": round((px / prev - 1) * 100, 2),
                    "auc_share": round(auc_vol / yday_vol * 100, 2) if yday_vol > 0 else None,
                })
            except Exception:
                continue
    if not out:
        return None
    out.sort(key=lambda x: -(x.get("auc_chg") or 0))
    strong = [x for x in out if (x.get("auc_chg") or 0) >= 2 and (x.get("auc_share") or 0) >= 2]
    return {"asof": now.strftime("%Y-%m-%d %H:%M"), "n": len(out),
            "items": out[:top_n], "strong": strong[:top_n],
            "basis": "竞价涨幅 + 竞价量占昨日成交比"}


def _secid(code):
    return ("1." if str(code).startswith("6") else "0.") + str(code)


def build_fundflow(codes, chunk=40):
    """【资金流】东财主力/超大单/大单净额，批量取。

    ⚠ 口径提醒：主力净额是「当日主动买卖差额」，可以被对倒做出来，
       不代表筹码真的集中。只作辅助，不当唯一依据。
    """
    out = {}
    codes = [str(c) for c in codes if c][:200]
    for i in range(0, len(codes), chunk):
        part = codes[i:i + chunk]
        url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids="
               + ",".join(_secid(c) for c in part)
               + "&fields=f12,f62,f184,f66,f72")
        try:
            j = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12).json()
            diff = (j.get("data") or {}).get("diff") or []
        except Exception as e:
            print(f"  ⚠ 资金流取数失败：{e}")
            continue
        for x in diff:
            try:
                out[str(x.get("f12"))] = {
                    "main": round(float(x.get("f62") or 0) / 1e8, 2),      # 主力净额（亿）
                    "main_pct": round(float(x.get("f184") or 0), 2),        # 主力净占比 %
                    "xl": round(float(x.get("f66") or 0) / 1e8, 2),         # 超大单净额（亿）
                    "lg": round(float(x.get("f72") or 0) / 1e8, 2),         # 大单净额（亿）
                }
            except Exception:
                continue
    return out


def chip_distribution(bars, bins=40, decay=0.97):
    """返回 {profit_ratio, avg_cost, support, resistance, concentration, main_cost, dist_main}

    bars: [{c, h, l, v}]，至少 60 根。
    """
    if not bars or len(bars) < 60:
        return None
    px = float(bars[-1]["c"])
    lo = min(float(x["l"]) for x in bars)
    hi = max(float(x["h"]) for x in bars)
    if hi <= lo:
        return None
    step = (hi - lo) / bins
    vols = [0.0] * bins
    # 【时间衰减】越久远的成交对“当前筹码”贡献越小（筹码会换手），
    # 用逐日 0.97 的衰减近似，否则半年前的高位密集峰会把结果带偏。
    n = len(bars)
    for i, x in enumerate(bars):
        w = decay ** (n - 1 - i)
        p = (float(x["h"]) + float(x["l"]) + float(x["c"])) / 3.0
        idx = int((p - lo) / step)
        idx = max(0, min(bins - 1, idx))
        vols[idx] += float(x["v"] or 0) * w
    total = sum(vols)
    if total <= 0:
        return None

    def center(i):
        return lo + step * (i + 0.5)

    # 平均成本（成交量加权）
    avg_cost = sum(vols[i] * center(i) for i in range(bins)) / total
    # 获利比例：成本低于现价的筹码
    profit = sum(vols[i] for i in range(bins) if center(i) <= px) / total

    # 密集区：成交量最大的档，向两侧扩展到覆盖 90% 筹码
    peak = max(range(bins), key=lambda i: vols[i])
    acc, l, r = vols[peak], peak, peak
    target = total * 0.9
    while acc < target and (l > 0 or r < bins - 1):
        left = vols[l - 1] if l > 0 else -1
        right = vols[r + 1] if r < bins - 1 else -1
        if right >= left:
            r += 1; acc += vols[r]
        else:
            l -= 1; acc += vols[l]
    support, resistance = round(lo + step * l, 2), round(lo + step * (r + 1), 2)
    main_cost = round(center(peak), 2)
    concentration = round((resistance - support) / avg_cost * 100, 1) if avg_cost else None

    return {
        "px": round(px, 2),
        "profit_ratio": round(profit * 100, 1),      # 获利盘 %
        "avg_cost": round(avg_cost, 2),
        "support": support, "resistance": resistance,  # 密集区上下沿
        "concentration": concentration,               # 90%筹码带宽/均价 %
        "main_cost": main_cost,                       # 密集峰中心（推断值，非真实主力成本）
        "dist_main": round((px / main_cost - 1) * 100, 1) if main_cost else None,  # 现价距密集峰，正=高于筹码密集区
    }


# ============ 缠论（日线单级别） ============
# 只做可判定的部分：包含处理 → 分型 → 笔 → 中枢 → 背驰。
# 不做线段与多级别递归（太重，收益不成正比）。

def _chan_merge(bars):
    """K线包含处理：把有包含关系的K线合并，方向由前一根决定（升取高高、降取低低）。"""
    out = []
    for b in bars:
        if not out:
            out.append(dict(b)); continue
        p = out[-1]
        inside = (b["h"] <= p["h"] and b["l"] >= p["l"]) or (b["h"] >= p["h"] and b["l"] <= p["l"])
        if not inside:
            out.append(dict(b)); continue
        up = True if len(out) < 2 else out[-1]["h"] >= out[-2]["h"]
        if up:
            p["h"] = max(p["h"], b["h"]); p["l"] = max(p["l"], b["l"])
        else:
            p["h"] = min(p["h"], b["h"]); p["l"] = min(p["l"], b["l"])
        p["c"] = b["c"]; p["d"] = b["d"]
    return out


def _chan_fx(m):
    """顶/底分型：中间那根同时高于（低于）左右两根的高低点。"""
    fx = []
    for i in range(1, len(m) - 1):
        hi, lo = m[i]["h"], m[i]["l"]
        if hi > m[i-1]["h"] and hi > m[i+1]["h"] and lo > m[i-1]["l"] and lo > m[i+1]["l"]:
            fx.append((i, "top"))
        elif lo < m[i-1]["l"] and lo < m[i+1]["l"] and hi < m[i-1]["h"] and hi < m[i+1]["h"]:
            fx.append((i, "bottom"))
    return fx


def _chan_bi(m, fx, min_gap=4):
    """笔：顶底交替，且两个分型之间至少隔 min_gap 根合并K线（简化版新笔定义）。"""
    bis, last = [], None
    for i, t in fx:
        if last is None:
            last = (i, t); continue
        if t == last[1]:
            # 同向分型，取更极端的一个
            if (t == "top" and m[i]["h"] > m[last[0]]["h"]) or (t == "bottom" and m[i]["l"] < m[last[0]]["l"]):
                last = (i, t)
            continue
        if i - last[0] >= min_gap:
            bis.append({"a": last[0], "b": i, "dir": "up" if last[1] == "bottom" else "down",
                        "hi": max(m[last[0]]["h"], m[i]["h"]), "lo": min(m[last[0]]["l"], m[i]["l"])})
            last = (i, t)
    return bis


def _chan_zs(bis):
    """中枢：最近连续三笔的重叠区间。返回 {zg, zd, ok}，无重叠则 None。"""
    if len(bis) < 3:
        return None
    a, b, c = bis[-3], bis[-2], bis[-1]
    zg = min(a["hi"], b["hi"], c["hi"])
    zd = max(a["lo"], b["lo"], c["lo"])
    return {"zg": round(zg, 2), "zd": round(zd, 2)} if zg > zd else None


def _chan_macd_area(bars, i0, i1):
    """区间 MACD 柱面积（用收盘价近似），用来比较相邻同向笔的力度。"""
    closes = [x["c"] for x in bars]
    def ema(vals, n):
        k = 2.0 / (n + 1); e = vals[0]; out = []
        for v in vals:
            e = v * k + e * (1 - k); out.append(e)
        return out
    if len(closes) < 30:
        return 0.0
    e12, e26 = ema(closes, 12), ema(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema(dif, 9)
    bar = [(a - b) * 2 for a, b in zip(dif, dea)]
    return round(sum(abs(x) for x in bar[i0:i1 + 1]), 3)


def chan_analysis(bars):
    """对一段日K（至少 60 根）给出缠论状态。返回 None 表示数据不足。"""
    if not bars or len(bars) < 60:
        return None
    m = _chan_merge(bars)
    fx = _chan_fx(m)
    bis = _chan_bi(m, fx)
    if not bis:
        return None
    zs = _chan_zs(bis)
    last = bis[-1]
    # 背驰：比较最近两段同向笔的 MACD 面积，后段力度不足前段的 80% → 背驰
    beichi = False
    same = [b for b in bis if b["dir"] == last["dir"]]
    if len(same) >= 2:
        prev = same[-2]
        cur_area = _chan_macd_area(bars, last["a"], last["b"])
        prev_area = _chan_macd_area(bars, prev["a"], prev["b"])
        if prev_area > 0 and cur_area < prev_area * 0.8:
            beichi = True
    px = bars[-1]["c"]
    zone = None
    if zs:
        if px > zs["zg"]:
            zone = "中枢上"
        elif px < zs["zd"]:
            zone = "中枢下"
        else:
            zone = "中枢内"
    return {
        "px": round(px, 2), "zone": zone,        # 现价相对最近中枢的位置
        "fx": fx[-1][1] if fx else None,        # 最新分型：top / bottom
        "bi_n": len(bis),                        # 笔数量
        "dir": last["dir"],                      # 最近一笔方向 up / down
        "zs": zs,                                # 中枢区间
        "beichi": beichi,                        # 是否背驰
        "merged": len(m),
    }


def build_dip_pool(data, limit=24):
    """【低吸池】候选来自「前几天涨停、今天回调还没封板」的票。

    关键修正：不能从今天的涨停池里选——当天已经涨停的票买的是板价，
    那是打板不是低吸，也违反我们自己的封板闸。
    现在的口径：近 3 个交易日曾涨停 → 今日涨幅 <8%（还没封）→ 位置成立 → 算赔率。
    """
    ld = data.get("limit_decoded") or {}
    today_asof = ld.get("asof")

    # 1) 近 3 个交易日涨停池（含今天，今天涨停的会被后面的涨幅条件挡掉）
    cand, seen = [], set()
    for k in range(0, 5):
        d = cn_now() - timedelta(days=k)
        if d.weekday() >= 5:
            continue
        ds = d.strftime("%Y%m%d")
        p = _fetch_pools_one_day(ds, 100)
        if not p.get("ok"):
            continue
        for s in p.get("zt") or []:
            code = s.get("code")
            if not code or code in seen:
                continue
            seen.add(code)
            cand.append({**s, "pool_ds": ds})
        if len(cand) >= 120:
            break
    if not cand:
        return {"ok": False, "asof": today_asof, "rows": []}

    idx_dev = _index_dev(3)
    # 低吸票今天没涨停，要用它「涨停那天的池子」来判梯队角色
    _role_map = {}
    _by_day = {}
    for s in cand:
        _by_day.setdefault(s.get("pool_ds"), []).append(s)
    for ds, rows_ in _by_day.items():
        for k_, v_ in classify_board_roles(rows_).items():
            _role_map[k_] = v_
    rows = []
    _stat = {"cand": len(cand), "no_k": 0, "sealed": 0, "no_type": 0}
    # 【修正】原先只遍历 cand[:120]，而今天的涨停池往往就有 100+ 家，
    # 把前 120 个位置全占满，全部被"今日仍封板"挡掉，昨天/前天的票根本没轮到。
    # 现在：今日已封的直接跳过（不必再拉 K 线），其余全部遍历。
    _today_codes = {str(s.get("code")) for s in (ld.get("zt_rows") or [])}
    _today_ds = (ld.get("trade_date") or "").replace("-", "")
    for s in cand:
        code = s.get("code")
        if str(code) in _today_codes or (s.get("pool_ds") == _today_ds):
            _stat["sealed"] += 1
            continue
        k = _kline_ohlc(code, 250)   # 250根：成本三锚需要 MA120，60根算不出来
        if len(k) < 25:
            _stat["no_k"] += 1
            continue
        last, prev = k[-1], k[-2]
        chg = (last["c"] / prev["c"] - 1) * 100
        # 今日已经封板的，属于打板区间，不进低吸池
        if chg >= limit_pct(code, s.get("name")) - 1.0:
            _stat["sealed"] += 1
            continue
        typ, why = classify_dip(k, int(s.get("lbc") or 0), s.get("hybk") or "")
        if not typ:
            _stat["no_type"] += 1
            continue

        # 【缩量回踩】放量下跌的回踩和缩量回踩是两回事：量要缩到最近的涨停日六成以下。
        # 涨停日取近 12 根里涨幅最大的那天（基本就是那根板）。
        _zt_i = max(range(max(0, len(k) - 12), len(k)),
                    key=lambda j: (k[j]["c"] / k[j - 1]["c"]) if j > 0 else 0)
        _zt_v = k[_zt_i].get("v") or 0
        if _zt_v > 0 and (last.get("v") or 0) > _zt_v * 0.6:
            _stat["vol_high"] = _stat.get("vol_high", 0) + 1
            continue

        # 【换手上限】换手过高=筹码散了，反弹没力（襄阳轴承 11-20 换手 33% 就是反例）。
        # 流通股本用涨停池里的流通市值反推，拿不到就跳过这条（宁可放行）。
        _turn = None
        try:
            _ltsz = float(s.get("ltsz") or 0)          # 流通市值（元）
            if _ltsz > 0 and px > 0:
                _float_shares = _ltsz / px               # 流通股数（股）
                _vol_shares = (last.get("v") or 0) * 100  # 腾讯 K 线成交量单位是手
                if _float_shares > 0:
                    _turn = _vol_shares / _float_shares * 100
        except Exception:
            _turn = None
        if _turn is not None and _turn > TURN_MAX:
            _stat["turn_high"] = _stat.get("turn_high", 0) + 1
            continue
        px = last["c"]
        rr = calc_rr([[x["d"], x["o"], x["c"], x["h"], x["l"], x["v"]] for x in k], px)
        ab = calc_abnormal([[x["d"], x["o"], x["c"], x["h"], x["l"], x["v"]] for x in k],
                           code, s.get("name"), idx_dev)
        _br = _role_map.get(str(code)) or {}
        try:
            _wr, _wr_n = dip_type_winrate(k, typ)
        except Exception:
            _wr, _wr_n = None, 0
        rows.append({
            "code": code, "name": s.get("name"), "hybk": s.get("hybk") or "",
            "board_role": _br.get("role"), "board_leader": _br.get("leader"),
            "lbc": int(s.get("lbc") or 0), "type": typ, "why": why,
            "price": round(px, 2), "close": round(px, 2),
            "winrate": _wr, "wr_n": _wr_n,
            "chg": round(chg, 2), "pool_ds": s.get("pool_ds"),
            "rr": rr, "abnormal": ab,
            "chan": chan_analysis([{"d": x["d"], "o": x["o"], "c": x["c"], "h": x["h"], "l": x["l"]} for x in k]),
            "chip": chip_distribution([{"c": x["c"], "h": x["h"], "l": x["l"], "v": x.get("v") or 0} for x in k]),
            "anchors": cost_anchors5(
                [{"c": x["c"], "h": x["h"], "l": x["l"], "v": x.get("v") or 0} for x in k],
                (float(s.get("ltsz") or 0) * 1e8 / px) if (s.get("ltsz") and px) else None),
        })
        if len(rows) >= limit:
            break

    try:
        _ff = build_fundflow([r["code"] for r in rows])
        for r in rows:
            r["flow"] = _ff.get(str(r["code"]))
    except Exception as _e:
        print(f"  ⚠ 低吸池资金流附加失败：{_e}")

    # 【现价覆盖】看盘时要看的是"现在多少钱"，不是昨天收盘。
    # close 保留日线收盘（低吸判定、赔率、缠论都用它），price 换成实时价，
    # chg 同步换成实时涨跌幅（相对昨收）。拿不到行情就退回收盘价并标 live=False。
    try:
        _qt = _batch_quotes_raw([r["code"] for r in rows])
        _live = 0
        for r in rows:
            q = _qt.get(str(r["code"]))
            if not q or not q.get("price") or not q.get("prev"):
                r["live"] = False
                continue
            r["price"] = round(float(q["price"]), 2)
            r["chg"] = round((float(q["price"]) / float(q["prev"]) - 1) * 100, 2)
            r["open"] = round(float(q.get("open") or 0), 2) or None
            r["live"] = True
            _live += 1
        print(f"  🎣 低吸池现价覆盖：{_live}/{len(rows)} 取自实时行情")
    except Exception as _e:
        print(f"  ⚠ 低吸池现价覆盖失败：{_e}")

    rows.sort(key=lambda r: (-(1 if (r.get("rr") or {}).get("ok") else 0),
                             -((r.get("rr") or {}).get("ratio") or 0)))
    print(f"  🎣 低吸池筛选：候选 {_stat['cand']} → K线不足 {_stat['no_k']} · 今日仍封板 {_stat['sealed']} · "
          f"位置不符 {_stat['no_type']} · 量未缩 {_stat.get('vol_high',0)} · 换手过高 {_stat.get('turn_high',0)} → 入选 {len(rows)}")
    return {"ok": bool(rows), "asof": today_asof, "rows": rows, "stat": _stat,
            "basis": "近3日涨停 → 今日回调未封板 → 五类位置 + 回调位赔率"}


# ============ 大模型决策层（DeepSeek） ============
# 规则先过闸，模型只做最后一道「要不要下手」的判断。
# 设计原则：模型挂了不影响交易（降级为纯规则），不阻塞主流程。
LLM_KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()
LLM_URL = "https://api.deepseek.com/chat/completions"
LLM_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
LLM_LOG = []

ROLE_BRIEF = {
    "D1": "你是锋，锐意进取的突破手。只做趋势突破：均线多头、放量创阶段新高。你接受较高波动，但不追已经连续大涨的票。",
    "D2": "你是衡，均衡稳健的多头共识派。看均线排列、量价配合、板块共振，宁可错过也不追高。",
    "D3": "你是镜，辩证中立。你先问「这个位置如果错了，亏多少」，再看能赚多少，赔率不合适就不做。",
    "D4": "你是啸，做假阴真阳和强势回调。你在别人恐慌时买，但必须有支撑位和明确止损。",
    "D5": "你是渊，逆向耐心型。你等回踩到位、缩量、不破关键位才出手，从不追涨。",
    "D6": "你是焰，专注涨停回调。你在连板股回踩不破时介入，赚二次启动的溢价，时间窗口只有一到两天。",
    "D7": "你是沉，做深跌反转。你只在跌透、缩量、出现止跌信号时出手，胜率低但赔率高。",
}


def llm_decide(role, ctx, timeout=15):
    """让角色模型判断是否出手。返回 {action, confidence, reason} 或 None（失败即降级）。"""
    if not LLM_KEY:
        return None
    brief = ROLE_BRIEF.get(role, "你是短线交易员。")
    system = (brief + "\n只输出一行 JSON，不要任何其他文字："
              '{"action":"buy"或"pass","confidence":0-100的整数,"reason":"不超过30字的中文理由"}')
    try:
        r = requests.post(LLM_URL, timeout=timeout,
                          headers={"Authorization": "Bearer " + LLM_KEY, "Content-Type": "application/json"},
                          json={"model": LLM_MODEL, "temperature": 0.3, "max_tokens": 120,
                                "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": ctx}]})
        if r.status_code != 200:
            print(f"  ⚠ LLM {role} 返回 {r.status_code}")
            return None
        txt = (r.json()["choices"][0]["message"]["content"] or "").strip()
        s, e = txt.find("{"), txt.rfind("}")
        if s < 0 or e < 0:
            return None
        obj = json.loads(txt[s:e + 1])
        act = str(obj.get("action", "")).lower()
        if act not in ("buy", "pass"):
            return None
        return {"action": act, "confidence": int(obj.get("confidence") or 0),
                "reason": str(obj.get("reason") or "")[:40]}
    except Exception as ex:
        print(f"  ⚠ LLM {role} 调用失败：{ex}")
        return None


def llm_log(data, role, stock, decision):
    """记录模型判断，供面板复盘。"""
    entry = {"time": cn_now().strftime("%m-%d %H:%M"), "role": role,
             "code": stock.get("code"), "name": stock.get("name"),
             "action": (decision or {}).get("action", "skip"),
             "conf": (decision or {}).get("confidence"),
             "reason": (decision or {}).get("reason", "降级：模型不可用")}
    LLM_LOG.append(entry)
    del LLM_LOG[:-40]
    if isinstance(data, dict):
        data["llm_log"] = LLM_LOG[-40:]


def llm_observe(data, market_trend):
    """【观察模式】收盘后七个角色对评分池榜首各表一次态：只记录、不下单。

    目的：一是让角色「开口」，二是积累判断样本，日后可对照次日涨跌校准。
    """
    if not LLM_KEY:
        return
    pool = (data.get("score_pool") or {}).get("rows") or []
    top = None
    for r in pool:
        if r.get("board_role") in ("龙头", "卡位", "中军") or (r.get("lbc") or 0) >= 2:
            top = r
            break
    if not top:
        top = pool[0] if pool else None
    if not top:
        return
    print(f"  🧠 角色圆桌：{top.get('name')}（{top.get('hybk')} · {top.get('lbc')}板 · {top.get('board_role')}）")
    for role in ["D1", "D2", "D3", "D4", "D5", "D6", "D7"]:
        ctx = (f"标的：{top.get('name')}({top.get('code')})\n"
               f"板块：{top.get('hybk')}  连板：{top.get('lbc')}  板块角色：{top.get('board_role')}\n"
               f"今日涨幅：{top.get('chg')}%  评分：{top.get('score')}\n"
               f"大盘环境：{market_trend}\n"
               f"问题：按你的风格，明天你会不会买它？")
        d = llm_decide(role, ctx)
        if d:
            print(f"     {role} {d['action']} 信心{d['confidence']} · {d['reason']}")
        llm_log(None, role, {"code": top.get("code"), "name": top.get("name")}, d)


def classify_board_roles(zt_rows):
    """【板块角色】按板块内部给每只票定位：龙头/中军/卡位/助攻/补涨/跟风。

    判断依据（每一项都能落到一个具体字段上）：
      龙头  = 板块内连板数最高；连板并列时比封单额（fund）
      卡位  = 与龙头同连板数但不是龙头本身（同身位竞争）
      中军  = 板块内流通市值（ltsz）最大的那只，且连板 ≤2，且板块至少 3 只
      补涨  = 龙头已到 ≥5 板（接近尾声）时，板块内冒出的首板
      助攻  = 龙头 ≥3 板时，板块内 1~2 板的跟随票
      跟风  = 以上都不是，只是跟着涨
    """
    by_sector = {}
    for s in zt_rows or []:
        by_sector.setdefault(s.get("hybk") or "其他", []).append(s)

    def _lb(x):
        try:
            return int(x.get("lbc") or 0)
        except Exception:
            return 0

    def _fund(x):
        try:
            return float(x.get("fund") or 0)
        except Exception:
            return 0.0

    def _cap(x):
        try:
            return float(x.get("ltsz") or 0)
        except Exception:
            return 0.0

    out = {}
    for hy, arr in by_sector.items():
        if not arr:
            continue
        leader = max(arr, key=lambda x: (_lb(x), _fund(x)))
        max_lb = _lb(leader)
        big = max(arr, key=_cap)
        for s in arr:
            c = str(s.get("code"))
            lb = _lb(s)
            if len(arr) < 3:
                role = "独苗"          # 板块里就一两只，谈不上梯队，别硬封龙头
            elif c == str(leader.get("code")):
                role = "龙头"
            elif lb == max_lb:
                role = "卡位"
            elif c == str(big.get("code")) and lb <= 2 and len(arr) >= 3:
                role = "中军"
            elif max_lb >= 5 and lb <= 1:
                role = "补涨"
            elif max_lb >= 3 and lb <= 2:
                role = "助攻"
            else:
                role = "跟风"
            out[c] = {"role": role, "sector": hy,
                      "leader": leader.get("name"), "leader_lb": max_lb,
                      "sector_n": len(arr)}
    return out


def build_score_pool(data, top_n=40):
    """【研究评分池】把涨停梯队 + 题材热度 + 机构共识合成 0-100 分。

    不额外拉接口：全部基于同一次运行已经拿到的三份数据。
    评分口径（满分 100，超出部分截断）：
      连板 30  · 封单/资金 20 · 换手健康 15 · 题材热度 15 · 机构共识 20
      炸板惩罚 -3/次
    """
    ld = data.get("limit_decoded") or {}
    zt = ld.get("zt_rows") or []
    radar = data.get("theme_radar") or {}
    themes = radar.get("themes") or []
    feed = data.get("research_feed") or {}
    cons = {str(r.get("code")): r for r in (feed.get("consensus") or [])}
    hot = {t.get("name"): i for i, t in enumerate(themes[:5])}

    rows = []
    for s in zt:
        parts = {}
        # 连板
        lb = parts["board"] = round(min(int(s.get("lbc") or 0), 7) / 7 * 30, 1)
        # 封单/资金（fund 单位：亿）
        parts["seal"] = round(min(float(s.get("fund") or 0), 2.0) / 2.0 * 20, 1)
        # 换手健康：15% 附近最好，偏离越大越低
        hs = float(s.get("hs") or 0)
        parts["turn"] = round(max(0.0, 1 - abs(hs - 15) / 30) * 15, 1)
        # 题材热度：命中前五热点板块
        hy = s.get("hybk") or ""
        rank = hot.get(hy)
        parts["theme"] = round(max(0.0, (5 - rank) / 5) * 15, 1) if rank is not None else 0.0
        # 机构共识
        c = cons.get(str(s.get("code")))
        if c:
            orgs = len(c.get("orgs") or [])
            parts["inst"] = round(min(1.0, 0.4 + orgs / 5 * 0.6) * 20, 1)
        else:
            parts["inst"] = 0.0
        # 炸板惩罚
        parts["penalty"] = -3.0 * int(s.get("zbc") or 0)
        score = round(sum(parts.values()), 1)
        score = max(0.0, min(100.0, score))
        rows.append({
            "code": s.get("code"), "name": s.get("name"), "hybk": hy,
            "lbc": int(s.get("lbc") or 0), "zdp": s.get("zdp"),
            "hs": round(hs, 1), "zbc": int(s.get("zbc") or 0), "ltsz": s.get("ltsz"),
            "consensus": len((c or {}).get("orgs") or []),
            "score": score, "parts": parts,
        })
    rows.sort(key=lambda r: -r["score"])
    _roles = classify_board_roles(zt)
    for r in rows:
        br = _roles.get(str(r.get("code"))) or {}
        r["board_role"] = br.get("role")
        r["board_leader"] = br.get("leader")
        r["sector_n"] = br.get("sector_n")
    out = rows[:top_n]
    # 只给前 20 只算真门禁（每只要拉一次 K 线），避免 Actions 跑太久
    for r in out[:20]:
        try:
            r["gates"] = eval_gates(r["code"], r["name"], r.get("ltsz"), r["score"], r.get("lbc") or 0)
        except Exception:
            r["gates"] = None
    return {
        "ok": bool(rows),
        "asof": ld.get("asof"),
        "universe": len(zt),
        "basis": "涨停梯队 + 题材热度 + 机构共识",
        "rows": out,
    }


def refresh_review_layer(data):
    """【复盘层刷新】涨停池 / 题材雷达 / 涨跌解读 / 昨日表现 / 研报 / 评分池 / 复盘块。

    为什么要单独抽一个函数：原来这套刷新只写在「非交易时段」分支里，
    而 is_close_time()（15:00 之后任意时刻）的收盘分支在它之前就 return 了。
    GitHub 的 cron 实测几乎全部落在 15:00 之后（12-23、12-24 无一例外），
    于是这个分支成了唯一实际执行路径 —— 而它只刷新资产和环境闸，
    涨停池 / 复盘 / 情绪指标就一路冻结在最后一次「盘中或盘前成功运行」的那天。
    2026-12-22 00:37 之后，limit_decoded 再没更新过，面板 trade_date 停在 12-21，
    涨停家数、连板高度、晋级率全是三天前的数字，看起来却"有数据"。
    """
    try:
        backfill_review_blocks(data)
    except Exception as e:
        print(f"  ⚠ 盘后补拉异常：{e}")
    try:
        data["lhb"] = build_lhb()
        _l = data["lhb"]
        print(f"  🐯 龙虎榜：{_l.get('asof')} · {_l.get('count', 0)} 只上榜")
    except Exception as e:
        print(f"  ⚠ 龙虎榜异常：{e}")
    try:
        data["score_pool"] = build_score_pool(data)
        _sp = data["score_pool"]
        print(f"  🎯 评分池：{_sp['universe']} 只候选 · 前 {len(_sp['rows'])} 只")
    except Exception as e:
        print(f"  ⚠ 评分池异常：{e}")
    try:
        data["dip_pool"] = build_dip_pool(data)
    except Exception as e:
        print(f"  ⚠ 低吸池异常：{e}")
    try:
        data["review"] = build_review_block(data)
        update_review_verify(data)
        _rv = data["review"]
        print(f"  🧭 复盘：{_rv['mood']['emoji']} {_rv['mood']['stage']} · 涨停 {_rv['mood']['n_zt']}"
              f" · 最高 {_rv['mood']['max_lb']} 板 · 明日预期「{_rv['expect']['dir']}」")
        try:
            update_gate_track(data, data.get("score_pool") or {})
        except Exception as e:
            print(f"  ⚠ 门禁追踪异常：{e}")
    except Exception as e:
        print(f"  ⚠ 复盘块异常：{e}")
    return data


def backfill_review_blocks(data):
    """【盘后补拉】复盘类数据（涨停池 / 题材雷达 / 涨跌解读 / 昨日表现 / 机构研报）。

    为什么需要：GitHub Actions 的 schedule 常被推迟数小时，实际触发往往已经收盘。
    原逻辑在非交易时段直接 return，导致这些块永远停在最后一次“盘中成功运行”的日期，
    面板看着有数据，其实是几天前的（涨停家数、连板数、晋级率全错）。

    幂等：只有当 limit_decoded.asof 落后于最新涨停池归属日时才补拉。
    """
    pools = get_limit_pools()
    if not pools.get("ok"):
        print("  ⚠ 盘后补拉：涨停池拉不到，跳过")
        return False
    pd = pools.get("pool_date") or ""
    target = f"{pd[:4]}-{pd[4:6]}-{pd[6:]}" if len(pd) == 8 else ""
    _ld = data.get("limit_decoded") or {}
    cur = str(_ld.get("asof") or "")[:10]
    cur_full = str(_ld.get("asof") or "")
    # 【收盘口径修正】盘中抓到的池子是快照（炸板/尾盘封板都没算），
    # 收盘后就算日期相同也必须重拉一次，否则涨停家数和梯队永远是 13:30 的样子。
    need_close_refresh = False
    if target and cur == target:
        try:
            _hr = int(cur_full.split(" ")[1].split(":")[0])
        except Exception:
            _hr = 15
        if cn_now().hour >= 15 and _hr < 15:
            need_close_refresh = True
            print(f"  🔄 asof {cur_full} 是盘中快照，收盘后重拉一次涨停池")
    if target and cur >= target and not need_close_refresh:
        print(f"  ✅ 复盘数据已是最新（{cur}），不重复补拉")
        return False

    zt, dt = pools.get("zt", []), pools.get("dt", [])
    zt_tc, dt_tc = pools.get("zt_tc") or 0, pools.get("dt_tc") or 0
    today_key = cn_now().strftime("%Y-%m-%d")

    hist = data.setdefault("theme_history", {})
    prev_snap = None
    for k in sorted(hist.keys()):
        if k < today_key:
            prev_snap = hist[k]
    if zt:
        radar = build_theme_radar(zt, dt, prev_snap, zt_tc=zt_tc, dt_tc=dt_tc)
        data["theme_radar"] = radar
        hist[today_key] = {t["name"]: {"n": t["n"], "max_lb": t["max_lb"]} for t in radar["themes"]}
        for k in sorted(hist.keys())[:-30]:
            hist.pop(k, None)

    decoded = build_limit_decoded(zt, dt, zt_tc=zt_tc, dt_tc=dt_tc)
    data["limit_decoded"] = decoded
    if pd and len(str(pd)) == 8:
        data["trade_date"] = f"{str(pd)[:4]}-{str(pd)[4:6]}-{str(pd)[6:]}"
        decoded["trade_date"] = data["trade_date"]

    try:
        data["yesterday_perf"] = build_yesterday_perf(zt, pools.get("pool_date"))
    except Exception as e:
        print(f"  ⚠ 昨日表现补拉失败：{e}")

    try:
        reports = get_research_reports(days=7)
        surveys = get_org_surveys(days=3)
        data["research_feed"] = build_research_block(reports, surveys)
    except Exception as e:
        print(f"  ⚠ 机构研报补拉失败：{e}")

    data["score_pool"] = build_score_pool(data)
    print(f"  📈 盘后补拉完成：涨停 {decoded['zt_count']} 家 · 最高 {decoded['max_lb']} 连板 · asof {decoded['asof']}"
          f" · 评分池 {len(data['score_pool']['rows'])} 只")
    return True


def update_role_metrics(data):
    """补算每个角色的 胜率 / 盈亏比 / 夏普 / 最大回撤（此前恒为 None，面板显示为空）。"""
    for p in data.get("players", []):
        trades = p.get("trades") or []
        sells = [t for t in trades if t.get("type") == "sell" and t.get("profit") is not None]
        if sells:
            wins = [t for t in sells if (t.get("profit") or 0) > 0]
            p["winRate"] = round(len(wins) / len(sells), 3)
            gains = [(t.get("profit") or 0) for t in sells if (t.get("profit") or 0) > 0]
            losses = [abs(t.get("profit") or 0) for t in sells if (t.get("profit") or 0) < 0]
            if gains and losses:
                p["plRatio"] = round((sum(gains) / len(gains)) / (sum(losses) / len(losses)), 2)
            elif gains:
                p["plRatio"] = round(sum(gains) / len(gains), 2)
        else:
            p.setdefault("winRate", 0.0)
            p.setdefault("plRatio", 0.0)

        hist = [float(x) for x in (p.get("asset_history") or []) if x]
        if len(hist) >= 3:
            rets = [hist[i] / hist[i - 1] - 1 for i in range(1, len(hist)) if hist[i - 1]]
            if rets:
                mean = sum(rets) / len(rets)
                sd = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
                p["sharpe"] = round((mean / sd) * (252 ** 0.5), 2) if sd > 0 else 0.0
            peak, mdd = hist[0], 0.0
            for v in hist:
                peak = max(peak, v)
                if peak > 0:
                    mdd = max(mdd, (peak - v) / peak)
            p["maxDrawdown"] = round(mdd, 4)
        else:
            p["sharpe"] = p.get("sharpe") or 0.0
            p["maxDrawdown"] = p.get("maxDrawdown") or 0.0


def _batch_quotes(codes):
    """腾讯批量报价：一次请求拿多只，返回 {code: 现价}。"""
    out = {}
    codes = [c for c in codes if c][:60]
    if not codes:
        return out
    try:
        q = ",".join(("sh" if str(c).startswith("6") else "sz") + str(c) for c in codes)
        r = requests.get("https://qt.gtimg.cn/q=" + q, timeout=10)
        r.encoding = "gbk"
        for line in r.text.strip().split(";"):
            if "~" not in line:
                continue
            arr = line.split("~")
            if len(arr) > 4 and float(arr[3] or 0) > 0:
                out[arr[0].split("_")[-1][2:]] = float(arr[3])
    except Exception:
        pass
    return out


def update_gate_track(data, pool):
    """门禁命中率追踪：每天记录前 20 名的判定与收盘价，次日回填涨跌。

    gate_history: {YYYY-MM-DD: [{code,name,score,close,gates:{k:level}}]}  最多 30 天
    gate_stats:   {k: {n, win, sum_ret}}
    """
    hist = data.setdefault("gate_history", {})
    stats = data.setdefault("gate_stats", {})
    today = cn_now().strftime("%Y-%m-%d")

    past = [d for d in sorted(hist.keys()) if d < today and any("ret" not in x for x in hist[d])]
    if past:
        d0 = past[-1]
        need = [x for x in hist[d0] if "ret" not in x and x.get("close")]
        quotes = _batch_quotes([x["code"] for x in need])
        filled = 0
        for x in need:
            px = quotes.get(str(x["code"]))
            if not px or not x.get("close"):
                continue
            ret = (px / float(x["close"]) - 1) * 100
            x["ret"] = round(ret, 2)
            filled += 1
            for k, lv in (x.get("gates") or {}).items():
                if lv is None:
                    continue
                st = stats.setdefault(k, {"n": 0, "win": 0, "sum_ret": 0.0})
                st["n"] += 1
                st["win"] += 1 if ret > 0 else 0
                st["sum_ret"] = round(st["sum_ret"] + ret, 2)
        if filled:
            print(f"  🎯 门禁回填 {d0}：{filled} 只 · 累计样本 {sum(v['n'] for v in stats.values())}")

    rows = []
    for r in (pool.get("rows") or [])[:20]:
        g = r.get("gates") or {}
        rows.append({
            "code": r.get("code"), "name": r.get("name"), "score": r.get("score"),
            "close": g.get("price"),
            "gates": {it["k"]: it.get("level") for it in (g.get("items") or [])} or None,
        })
    if rows:
        hist[today] = rows
    for d in sorted(hist.keys())[:-30]:
        hist.pop(d, None)


def apply_force_close(data):
    """执行一次性清仓指令（data["force_close"] = ["603906", ...]）。

    用途：口径错误或人工判定要撤掉的持仓。按成本价平仓、零盈亏，
    成交记录写明原因，执行完清空指令，避免反复触发。
    """
    codes = data.get("force_close") or []
    if not codes:
        return
    codes = {str(c) for c in codes}
    done = 0
    for p in data["players"]:
        keep = []
        for h in (p.get("holdings") or []):
            if str(h.get("code")) in codes:
                cost = float(h.get("buyPrice") or h.get("cost") or 0)
                qty = int(h.get("qty") or 0)
                p["cash"] = round(p["cash"] + cost * qty, 2)
                p.setdefault("trades", []).append({
                    "type": "sell", "code": h.get("code"), "name": h.get("name"),
                    "qty": qty, "price": round(cost, 2), "fee": 0,
                    "time": cn_now().isoformat(),
                    "reason": "人工指令平仓：按成本价清掉（零盈亏）",
                })
                done += 1
                print(f"  🧹 清仓 {p['id']} {h.get('name')}({h.get('code')}) {qty}股 @{cost:.2f}（零盈亏）")
            else:
                keep.append(h)
        p["holdings"] = keep
    data["force_close"] = []
    if done:
        print(f"  ✅ 清仓完成 {done} 笔")


def main():
    print(f"{'='*50}")
    print(f"  AI六角色交易引擎启动 {cn_now().strftime('%Y-%m-%d %H:%M:%S')} (北京时间 UTC+8)")
    print(f"{'='*50}")
    
    data = load_data()
    # 【环境闸】先用上一轮结果兜底，交易前会用最新数据再刷一次
    try:
        global _ENV_CAP, _ENV_NOTE
        _eg = data.get("env_gate") or {}
        _ENV_CAP = float(_eg.get("pos_cap", 1.0) if _eg else 1.0)
        _ENV_NOTE = "；".join(_eg.get("flags") or []) if _eg else ""
    except Exception:
        pass
    try:
        apply_force_close(data)
    except Exception as e:
        print(f"  ⚠ 清仓指令执行失败：{e}")
    bt_notes = load_bt_tune()   # 回测调参（bt_tune.json）优先于出厂值，adaptive_tune 再在其基础上微调
    update_role_stats(data)     # 角色表现记忆 → 动态权重 + 市况自适应倍率
    market_trend = get_market_trend()
    data["market_trend"] = market_trend
    data["bull_only"] = bool(BULL_ONLY)

    # 【高度与宽度】情绪两维序列（读 zt_archive，零额外请求）
    try:
        _hb = build_height_breadth(data)
        if _hb:
            data["height_breadth"] = _hb
            print(f"  · 高度与宽度：{_hb['now']}（宽 {_hb['width'][-1]} / 高 {_hb['height'][-1]}）")
    except Exception as _e:
        print(f"  ⚠ 高度宽度计算失败：{_e}")

    # 【竞价异动】9:25 之后才有意义；收盘后保留当日最后一次快照
    try:
        _au = build_auction_gap(data)
        if _au:
            data["auction_gap"] = _au          # 与「竞价强度」(data["auction"]) 分开存
        print(f"  · 竞价异动写入：{'是' if data.get('auction_gap') else '否'}")
    except Exception as _e:
        print(f"  ⚠ 竞价异动计算失败：{_e}")

    # 【涨停池归档】东财只提供最近一两天的池，历史回测（如"新晋板块·首阴低吸"）
    # 需要每天自己攒。这里按日期存一份精简版：代码/名称/连板/板块，最多留 120 天。
    try:
        _ld = data.get("limit_decoded") or {}
        _td = str(_ld.get("trade_date") or "")[:10]
        _rows = _ld.get("zt_rows") or []
        if _td and _rows:
            arc = data.setdefault("zt_archive", {})
            _new = [{"c": str(x.get("code")), "n": x.get("name"),
                     "lb": int(x.get("lbc") or 0), "hy": x.get("hybk") or ""} for x in _rows]
            _old = arc.get(_td) or []
            # 【定稿规则】盘中每次运行都会重写当天归档，若不设规则，炸板回落后的最后一次运行
            # 会把当天高点盖掉（实测 11-19：41 家 / 4 板 被写成 19 家 / 3 板），
            # 导致"高度与宽度"这张卡的当日值是最后一瞥的快照而非当天峰值。
            # 规则：收盘（>=15:00）无条件写定稿；盘中只在新数据更大时更新，不让回落覆盖高点。
            _closed = cn_now().hour >= 15
            _new_peak = max((x["lb"] for x in _new), default=0)
            _old_peak = max((x["lb"] for x in _old), default=0)
            if _closed or not _old or len(_new) > len(_old) or _new_peak > _old_peak:
                arc[_td] = _new
            for _k in sorted(arc.keys())[:-120]:
                arc.pop(_k, None)
    except Exception as _e:
        print(f"  ⚠ 涨停池归档失败：{_e}")
    if LLM_LOG:
        data["llm_log"] = LLM_LOG[-40:]
    _ld0 = data.get("limit_decoded") or {}
    data["trade_date"] = _ld0.get("trade_date") or (str(_ld0.get("asof"))[:10] if _ld0.get("asof") else None)
    trend_text = "多头📈" if market_trend == "bull" else "空头📉" if market_trend == "bear" else "震荡🔄"
    print(f"\n🌐 大盘趋势：{trend_text}")
    
    # 【北向资金监控】结合北向资金调整市场判断
    northbound = get_northbound_flow()
    if northbound == "bull" and market_trend == "neutral":
        market_trend = "bull"  # 北向大幅流入，震荡转多
        print("  🌍 北向资金大幅流入，市场判断调整为多头")
    elif northbound == "bear" and market_trend == "neutral":
        market_trend = "bear"  # 北向大幅流出，震荡转空
        print("  🌍 北向资金大幅流出，市场判断调整为空头")
    
    # 【每日收盘总结】
    if is_close_time() or FORCE_SUMMARY:
        if FORCE_SUMMARY:
            print("\n🔧 FORCE_SUMMARY=1：忽略时间窗口，强制发送每日总结")
        else:
            print("\n📊 收盘时间，发送每日总结...")
        all_codes = set()
        for player in data["players"]:
            for hold in player["holdings"]:
                all_codes.add(hold["code"])
        all_stock_data = {}
        for code in all_codes:
            info = get_stock_info(code)
            if info: all_stock_data[code] = info
        # 收盘记录：每交易日一条资产快照（此前收盘分支只刷新 asset 不进曲线，
        # 且交易时段分支每次运行都 append 一条，盘内 9 个 cron 会让曲线每日 +9 条）
        today_str = cn_now().strftime("%Y-%m-%d")
        new_day = data.get("last_record_date") != today_str
        if new_day:
            data["last_record_date"] = today_str
        for player in data["players"]:
            total_value = player["cash"]
            for hold in player["holdings"]:
                if hold["code"] in all_stock_data:
                    total_value += all_stock_data[hold["code"]]["price"] * hold["qty"]
            player["asset"] = total_value
            record_daily_asset(data, player, total_value, new_day)
        align_day_labels(data)
        data["last_close_run"] = cn_now().isoformat()
        # 【先刷复盘层再算环境闸】环境闸要读涨停家数，必须用当天最新的池。
        # 顺序颠倒过一次：先算闸时读到的还是昨天那份池（86 家），
        # 补拉完才变成当天真实的 24 家，闸和复盘显示两套数，看着像有 bug。
        refresh_review_layer(data)

        # 【收盘口径刷新环境闸】GitHub 的 cron 实测几乎全被推迟到 15:00 之后，
        # 而 is_close_time() 在这个分支里直接 return，导致 env_gate 永远停在最后一次
        # 盘中运行。2026-12-18~12-22 就卡在 12-18 14:33 的失败值上，机器人五天没交易。
        # 收盘后成交额是全天真实值、不需要外推，是当天最可靠的一次取数时点。
        try:
            _eg = build_env_gate(data, closed=True)
            if _eg:
                data["env_gate"] = _eg
                print(f"  🚦 环境闸（收盘口径·{_eg.get('source')}）："
                      f"仓位 {int((_eg.get('pos_cap') or 0) * 100)}%"
                      f" · 成交额 {(_eg.get('amt_used') or 0) / 10000:.2f} 万亿"
                      f" · 涨停 {_eg.get('zt_count')} 家")
                for _f in (_eg.get("flags") or []):
                    print(f"     · {_f}")
        except Exception as _e:
            print(f"  ⚠ 收盘环境闸刷新异常：{_e}")
        send_daily_summary(data, market_trend)
        save_data(data)
        return

    if not is_trade_time():
        # 【盘后补拉】定时任务被推迟到收盘后触发时，这里补一次复盘数据
        try:
            backfill_review_blocks(data)
        except Exception as e:
            print(f"  ⚠ 盘后补拉异常：{e}")
        # 【评分池】不依赖补拉是否发生：拿 data 里现有的涨停池/题材/研报直接算
        try:
            data["score_pool"] = build_score_pool(data)
            _sp = data["score_pool"]
            print(f"  🎯 评分池：{_sp['universe']} 只候选 · 前 {len(_sp['rows'])} 只" +
                  (f" · 榜首 {_sp['rows'][0]['name']} {_sp['rows'][0]['score']} 分" if _sp["rows"] else ""))
        except Exception as e:
            print(f"  ⚠ 评分池计算异常：{e}")
        # 【龙虎榜】独立字段，单独算单独落盘，便于排查
        try:
            data["lhb"] = build_lhb()
            _l = data["lhb"]
            print(f"  🐯 龙虎榜：{_l.get('asof')} · {_l.get('count', 0)} 只上榜 · 净买榜首 "
                  f"{(_l['rows'][0]['name'] + ' ' + str(_l['rows'][0]['net']) + '亿') if _l.get('rows') else '无'}")
        except Exception as e:
            print(f"  ⚠ 龙虎榜异常：{e}")
        # 【复盘闭环】生成明日预期并验证昨日预期
        # 【竞价强度】9:25~9:35 采集一次，当天只存一份
        try:
            if not data.get("auction") or str(data.get("auction", {}).get("asof", ""))[:10] != cn_now().strftime("%Y-%m-%d"):
                _auc_codes = list(STOCK_POOL) + [str(s.get("code")) for s in ((data.get("limit_decoded") or {}).get("zt_rows") or [])]
                _auc = build_auction(_auc_codes)
                if _auc:
                    data["auction"] = _auc
                    print(f"  🔔 竞价强度：{_auc['n']} 只，强:{len(_auc['strong'])} 只"
                          + (f" · 首位 {_auc['items'][0]['name']} {_auc['items'][0]['auc_chg']:+.2f}%" if _auc.get("items") else ""))
        except Exception as _e:
            print(f"  ⚠ 竞价采集异常：{_e}")

        try:
            data["dip_pool"] = build_dip_pool(data)
            _dp = data["dip_pool"]
            print(f"  🎣 低吸池：{len(_dp['rows'])} 只 · " +
                  ("、".join(f"{r['name']}({r['type']})" for r in _dp["rows"][:4]) if _dp["rows"] else "今日无符合位置"))
        except Exception as e:
            print(f"  ⚠ 低吸池异常：{e}")
        try:
            data["review"] = build_review_block(data)
            update_review_verify(data)
            _rv = data["review"]
            print(f"  🧭 复盘：{_rv['mood']['emoji']} {_rv['mood']['stage']} · 涨停 {_rv['mood']['n_zt']} · "
                  f"最高 {_rv['mood']['max_lb']} 板 · 明日预期「{_rv['expect']['dir']}」 · "
                  f"后排 {len(_rv['ladder']['back'])} 只")
            try:
                update_gate_track(data, data["score_pool"])
            except Exception as e:
                print(f"  ⚠ 门禁追踪异常：{e}")
        except Exception as e:
            print(f"  ⚠ 复盘块异常：{e}")
        # 非交易时段也刷新资产快照并落盘：data.json 必须带正确的 asset 字段。
        # 面板每 30 秒同步它（syncFromServer），asset 缺失时会退化用 cash，
        # 持仓市值被忽略，导致面板与推送口径不一致。
        # 【收盘刷新环境闸】收盘后也要更新一次，否则 data.env_gate 停在盘中甚至旧版本
        try:
            if cn_now().hour >= 15:
                _eg = build_env_gate(data)
                if _eg:
                    data["env_gate"] = _eg
                    print(f"  🚦 环境闸（收盘口径）：仓位 {int(_eg['pos_cap']*100)}%"
                          f" · 上涨占比 {(_eg.get('up_ratio') or 0)*100:.0f}% · 涨停 {_eg.get('zt_count')} 家")
        except Exception as _e:
            print(f"  ⚠ 环境闸刷新异常：{_e}")

        # 【角色圆桌】收盘后让七个角色对榜首表态（每轮只跑一次，避免重复刷模型）
        try:
            _today = cn_now().strftime("%Y-%m-%d")
            if (cn_now().hour >= 15 or cn_now().hour < 9) and (data.get("llm_observe_day") != _today):
                llm_observe(data, data.get("market_trend") or "neutral")
                data["llm_observe_day"] = _today
        except Exception as e:
            print(f"  ⚠ 角色圆桌异常：{e}")

        data = refresh_assets(data)
        save_data(data)
        print("  ⏸️  非交易时间（已刷新并保存资产快照），退出")
        return

    # 【盘中运行打点】面板靠这个字段判断"今天到底有没有在交易时段跑过"。
    # 只靠 last_update 判断不出来：晚上补跑一次就会把它刷新成一个很新的时间，
    # 面板看着"数据很新"，其实当天一次盘中决策都没做（2026-12 长期如此）。
    data["last_intraday_run"] = cn_now().isoformat()

    # 【国家队领先指标】异动强度 → 仓位系数（先于普通情绪反应，应用到实际买入仓位）
    ntf = national_team_factor()
    print(f"  🛡️ 国家队仓位系数：{ntf:.2f}")

    all_codes = set(STOCK_POOL)
    for player in data["players"]:
        for hold in player["holdings"]:
            all_codes.add(hold["code"])
    
    print(f"\n📊 正在获取 {len(all_codes)} 只股票行情...")
    all_stock_data = {}
    for i, code in enumerate(all_codes):
        info = get_stock_info(code)
        if info: all_stock_data[code] = info
        if (i + 1) % 20 == 0:
            print(f"  已获取 {i+1}/{len(all_codes)}")
    print(f"  ✅ 成功获取 {len(all_stock_data)} 只股票行情")
    
    # 【板块轮动】计算强势板块
    strong_sectors = get_sector_strength(all_stock_data)
    print(f"  🔥 强势板块：{'、'.join(strong_sectors)}")

    # 【分歧感知】全市场涨跌宽度 + 角色悲观度 → 全局收敛系数（看不清就少做）
    sentiment_factor = compute_sentiment_factor(all_stock_data, data)
    ms = data.get("market_sentiment", {})
    print(f"  🧭 市场宽度{ms.get('breadth', 0.5)*100:.0f}% 分歧={ms.get('divergent')} "
          f"角色悲观度{ms.get('pessimism', 0)*100:.0f}% → 全局仓位×{sentiment_factor:.2f}")

    # 【融资杠杆】两市融资余额杠杆温度计 → 过热注意风险 / 出清或可抄底（结合历史分位）
    margin = get_margin_data()
    msig = margin_risk_signal(margin)
    data["margin_leverage"] = {"signal": msig, "latest": margin.get("latest") if margin.get("ok") else None}
    # 【推送去重】融资杠杆是日频指标，一天只推一次；否则盘中每轮 cron 都会重复轰炸
    _today_m = cn_now().strftime("%Y-%m-%d")
    _m_dup = (data.get("last_margin_push") == _today_m and
              data.get("last_margin_level") == msig.get("level"))
    if _m_dup:
        print(f"  ℹ️ 融资杠杆（{msig.get('title')}）今日已推送过，跳过重复提醒")
    if msig.get("level") == "overheat" and not _m_dup:
        print(f"  🔴 融资杠杆：{msig['title']}｜{msig['advice']}")
        push_report(f"🔴 融资杠杆提醒 · {msig['title']}", msig["advice"])
        data["last_margin_push"] = _today_m
        data["last_margin_level"] = msig.get("level")
    elif msig.get("level") == "bottom" and not _m_dup:
        print(f"  🟢 融资杠杆：{msig['title']}｜{msig['advice']}")
        push_report(f"🟢 融资杠杆提醒 · {msig['title']}", msig["advice"])
        data["last_margin_push"] = _today_m
        data["last_margin_level"] = msig.get("level")
    elif msig.get("level") not in ("na", None):
        print(f"  💰 融资杠杆：占流通市值 {msig.get('rzyezb')}%（{msig.get('pct_zb')}分位）· {msig.get('title')}")

    # ---- 涨跌解读 / 题材雷达 / 机构研报（东财多源采集，复盘类页面的数据底座） ----
    try:
        pools = get_limit_pools()
        zt, dt = pools.get("zt", []), pools.get("dt", [])
        zt_tc, dt_tc = pools.get("zt_tc") or 0, pools.get("dt_tc") or 0
        today_key = cn_now().strftime("%Y-%m-%d")
        hist = data.setdefault("theme_history", {})
        prev_snap = None
        for k in sorted(hist.keys()):
            if k < today_key:
                prev_snap = hist[k]  # 最近一个历史交易日快照，用于题材阶段环比
        if zt:
            radar = build_theme_radar(zt, dt, prev_snap, zt_tc=zt_tc, dt_tc=dt_tc)
            data["theme_radar"] = radar
            hist[today_key] = {t["name"]: {"n": t["n"], "max_lb": t["max_lb"]} for t in radar["themes"]}
            for k in sorted(hist.keys())[:-30]:  # 只保留最近30个交易日快照
                hist.pop(k, None)
            top = radar["themes"][0] if radar["themes"] else None
            if top:
                print(f"  🛰 题材雷达：{top['emoji']} {top['name']}（{top['n']}家涨停/最高{top['max_lb']}板/{top['stage']}）")
        decoded = build_limit_decoded(zt, dt, zt_tc=zt_tc, dt_tc=dt_tc)
        data["limit_decoded"] = decoded
        global _ZT_MAP
        try:
            _ZT_MAP = {str(s.get("code")): {"fund": s.get("fund"), "zbc": s.get("zbc"), "fbt": s.get("fbt")}
                       for s in (decoded.get("zt_rows") or [])}
        except Exception:
            _ZT_MAP = {}
        try:
            data["dip_pool"] = build_dip_pool(data)
        except Exception as _e:
            print(f"  ⚠ 盘中低吸池计算失败：{_e}")
        try:
            _e2 = build_env_gate(data)
            if _e2:
                data["env_gate"] = _e2
                _ENV_CAP = float(_e2.get("pos_cap", 1.0))
                _ENV_NOTE = "；".join(_e2.get("flags") or [])
                # 【情绪仓位系数】用「高度与宽度」再压一档：退潮期不开新仓/半仓。
                # 依据：2026-11 复盘——双降、宽降高效的日子里做接力，接一个埋一个。
                # 【防读到隔夜值】height_breadth 若还不是今天的，就地重算一次。
                # 2026-11-24 的教训：库里留着昨天的「双升」，mood_cap_k 算出 1.0，
                # 而当天其实是「双降」该 0.35——数字齐全、不报错，仓位差了三倍。
                _hb = data.get("height_breadth") or {}
                _today = cn_now().strftime("%Y-%m-%d")
                if (_hb.get("dates") or [""])[-1] != _today:
                    _hb2 = build_height_breadth(data)
                    if _hb2:
                        _hb = _hb2
                        data["height_breadth"] = _hb2
                _ph = _hb.get("now") or ""
                _MOOD_K = {"双升": 1.0, "-": 1.0, "宽降高效": 0.5, "双降": 0.35}.get(_ph, 1.0)
                if _MOOD_K < 1.0:
                    _ENV_CAP = round(_ENV_CAP * _MOOD_K, 2)
                    _ENV_NOTE = (_ENV_NOTE + "；" if _ENV_NOTE else "") + f"情绪{_ph}→×{_MOOD_K}"
                data["mood_cap_k"] = _MOOD_K
                data["mood_phase"] = _ph
                print(f"  🚧 环境闸：仓位上限 {int(_ENV_CAP*100)}% · 成交额 {( _e2.get('amt_used') or 0)/10000:.2f} 万亿 · 上涨占比 "
                      f"{( _e2.get('breadth') or 0)*100:.0f}%" + (f" · {_ENV_NOTE}" if _ENV_NOTE else ""))
        except Exception as _e:
            print(f"  ⚠ 环境闸刷新失败：{_e}")
        if pools.get("pool_date") and len(str(pools["pool_date"])) == 8:
            _pd = str(pools["pool_date"])
            data["trade_date"] = f"{_pd[:4]}-{_pd[4:6]}-{_pd[6:]}"
            decoded["trade_date"] = data["trade_date"]
        print(f"  📈 涨跌解读：全市场涨停 {decoded['zt_tc']} 家（实拉 {decoded['zt_count']}）· 跌停 {decoded['dt_tc']} 家（实拉 {decoded['dt_count']}）· 最高 {decoded['max_lb']} 连板 · 情绪{decoded['mood']}")
        # 情绪梯队数据层：昨日涨停今日表现 + 真实晋级率（缺失 → ok=False，前端 unknown）
        yperf = build_yesterday_perf(zt, pools.get("pool_date"))
        data["yesterday_perf"] = yperf
        if yperf.get("ok"):
            pr = yperf["promote"]
            print(f"  🌡 情绪梯队数据层：昨日涨停今日均涨 {sum(r['today_pct'] for r in yperf['rows'])/len(yperf['rows']):+.2f}% · 首板晋级 {pr['hit_1to2']}/{pr['base_1to2']} · 二进三 {pr['hit_2to3']}/{pr['base_2to3']}")
        else:
            print(f"  🌡 情绪梯队数据层：不可得（{yperf.get('reason')}）→ 前端 unknown")
        reports = get_research_reports(days=7)
        surveys = get_org_surveys(days=3)
        data["research_feed"] = build_research_block(reports, surveys)
        print(f"  📚 机构研报：近7日 {len(reports)} 篇 · 共识标的 {len(data['research_feed']['consensus'])} 只 · 调研 {len(surveys)} 条")
        data["score_pool"] = build_score_pool(data)
        try:
            data["review"] = build_review_block(data)
            update_review_verify(data)
        except Exception as e:
            print(f"  ⚠ 复盘块异常：{e}")
        try:
            update_gate_track(data, data["score_pool"])
        except Exception as e:
            print(f"  ⚠ 门禁追踪异常：{e}")
        _sp = data["score_pool"]
        if _sp["rows"]:
            _top = _sp["rows"][0]
            print(f"  🎯 评分池：{_sp['universe']} 只候选 · 榜首 {_top['name']} {_top['score']} 分")
    except Exception as e:
        print(f"  [warn] 涨跌解读/题材雷达/机构研报生成失败: {e}")

    for player in data["players"]:
        rid = player["id"]
        print(f"\n🎯 {player['id']} {player['name']} (现金:{player['cash']:.0f} 持仓:{len(player['holdings'])})")
        # 【人格化心理独白】基于情绪/回撤/性格，给出拟人化状态（推送与看板可读）
        _m = _ROLE_MOOD.get(rid, 0.0)
        _dd = _ROLE_DRAWDOWN.get(rid, 0.0)
        _mt = "亢奋🔥" if _m > 0.3 else "谨慎❄️" if _m < -0.3 else "平和😌"
        _gt = f"·回撤{_dd*100:.0f}%警戒🛡️" if _dd >= _DRAWDOWN_GUARD else ""
        print(f"  🧠 {rid}{player['name']}（{ROLES[rid]['temperament']}）·情绪{_mt}{_gt}")
        sell_signals = check_sell_signals(player, all_stock_data)
        for hold, reason, ratio in sell_signals:
            if hold["code"] in all_stock_data:
                do_sell(player, hold, all_stock_data[hold["code"]], reason, data, ratio)
        buy_signal = check_buy_signals(player, all_stock_data, all_stock_data,
                                        market_trend, data.get("consecutive_losses", {}), strong_sectors,
                                        all_players=data["players"])
        if buy_signal:
            code, st, score, reason, override = buy_signal
            do_buy(player, code, st, score, reason, ntf * sentiment_factor, market_trend, override=override)
    
    # 【低吸通道】按位置分工，只有对口角色会动，且必须赔率够、异动有余量
    try:
        _n = check_dip_buys(data, data["players"], ntf, market_trend)
        if _n:
            print(f"  🎣 本轮低吸建仓 {_n} 笔")
    except Exception as e:
        print(f"  ⚠ 低吸通道异常：{e}")

    print(f"\n💰 更新资产...")
    # 资产曲线口径：每个交易日只记一条（与前端「每日收盘记录一次」及后台收盘分支一致）。
    # 此前每次运行都 append——盘内 9 个 cron 会让曲线每日 +9 条、x 轴标签重复，日报表失真。
    today_str = cn_now().strftime("%Y-%m-%d")
    new_day = data.get("last_record_date") != today_str
    if new_day:
        data["last_record_date"] = today_str
    for player in data["players"]:
        total_value = player["cash"]
        for hold in player["holdings"]:
            if hold["code"] in all_stock_data:
                total_value += all_stock_data[hold["code"]]["price"] * hold["qty"]
        player["asset"] = total_value
        record_daily_asset(data, player, total_value, new_day)
        total_return = (total_value - INIT_CASH) / INIT_CASH * 100
        print(f"  {player['id']}: 总资产{total_value:.0f} 收益{total_return:+.2f}%")

    # 日期标签与资产快照序列等长（前端收益曲线/本月收益图的 x 轴用）。
    # 此前服务器不产标签，前端只有内嵌快照里的陈旧 ["09-22","09-23"]，
    # 同步后标签与 6+ 条资产曲线长度不匹配，x 轴错位、tooltip 全显示同一标签。
    # 对齐口径：与 players[0]（前端图表基准角色）的 assetHistory 等长；
    # 长度不匹配（新增记录/旧数据缺标签/历史按 max_len 补齐过）时按 last_update
    # 工作日倒推重建——而非今天日期重复填充，那会让整条曲线共用同一个 x 轴标签。
    align_day_labels(data)

    save_data(data)
    print(f"\n{'='*50}")
    print(f"  ✅ 交易引擎完成，数据已保存")
    print(f"{'='*50}")

if __name__ == "__main__":
    main()
