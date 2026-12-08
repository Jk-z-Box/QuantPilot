from __future__ import annotations

import copy
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import journal
from .accounts import PaperBroker, ledger, valuation
from .action_review import ActionReview
from .ai import apply_revision, review
from .ai_client import fingerprint, ready
from .ai_errors import AIError
from .chatgpt import ChatGPTConnection
from .codex_client import CodexConnection
from .contracts import settlement
from .entry_status import report as entry_report
from .execution import ExchangeBroker
from .feeds import Feeds
from .funds import AccountStreams
from .history import History
from .limits import contract_limits
from .logic import LogicEngine
from .market import FuturesMarket
from .market_streams import MarketStreams
from .models import (
    Account,
    Preferences,
    account_revision,
    defaults,
    pair_enabled,
    policy_matches,
    signal_policy,
)
from .notifications import Notifications, emit, opportunity_message
from .position_automation import loss_add_ready
from .position_review import PositionReviews
from .research import ResearchEngine
from .risk_budget import summary as risk_summary
from .risk_policy import LIMITS
from .risk_policy import migrate as migrate_risk
from .risk_policy import policy as account_policy
from .risk_policy import preset as risk_preset
from .risk_review import RiskReviews, record_change
from .rules import effective
from .signals import evaluate, required_bars


