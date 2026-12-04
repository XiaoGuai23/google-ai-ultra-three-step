import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import multiline_ultra as mu

BASE = "g1.30gb"
GMAIL = "g1.workspace_addon"
ULTRA = "g1.ai.pro"


def phase(micros, period="P1M"):
    return {"micros": str(micros), "period": period, "cycles": 1, "formatted": str(micros)}


def offer(product, offer_id, token, phases):
    return {"product": product, "id": offer_id, "token": token, "phases": phases}


def purchase(products, token, when=100):
    return {
        "products": list(products),
        "purchaseToken": token,
        "purchaseTime": when,
        "purchaseState": 1,
    }


def state_for(stage, products, token):
    state = mu.StateStore.empty()
    state.update({
        "last_stage": stage,
        "products": list(products),
        "latest_token": token,
        "offer_tokens": {BASE: "base-offer", GMAIL: "gmail-offer", ULTRA: "ultra-offer"},
    })
    return state


def build_message(stage, offers, state):
    try:
        return mu.build_launch_message(stage, offers, state)
    except (TypeError, mu.OfferSelectionError) as exc:
        raise AssertionError("build_launch_message rejected the fixed Plan A input: %s" % exc) from exc


class FakeBridge:
    def __init__(self, offers):
        self.offers = list(offers)
        self.stages = []
        self.queries = []

    def query(self, products):
        self.queries.append(list(products))
        return list(self.offers)

    def launch(self, message):
        self.stages.append(message["stage"])
        return {"code": 0, "message": ""}

    def verify(self):
        if not self.stages:
            return []
        shapes = {
            mu.STAGE_INITIAL: ([BASE, GMAIL], "p0"),
            mu.STAGE_ADD_ULTRA: ([BASE, ULTRA], "p1"),
            mu.STAGE_STRIP_BASE: ([ULTRA], "p2"),
        }
        products, token = shapes[self.stages[-1]]
        return [purchase(products, token, 100 + len(self.stages))]


class FakeDevice:
    MODULE_REMOTE = "/data/local/tmp/module_910.apk"

    def __init__(self):
        self.default_installs = 0
        self.pushes = []

    def ensure_module_apk(self):
        self.default_installs += 1

    def sh(self, *args, **kwargs):
        self.pushes.append((args, kwargs))
        return ""


