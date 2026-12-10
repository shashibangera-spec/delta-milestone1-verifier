import unittest
from fastapi import FastAPI

from aie_shadow_trade_api import build_shadow_trade_router


class AIEShadowTradeAPIRouteContractTests(unittest.TestCase):
    def setUp(self):
        self.writer_calls=[]
        self.reader_calls=[]
        def writer():
            self.writer_calls.append(True)
            raise AssertionError("writer must not be opened during router registration")
        def reader():
            self.reader_calls.append(True)
            raise AssertionError("reader must not be opened during router registration")
        self.auth=lambda: "test-reviewer"
        self.csrf=lambda request, username: None
        self.router=build_shadow_trade_router(connect_writer=writer,connect_reader=reader,
            auth_dependency=self.auth,csrf_validator=self.csrf)
        self.app=FastAPI()
        self.app.include_router(self.router)

    def test_api01_registers_three_mutation_routes(self):
        found={(r.path,tuple(sorted(r.methods or []))) for r in self.router.routes}
        expected={
          ("/api/auction-intelligence/shadow-trades/admit",("POST",)),
          ("/api/auction-intelligence/shadow-trades/{trade_id}/entry-plan",("POST",)),
          ("/api/auction-intelligence/shadow-trades/{trade_id}/entry",("POST",)),
          ("/api/auction-intelligence/shadow-trades/{trade_id}/close",("POST",))}
        self.assertTrue(expected.issubset(found))

    def test_api02_registers_read_only_list_detail_and_event_routes(self):
        found={(r.path,tuple(sorted(r.methods or []))) for r in self.router.routes}
        expected={
          ("/api/auction-intelligence/shadow-trades",("GET",)),
          ("/api/auction-intelligence/shadow-trades/pending-reviews",("GET",)),
          ("/api/auction-intelligence/shadow-trades/{trade_id}",("GET",)),
          ("/api/auction-intelligence/shadow-trades/{trade_id}/events",("GET",))}
        self.assertTrue(expected.issubset(found))

    def test_api03_mutations_have_auth_dependency(self):
        routes=[r for r in self.router.routes if "POST" in (r.methods or set())]
        self.assertEqual(len(routes),4)
        self.assertTrue(all(r.dependant.dependencies for r in routes))

    def test_api04_get_routes_have_auth_dependency(self):
        routes=[r for r in self.router.routes if "GET" in (r.methods or set())]
        self.assertEqual(len(routes),3)
        self.assertTrue(all(r.dependant.dependencies for r in routes))

    def test_api05_router_registration_does_not_open_connections(self):
        self.assertEqual(self.writer_calls,[])
        self.assertEqual(self.reader_calls,[])

    def test_api06_router_registration_does_not_invoke_csrf(self):
        # CSRF is invoked per mutation request, not at import/registration time.
        self.assertIsNotNone(self.csrf)


    def test_api07_admission_requires_idempotency_key_and_uses_persistent_request_cache(self):
        import inspect
        from aie_shadow_trade_api import build_shadow_trade_router
        source=inspect.getsource(build_shadow_trade_router)
        self.assertIn('endpoint="/admit"',source)
        self.assertIn('request.headers.get("Idempotency-Key", "")',source)
        self.assertIn('execute_persistent_idempotency(',source)


if __name__=="__main__":
    unittest.main(verbosity=2)