class Workspace:
    def __init__(self, store, vault, settings, market=None, feeds=None):
        self.store, self.vault, self.settings = store, vault, settings
        self.market = market or FuturesMarket(settings.market_mode == "demo")
        self.feeds = feeds or Feeds(vault, store)
        self.paper, self.exchange = PaperBroker(store), ExchangeBroker(store, vault)
        self.quotes, self.opportunities, self.frames, self.errors = {}, {}, {}, {}
        self.signal_frames = {}
        self.paper.signal_frames = self.signal_frames
        self.exchange.signal_frames = self.signal_frames
        self.lock, self.stop_event = threading.RLock(), threading.Event()
        self.quote_wake = threading.Event()
        self.quote_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="quote-fetch")
        self.streams = MarketStreams(self)
        self.market.streams = self.streams
        self.thread = None
        self.quote_thread = None
        self.last_evaluation, self.last_ai = 0, 0
        self.ai_status = "未启用"
        self.ai_error = None
        self.ai_cache = {}
        with store.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS v2_orders(id TEXT PRIMARY KEY,account_id TEXT NOT NULL,action TEXT NOT NULL,state TEXT NOT NULL,result TEXT NOT NULL,created REAL NOT NULL)"
            )
            initial = {
                "v2_watchlist": defaults(),
                "v2_preferences": Preferences().model_dump(),
                "v2_accounts": {
                    "paper-default": Account(id="paper-default", name="我的模拟账户").model_dump()
                },
                "v2_ledgers": {"paper-default": ledger(10000)},
                "v2_external": {},
                "v2_evidence": [],
                "v2_archived_accounts": {},
                "v2_sizing_migration": {},
                "v2_entry_status": {},
                "v2_display_order": [],
            }
            for key, value in initial.items():
                db.execute("INSERT OR IGNORE INTO kv VALUES (?,?)", (key, json.dumps(value)))
            prefs = {**Preferences().model_dump(), **self.store.read(db, "v2_preferences")}
            self.store.write(db, "v2_preferences", Preferences.model_validate(prefs).model_dump())
            accounts = self.store.read(db, "v2_accounts")
            legacy_action_review = prefs.get("ai_action_enabled", False)
            prefs["ai_action_enabled"] = False
            self.store.write(db, "v2_preferences", prefs)
            migrated = self.store.read(db, "v2_sizing_migration")
            for aid, account in accounts.items():
                if "leverage" in account or any("notional" in s for s in account["sizing"]):
                    migrated.setdefault(aid, copy.deepcopy(account))
                    leverage = account.pop("leverage", 1)
                    for sizing in account["sizing"]:
                        sizing.pop("notional", None)
                        sizing.setdefault("quantity", None)
                        sizing.setdefault("leverage", leverage)
                    account["auto"] = False
                account.setdefault("ai_action_enabled", legacy_action_review)
                for sizing in account["sizing"]:
                    sizing.setdefault("margin_mode", "isolated")
                if account["kind"] != "paper":
                    account["capital"] = None
            row = db.execute("SELECT value FROM kv WHERE key='v2_logic'").fetchone()
            legacy_parameters = json.loads(row[0])["current"]["parameters"] if row else {}
            if any("risk_policy" not in a for a in accounts.values()):
                db.execute(
                    "INSERT OR IGNORE INTO kv VALUES (?,?)",
                    (
                        "v2_risk_pre_v015",
                        json.dumps(
                            {"accounts": accounts, "preferences": prefs, "parameters": legacy_parameters}
                        ),
                    ),
                )
            accounts = {
                aid: Account.model_validate(migrate_risk(a, prefs["profile"], legacy_parameters)).model_dump()
                for aid, a in accounts.items()
            }
            self.store.write(db, "v2_accounts", accounts)
            self.store.write(db, "v2_sizing_migration", migrated)
        self.funds = AccountStreams(self)
        self.chatgpt = ChatGPTConnection(vault)
        self.codex = CodexConnection()
        self.research = ResearchEngine(self)
        self.logic = LogicEngine(self)
        journal.initialize(self.store)
        journal.backfill_legacy(self.store)
        self.notifications = Notifications(self)
        self.history = History(self)
        self.position_reviews = PositionReviews(self)
        self.risk_reviews = RiskReviews(self)
        self.paper.risk_reviews = self.risk_reviews
        self.exchange.risk_reviews = self.risk_reviews
        self.action_review = ActionReview(self)
        self.paper.action_review = self.action_review
        self.exchange.action_review = self.action_review

    def codex_action(self, action):
        if action == "activate":
            if not self.codex.status()["ready"]:
                raise ValueError("请先完成官方设备码授权")
            result = {"ready": True}
        else:
            if action not in ("login", "cancel", "logout"):
                raise ValueError("无效的连接操作")
            result = self.codex.call(action)
        # A new identity must never inherit enabled automated trading or AI tasks.
        with self.store.transaction() as db:
            prefs = self.store.read(db, "v2_preferences")
            if action == "activate" or prefs["ai_provider"] == "codex":
                if action == "activate":
                    prefs["ai_provider"] = "codex"
                prefs.update(
                    ai_enabled=False,
                    ai_intervene=False,
                    ai_action_enabled=False,
                    ai_data_enabled=False,
                    ai_model="",
                )
                self.store.write(db, "v2_preferences", prefs)
            accounts = self.store.read(db, "v2_accounts")
            for account in accounts.values():
                account["auto"] = False
            self.store.write(db, "v2_accounts", accounts)
            self.store.audit(db, "codex_connection_changed", {"action": action})
        self.auth_changed()
        return result

    def auth_changed(self):
        with self.store.transaction() as db:
            accounts = self.store.read(db, "v2_accounts")
            for account in accounts.values():
                account["risk_ai"]["enabled"] = False
                account["ai_action_enabled"] = False
                account["position_review_enabled"] = False
                account["strategy_recheck_enabled"] = False
                account["profit_trailing_enabled"] = False
                account["ai_take_profit_enabled"] = False
            self.store.write(db, "v2_accounts", accounts)
        if hasattr(self, "action_review"):
            self.action_review.invalidate()
        if hasattr(self, "logic"):
            self.logic.settings(
                {**self.store.get("v2_logic")["settings"], "enabled": False, "auto_optimize": False}
            )
        with self.lock:
            self.ai_cache.clear()
            self.ai_error = None
            self.last_evaluation = 0
            self.ai_status = "连接已更新，请选择模型并保存 AI 设置"
            for op in self.opportunities.values():
                op["valid"] = False
                op.pop("ai", None)
                op["blockers"] = ["AI 连接已变更，等待重新评估"]
        self.research.invalidate()

    def limits(self, instrument_id, exchange, aid=""):
        item = next((i for i in self.store.get("v2_watchlist") if i["id"] == instrument_id), None)
        if not item or exchange not in ("binance", "okx", "gate"):
            raise ValueError("请选择有效交易对及交易所")
        account = self.store.get("v2_accounts").get(aid)
        try:
            if (
                account
                and account["kind"] != "paper"
                and account["exchange"] == exchange
                and self.vault.get("v2:account:" + aid)
            ):
                client = self.exchange.client(account)
                with self.exchange.locks[aid]:
                    return contract_limits(client, exchange, item["symbol"])
            with self.market.locks[exchange]:
                return contract_limits(
                    self.market.client(exchange, settlement(item["symbol"])), exchange, item["symbol"]
                )
        except Exception:
            return {
                "max_leverage": 1,
                "verified": False,
                "note": "合约规格暂无法核验，仅允许 1 倍；请检查网络、合约是否上市及账户 API。",
            }

    def save_watchlist(self, items):
        with self.store.transaction() as db:
            old = {i["id"]: i for i in self.store.read(db, "v2_watchlist")}
            for item in items:
                item["id"] = item["id"] or secrets.token_hex(6)
            ids = [i["id"] for i in items]
            if len(ids) != len(set(ids)) or len({(i["exchange"], i["symbol"]) for i in items}) != len(items):
                raise ValueError("监测列表存在重复交易对")
            changed = {
                key
                for key, item in old.items()
                if key not in ids
                or any(
                    new["id"] == key
                    and (new["symbol"], new["exchange"]) != (item["symbol"], item["exchange"])
                    for new in items
                )
            }
            books = self.store.read(db, "v2_ledgers")
            if any(changed & set(book["positions"]) for book in books.values()):
                raise ValueError("持仓中的交易对不能删除或更换市场")
            accounts = self.store.read(db, "v2_accounts")
            if any(changed & set(a["allowed"]) for a in accounts.values() if a["kind"] != "paper"):
                raise ValueError("请先移除账户中的交易对授权")
            self.store.write(db, "v2_watchlist", items)
            self.store.audit(db, "v2_watchlist_saved", {"count": len(items)})
        with self.lock:
            for key in changed:
                for state in (self.quotes, self.opportunities, self.frames):
                    state.pop(key, None)
            self.last_evaluation = 0
        return items

    def save_display_order(self, ids):
        with self.store.transaction() as db:
            current = [i["id"] for i in self.store.read(db, "v2_watchlist")]
            if len(ids) != len(set(ids)) or set(ids) != set(current):
                raise ValueError("监测列表已变化，请刷新后重新排序")
            self.store.write(db, "v2_display_order", ids)
        return ids

    def save_account(self, account, expected_revision=None):
        with self.exchange.guard:
            guard = self.exchange.locks.setdefault(account.get("id", ""), threading.RLock())
        with guard:
            return self._save_account(account, expected_revision)

    def _save_account(self, account, expected_revision=None):
        account = Account.model_validate(account).model_dump()
        account["id"] = account["id"] or secrets.token_hex(8)
        prefs = self.store.get("v2_preferences")
        if account["ai_action_enabled"] and (not prefs["ai_model"] or not ready(prefs, self.vault)):
            raise ValueError("请先在数据与 AI 中连接 AI 并选择模型，再开启本账户交易前审核")
        if account["risk_ai"]["enabled"] and (not prefs["ai_model"] or not ready(prefs, self.vault)):
            raise ValueError("请先连接 AI 并选择模型，再启用账户额度自动管理")
        for sizing in account["sizing"]:
            if sizing["leverage"] > 1:
                limits = self.limits(sizing["instrument_id"], account["exchange"], account["id"])
                if not limits["verified"] or sizing["leverage"] > limits["max_leverage"]:
                    raise ValueError(f"{sizing['instrument_id']} 杠杆未通过交易所上限校验：{limits['note']}")
        with self.store.transaction() as db:
            accounts = self.store.read(db, "v2_accounts")
            old = accounts.get(account["id"])
            if expected_revision is not None and (not old or account_revision(old) != expected_revision):
                raise ValueError("账户设置已被其他操作修改，请重新打开设置后保存")
            if account["id"] in self.store.read(db, "v2_archived_accounts"):
                raise ValueError("账户已删除，请新建账户")
            if len(accounts) >= 20 and not old:
                raise ValueError("最多支持 20 个账户")
            watch = {i["id"]: i for i in self.store.read(db, "v2_watchlist")}
            if any(k not in watch for k in account["allowed"]) or any(
                s["instrument_id"] not in watch for s in account["sizing"]
            ):
                raise ValueError("请选择监测列表中的交易对")
            if (account["kind"] != "paper" or account["settle"] != "USDT") and any(
                watch[k]["exchange"] != account["exchange"]
                for k in set(account["allowed"]) | {s["instrument_id"] for s in account["sizing"]}
            ):
                raise ValueError("账户只能授权同一交易所的交易对")
            if any(
                settlement(watch[s["instrument_id"]]["symbol"]) != account["settle"]
                for s in account["sizing"]
            ):
                raise ValueError("交易对结算币种与此账户钱包不一致，请为该币种新建结算账户")
            if old and account["settle"] != old.get("settle", "USDT"):
                raise ValueError("现有钱包不能更改结算币种，请新建账户")
            if old and (account["kind"], account["exchange"]) != (old["kind"], old["exchange"]):
                raise ValueError("现有账户不能更换类型或交易所，请新建账户")
            if account["auto"] and account["kind"] != "paper":
                gate = self.exchange.availability(account)
                if not gate["ready"]:
                    raise ValueError(gate["reason"])
                if not account["allowed"]:
                    raise ValueError("请先授权自动交易的交易对")
            books = self.store.read(db, "v2_ledgers")
            positions = (
                books.get(account["id"], {}).get("positions", {})
                if account["kind"] == "paper"
                else self.store.read(db, "v2_managed").get(account["id"], {})
            )
            by_id = {s["instrument_id"]: s for s in account["sizing"]}
            if any(k in by_id and by_id[k]["leverage"] != p["leverage"] for k, p in positions.items()):
                raise ValueError("请先平仓，再更改该交易对杠杆")
            if any(
                k in by_id and by_id[k]["margin_mode"] != p.get("margin_mode", "isolated")
                for k, p in positions.items()
            ):
                raise ValueError("请先平仓，再更改该交易对逐仓 / 全仓模式")
            old_modes = {
                s["instrument_id"]: s.get("margin_mode", "isolated") for s in (old or {}).get("sizing", [])
            }
            if any(s["margin_mode"] != old_modes.get(k, "isolated") for k, s in by_id.items()) and (
                self.store.read(db, "v2_execution_blocks").get(account["id"])
                or db.execute(
                    "SELECT 1 FROM v2_orders WHERE account_id=? AND state IN ('sending','unknown')",
                    (account["id"],),
                ).fetchone()
            ):
                raise ValueError("账户存在待核对订单，不能更改保证金模式")
            if old and old["capital"] != account["capital"]:
                raise ValueError("修改初始资金请使用重置账户")
            if old:
                record_change(self.store, db, account, account_policy(old), "manual", "手动保存账户额度")
            accounts[account["id"]] = account
            if account["kind"] == "paper" and account["id"] not in books:
                books[account["id"]] = ledger(account["capital"], account["settle"])
            self.store.write(db, "v2_accounts", accounts)
            self.store.write(db, "v2_ledgers", books)
            self.store.audit(
                db,
                "v2_account_saved",
                {"account_id": account["id"], "kind": account["kind"], "auto": account["auto"]},
            )
        return account

    def delete_account(self, aid):
        with self.exchange.guard:
            guard = self.exchange.locks.setdefault(aid, threading.RLock())
        with guard, self.store.transaction() as db:
            accounts = self.store.read(db, "v2_accounts")
            account = accounts.get(aid)
            if not account:
                raise ValueError("账户不存在或已删除")
            if account["auto"]:
                raise ValueError("请先暂停该账户自动交易")
            books = self.store.read(db, "v2_ledgers")
            if books.get(aid, {}).get("positions") or self.store.read(db, "v2_managed").get(aid):
                raise ValueError("账户仍有持仓，请先平仓或重置模拟账户")
            if (
                self.store.read(db, "v2_execution_blocks").get(aid)
                or db.execute(
                    "SELECT 1 FROM v2_orders WHERE account_id=? AND state IN ('sending','unknown')", (aid,)
                ).fetchone()
            ):
                raise ValueError("账户存在待核对订单，不能删除")
            archives = self.store.read(db, "v2_archived_accounts")
            archives[aid] = {"account": account, "ledger": books.pop(aid, None), "deleted_at": time.time()}
            accounts.pop(aid)
            db.execute("DELETE FROM credentials WHERE name=?", ("v2:account:" + aid,))
            self.store.write(db, "v2_accounts", accounts)
            self.store.write(db, "v2_ledgers", books)
            self.store.write(db, "v2_archived_accounts", archives)
            self.store.audit(db, "v2_account_deleted", {"account_id": aid})
        with self.exchange.guard:
            self.exchange.clients = {k: v for k, v in self.exchange.clients.items() if k[0] != aid}
        return {"deleted": True, "history_preserved": True}

    def save_credentials(self, aid, credentials):
        with self.exchange.guard:
            guard = self.exchange.locks.setdefault(aid, threading.RLock())
        with guard, self.store.transaction() as db:
            account = self.store.read(db, "v2_accounts").get(aid)
            if not account or account["kind"] == "paper":
                raise ValueError("请选择有效的交易所账户")
            if account["auto"]:
                raise ValueError("请先停止该账户自动交易")
            if self.store.read(db, "v2_managed").get(aid) or self.store.read(db, "v2_execution_blocks").get(
                aid
            ):
                raise ValueError("账户仍有受管理仓位或待核对状态，请先处理再更换密钥")
            if db.execute(
                "SELECT 1 FROM v2_orders WHERE account_id=? AND state IN ('sending','unknown')", (aid,)
            ).fetchone():
                raise ValueError("账户有待核对订单，不能更换密钥")
            if account["exchange"] == "okx" and not credentials["password"]:
                raise ValueError("OKX 账户需要填写 Passphrase")
            encrypted = self.vault.fernet.encrypt(json.dumps(credentials).encode())
            db.execute("INSERT OR REPLACE INTO credentials VALUES (?,?)", ("v2:account:" + aid, encrypted))
            self.store.audit(db, "credential_saved", {"name": "v2:account:" + aid})
            # Clear clients before releasing the execution lock so an old client cannot persist.
            with self.exchange.guard:
                self.exchange.clients = {k: v for k, v in self.exchange.clients.items() if k[0] != aid}
        return {"saved": True}

    def delete_key(self, provider):
        if provider == "openai" and self.store.get("v2_preferences")["ai_provider"] == "api_key":
            prefs = self.store.get("v2_preferences")
            self.preferences(
                {
                    **prefs,
                    "ai_enabled": False,
                    "ai_intervene": False,
                    "ai_action_enabled": False,
                    "ai_data_enabled": False,
                }
            )
            self.ai_status = "未启用 · 密钥已删除"
        self.vault.delete("v2:" + ("ai:" if provider == "openai" else "feed:") + provider)
        self.feeds.cache.clear()
        self.last_evaluation = 0
        with self.lock:
            for op in self.opportunities.values():
                op["valid"] = False
                op["blockers"] = ["数据配置已变更，等待重新评估"]
            self.ai_cache.clear()

    def reset(self, aid, capital):
        with self.store.transaction() as db:
            accounts = self.store.read(db, "v2_accounts")
            a = accounts.get(aid)
            if not a or a["kind"] != "paper":
                raise ValueError("只能重置本地模拟账户")
            books = self.store.read(db, "v2_ledgers")
            generation = books[aid]["generation"] + 1
            books[aid] = {**ledger(capital, a.get("settle", "USDT")), "generation": generation}
            a["capital"], a["auto"] = capital, False
            self.store.write(db, "v2_accounts", accounts)
            self.store.write(db, "v2_ledgers", books)
            self.store.audit(db, "v2_account_reset", {"account_id": aid, "capital": capital})

    def preferences(self, prefs):
        prefs = Preferences.model_validate(prefs).model_dump()
        if prefs["ai_action_enabled"]:
            raise ValueError("交易前 AI 审核已迁移到账户设置，请按账户启用")
        if (prefs["ai_enabled"] or prefs["ai_data_enabled"]) and (
            not prefs["ai_model"] or not ready(prefs, self.vault)
        ):
            raise ValueError("请先完成所选 AI 连接并选择模型；官方登录需获准使用 ChatGPT 计划")
        with self.store.transaction() as db:
            previous = self.store.read(db, "v2_preferences")
            if any(previous[k] != prefs[k] for k in ("profile", "min_score", "ai_provider", "ai_model")):
                logic = self.store.read(db, "v2_logic")
                if logic.get("forward"):
                    logic["forward"] = None
                    self.store.write(db, "v2_logic", logic)
            self.store.write(db, "v2_preferences", prefs)
            if previous["ai_provider"] != prefs["ai_provider"]:
                accounts = self.store.read(db, "v2_accounts")
                for account in accounts.values():
                    account["auto"] = False
                self.store.write(db, "v2_accounts", accounts)
            self.store.write(db, "kill", prefs["halted"])
            if prefs["halted"]:
                accounts = self.store.read(db, "v2_accounts")
                for account in accounts.values():
                    account["auto"] = False
                self.store.write(db, "v2_accounts", accounts)
            self.store.audit(
                db, "v2_preferences_saved", {"profile": prefs["profile"], "halted": prefs["halted"]}
            )
        with self.lock:
            if previous["profile"] != prefs["profile"] or any(
                previous[k] != prefs[k]
                for k in (
                    "ai_provider",
                    "ai_enabled",
                    "ai_model",
                    "ai_intervene",
                    "evaluation_interval",
                    "ai_reaudit_threshold_pct",
                    "min_score",
                    "ai_data_enabled",
                )
            ):
                for op in self.opportunities.values():
                    op["valid"] = False
                    op["blockers"] = ["风险配置已变更，等待重新评估"]
                    op["reasons"] = []
                self.ai_cache.clear()
                self.ai_error = None
                self.ai_status = "等待复核" if prefs["ai_enabled"] else "未启用"
        if any(previous[k] != prefs[k] for k in ("ai_provider", "ai_model", "ai_data_enabled")):
            self.research.invalidate()
        self.last_evaluation = 0
        return prefs

    def scan(self, item, analyze, prefs):
        key = item["id"]
        try:
            quote = self.market.quote(item)
        except Exception:
            with self.lock:
                self.quotes[key] = {
                    "error": "行情源不可用，请检查网络、地区限制或合约是否上市",
                    "received_at": time.time(),
                }
                if key in self.opportunities:
                    self.opportunities[key]["valid"] = False
                    self.opportunities[key]["blockers"] = ["行情源不可用"]
            return
        frames, op = None, None
        if analyze:
            logic = self.logic.current()
            if hasattr(self.market, "derivatives"):
                try:
                    context = self.market.derivatives(item)
                    quote = {**context, **quote}
                    quote["open_interest"] = context.get("open_interest", quote.get("open_interest"))
                    if context.get("funding_rate") is not None:
                        quote["funding_rate"] = context["funding_rate"]
                except Exception:
                    quote["context_unavailable"] = True
            frames = {}
            for frame in ("1w", "1d", "4h", "1h"):
                try:
                    frames[frame] = self.market.candles(item, frame, closed=True)
                except Exception:
                    frames[frame] = []
            params = effective(logic["parameters"])
            frames, history_notes = self.history.supplement(
                item,
                frames,
                required_bars(params),
            )
            evidence = (
                self.feeds.evidence(item)
                if not self.market.demo
                else [
                    {
                        "category": category,
                        "status": "missing",
                        "source": "演示模式不伪造外部证据",
                        "note": "未连接真实数据服务",
                    }
                    for category in ("etf", "options", "liquidation", "macro")
                ]
            )
            if not self.market.demo:
                evidence = self.research.supplement(item, evidence)
                evidence += self.history.context(item)
            # Fetch again after slower data providers; never stamp stale quotes with receipt time.
            try:
                quote = self.market.quote(item)
            except Exception:
                quote = {**quote, "timestamp": 0}
            op = evaluate(
                item,
                frames,
                quote,
                evidence,
                prefs["profile"],
                time.time(),
                prefs["min_score"],
                logic["parameters"],
            )
            op["history"] = history_notes
            op["logic_version"] = logic["id"]
            op["demo"] = self.market.demo
            if op.get("id"):
                op["id"] += ":" + logic["id"]
            op["policy"] = signal_policy(prefs)
            if op.get("id"):
                with self.lock:
                    self.signal_frames[op["id"]] = {f: rows[-360:] for f, rows in frames.items()}
                    for expired in list(self.signal_frames)[:-100]:
                        self.signal_frames.pop(expired, None)
        with self.lock:
            current_item = next((i for i in self.store.get("v2_watchlist") if i["id"] == key), None)
            if not current_item or (item["symbol"], item["exchange"]) != (
                current_item["symbol"],
                current_item["exchange"],
            ):
                return
            self.quotes[key] = quote
            if frames is not None:
                self.frames[key] = frames
            if op:
                if self.logic.current()["id"] != logic["id"]:
                    return
                current_prefs = self.store.get("v2_preferences")
                if any(
                    current_prefs[k] != prefs[k]
                    for k in (
                        "profile",
                        "min_score",
                        "ai_provider",
                        "ai_enabled",
                        "ai_model",
                        "ai_intervene",
                        "evaluation_interval",
                        "ai_reaudit_threshold_pct",
                        "ai_data_enabled",
                    )
                ):
                    return
                cached = self.ai_cache.get(key)
                if (
                    cached
                    and cached["signal_id"] == op.get("id")
                    and time.time() - cached["at"] < min(prefs["ai_interval"], cached["revision"]["ttl"])
                ):
                    op = apply_revision(op, cached["revision"], cached["at"], prefs["ai_intervene"])
                self.opportunities[key] = op
                if op.get("valid"):
                    with self.store.transaction() as db:
                        emit(
                            db,
                            "opportunity:" + op["id"],
                            "opportunity",
                            opportunity_message(op),
                        )

    def tick(self):
        items = self.store.get("v2_watchlist")
        prefs = self.store.get("v2_preferences")
        do_analysis = time.time() - self.last_evaluation >= prefs["evaluation_interval"]
        books = self.store.get("v2_ledgers")
        held = {k for b in books.values() for k in b["positions"]}
        held.update(k for positions in self.store.get("v2_managed").values() for k in positions)
        selected = [i for i in items if i["enabled"] or i["id"] in held]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(self.scan, item, do_analysis, prefs) for item in selected]
            for future in futures:
                future.result()
        if do_analysis:
            self.last_evaluation = time.time()
        if prefs["ai_enabled"] and time.time() - self.last_ai >= prefs["ai_interval"]:
            try:
                self.review_ai(prefs)
            except ValueError:
                if self.ai_error is None:
                    self.ai_status = "AI 复核暂未完成；已有仓位保护继续运行"

    def fast_tick(self):
        stored = self.store.get_many(("v2_watchlist", "v2_ledgers", "v2_managed", "v2_preferences"))
        items, books = stored["v2_watchlist"], stored["v2_ledgers"]
        held = {k for book in books.values() for k in book["positions"]}
        held.update(k for positions in stored["v2_managed"].values() for k in positions)
        prefs = stored["v2_preferences"]
        # Fresh stream events already update the quote cache. Fetch only missing/stale prices.
        futures = [
            self.quote_pool.submit(self.scan, item, False, prefs)
            for item in items
            if (item["enabled"] or item["id"] in held) and self.streams.quote(item) is None
        ]
        for future in futures:
            future.result()
        journal.sample(self)
        self.execute()
        self.streams.changed.set()  # The shared publisher also covers fills and protection changes.
        self.position_reviews.scheduled()
        self.risk_reviews.scheduled()

    def review_ai(self, prefs=None):
        prefs = prefs or self.store.get("v2_preferences")
        if not prefs["ai_enabled"]:
            raise ValueError("AI 尚未启用")
        with self.lock:
            if time.time() - self.last_ai < 60:
                raise ValueError("AI 请求至少间隔 60 秒")
            self.last_ai = time.time()
            opportunities = copy.deepcopy(list(self.opportunities.values()))
            reviewed_ids = {op["instrument_id"]: op.get("id") for op in opportunities}
        context = fingerprint(prefs, self.vault)
        try:
            risk = []
            for index, (_aid, book) in enumerate(self.store.get("v2_ledgers").items()):
                snap = valuation(book, self.quotes, time.time())
                risk.append(
                    {
                        "account": "paper-" + str(index),
                        "equity": snap["equity"],
                        "available": snap["available"],
                        "exposure": snap["exposure"],
                        "positions": snap["positions"],
                    }
                )
            for index, snap in enumerate(self.store.get("v2_external").values()):
                risk.append(
                    {
                        "account": "exchange-" + str(index),
                        "equity": snap.get("equity"),
                        "available": snap.get("available"),
                        "positions": snap.get("positions", []),
                    }
                )
            revisions = review(prefs, self.vault, opportunities, risk=risk)
            with self.lock:
                for revision in revisions:
                    key = revision["instrument_id"]
                    if (
                        key in self.opportunities
                        and self.opportunities[key].get("id") == reviewed_ids.get(key)
                        and self.store.get("v2_preferences") == prefs
                        and context == fingerprint(prefs, self.vault)
                    ):
                        stamp = time.time()
                        self.ai_cache[key] = {
                            "revision": revision,
                            "at": stamp,
                            "signal_id": self.opportunities[key].get("id"),
                        }
                        self.opportunities[key] = apply_revision(
                            self.opportunities[key], revision, stamp, prefs["ai_intervene"]
                        )
            if self.store.get("v2_preferences") == prefs and context == fingerprint(prefs, self.vault):
                self.ai_status = "已完成风险复核"
                self.ai_error = None
            self.store.record("v2_ai_review", {"count": len(revisions)})
            with self.store.transaction() as db:
                for revision in revisions:
                    if prefs["ai_intervene"] and revision.get("action") not in (None, "hold"):
                        emit(
                            db,
                            f"ai:{self.last_ai}:{revision['instrument_id']}",
                            "ai",
                            f"QuantPilot · AI 干预建议\n{revision['instrument_id']} · {revision.get('action')}\n实际执行仍需价格及账户检查。",
                        )
        except ValueError as exc:
            error = exc if isinstance(exc, AIError) else AIError("invalid_response")
            # Ignore failures from a request whose settings were changed while in flight.
            if self.store.get("v2_preferences") == prefs:
                with self.lock:
                    self.ai_cache.clear()
                    for op in self.opportunities.values():
                        op.pop("ai", None)
                self.ai_error = {**error.public(), "checked_at": time.time()}
                self.ai_status = error.title
                self.store.record(
                    "v2_ai_review_failed", {"kind": error.kind, "http_status": error.http_status}
                )
            raise
        return {"status": self.ai_status}

    def execute(self):
        with self.lock:
            quotes, ops = copy.deepcopy(self.quotes), copy.deepcopy(self.opportunities)
        items = {i["id"]: i for i in self.store.get("v2_watchlist")}
        prefs = self.store.get("v2_preferences")
        accounts = self.store.get("v2_accounts")
        for account in accounts.values():
            aid = account["id"]
            try:
                if account["kind"] == "paper":
                    self.paper.protect(
                        account, quotes, self.position_reviews.opportunities(account, ops, quotes)
                    )
                else:
                    self.exchange.manage(
                        account, quotes, self.position_reviews.opportunities(account, ops, quotes), items
                    )
                if not account["auto"] or prefs["halted"]:
                    continue
                for key, op in ops.items():
                    if (
                        not pair_enabled(account, key)
                        or key not in items
                        or not items[key]["enabled"]
                        or not op.get("valid")
                        or op["profile"] != prefs["profile"]
                        or op.get("min_score", 80) != prefs["min_score"]
                        or not policy_matches(op, prefs)
                    ):
                        continue
                    if prefs["ai_enabled"] and (
                        not op.get("ai") or time.time() - op["ai"]["checked_at"] > prefs["ai_interval"]
                    ):
                        continue
                    try:
                        if account["kind"] == "paper":
                            book = self.store.get("v2_ledgers")[aid]
                            position = book["positions"].get(key)
                            adding = bool(position)
                            if adding:
                                sign = 1 if position["side"] == "long" else -1
                                trigger = self.position_reviews.points(account, key, position)["add_at"]
                                loss_ready = loss_add_ready(account, key, position, quotes.get(key), op)
                                if not loss_ready and (
                                    trigger is None or (quotes[key]["mid"] - trigger) * sign < 0
                                ):
                                    continue
                            result = self.paper.enter(account, op, quotes, items, prefs["profile"], adding)
                        else:
                            held = self.position_reviews.held(account).get(key)
                            if held:
                                trigger = self.position_reviews.points(account, key, held)["add_at"]
                                loss_ready = loss_add_ready(account, key, held, quotes.get(key), op)
                                if trigger is None and not loss_ready:
                                    continue
                                op = {**op, "position_add_at": trigger}
                            result = self.exchange.enter(account, op, quotes, items, prefs["profile"])
                        if result.get("status") in ("duplicate", "duplicate_or_pending"):
                            self.errors[aid] = (
                                "本账户已执行过当前信号，或同一订单正在核对；等待新的已收盘 K 线信号，不重复开仓。"
                            )
                        else:
                            self.errors.pop(aid, None)
                            entry_report(
                                self,
                                aid,
                                op,
                                result.get("status", "unknown"),
                                "请以本账户成交记录及保护单状态为准",
                                "add" if (adding if account["kind"] == "paper" else bool(held)) else "open",
                            )
                    except ValueError as exc:
                        rejection = {
                            "reason": str(exc),
                            "budget": getattr(exc, "details", None),
                            "signal": {
                                k: op.get(k)
                                for k in (
                                    "id",
                                    "symbol",
                                    "direction",
                                    "score",
                                    "logic_version",
                                    "evaluated_at",
                                    "plan",
                                    "blockers",
                                )
                            },
                        }
                        with self.store.transaction() as db:
                            last = db.execute(
                                "SELECT detail FROM v2_trade_events WHERE account_id=? AND instrument_id=? AND action='rejected' ORDER BY id DESC LIMIT 1",
                                (aid, key),
                            ).fetchone()
                            if not last or json.loads(last[0]) != rejection:
                                journal.event(db, aid, key, "rejected", rejection)
                        self.errors[aid] = str(exc)
                        entry_report(
                            self,
                            aid,
                            op,
                            "pending" if str(exc).startswith("等待") else "blocked",
                            str(exc),
                            "add" if (adding if account["kind"] == "paper" else bool(held)) else "open",
                        )
            except Exception:
                self.errors[aid] = "账户执行暂停，请检查数据与审计记录"

    def state(self):
        now = time.time()
        with self.lock:
            quotes, ops = copy.deepcopy(self.quotes), copy.deepcopy(self.opportunities)
        for key, op in ops.items():
            q = quotes.get(key, {})
            if (
                op.get("expires_at", 0) <= now
                or q.get("error")
                or not -5 <= now - q.get("timestamp", 0) <= 15
            ):
                op["valid"] = False
                if "行情或机会已过期" not in op["blockers"]:
                    op["blockers"].append("行情或机会已过期")
        prefs = self.store.get("v2_preferences")
        books, external = self.store.get("v2_ledgers"), self.store.get("v2_external")
        accounts = []
        risk_records = self.store.get("v2_risk_reviews")
        instruments = {i["id"]: i for i in self.store.get("v2_watchlist")}
        for a in self.store.get("v2_accounts").values():
            summary = (
                valuation(books[a["id"]], quotes, now)
                if a["kind"] == "paper"
                else self.funds.display(a, external.get(a["id"], {}))
            )
            for position in summary.get("positions", []):
                key = position.get("instrument_id") or next(
                    (
                        i["id"]
                        for i in self.store.get("v2_watchlist")
                        if i["exchange"] == a["exchange"] and i["symbol"] == position.get("symbol")
                    ),
                    None,
                )
                held = self.position_reviews.held(a).get(key)
                position["instrument_id"] = key
                position["planned_points"] = (
                    self.position_reviews.points(a, key, held)
                    if held
                    else {
                        "stop": None,
                        "targets": [],
                        "add_at": None,
                        "reduce_at": None,
                        "review_status": "未计划",
                    }
                )
            try:
                book = (
                    books[a["id"]]
                    if a["kind"] == "paper"
                    else self.exchange.risk_book(
                        a, external.get(a["id"], {}), instruments, validate_buffers=False
                    )
                )
                budgets = risk_summary(a, book, valuation(book, quotes, now), quotes, instruments)
            except (ValueError, KeyError, TypeError):
                budgets = {"valuation_valid": False, "message": "资金、持仓或待成交订单尚未完整核验"}
            accounts.append(
                {
                    **a,
                    "revision": account_revision(a),
                    "summary": summary,
                    "execution": self.exchange.availability(a),
                    "credential_saved": bool(self.vault.get("v2:account:" + a["id"])),
                    "last_error": self.errors.get(a["id"]),
                    "position_review": self.position_reviews.state(a),
                    "risk_budget": budgets,
                    "risk_review": risk_records.get(a["id"], {}),
                }
            )
        with self.store.connect() as db:
            orders = [
                {**dict(r), "result": json.loads(r["result"])}
                for r in db.execute(
                    "SELECT * FROM v2_orders WHERE created>=? OR state IN ('sending','unknown','protected') ORDER BY created DESC LIMIT 100",
                    (self.logic.history_scope(db)["started_at"],),
                )
            ]
            changes = [
                {**dict(r), "changes": json.loads(r["changes"])}
                for r in db.execute("SELECT * FROM v2_position_changes ORDER BY id DESC LIMIT 30")
            ]
        return {
            "history_scope": self.logic.history_scope(),
            "position_changes": changes,
            "version": "0.17.0",
            "now": now,
            "demo": self.market.demo,
            "watchlist": self.store.get("v2_watchlist"),
            "display_order": self.store.get("v2_display_order"),
            "preferences": prefs,
            "quotes": quotes,
            "opportunities": ops,
            "accounts": accounts,
            "risk_schema": {
                "limits": LIMITS,
                "presets": {k: risk_preset(k) for k in ("conservative", "balanced", "aggressive")},
            },
            "orders": orders,
            "archived_accounts": {
                k: v["account"]["name"] for k, v in self.store.get("v2_archived_accounts").items()
            },
            "ai_status": self.ai_status,
            "ai_error": copy.deepcopy(self.ai_error),
            "source_diagnostics": getattr(self.feeds, "diagnostics", {}),
            "ai_data_status": self.store.get("v2_ai_data_status"),
            "ai_data_evidence": self.research.observations(),
            "last_evaluation": self.last_evaluation,
            "providers": {name: bool(self.vault.get("v2:feed:" + name)) for name in ("coinglass", "finnhub")},
            "chatgpt": self.chatgpt.status(),
            "codex": self.codex.status(),
            "notifications": self.notifications.state(),
            "action_reviews": self.action_review.state(),
            "history": self.history.state(),
            "ai_key_saved": bool(self.vault.get("v2:ai:openai")),
        }

    def start(self):
        with self.store.transaction() as db:
            accounts = self.store.read(db, "v2_accounts")
            for account in accounts.values():
                account["auto"] = False
            self.store.write(db, "v2_accounts", accounts)
            self.store.audit(db, "v2_startup", {"all_accounts_paused": True})

        def loop():
            while not self.stop_event.is_set():
                try:
                    self.tick()
                except Exception:
                    self.ai_status = "监测任务异常，自动开仓等待数据恢复"
                self.stop_event.wait(5)

        def fast_loop():
            while not self.stop_event.is_set():
                try:
                    self.fast_tick()
                except Exception:
                    self.errors["system"] = "行情或账户执行异常，等待重新核对"
                self.quote_wake.wait(3)
                self.quote_wake.clear()
                self.stop_event.wait(0.1)

        self.quote_thread = threading.Thread(target=fast_loop, name="quote-protection", daemon=True)
        self.quote_thread.start()
        self.thread = threading.Thread(target=loop, name="mission-control", daemon=True)
        self.thread.start()
        self.streams.start()
        self.funds.start()

        def publish_loop():
            while not self.stop_event.is_set():
                self.streams.changed.wait(1)
                self.streams.changed.clear()
                if self.stop_event.is_set():
                    break
                try:
                    self.funds.publish()
                except Exception:
                    self.errors["stream"] = "估值推送暂不可用，正在重新同步"
                self.stop_event.wait(0.05)

        threading.Thread(target=publish_loop, name="realtime-valuation", daemon=True).start()
        self.research.start()
        self.notifications.start()

        def logic_loop():
            while not self.stop_event.wait(15):
                try:
                    self.logic.scheduled()
                except Exception:
                    self.store.record("logic_scheduler_failed", {})

        threading.Thread(target=logic_loop, name="logic-scheduler", daemon=True).start()

    def stop(self):
        self.stop_event.set()
        self.quote_pool.shutdown(wait=False, cancel_futures=True)
        self.quote_wake.set()
        self.streams.changed.set()
        self.streams.stop()
        self.funds.stop()
        self.action_review.pool.shutdown(wait=False, cancel_futures=True)
        self.position_reviews.pool.shutdown(wait=False, cancel_futures=True)
        self.risk_reviews.pool.shutdown(wait=False, cancel_futures=True)
        self.history.pool.shutdown(wait=False, cancel_futures=True)
        if self.research.thread:
            self.research.thread.join(timeout=3)
        if self.thread:
            self.thread.join(timeout=25)
        if self.quote_thread:
            self.quote_thread.join(timeout=25)