class PlanATests(unittest.TestCase):
    def setUp(self):
        self.offers = [
            offer(BASE, "regular", "base-regular", [phase(13000)]),
            offer(GMAIL, "regular", "gmail-regular", [phase(29000)]),
            offer(ULTRA, "regular", "ultra-regular", [phase(3200000)]),
        ]

    def test_initial_builds_30gb_and_gmail_order(self):
        message = build_message(mu.STAGE_INITIAL, self.offers, mu.StateStore.empty())
        self.assertEqual(message["oldToken"], "")
        self.assertEqual(message["items"], [
            {"product": BASE, "offerToken": "base-regular", "keep": False},
            {"product": GMAIL, "offerToken": "gmail-regular", "keep": False},
        ])
        self.assertEqual(message["expectedProducts"], [BASE, GMAIL])

    def test_add_ultra_keeps_30gb_and_replaces_gmail(self):
        state = state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0")
        message = build_message(mu.STAGE_ADD_ULTRA, self.offers, state)
        self.assertEqual(message["oldToken"], "p0")
        self.assertEqual(message["items"], [
            {"product": BASE, "offerToken": "base-offer", "keep": True},
            {"product": ULTRA, "offerToken": "ultra-regular", "keep": False,
             "replaceFrom": GMAIL, "replacementMode": 3},
        ])
        self.assertNotIn("replacementMode", message)

    def test_strip_base_and_auto_leave_only_ultra(self):
        state = state_for(mu.STAGE_ADD_ULTRA, [BASE, ULTRA], "p1")
        message = build_message(mu.STAGE_STRIP_BASE, self.offers, state)
        self.assertEqual(message["oldToken"], "p1")
        # Ultra 已在订阅里，只能 KEEP_EXISTING 保留，不能再买一次（否则「您已经拥有此内容」）
        self.assertEqual(message["items"], [
            {"product": ULTRA, "offerToken": "ultra-offer", "keep": True},
        ])
        self.assertNotIn("replacementMode", message)
        self.assertEqual(message["expectedProducts"], [ULTRA])
        self.assertEqual(
            mu.auto_stages(),
            [mu.STAGE_INITIAL, mu.STAGE_ADD_ULTRA, mu.STAGE_STRIP_BASE],
        )

    def test_invalid_resume_state_stops_before_query(self):
        bridge = FakeBridge(self.offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            store.save(state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0"))
            try:
                controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            except TypeError as exc:
                self.fail("StageController must use the fixed Plan A signature: %s" % exc)
            with self.assertRaises(mu.StateError):
                controller.run(mu.STAGE_STRIP_BASE)
            self.assertEqual(bridge.queries, [])
            self.assertEqual(bridge.stages, [])

    def test_purchase_must_be_new_and_exact_shape(self):
        combined = purchase([BASE, ULTRA], "p1", 200)
        ultra_only = purchase([ULTRA], "p2", 300)
        existing_initial = purchase([BASE, GMAIL], "existing", 100)
        self.assertIsNone(mu.select_stage_purchase([combined], {ULTRA}, "p0"))
        self.assertIsNone(mu.select_stage_purchase(
            [existing_initial], {BASE, GMAIL}, {"existing"},
        ))
        self.assertEqual(
            mu.select_stage_purchase([combined, ultra_only], {ULTRA}, "p1")["purchaseToken"],
            "p2",
        )
        deferred = getattr(mu, "select_deferred_strip_purchase", None)
        self.assertIsNotNone(deferred, "deferred strip-base must accept a confirmed plan change")
        # 30GB 停续（基础项已换成 Ultra）才算第 3 步生效；只挂在组合里不算
        stopped = dict(purchase([ULTRA, BASE], "p1", 200))
        stopped["renewals"] = {ULTRA: True, BASE: False}
        self.assertEqual(deferred([stopped], "p1")["purchaseToken"], "p1")
        self.assertIsNone(deferred([combined], "p1"))
        self.assertEqual(deferred([ultra_only], "p1")["purchaseToken"], "p2")

    def test_library_json_maps_products_and_purchased_state(self):
        parser = getattr(mu, "library_row_to_purchase", None)
        self.assertIsNotNone(parser, "library JSON parser must exist")
        raw = json.dumps({
            "productIds": [BASE, ULTRA],
            "purchaseToken": "db-token",
            "purchaseTime": 123456,
            "purchaseState": 0,
            "orderId": "SOP.test",
        })
        self.assertEqual(parser(raw), {
            "products": [BASE, ULTRA],
            "purchaseToken": "db-token",
            "purchaseTime": 123456,
            "purchaseState": 1,
            "orderId": "SOP.test",
        })

    def _wal_snapshot(self, tmp):
        """模拟 Play 的真实状态：新订单只写进 -wal，主库还没 checkpoint。"""
        live = Path(tmp) / "live"
        live.mkdir()
        db = live / "library.db"
        con = sqlite3.connect(str(db))
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("create table ownership(doc_id text, inapp_purchase_data text)")
        con.commit()
        con.execute("insert into ownership values (?,?)", (
            "subs:com.google.android.apps.subscriptions.red:g1.30gb",
            json.dumps({
                "productIds": [BASE, GMAIL],
                "purchaseToken": "wal-token",
                "purchaseTime": 999,
                "purchaseState": 0,
                "orderId": "SOP.wal",
            }),
        ))
        con.commit()
        snapshot = Path(tmp) / "snapshot"
        snapshot.mkdir()
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(db) + suffix)
            if source.exists():
                shutil.copy2(str(source), str(snapshot / ("library.db" + suffix)))
        con.close()
        return snapshot / "library.db"

    def test_library_snapshot_replays_wal_instead_of_missing_new_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._wal_snapshot(tmp)
            rows = mu.read_library_purchases(db)
            self.assertEqual([row["purchaseToken"] for row in rows], ["wal-token"])
            self.assertEqual(rows[0]["products"], [BASE, GMAIL])

    def test_library_snapshot_digest_changes_after_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._wal_snapshot(tmp)
            first = mu.snapshot_digest(db)
            con = sqlite3.connect(str(db))
            con.execute("PRAGMA wal_checkpoint(FULL)")
            con.close()
            self.assertNotEqual(first, mu.snapshot_digest(db))

    def test_adopt_rebuilds_state_from_existing_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(None, store, lambda _message: True)
            adopted = controller._adopt_rows(
                [purchase([BASE, GMAIL], "p0", 100)], mu.STAGE_INITIAL, "", fetch_tokens=False,
            )
            self.assertEqual(adopted["purchaseToken"], "p0")
            state = store.load()
            self.assertEqual(state["last_stage"], mu.STAGE_INITIAL)
            self.assertEqual(state["products"], [BASE, GMAIL])
            # 补录之后第二步的前置条件成立，可以直接续跑
            message = build_message(mu.STAGE_ADD_ULTRA, self.offers, state)
            self.assertEqual(message["oldToken"], "p0")

    def test_adopt_rejects_order_that_does_not_match_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(None, store, lambda _message: True)
            with self.assertRaises(mu.StateError):
                controller._adopt_rows(
                    [purchase([BASE, ULTRA], "p1", 100)], mu.STAGE_INITIAL, "", fetch_tokens=False,
                )
            self.assertFalse((Path(tmp) / "state.json").exists())

    def test_run_tells_operator_to_adopt_instead_of_paying_twice(self):
        bridge = FakeBridge(self.offers)
        bridge.verify = lambda: [purchase([BASE, GMAIL], "p0", 100)]
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            with self.assertRaises(mu.StateError) as caught:
                controller.run(mu.STAGE_INITIAL)
            self.assertIn("补录", str(caught.exception))
            self.assertEqual(bridge.stages, [])
            self.assertFalse((Path(tmp) / "state.json").exists())

    def test_deferred_strip_accepts_in_place_rewrite_to_ultra_only(self):
        rewritten = purchase([ULTRA], "p1", 200)      # 同一订阅原地改写，token 不变
        self.assertEqual(
            mu.select_deferred_strip_purchase([rewritten], "p1")["purchaseToken"], "p1",
        )
        self.assertIsNone(
            mu.select_deferred_strip_purchase([purchase([BASE, GMAIL], "p1", 200)], "p1"),
        )

    def test_strip_success_when_ultra_becomes_base_with_new_token(self):
        """真实形态：新 token，productIds=[g1.ai.pro,g1.30gb]，30GB 已停续。"""
        row = dict(purchase([ULTRA, BASE], "p-new", 300))
        row["renewals"] = {ULTRA: True, BASE: False}
        self.assertTrue(mu.is_strip_completed(row))
        self.assertEqual(
            mu.select_deferred_strip_purchase([row], "p-old")["purchaseToken"], "p-new",
        )
        # 30GB 还在续费时（第 2 步刚完成、或收银台没真正生效）不能算成功
        still_renewing = dict(purchase([ULTRA, BASE], "p-new", 300))
        still_renewing["renewals"] = {ULTRA: True, BASE: True}
        self.assertFalse(mu.is_strip_completed(still_renewing))
        self.assertIsNone(mu.select_deferred_strip_purchase([still_renewing], "p-old"))

    def test_adopt_strip_base_accepts_pending_removal_shape(self):
        row = dict(purchase([ULTRA, BASE], "p-new", 300))
        row["renewals"] = {ULTRA: True, BASE: False}
        self.assertEqual(
            mu.pick_adopt_purchase([row], mu.STAGE_STRIP_BASE)["purchaseToken"], "p-new",
        )
        self.assertIsNone(
            mu.pick_adopt_purchase([purchase([BASE, ULTRA], "p1", 200)], mu.STAGE_STRIP_BASE),
        )

    def test_duplicate_initial_is_blocked_before_launch(self):
        rows = [purchase([BASE, GMAIL], "p0", 100)]
        with self.assertRaises(mu.StateError):
            mu.block_duplicate_initial(mu.STAGE_INITIAL, mu.StateStore.empty(), rows)
        # 状态里已经有 initial（重跑场景）时不拦，交给正常回查逻辑
        mu.block_duplicate_initial(
            mu.STAGE_INITIAL, state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0"), rows,
        )
        # 后面阶段的校验不受影响
        mu.block_duplicate_initial(mu.STAGE_ADD_ULTRA, mu.StateStore.empty(), rows)

    def test_saved_offer_token_falls_back_to_live_offer(self):
        state = state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0")
        state["offer_tokens"] = {}
        message = build_message(mu.STAGE_ADD_ULTRA, self.offers, state)
        self.assertEqual(message["items"][0]["offerToken"], "base-regular")
        self.assertEqual(message["items"][1]["offerToken"], "ultra-regular")

    def test_frida_event_arriving_before_wait_is_not_lost(self):
        bridge = mu.FridaBridge(timeout=0)
        bridge._on_message({"type": "send", "payload": {"ev": "ready"}}, None)
        try:
            payload = bridge._wait("ready")
        except mu.StateError as exc:
            self.fail("an event received before _wait must not time out: %s" % exc)
        self.assertEqual(payload["ev"], "ready")

    def test_controller_runs_three_stages_and_saves_latest_token(self):
        bridge = FakeBridge(self.offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            try:
                controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            except TypeError as exc:
                self.fail("StageController must use the fixed Plan A signature: %s" % exc)
            controller.run_auto()
            self.assertEqual(
                bridge.stages,
                [mu.STAGE_INITIAL, mu.STAGE_ADD_ULTRA, mu.STAGE_STRIP_BASE],
            )
            state = store.load()
            self.assertEqual(state["latest_token"], "p2")
            self.assertEqual(state["products"], [ULTRA])
            self.assertEqual(len(state["history"]), 3)

    def test_billing_module_requires_local_apk_and_pushes_it(self):
        device = FakeDevice()
        with self.assertRaises(mu.StateError):
            mu.ensure_billing_module(device, device.MODULE_REMOTE, "")
        self.assertEqual(device.default_installs, 0)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "module_910.apk"
            source.write_bytes(b"apk")
            mu.ensure_billing_module(device, device.MODULE_REMOTE, str(source))
            self.assertEqual(device.pushes, [
                (("push", str(source), device.MODULE_REMOTE), {"timeout": 120, "check": True}),
            ])
        with self.assertRaises(mu.StateError):
            mu.ensure_billing_module(device, device.MODULE_REMOTE, "missing.apk")

    def test_manual_confirm_covers_all_plan_a_stages(self):
        expected = {
            mu.STAGE_INITIAL: ("今日应付", "后续总价"),
            mu.STAGE_ADD_ULTRA: ("保留 30GB", "替换 Gmail", "Ultra 立即生效", "首次合单扣款日期"),
            mu.STAGE_STRIP_BASE: ("移除 30GB", "只保留 Ultra"),
        }
        for stage, phrases in expected.items():
            with self.subTest(stage=stage):
                message = {"stage": stage, "items": []}
                output = io.StringIO()
                with patch("builtins.input", return_value="n"):
                    with redirect_stdout(output):
                        confirmed = mu.manual_confirm(message)
                self.assertFalse(confirmed)
                for phrase in phrases:
                    self.assertIn(phrase, output.getvalue())
                self.assertNotIn("每项 $0 试用", output.getvalue())


if __name__ == "__main__":
    unittest.main()
