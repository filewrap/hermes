"""Offline contracts. No provider, API key, saved settings, or Telegram client required."""
import copy
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace as NS
from unittest.mock import patch

from agent.subagents.run_grants import (
    GrantError, Route, RunGrant, bind_run, granted_tool_schema, guard_request,
    provider_slot, resolve_scoped, scope_of,
)


AUDIT = Route("audit", "alpha", "model-a", "https://a.invalid/v1")
DOCS = Route("docs", "beta", "model-b", "https://b.invalid/v1")
ALT = Route("peer", "alpha", "model-c", "https://a.invalid/v1")


def grant(n=50, d=2, auth=lambda _: True, expiry=None, provider_limits=None):
    return RunGrant((AUDIT, DOCS, ALT), max_tasks=n, max_depth=d,
                    expires_in=expiry, authorize_route=auth, provider_limits=provider_limits)


def worker(sc):
    r = sc.route
    return NS(_delegate_run_scope=sc, _delegate_depth=sc.depth,
              _delegate_role="orchestrator" if sc.aliases else "leaf",
              provider=r.provider, model=r.model, base_url=r.base_url, api_mode="chat_completions")


def task(alias, **more):
    return dict(goal="Review the document headings", run_route=alias, **more)


class TestRunGrants(unittest.TestCase):
    def test_exact_scope_and_cleanup(self):
        a, b, g = NS(), NS(), grant()
        with bind_run(a, g) as s:
            self.assertIsNone(scope_of(b))
            sub = s.child(task("audit", child_routes=["docs"]))
            self.assertEqual(sub.child(task("docs")).run_id, s.run_id)
            with self.assertRaises(GrantError):
                sub.child(task("peer"))
            with self.assertRaises(GrantError):
                sub.child(task("docs", child_routes=["docs"]))
            with self.assertRaises(GrantError):
                with bind_run(a, grant()):
                    pass
        self.assertIsNone(scope_of(a))
        with self.assertRaises(GrantError):
            guard_request(worker(sub), {})
        with self.assertRaises(GrantError):
            with bind_run(b, g):
                pass

    def test_inputs_are_not_authority(self):
        with bind_run(NS(), grant()) as s:
            for item in [task("unknown"), {"goal": "review"}, task("audit", child_routes="docs"),
                         task("audit", child_routes=["external"]), task("docs", provider="alpha"),
                         task("docs", base_url="https://bad.invalid"), task("docs", model="other"),
                         task("docs", option="elsewhere"), task("docs", fallback_providers=[])]:
                with self.subTest(item=item), self.assertRaises(GrantError):
                    s.child(item)
        for bad in (0, -1, True, "2"):
            with self.assertRaises(GrantError):
                grant(n=bad)
        for addr in ("https://secret@abc.invalid", "https://unrelated.invalid/?key=123", "https://[secret"):
            with self.assertRaises(GrantError) as cm:
                Route("abc", "alpha", "a", addr)
            self.assertNotIn(addr, str(cm.exception))

    def test_default_paid_routes_unmodified_and_explicit_time_limit(self):
        a = NS(_fallback_chain=[{"provider": "paid", "model": "default"}])
        before = copy.deepcopy(vars(a))
        g = grant(expiry=10)
        with bind_run(a, g) as s:
            with patch("agent.subagents.run_grants.time.monotonic", return_value=g.expires + 1):
                with self.assertRaises(GrantError):
                    s.child(task("audit"))
        self.assertEqual(vars(a), before)

    def test_current_authorization_and_live_endpoint_checked(self):
        live = [True]
        with bind_run(NS(), grant(auth=lambda _: live[0])) as s:
            w = worker(s.child(task("audit")))
            from agent.strict_free_policy import enforce_agent_request
            with patch("agent.strict_free_policy.enabled", return_value=False):
                self.assertEqual(enforce_agent_request(w, {"model": w.model}, client=NS(base_url=w.base_url)),
                                 {"model": w.model})
                for args, client in [({"model": "other"}, None), ({"extra_body": {"models": ["other"]}}, None),
                                     ({"extra_query": {"model": "other"}}, None), ({}, NS(base_url="https://z.invalid")),
                                     ({"web_search_options": {}}, None), ({"tools": [{"type": "server_search"}]}, None)]:
                    with self.assertRaises(GrantError):
                        enforce_agent_request(w, args, client=client)
                w._fallback_chain = ["other"]
                with self.assertRaises(GrantError):
                    guard_request(w, {})
                w._fallback_chain = []
                live[0] = False
                with self.assertRaises(GrantError):
                    guard_request(w, {})

    def test_read_only_schema_applied_even_to_old_cached_definition(self):
        old = [{"type":"function", "function":{"name":"delegate_task", "parameters":{
            "properties":{"tasks":{"type":"array","items":{"properties":{"goal":{"type":"string"},
                       "option":{"type":"string"}, "model":{"type":"string"}}, "required":["goal","group"]}}}}}}]
        before = copy.deepcopy(old)
        a = NS()
        self.assertIs(granted_tool_schema(a, old), old)
        with bind_run(a, grant()) as s:
            scoped = granted_tool_schema(a, old)
            it = scoped[0]["function"]["parameters"]["properties"]["tasks"]["items"]
            self.assertEqual(it["required"], ["goal","run_route"])
            self.assertEqual(it["properties"]["run_route"]["enum"], ["audit","docs","peer"])
            self.assertNotIn("model", it["properties"])
            self.assertEqual(granted_tool_schema(worker(s.child(task("audit"))), old), [])
            self.assertEqual(old, before)

    def test_resolver_must_return_exact_route_and_may_not_leak_message(self):
        from agent.subagents import config
        with bind_run(NS(), grant()) as s:
            with patch.object(config, "_resolve_delegation_credentials", side_effect=ValueError("SECRET")):
                with self.assertRaises(GrantError) as cm:
                    resolve_scoped(s, [task("audit")], NS())
                self.assertNotIn("SECRET", str(cm.exception))
            with patch.object(config, "_resolve_delegation_credentials", return_value={
                    "provider":"alpha", "model":"wrong", "base_url":AUDIT.base_url,"api_mode":"chat_completions"}):
                with self.assertRaises(GrantError):
                    resolve_scoped(s, [task("audit")], NS())

    def test_atomic_whole_tree_budget(self):
        g = grant(50)
        with bind_run(NS(), g):
            def one(_):
                try:
                    g.charge(1)
                    return 1
                except GrantError:
                    return 0
            with ThreadPoolExecutor(max_workers=12) as pool:
                self.assertEqual(sum(pool.map(one, range(65))), 50)

    def test_concurrent_provider_lanes_queue_and_drain(self):
        from agent.subagents import config
        mux = threading.Lock()
        shared = {"all":0,"alpha":0,"beta":0}
        peak = dict(shared)
        waited = threading.Event()
        def event(kind):
            if kind == "subagent.waiting":
                waited.set()
        with bind_run(NS(), grant(provider_limits={"alpha":2})) as s, patch.object(config, "_get_max_concurrent_children", return_value=3), \
                patch.object(config, "_get_max_concurrent_per_model", return_value=2):
            ws = [worker(s.child(task(alias))) for alias in (["audit","peer","docs"]*5)]
            def call(w):
                w.tool_progress_callback = event
                with provider_slot(w, {}):
                    with mux:
                        for k in ("all", w.provider):
                            shared[k] += 1
                            peak[k] = max(peak[k], shared[k])
                    time.sleep(0.015)
                    with mux:
                        for k in ("all", w.provider):
                            shared[k] -= 1
                return 1
            with ThreadPoolExecutor(max_workers=10) as pool:
                self.assertEqual(sum(pool.map(call, ws)), len(ws))
        self.assertTrue(waited.is_set())
        self.assertEqual(shared, {"all":0, "alpha":0,"beta":0})
        self.assertLessEqual(peak["all"],3)
        self.assertLessEqual(peak["alpha"],2)
        self.assertLessEqual(peak["beta"],2)

    def test_cancel_while_queued_before_provider_dispatch(self):
        from agent.subagents import config
        from tools.delegate_tool_lanes import try_acquire_lane, release_lane
        key = AUDIT.provider, AUDIT.model
        self.assertTrue(try_acquire_lane(key, 1))
        entered = []
        waiting = threading.Event()
        try:
            with ThreadPoolExecutor(max_workers=1) as pool, \
                    patch.object(config, "_get_max_concurrent_per_model", return_value=1), \
                    patch.object(config, "_get_max_concurrent_children", return_value=1):
                with bind_run(NS(), grant()) as s:
                    w = worker(s.child(task("audit")))
                    w.tool_progress_callback = lambda event: waiting.set() if event == "subagent.waiting" else None
                    def wire():
                        with provider_slot(w, {}):
                            entered.append(True)
                    result = pool.submit(wire)
                    self.assertTrue(waiting.wait(3))
                with self.assertRaises(GrantError):
                    result.result(3)
        finally:
            release_lane(key)
        self.assertFalse(entered)

    def test_actual_model_handler_fifty_tasks_two_routes_and_nested_leaf(self):
        from run_agent import AIAgent
        from agent.subagents import config, spawn, live_log, auto_resume
        from tools import delegate_tool_budget
        calls, sizes = [], []
        root = NS(_delegate_depth=0,_fallback_chain=[{"provider":"paid","model":"global"}])
        default_cfg = {"max_iterations": 6, "worker_models":["paid-global"],
                       "max_concurrent_children":3, "max_spawn_depth":1, "fallback_providers":["paid"]}
        before = copy.deepcopy(default_cfg)
        def dispatch(p, tasks):
            return json.loads(AIAgent._dispatch_delegate_task(p, {"tasks": tasks}))
        def creds(cfg, parent):
            self.assertEqual(cfg["fallback_providers"], [])
            return {**{k:cfg[k] for k in ("provider","model","base_url","api_mode")}, "api_key":"offline"}
        def child(**kw):
            return worker(kw["routing_cfg"]["_run_scope"])
        def run(batch, background):
            self.assertFalse(background)
            sizes.append((len(batch.children), batch.max_children))
            reports = []
            for _, _, w in batch.children:
                calls.append((w.provider, w.model, w._delegate_depth))
                if w._delegate_role == "orchestrator":
                    reports.append(dispatch(w, [task("docs")]))
                else:
                    reports.append({"done": True})
            return json.dumps({"results": reports})
        def batch(ts, children, parent, route, context, role, concurrency, *rest, **kw):
            return NS(children=children, max_children=concurrency)
        with ExitStack() as stack:
            for obj, attrs in [(spawn,{"is_spawn_paused":lambda:False, "_load_config":lambda:default_cfg,
                    "_effective_worker_max_iterations":lambda cfg:6, "_get_max_concurrent_children":lambda:3,
                    "_oneshot_spawn_budget":lambda p,n:None, "_parent_live_home":lambda p:None,
                    "_build_child_preserving_parent_tools":child, "pin_child_service_tier":lambda *a:None,
                    "_capture_origin":lambda:(), "_announce_batch":lambda *a:None, "_Batch":batch, "_run_batch":run}),
                    (delegate_tool_budget,{"run_budget_refusal":lambda _:None}),
                    (config,{"_load_config":lambda:default_cfg, "_resolve_delegation_credentials":creds}),
                    (live_log,{"create_live_transcripts":lambda *a,**k:(None,[],[])}),
                    (auto_resume,{"refuse_waiting_duplicates":lambda tasks,routes,p:routes})]:
                for name, value in attrs.items():
                    stack.enter_context(patch.object(obj, name, value))
            with bind_run(root, grant(n=50)):
                out = dispatch(root, [task("audit",child_routes=["docs"])]+[task("peer") for _ in range(48)])
                self.assertEqual(len(out["results"]),49)
                self.assertEqual(sizes,[(49,3),(1,3)])
                self.assertEqual(len(calls),50)
                self.assertIn(("beta","model-b",2),calls)
                self.assertIn("error",dispatch(root,[task("audit")]))
            calls.clear()
            with bind_run(root, grant(n=50)):
                self.assertEqual(len(dispatch(root,[task("audit")]*50)["results"]),50)
                self.assertEqual(sizes[-1],(50,3))
            self.assertIn("error",dispatch(root,[task("audit")]))
            self.assertEqual(default_cfg,before)

    def test_native_build_pins_worker_role_no_fallback_or_resume(self):
        """Exercise the real child builder; only I/O, transport initialization and host storage are doubled."""
        from agent.subagents import spawn
        from agent.subagents import config
        from agent.subagents import routes as native_routes
        import run_agent
        root = NS(_delegate_depth=0, provider="paid", model="default", disabled_toolsets=[])
        with ExitStack() as stack, bind_run(root, grant()) as s:
            def route_rt(parent_agent, cfg, parent_key, **kw):
                return {"provider": kw["override_provider"], "model": kw["model"],
                        "base_url": kw["override_base_url"], "api_mode": "chat_completions",
                        "fallback_model": [], "acp_command":None}
            for obj, attrs in [(spawn, {
                    "_resolve_child_runtime":route_rt, "_get_orchestrator_enabled":lambda:True,
                    "_resolve_workspace_hint":lambda _:None,
                    "_resolve_child_toolsets":lambda p,cap,role: (cap+["mcp-not-authorized"],[]),
                    "_build_child_system_prompt":lambda **kw:"Child", "_build_child_progress_callback":lambda *a,**k:None,
                    "_open_child_session_db":lambda _:None, "_open_child_persistence":lambda _:None,
                    "_get_rate_limit_max_retries":lambda:1, "_reserve_child_transcript":lambda _:None,
                    "_apply_child_compression_cap":lambda *a:None, "_attach_child":lambda *a:None,
                    "_safe_progress":lambda *a,**kw:None}),
                    (config,{"_load_config":dict}), (run_agent,{"AIAgent":NS})]:
                for name, value in attrs.items():
                    stack.enter_context(patch.object(obj,name,value))
            # In a full checkout these native modules exist (the sparse replay supplies offline placeholders).
            stack.enter_context(patch("agent.conversation_compression_checkpoint.checkpoint_required_from_config",return_value=False))
            stack.enter_context(patch("hermes_cli.lifecycle.invoke_hook",return_value=None))
            stack.enter_context(patch("agent.prompt_cache_scope.conversation_id",return_value="session"))
            stack.enter_context(patch("agent.prompt_cache_scope.sibling_cache_scope",return_value="scope"))
            with patch.object(native_routes,"delegated_profile_scope",side_effect=lambda *_:ExitStack()):
                sub = s.child(task("audit",child_routes=["docs"]))
                def build(p,sc):
                    r = sc.route
                    return spawn._build_child_agent(0, "Review headings", None, None, r.model, 6, 1, p,
                                override_provider=r.provider, override_base_url=r.base_url,
                                override_api_mode="chat_completions", routing_cfg={"_run_scope":sc})
                lead = build(root,sub)
                self.assertEqual(lead._delegate_role,"orchestrator")
                self.assertEqual(lead.enabled_toolsets,["nanobot_readonly_noweb","delegation"])
                self.assertIsNone(lead._delegate_resume)
                self.assertIsNone(lead._fallback_chain)
                self.assertIsNone(lead._credential_pool)
                leaf = build(lead, sub.child(task("docs")))
                self.assertEqual(leaf._delegate_role,"leaf")
                self.assertEqual(leaf.enabled_toolsets,["nanobot_readonly_noweb"])
                self.assertEqual(leaf._progress_identity_ref["provider"],"beta")
                self.assertEqual(leaf._progress_identity_ref["model"],"model-b")
                with self.assertRaises(GrantError):
                    spawn._build_child_agent(0,"Bypass route",None,None,"paid",6,1,lead)
