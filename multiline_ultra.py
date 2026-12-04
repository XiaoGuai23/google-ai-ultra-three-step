#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan A：30GB + Gmail Add On → 30GB + AI Ultra → AI Ultra。

只构造 Billing 9.1.0 结算参数并拉起 Play 收银台，不自动点击购买。
"""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

STAGE_INITIAL = "initial"
STAGE_ADD_ULTRA = "add-ultra"
STAGE_STRIP_BASE = "strip-base"
STAGE_AUTO = "auto"
STAGE_INSPECT = "inspect"
STAGE_ADOPT = "adopt"

BASE_SKU = "g1.30gb"
GMAIL_SKU = "g1.workspace_addon"
ULTRA_SKU = "g1.ai.pro"
WITHOUT_PRORATION = 3
DEFAULT_STATE_PATH = "multiline-ultra-report/plan-a-state.json"
DEFAULT_BILLING_MODULE = "/data/local/tmp/module_910.apk"
DEFAULT_BILLING_MODULE_SOURCE = str(
    Path(__file__).resolve().parent / "modules" / "module_910.apk"
)

PROJECT_DIR = Path(__file__).resolve().parent
REPORT_DIR = PROJECT_DIR / "multiline-ultra-report"
# library.db 单独放一个目录，-wal/-shm 必须和它同名放在一起才能回放
SNAPSHOT_DIR = REPORT_DIR / "library-live"
LIBRARY_DB = "/data/data/com.android.vending/databases/library.db"
REMOTE_SNAPSHOT_DIR = "/data/local/tmp/plan_a_library_snapshot"


class OfferSelectionError(ValueError):
    """没有满足当前阶段条件的 Offer。"""


class StateError(RuntimeError):
    """订单状态或设备流程不满足继续执行的条件。"""


class UserAborted(RuntimeError):
    """用户没有确认收银台结果。"""


def _micros(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def select_regular_offer(offers, product_id):
    """选择单阶段普通付费月付 Offer。"""
    for row in offers:
        if row.get("product") != product_id or not row.get("token"):
            continue
        phases = row.get("phases")
        if not isinstance(phases, list) or len(phases) != 1:
            continue
        recurring = phases[0]
        if recurring.get("period") == "P1M" and (_micros(recurring.get("micros")) or 0) > 0:
            return row
    raise OfferSelectionError("%s 没有单阶段普通付费 P1M Offer" % product_id)


class StateStore:
    """保存连续换购所需的最新 purchaseToken 和各商品 Offer token。"""

    VERSION = 1

    def __init__(self, path):
        self.path = Path(path)

    @staticmethod
    def empty():
        return {
            "version": StateStore.VERSION,
            "latest_token": "",
            "products": [],
            "offer_tokens": {},
            "last_stage": "",
            "history": [],
        }

    def load(self):
        if not self.path.exists():
            return self.empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError("无法读取订单状态：%s" % exc) from exc
        valid = (
            isinstance(data, dict)
            and data.get("version") == self.VERSION
            and isinstance(data.get("latest_token"), str)
            and isinstance(data.get("products"), list)
            and isinstance(data.get("offer_tokens"), dict)
            and isinstance(data.get("last_stage"), str)
            and isinstance(data.get("history"), list)
        )
        if not valid:
            raise StateError("订单状态格式异常；请备份状态文件后从 initial 重新执行")
        return data

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def record(self, purchase, offer_tokens, stage):
        token = purchase.get("purchaseToken") if purchase else ""
        if not token:
            raise StateError("缺少最新 purchaseToken，停止后续阶段")
        state = self.load()
        state["latest_token"] = token
        state["products"] = list(purchase.get("products") or [])
        merged = dict(state.get("offer_tokens") or {})
        merged.update({key: value for key, value in offer_tokens.items() if value})
        state["offer_tokens"] = merged
        state["last_stage"] = stage
        state["history"].append({
            "stage": stage,
            "purchaseToken": token,
            "products": state["products"],
            "purchaseTime": purchase.get("purchaseTime", 0),
        })
        state["history"] = state["history"][-20:]
        self.save(state)
        return state


def build_launch_message(stage, offers, state):
    """生成固定 Plan A 阶段的 Frida launch 消息。"""
    saved_tokens = state.get("offer_tokens") or {}
    old_token = "" if stage == STAGE_INITIAL else state.get("latest_token") or ""
    if stage != STAGE_INITIAL and not old_token:
        raise StateError("没有上一阶段的 purchaseToken；请先完成前一阶段")

    if stage == STAGE_INITIAL:
        items = [
            {"product": BASE_SKU, "offerToken": select_regular_offer(offers, BASE_SKU)["token"], "keep": False},
            {"product": GMAIL_SKU, "offerToken": select_regular_offer(offers, GMAIL_SKU)["token"], "keep": False},
        ]
    elif stage == STAGE_ADD_ULTRA:
        # 30GB 是 KEEP_EXISTING 保留项，收银台不校验它的 offerToken
        base_token = resolve_offer_token(offers, saved_tokens, BASE_SKU, required=False)
        items = [
            {"product": BASE_SKU, "offerToken": base_token, "keep": True},
            {
                "product": ULTRA_SKU,
                "offerToken": select_regular_offer(offers, ULTRA_SKU)["token"],
                "keep": False,
                "replaceFrom": GMAIL_SKU,
                "replacementMode": WITHOUT_PRORATION,
            },
        ]
    elif stage == STAGE_STRIP_BASE:
        # Ultra 已在订阅里，不能再「买」一次；用 KEEP_EXISTING 只保留 Ultra，其余项被移除
        ultra_token = resolve_offer_token(offers, saved_tokens, ULTRA_SKU, required=False)
        items = [{"product": ULTRA_SKU, "offerToken": ultra_token, "keep": True}]
    else:
        raise ValueError("不支持的下单阶段：%s" % stage)

    message = {
        "action": "launch",
        "stage": stage,
        "oldToken": old_token,
        "items": items,
        "expectedProducts": [row["product"] for row in items],
    }
    return message


FRIDA_JS = r'''// Plan A：Billing 9.1.0 Item 级替换，不自动确认购买。
var dexLoader = null, ctxRef = null, clientRef = null;
var pdMap = {}, replacementParamsClass = null, billingReady = false, pending = [];
var KEEP_EXISTING = 6;
function L(value) { Java.classFactory.loader = value; }
function S(value) { send(value); }

function getActivity() {
  L(null);
  try {
    var AT = Java.use("android.app.ActivityThread");
    var Activity = Java.use("android.app.Activity");
    var activities = AT.currentActivityThread().mActivities.value;
    var iterator = activities.values().iterator();
    while (iterator.hasNext()) {
      var record = iterator.next();
      var field = record.getClass().getDeclaredField("activity");
      field.setAccessible(true);
      var activity = Java.cast(field.get(record), Activity);
      if (!activity.isFinishing() && !activity.isDestroyed()) return activity;
    }
  } catch (e) { S({ev: "error", where: "getActivity", message: String(e)}); }
  return null;
}

function queryProducts(products) {
  L(dexLoader);
  var Product = Java.use("com.android.billingclient.api.QueryProductDetailsParams$Product");
  var Params = Java.use("com.android.billingclient.api.QueryProductDetailsParams");
  var Listener = Java.use("com.android.billingclient.api.ProductDetailsResponseListener");
  var callback = Java.registerClass({
    name: "pa.Q" + Date.now(), implements: [Listener], methods: {
      onProductDetailsResponse: function(result, detailsOrResult, maybeList) {
        try {
          L(dexLoader);
          var list = maybeList || (detailsOrResult && detailsOrResult.getProductDetailsList
            ? detailsOrResult.getProductDetailsList() : detailsOrResult);
          var code = result.getResponseCode();
          if (code !== 0) {
            S({ev: "error", where: "queryProducts", code: code,
               message: String(result.getDebugMessage() || "")});
            return;
          }
          var PD = Java.use("com.android.billingclient.api.ProductDetails");
          var Offer = Java.use("com.android.billingclient.api.ProductDetails$SubscriptionOfferDetails");
          var Phase = Java.use("com.android.billingclient.api.ProductDetails$PricingPhase");
          var rows = [];
          pdMap = {};
          for (var i = 0; list && i < list.size(); i++) {
            var pd = Java.cast(list.get(i), PD);
            var productId = String(pd.getProductId());
            pdMap[productId] = pd;
            var offers = pd.getSubscriptionOfferDetails();
            if (!offers) continue;
            for (var j = 0; j < offers.size(); j++) {
              var offer = Java.cast(offers.get(j), Offer);
              var phaseList = offer.getPricingPhases().getPricingPhaseList();
              var phases = [];
              for (var k = 0; k < phaseList.size(); k++) {
                var phase = Java.cast(phaseList.get(k), Phase);
                phases.push({
                  micros: String(phase.getPriceAmountMicros()),
                  period: String(phase.getBillingPeriod()),
                  cycles: phase.getBillingCycleCount(),
                  formatted: String(phase.getFormattedPrice())
                });
              }
              rows.push({
                product: productId,
                id: String(offer.getOfferId()),
                token: String(offer.getOfferToken()),
                title: String(pd.getTitle()),
                phases: phases
              });
            }
          }
          S({ev: "offers", rows: rows});
        } catch (e) { S({ev: "error", where: "onProductDetails", message: String(e)}); }
      }
    }
  });
  var requested = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < products.length; i++) {
    requested.add(Product.newBuilder().setProductId(products[i]).setProductType("subs").build());
  }
  clientRef.queryProductDetailsAsync(Params.newBuilder().setProductList(requested).build(), callback.$new());
}

function launch(message) {
  S({ev: "launch_stage", detail: "begin"});
  L(dexLoader);
  if (!replacementParamsClass) throw new Error("Plan A 需要 Billing 9.1.0 Item 级替换 API");
  var PDP = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams");
  var BFP = Java.use("com.android.billingclient.api.BillingFlowParams");
  var list = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < message.items.length; i++) {
    var item = message.items[i];
    var pd = pdMap[item.product];
    if (!pd) throw new Error("ProductDetails 未加载：" + item.product);
    var builder = PDP.newBuilder().setProductDetails(pd);
    if (item.keep) {
      var kept = replacementParamsClass.newBuilder()
        .setOldProductId(item.product).setReplacementMode(KEEP_EXISTING).build();
      builder = builder.setSubscriptionProductReplacementParams(kept);
    } else {
      if (!item.offerToken) throw new Error("缺少 offerToken：" + item.product);
      builder = builder.setOfferToken(item.offerToken);
      if (item.replaceFrom) {
        var replacement = replacementParamsClass.newBuilder()
          .setOldProductId(item.replaceFrom).setReplacementMode(item.replacementMode).build();
        builder = builder.setSubscriptionProductReplacementParams(replacement);
      }
    }
    list.add(builder.build());
  }
  var flow = BFP.newBuilder().setProductDetailsParamsList(list);
  if (message.oldToken) {
    var SUP = Java.use("com.android.billingclient.api.BillingFlowParams$SubscriptionUpdateParams");
    var update = SUP.newBuilder().setOldPurchaseToken(message.oldToken);
    if (message.replacementMode) update = update.setSubscriptionReplacementMode(message.replacementMode);
    flow = flow.setSubscriptionUpdateParams(update.build());
  }
  S({ev: "launch_stage", detail: "params_built", items: message.items.length});
  var params = flow.build();
  var activity = getActivity();
  if (!activity) { S({ev: "error", where: "launch", message: "没有可用 Activity"}); return; }
  L(null);
  var Handler = Java.use("android.os.Handler"), Looper = Java.use("android.os.Looper");
  var Runnable = Java.use("java.lang.Runnable");
  var runner = Java.registerClass({
    name: "pa.R" + Date.now(), implements: [Runnable], methods: {
      run: function() {
        try {
          L(dexLoader);
          var Activity = Java.use("android.app.Activity");
          var result = clientRef.launchBillingFlow(Java.cast(activity, Activity), params);
          S({ev: "launched", stage: message.stage, code: result.getResponseCode(),
             message: String(result.getDebugMessage() || "")});
        } catch (e) { S({ev: "error", where: "launchBillingFlow", message: String(e)}); }
      }
    }
  });
  Handler.$new(Looper.getMainLooper()).post(runner.$new());
}

function queryPurchases() {
  L(dexLoader);
  var Params = Java.use("com.android.billingclient.api.QueryPurchasesParams");
  var Listener = Java.use("com.android.billingclient.api.PurchasesResponseListener");
  var callback = Java.registerClass({
    name: "pa.P" + Date.now(), implements: [Listener], methods: {
      onQueryPurchasesResponse: function(result, list) {
        try {
          var rows = [];
          var Purchase = Java.use("com.android.billingclient.api.Purchase");
          for (var i = 0; list && i < list.size(); i++) {
            var purchase = Java.cast(list.get(i), Purchase);
            var source = purchase.getProducts(), products = [];
            for (var j = 0; j < source.size(); j++) products.push(String(source.get(j)));
            var orderId = "";
            try { orderId = String(purchase.getOrderId() || ""); } catch (_) {}
            rows.push({
              products: products,
              purchaseToken: String(purchase.getPurchaseToken()),
              purchaseTime: Number(String(purchase.getPurchaseTime())),
              purchaseState: purchase.getPurchaseState(),
              acknowledged: purchase.isAcknowledged(),
              orderId: orderId
            });
          }
          S({ev: "purchases", code: result.getResponseCode(), rows: rows});
        } catch (e) { S({ev: "error", where: "queryPurchases", message: String(e)}); }
      }
    }
  });
  clientRef.queryPurchasesAsync(Params.newBuilder().setProductType("subs").build(), callback.$new());
}

function handle(message) {
  try {
    if (message.action === "query") queryProducts(message.products || []);
    else if (message.action === "launch") launch(message);
    else if (message.action === "verify") queryPurchases();
  } catch (e) { S({ev: "error", where: String(message.action || "command"), message: String(e)}); }
}

function commandHandler(message) {
  if (!billingReady) pending.push(message);
  else handle(message);
  recv("command", commandHandler);
}
recv("command", commandHandler);

function boot() {
  Java.perform(function() {
    try {
      L(null);
      ctxRef = Java.use("android.app.ActivityThread").currentApplication().getApplicationContext();
      var Dex = Java.use("dalvik.system.DexClassLoader");
      dexLoader = Dex.$new("/data/local/tmp/module_910.apk",
        ctxRef.getCodeCacheDir().getAbsolutePath(), null, ctxRef.getClassLoader());
      L(dexLoader);
      var BillingClient = Java.use("com.android.billingclient.api.BillingClient");
      var PurchaseListener = Java.use("com.android.billingclient.api.PurchasesUpdatedListener");
      var listener = Java.registerClass({
        name: "pa.L" + Date.now(), implements: [PurchaseListener], methods: {
          onPurchasesUpdated: function(result, purchases) {
            S({ev: "purchase_cb", code: result.getResponseCode(),
               message: String(result.getDebugMessage() || "")});
          }
        }
      });
      var builder = BillingClient.newBuilder(ctxRef).setListener(listener.$new());
      try {
        var Pending = Java.use("com.android.billingclient.api.PendingPurchasesParams");
        builder.enablePendingPurchases(Pending.newBuilder().enableOneTimeProducts().build());
      } catch (_) {
        try { builder.enablePendingPurchases(); } catch (_) {}
      }
      clientRef = builder.build();
      try {
        replacementParamsClass = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams$SubscriptionProductReplacementParams");
      } catch (_) { replacementParamsClass = null; }
      var StateListener = Java.use("com.android.billingclient.api.BillingClientStateListener");
      var stateListener = Java.registerClass({
        name: "pa.S" + Date.now(), implements: [StateListener], methods: {
          onBillingSetupFinished: function(result) {
            var code = result.getResponseCode();
            if (code !== 0) {
              S({ev: "error", where: "billingSetup", code: code,
                 message: String(result.getDebugMessage() || "")});
              return;
            }
            if (!replacementParamsClass) {
              S({ev: "error", where: "billingSetup", message: "未找到 Billing 9.1.0 Item 级替换 API"});
              return;
            }
            billingReady = true;
            S({ev: "ready"});
            for (var i = 0; i < pending.length; i++) handle(pending[i]);
            pending = [];
          },
          onBillingServiceDisconnected: function() { billingReady = false; S({ev: "disconnected"}); }
        }
      });
      clientRef.startConnection(stateListener.$new());
    } catch (e) { S({ev: "error", where: "boot", message: String(e)}); }
  });
}

var tries = 0;
var timer = setInterval(function() {
  try {
    L(null);
    var app = Java.use("android.app.ActivityThread").currentApplication();
    tries++;
    if (app || tries > 10) { clearInterval(timer); boot(); }
  } catch (_) {
    tries++;
    if (tries > 10) { clearInterval(timer); boot(); }
  }
}, 400);
setInterval(function() {}, 1000);
'''


def auto_stages():
    return [STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE]


def can_advance(launched, purchase):
    return bool(
        launched and launched.get("code") == 0 and purchase and purchase.get("purchaseToken")
    )


def select_stage_purchase(purchases, expected_products, previous_tokens=(), allow_reused_token=False):
    expected = set(expected_products)
    if isinstance(previous_tokens, str):
        previous_tokens = {previous_tokens}
    else:
        previous_tokens = set(previous_tokens)
    candidates = []
    for row in purchases:
        if row.get("purchaseState", 1) != 1:
            continue
        token = row.get("purchaseToken") or ""
        if not token:
            continue
        if token in previous_tokens and not allow_reused_token:
            continue
        if expected == set(row.get("products") or []):
            candidates.append(row)
    if not candidates:
        return None
    return max(candidates, key=lambda row: int(row.get("purchaseTime") or 0))


def select_deferred_strip_purchase(purchases, previous_token):
    """第 3 步成功判据：仅 Ultra，或基础项已变成 Ultra（30GB 到期移除）。

    Play 在第 3 步常给出**新的** purchaseToken，但 productIds 仍是
    ["g1.ai.pro","g1.30gb"]（30GB 用到周期结束才消失），只把 30GB 的
    续费置 0、把基础项换成 Ultra。旧判据只认「只剩 Ultra」或「原 token
    原地改写」，因此会把成功当失败。
    """
    immediate = select_stage_purchase(purchases, {ULTRA_SKU}, previous_token)
    if immediate:
        return immediate
    candidates = [row for row in purchases if is_strip_completed(row)]
    if not candidates:
        return None
    # 优先本轮改写出来的新 token，其次同一 token 原地改写（到期生效的情况）
    fresh = [
        row for row in candidates
        if (row.get("purchaseToken") or "") != previous_token
    ]
    return max(fresh or candidates, key=lambda row: int(row.get("purchaseTime") or 0))


def _as_product_list(value):
    if isinstance(value, str):
        return [item for item in value.replace(" ", ",").split(",") if item]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item]
    if isinstance(value, dict):
        return [str(item) for item in value.keys()]
    return []


def library_row_to_purchase(raw):
    """解析 library.db 的 inapp_purchase_data（purchaseState 0 = 已购买）。"""
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(data, dict):
        return None
    token = data.get("purchaseToken") or data.get("token") or ""
    products = _as_product_list(
        data.get("productIds") or data.get("productId") or data.get("products")
    )
    if not token or not products:
        return None
    state = data.get("purchaseState", 0)
    if state is None or state is True or str(state).lower() in ("0", "purchased", "active"):
        state = 0
    return {
        "products": products,
        "purchaseToken": str(token),
        "purchaseTime": data.get("purchaseTime", 0),
        "purchaseState": 1 if state == 0 else 0,
        "orderId": data.get("orderId", ""),
    }


def snapshot_digest(db_path):
    """快照指纹：用来判断两次回查之间 Play 有没有真的把新订单写盘。"""
    digest = hashlib.sha1()
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(db_path) + suffix)
        if path.is_file():
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def library_snapshot(device, snapshot_dir=None):
    """把 library.db 连同 -wal/-shm 一起取回本机。

    Play 新订单刚落地时常常还只在 -wal 里，主库没有 checkpoint；
    只 cp library.db 会拿到旧快照，于是六次回查全部「查不到新订单」。
    """
    snapshot_dir = Path(snapshot_dir) if snapshot_dir else SNAPSHOT_DIR
    script = (
        "rm -rf {d}; mkdir -p {d}; "
        "cp -f {src} {d}/library.db; "
        "[ -f {src}-wal ] && cp -f {src}-wal {d}/library.db-wal; "
        "[ -f {src}-shm ] && cp -f {src}-shm {d}/library.db-shm; "
        "chmod 666 {d}/* 2>/dev/null; "
        "ls {d}"
    ).format(d=REMOTE_SNAPSHOT_DIR, src=LIBRARY_DB)
    listing = device.sh("shell", script) or ""
    if "library.db" not in listing:
        raise StateError(
            "设备上取不到 Play 订阅库：%s（需要 root，且 Play 商店已登录目标账号）" % LIBRARY_DB
        )
    if snapshot_dir.exists():
        shutil.rmtree(str(snapshot_dir), ignore_errors=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    # 逐个文件 pull：adb 对「远端目录 → 不存在/已存在的本地目录」处理不一致
    present = set(listing.split())
    for name in ("library.db", "library.db-wal", "library.db-shm"):
        if name not in present:
            continue
        device.sh(
            "pull", "%s/%s" % (REMOTE_SNAPSHOT_DIR, name),
            str(snapshot_dir / name), check=True,
        )
    db_path = snapshot_dir / "library.db"
    if not db_path.is_file():
        raise StateError("adb pull 没有取回 library.db；请检查设备连接后重试")
    return db_path, snapshot_digest(db_path)


def read_library_purchases(db_path):
    """在临时目录里连同 -wal 一起打开快照，读 g1.* 订阅订单。

    额外补一份 sku 级续费状态（renewals）：第 3 步之后 Play 往往仍把
    「Ultra + 30GB」留在 productIds 里，只把 30GB 的 subs_auto_renewing 置 0，
    要靠这个才能判定「30GB 已进入到期移除」= 第 3 步成功。
    """
    db_path = Path(db_path)
    if not db_path.is_file():
        return []
    temp_dir = Path(tempfile.mkdtemp(prefix="plan-a-lib-"))
    try:
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(db_path) + suffix)
            if source.is_file():
                shutil.copy2(str(source), str(temp_dir / ("library.db" + suffix)))
        con = sqlite3.connect(str(temp_dir / "library.db"))
        try:
            raw_rows = con.execute(
                "select inapp_purchase_data from ownership "
                "where doc_id like '%g1.%' "
                "and inapp_purchase_data is not null and inapp_purchase_data != ''"
            ).fetchall()
            renew_flags = {}
            try:
                for doc_id, renew in con.execute(
                    "select doc_id, subs_auto_renewing from ownership "
                    "where doc_id like 'subs:%g1.%'"
                ):
                    if renew is None:
                        continue
                    renew_flags[str(doc_id).rsplit(":", 1)[-1]] = bool(int(renew))
            except sqlite3.Error:
                renew_flags = {}
        finally:
            con.close()
    finally:
        shutil.rmtree(str(temp_dir), ignore_errors=True)
    rows = []
    for (raw,) in raw_rows:
        row = library_row_to_purchase(raw)
        if not row:
            continue
        row["renewals"] = {
            sku: renew_flags[sku] for sku in row["products"] if sku in renew_flags
        }
        rows.append(row)
    return rows


def query_library_purchases(device, snapshot_dir=None):
    """直接读取 Play library.db，避开 Frida Purchase 回调的类加载/超时问题。"""
    db_path, _digest = library_snapshot(device, snapshot_dir)
    return read_library_purchases(db_path)


ADOPT_STAGES = {
    STAGE_INITIAL: {BASE_SKU, GMAIL_SKU},
    STAGE_ADD_ULTRA: {BASE_SKU, ULTRA_SKU},
    STAGE_STRIP_BASE: {ULTRA_SKU},
}


def is_strip_completed(row):
    """第 3 步是否已经生效。

    三种形态都算成功：
      1. 只剩 g1.ai.pro；
      2. 还是组合，但基础项（productIds 第一项）已经变成 g1.ai.pro；
      3. 2 的基础上 30GB 的 subs_auto_renewing = 0（到期移除）。
    第 2 步结束时基础项一定是 g1.30gb，所以 2/3 不会误判。
    """
    products = list(row.get("products") or [])
    if row.get("purchaseState", 1) != 1 or not products:
        return False
    if set(products) == {ULTRA_SKU}:
        return True
    if products[0] != ULTRA_SKU:
        return False
    renewals = row.get("renewals") or {}
    if BASE_SKU in renewals:
        return renewals[BASE_SKU] is False
    return True


def pick_adopt_purchase(purchases, stage, token=""):
    """从订阅库里挑一条该阶段已完成形态的活跃订单，用于补录状态。"""
    if stage == STAGE_STRIP_BASE:
        rows = [
            row for row in purchases
            if is_strip_completed(row) and (not token or row.get("purchaseToken") == token)
        ]
        if not rows:
            return None
        return max(rows, key=lambda row: int(row.get("purchaseTime") or 0))
    expected = ADOPT_STAGES.get(stage)
    if not expected:
        raise StateError("不支持补录的阶段：%s" % stage)
    rows = [
        row for row in purchases
        if row.get("purchaseState", 1) == 1
        and set(row.get("products") or []) == expected
        and (not token or row.get("purchaseToken") == token)
    ]
    if not rows:
        return None
    return max(rows, key=lambda row: int(row.get("purchaseTime") or 0))


def block_duplicate_initial(stage, state, purchases):
    """状态是空的、库里却已经有 30GB+Gmail：绝不能再下一单，先补录。"""
    if stage != STAGE_INITIAL or state.get("last_stage"):
        return
    already = pick_adopt_purchase(purchases, STAGE_INITIAL)
    if not already:
        return
    raise StateError(
        "订阅库里已经有 %s 的订单（token %s…），状态文件却是空的；"
        "先跑「04b_补录已买订单」把订单补进状态，不要重复下单" % (
            ",".join(already.get("products") or []),
            (already.get("purchaseToken") or "")[:12],
        )
    )


def collect_offer_tokens(offers):
    tokens = {}
    for sku in (BASE_SKU, GMAIL_SKU, ULTRA_SKU):
        try:
            tokens[sku] = select_regular_offer(offers, sku)["token"]
        except OfferSelectionError:
            continue
    return tokens


def resolve_offer_token(offers, saved_tokens, product_id, required=True):
    """状态文件里有就用状态里的，没有就现查 Offer；「保留」项本来不校验 token。"""
    token = (saved_tokens or {}).get(product_id) or ""
    if token:
        return token
    try:
        return select_regular_offer(offers, product_id)["token"]
    except OfferSelectionError:
        if required:
            raise
        return ""


def products_for_query(stage):
    if stage == STAGE_INITIAL:
        return [BASE_SKU, GMAIL_SKU]
    if stage == STAGE_ADD_ULTRA:
        return [BASE_SKU, ULTRA_SKU]
    if stage == STAGE_STRIP_BASE:
        return [ULTRA_SKU]
    return [BASE_SKU, GMAIL_SKU, ULTRA_SKU]


def validate_stage_state(stage, state):
    prerequisites = {
        STAGE_ADD_ULTRA: (STAGE_INITIAL, {BASE_SKU, GMAIL_SKU}),
        STAGE_STRIP_BASE: (STAGE_ADD_ULTRA, {BASE_SKU, ULTRA_SKU}),
    }
    if stage not in prerequisites:
        return
    previous_stage, expected_products = prerequisites[stage]
    if state.get("last_stage") != previous_stage or set(state.get("products") or []) != expected_products:
        raise StateError(
            "状态与 %s 不匹配；请先完成 %s 并回查商品 %s" % (
                stage, previous_stage, sorted(expected_products),
            )
        )


class StageController:
    def __init__(self, bridge, store, confirm, verify_retries=1, retry_delay=0):
        self.bridge = bridge
        self.store = store
        self.confirm = confirm
        self.verify_retries = max(1, verify_retries)
        self.retry_delay = max(0, retry_delay)

    def run(self, stage):
        state = self.store.load()
        validate_stage_state(stage, state)
        if stage == STAGE_INITIAL and state.get("last_stage"):
            print(
                "   [!] 状态里已经是 %s；再拉一次收银台通常会被「您已经拥有此内容」挡住，"
                "要接着走就改跑 05" % state.get("last_stage"), flush=True,
            )
        before = self.bridge.verify()
        block_duplicate_initial(stage, state, before)
        offers = self.bridge.query(products_for_query(stage))
        message = build_launch_message(stage, offers, state)
        previous_tokens = {
            row.get("purchaseToken") for row in before if row.get("purchaseToken")
        }
        previous_tokens.add(message["oldToken"])
        if stage == STAGE_STRIP_BASE:
            done = select_deferred_strip_purchase(before, message["oldToken"])
            if done:
                print(
                    "   [db] 第 3 步已经生效：基础项=%s，续费=%s；不再拉起收银台"
                    % (describe_base(done), describe_renewals(done)), flush=True,
                )
                self.store.record(
                    done,
                    {row["product"]: row["offerToken"] for row in message["items"]},
                    stage,
                )
                return done
        launched = self.bridge.launch(message)
        if launched.get("code") != 0:
            raise StateError("拉起收银台失败：%s" % launched.get("message", launched))
        if not self.confirm(message):
            raise UserAborted("未确认购买，流程停止")

        purchase = None
        last_rows = list(before)
        digests = []
        for attempt in range(self.verify_retries):
            print(
                "   [host] 正在回查订单（%d/%d）订单 %d 条 ..."
                % (attempt + 1, self.verify_retries, len(last_rows)),
                flush=True,
            )
            last_rows = self.bridge.verify()
            digest = getattr(self.bridge, "last_digest", "")
            if digest:
                digests.append(digest)
            if stage == STAGE_STRIP_BASE:
                purchase = select_deferred_strip_purchase(last_rows, message["oldToken"])
            else:
                # 第 2 步若原地改写订阅（token 不变），也得以商品组合判定成功
                purchase = select_stage_purchase(
                    last_rows, message["expectedProducts"], previous_tokens,
                    allow_reused_token=(stage == STAGE_ADD_ULTRA),
                )
            if purchase:
                break
            if attempt + 1 >= self.verify_retries:
                break
            if len(digests) >= 2 and len(set(digests[-2:])) == 1:
                print("   [!] library.db 快照没有变化：Play 还没把新订单写盘，继续等 ...", flush=True)
            time.sleep(self.retry_delay)

        if not can_advance(launched, purchase):
            print("\n   [db] 当前 Play 订阅库里的 g1.* 订单：", flush=True)
            print_purchases(last_rows)
            expected = sorted(message["expectedProducts"])
            reused = select_stage_purchase(last_rows, message["expectedProducts"], ())
            if reused:
                raise StateError(
                    "订单 %s 已经在订阅库里（token %s…），只是没写进状态文件 %s；"
                    "请跑「04b 补录已买订单」，不要再下一次单" % (
                        ",".join(expected), (reused.get("purchaseToken") or "")[:12],
                        self.store.path.name,
                    )
                )
            for row in last_rows:
                if is_strip_completed(row):
                    raise StateError(
                        "30GB 已经进入到期移除（基础项=%s，续费=%s），这单不需要再拉收银台；"
                        "到 Play 订阅页确认「下次付款只含 Ultra」即可" % (
                            describe_base(row), describe_renewals(row),
                        )
                    )
            raise StateError(
                "没有回查到本阶段商品完全匹配的新订单（期望 %s；若基础项已是 g1.ai.pro，"
                "说明 30GB 只是到期移除、属正常）；不继续下一阶段。"
                "若是刚付款，Play 可能还没同步，稍后用 04b 补录即可" % ",".join(expected)
            )

        offer_tokens = {row["product"]: row["offerToken"] for row in message["items"]}
        self.store.record(purchase, offer_tokens, stage)
        return purchase

    def adopt(self, stage=STAGE_INITIAL, token=""):
        """订单已经付掉、但状态文件没写上时，用订阅库里的真实订单补状态，不重复下单。"""
        purchases = self.bridge.verify()
        return self._adopt_rows(purchases, stage, token, fetch_tokens=True)

    def _adopt_rows(self, purchases, stage, token, fetch_tokens):
        purchase = pick_adopt_purchase(purchases, stage, token)
        if not purchase:
            print("\n   [db] 当前 Play 订阅库里的 g1.* 订单：", flush=True)
            print_purchases(purchases)
            raise StateError(
                "订阅库里没有商品为 %s 的活跃订单，补录不成；别为此再付一次款"
                % ",".join(sorted(ADOPT_STAGES[stage]))
            )
        tokens = {}
        if fetch_tokens:
            try:
                tokens = collect_offer_tokens(self.bridge.query(products_for_query(STAGE_INSPECT)))
            except (OfferSelectionError, StateError) as exc:
                print("   [!] 取不到 Offer token（%s）；只补订单，下一步会自己再查" % exc, flush=True)
        self.store.record(purchase, tokens, stage)
        return purchase

    def run_auto(self):
        return [self.run(stage) for stage in auto_stages()]


def adopt_offline(db_path, store, stage=STAGE_INITIAL, token=""):
    """完全不碰设备：用本机已有的 library.db 快照补录（快照必须带 -wal）。"""
    purchases = read_library_purchases(db_path)
    if not purchases:
        raise StateError("本机快照 %s 里没有 g1.* 订单；先连设备回查一次，或检查路径" % db_path)
    controller = StageController(None, store, lambda _message: True)
    return controller._adopt_rows(purchases, stage, token, fetch_tokens=False)


def ensure_billing_module(device_module, remote_path, local_source):
    """Billing 9.1.0 必须从明确的本地 APK 推送，禁止回退旧版。"""
    if not local_source:
        raise StateError("必须提供 Billing 9.1.0 本地 APK")
    source = Path(local_source)
    if not source.is_file():
        raise StateError("Billing 模块本地文件不存在：%s" % source)
    device_module.sh("push", str(source), remote_path, timeout=120, check=True)


class FridaBridge:
    def __init__(self, timeout=90, frida_port=27042, billing_module=DEFAULT_BILLING_MODULE,
                 billing_module_source=DEFAULT_BILLING_MODULE_SOURCE):
        self.timeout = timeout
        self.frida_port = frida_port
        self.billing_module = billing_module
        self.billing_module_source = billing_module_source
        self.events = {}
        self.payloads = {}
        self.session = None
        self.script = None
        self.device = None
        self.last_digest = ""

    def __enter__(self):
        import frida
        import plan_a_device as device

        self.device = device
        device.ADB = device.find_adb()
        device.pick_device()
        device.ensure_root()
        device.ensure_network()
        device.stop_frida_server()
        device.ensure_vending()
        pid = device.launch_app()
        if not pid:
            raise StateError("Google One 进程启动失败")
        try:
            device.ensure_frida_server(self.frida_port)
            ensure_billing_module(device, self.billing_module, self.billing_module_source)
            device.sh("forward", "tcp:%d" % self.frida_port, "tcp:%d" % self.frida_port)
            remote = frida.get_device_manager().add_remote_device("127.0.0.1:%d" % self.frida_port)
            self.session = remote.attach(pid)
            source = FRIDA_JS.replace(DEFAULT_BILLING_MODULE, self.billing_module)
            self.script = self.session.create_script(source)
            self.script.on("message", self._on_message)
            self.script.load()
            self._wait("ready")
            return self
        except Exception:
            device.stop_frida_server()
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        if self.script:
            try:
                self.script.unload()
            except Exception:
                pass
        if self.session:
            try:
                self.session.detach()
            except Exception:
                pass
        if self.device:
            try:
                self.device.stop_frida_server()
            except Exception:
                pass

    def _on_message(self, message, _data):
        if message.get("type") != "send":
            payload = {"ev": "error", "where": "frida", "message": str(message)}
        else:
            payload = message.get("payload") or {}
        event = payload.get("ev", "")
        if not event:
            return
        if event == "launch_stage":
            print("   [launch] %s" % payload, flush=True)
        self.payloads[event] = payload
        if event in self.events:
            self.events[event].set()
        if event == "error":
            for waiter in self.events.values():
                waiter.set()

    def _wait(self, event):
        if event not in self.payloads and "error" not in self.payloads:
            waiter = self.events.setdefault(event, threading.Event())
            if not waiter.wait(self.timeout):
                raise StateError("等待 Frida 事件超时：%s" % event)
        if "error" in self.payloads:
            error = self.payloads.pop("error")
            raise StateError("%s：%s" % (error.get("where", "Frida"), error.get("message", error)))
        return self.payloads.get(event) or {}

    def query(self, products):
        print("   [host] query %s" % products, flush=True)
        self.events.setdefault("offers", threading.Event()).clear()
        self.payloads.pop("offers", None)
        self.payloads.pop("error", None)
        self.script.post({"type": "command", "action": "query", "products": products})
        rows = list(self._wait("offers").get("rows") or [])
        print("   [host] offers=%d" % len(rows), flush=True)
        return rows

    def launch(self, message):
        print("   [host] launch %s" % message.get("stage"), flush=True)
        self.events.setdefault("launched", threading.Event()).clear()
        self.payloads.pop("launched", None)
        self.payloads.pop("error", None)
        self.script.post({"type": "command", **message})
        return self._wait("launched")

    def verify(self):
        if not self.device:
            raise StateError("设备连接尚未建立")
        db_path, digest = library_snapshot(self.device)
        self.last_digest = digest
        return read_library_purchases(db_path)


def print_offers(rows):
    for row in rows:
        phases = " → ".join(
            "%s/%s" % (phase.get("formatted"), phase.get("period"))
            for phase in row.get("phases", [])
        )
        print("%s | %s | %s\n    TOKEN=%s" % (
            row.get("product"), row.get("id"), phases, row.get("token"),
        ))


def describe_base(row):
    products = row.get("products") or []
    return products[0] if products else "?"


def describe_renewals(row):
    renewals = row.get("renewals") or {}
    if not renewals:
        return "未知"
    return "、".join(
        "%s %s" % (sku, "续费中" if value else "已停续")
        for sku, value in renewals.items()
    )


def print_purchases(rows):
    if not rows:
        print("没有查询到活跃订阅。")
    for row in sorted(rows, key=lambda item: int(item.get("purchaseTime") or 0), reverse=True):
        token = row.get("purchaseToken") or ""
        products = row.get("products") or []
        # productIds 的第一项就是基础项，决定了会员等级
        print("products=%s%s | token=%s… | time=%s | state=%s | 续费=%s" % (
            ",".join(products),
            "（基础项 %s）" % products[0] if products else "",
            token[:12], row.get("purchaseTime"), row.get("purchaseState"),
            describe_renewals(row),
        ))


def _ensure_console_line_input():
    """恢复 Windows 控制台行输入/回显并关闭快速编辑，避免点击窗口冻结或吞掉回车。"""
    if os.name != "nt":
        return
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        if not handle or handle == ctypes.c_void_p(-1).value:
            return
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            return
        # ENABLE_PROCESSED_INPUT(0x1) | ENABLE_LINE_INPUT(0x2) | ENABLE_ECHO_INPUT(0x4) | ENABLE_EXTENDED_FLAGS(0x80)
        # 清除 ENABLE_QUICK_EDIT_MODE(0x40)
        desired = (mode.value | 0x0001 | 0x0002 | 0x0004 | 0x0080) & ~0x0040
        if desired != mode.value:
            kernel32.SetConsoleMode(ctypes.c_void_p(handle), desired)
    except Exception:
        pass


def manual_confirm(message):
    print("\n阶段：%s" % message["stage"])
    for row in message["items"]:
        print("  %s %s" % ("[保留]" if row["keep"] else "[新增/替换]", row["product"]))
    if message["stage"] == STAGE_INITIAL:
        print("第 1 步：请核对 30GB 与 Gmail Add On 的今日应付、各自优惠和后续总价。")
    elif message["stage"] == STAGE_ADD_ULTRA:
        print("第 2 步：请核对保留 30GB、替换 Gmail Add On 为 Ultra，以及 Ultra 立即生效、今日合计、首次合单扣款日期与后续总价。")
    elif message["stage"] == STAGE_STRIP_BASE:
        print("第 3 步：请核对移除 30GB 后只保留 Ultra，以及今日合计、后续价格和生效日期。完成后到 Play 订阅页核对下次付款仅 Ultra；当前周期可能仍显示组合方案。")
    else:
        raise StateError("未知确认阶段：%s" % message["stage"])
    print("脚本不会点击订阅。完成购买且结果正确后，输入 y 回查；其他输入均停止。", flush=True)
    _ensure_console_line_input()
    try:
        sys.stdout.flush()
        return input("确认回查？[y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Plan A：30GB+Gmail → 30GB+AI Ultra → AI Ultra（手动确认）"
    )
    parser.add_argument("--stage", default=STAGE_INSPECT,
                        choices=[STAGE_INSPECT, STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE,
                                 STAGE_AUTO, STAGE_ADOPT])
    parser.add_argument("--state", default=DEFAULT_STATE_PATH, help="本地订单状态 JSON")
    parser.add_argument("--timeout", type=int, default=90, help="每个 Frida 事件的等待秒数")
    parser.add_argument("--frida-port", type=int, default=27042, help="本机转发后的 Frida 端口")
    parser.add_argument("--billing-module", default=DEFAULT_BILLING_MODULE,
                        help="设备上的 Billing 9.1.0 模块路径")
    parser.add_argument("--billing-module-source", default=DEFAULT_BILLING_MODULE_SOURCE,
                        help="本地 Billing 9.1.0 APK")
    parser.add_argument("--verify-retries", type=int, default=6, help="付款后回查订单的次数")
    parser.add_argument("--retry-delay", type=int, default=5, help="两次回查之间的等待秒数")
    parser.add_argument("--adopt-stage", default=STAGE_INITIAL,
                        choices=[STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE],
                        help="--stage adopt 时，把已买订单补录成哪一阶段的状态")
    parser.add_argument("--adopt-token", default="", help="指定要补录的 purchaseToken 前缀（可选）")
    parser.add_argument("--offline", action="store_true",
                        help="补录时不连设备，只读本机 library.db 快照")
    parser.add_argument("--db", default="", help="本机 library.db 快照路径（配合 --offline）")
    return parser.parse_args(argv)


def default_snapshot_path():
    """优先用新快照目录，其次兼容旧的 library-live.db 单文件。"""
    for candidate in (SNAPSHOT_DIR / "library.db", REPORT_DIR / "library-live.db"):
        if candidate.is_file():
            return candidate
    return SNAPSHOT_DIR / "library.db"


def configure_console():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    _ensure_console_line_input()


def run_adopt(args, store):
    stage = args.adopt_stage
    if args.offline:
        db_path = Path(args.db) if args.db else default_snapshot_path()
        print("   [db] 离线补录，快照：%s" % db_path, flush=True)
        purchase = adopt_offline(db_path, store, stage, args.adopt_token)
    else:
        with FridaBridge(timeout=args.timeout, frida_port=args.frida_port,
                         billing_module=args.billing_module,
                         billing_module_source=args.billing_module_source) as bridge:
            purchase = StageController(bridge, store, manual_confirm).adopt(
                stage, args.adopt_token,
            )
    print("已补录阶段 %s：%s | token=%s…" % (
        stage, ",".join(purchase.get("products") or []),
        (purchase.get("purchaseToken") or "")[:12],
    ))
    print("状态文件：%s" % store.path.resolve())
    return 0


def main(argv=None):
    configure_console()
    args = parse_args(argv)
    store = StateStore(args.state)
    try:
        if args.stage == STAGE_ADOPT:
            return run_adopt(args, store)
        with FridaBridge(timeout=args.timeout, frida_port=args.frida_port,
                         billing_module=args.billing_module,
                         billing_module_source=args.billing_module_source) as bridge:
            if args.stage == STAGE_INSPECT:
                print("=== ProductDetails / Offers ===")
                print_offers(bridge.query(products_for_query(STAGE_INSPECT)))
                print("\n=== Purchases ===")
                print_purchases(bridge.verify())
                return 0
            controller = StageController(
                bridge, store, manual_confirm,
                verify_retries=args.verify_retries, retry_delay=args.retry_delay,
            )
            if args.stage == STAGE_AUTO:
                controller.run_auto()
            else:
                controller.run(args.stage)
            print("本阶段已回查并保存。状态文件：%s" % store.path.resolve())
            return 0
    except UserAborted as exc:
        print("已停止：%s" % exc)
        return 2
    except (OfferSelectionError, StateError, RuntimeError) as exc:
        print("错误：%s" % exc)
        return 1
    except KeyboardInterrupt:
        print("用户中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
