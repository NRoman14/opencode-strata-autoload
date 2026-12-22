"""Tests the lifecycle and real HTTP streaming without loading GPU models."""
import http.client
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from router import Coordinator, Gateway, Route


class FakeBackend:
    def __init__(self, port=0):
        self.port = port
        self.loaded = set()
        self.events = []
        self.fail_stop = False
        self.fail_start = False

    def start(self, route):
        self.loaded.add(route)
        self.events.append(("start", route))
        if len(self.loaded) > 1:
            raise AssertionError("Two models loaded")
        if self.fail_start:
            raise RuntimeError("Partial startup failure")

    def stop(self, route):
        if self.fail_stop:
            raise RuntimeError("Stop failed")
        self.events.append(("stop", route))
        self.loaded.discard(route)

    def ready(self, route):
        return route in self.loaded

    def cleanup(self):
        for route in tuple(self.loaded):
            self.stop(route)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.now = 0
        self.coordinator = Coordinator(self.backend, 600, lambda: self.now)
        self.a, self.b = Route("compact", 128), Route("ud-q4", 128)

    def test_reuses_loaded_model_and_unloads_before_switching(self):
        for route in (self.a, self.a, self.b, Route("ud-q4", 64)):
            with self.coordinator.lease(route):
                self.assertEqual(self.backend.loaded, {route})
        self.assertEqual([event[0] for event in self.backend.events], ["start", "stop", "start", "stop", "start"])

    def test_exact_ten_minutes_since_end_of_last_request(self):
        with self.coordinator.lease(self.a):
            self.now = 100
        self.now = 699
        self.assertFalse(self.coordinator.expire())
        self.now = 700
        self.assertTrue(self.coordinator.expire())
        self.assertEqual(self.backend.loaded, set())

    def test_idle_does_not_interrupt_active_generation(self):
        with self.coordinator.lease(self.a):
            self.now = 1000
            self.assertFalse(self.coordinator.expire())
            self.assertEqual(self.backend.loaded, {self.a})
        self.now = 1599
        self.assertFalse(self.coordinator.expire())
        self.now = 1600
        self.assertTrue(self.coordinator.expire())

    def test_failed_stop_prevents_loading_second_model(self):
        with self.coordinator.lease(self.a):
            pass
        self.backend.fail_stop = True
        with self.assertRaises(RuntimeError):
            with self.coordinator.lease(self.b):
                self.fail("Must not enter")
        self.assertEqual(self.backend.loaded, {self.a})
        self.assertNotIn(("start", self.b), self.backend.events)

    def test_partial_start_is_cleaned_before_next_request(self):
        self.backend.fail_start = True
        with self.assertRaises(RuntimeError):
            with self.coordinator.lease(self.a):
                pass
        self.assertEqual(self.backend.loaded, set())
        self.backend.fail_start = False
        with self.coordinator.lease(self.b):
            self.assertEqual(self.backend.loaded, {self.b})

    def test_failed_partial_cleanup_blocks_further_loads(self):
        self.backend.fail_start = self.backend.fail_stop = True
        with self.assertRaises(RuntimeError):
            with self.coordinator.lease(self.a):
                pass
        self.assertTrue(self.coordinator.blocked)
        self.backend.fail_start = self.backend.fail_stop = False
        with self.assertRaises(RuntimeError):
            with self.coordinator.lease(self.b):
                pass
        self.assertNotIn(("start", self.b), self.backend.events)

    def test_explicit_unload_can_recover_failed_cleanup(self):
        self.backend.fail_start = self.backend.fail_stop = True
        with self.assertRaises(RuntimeError):
            with self.coordinator.lease(self.a):
                pass
        self.backend.fail_start = self.backend.fail_stop = False
        with self.coordinator.lock:
            self.coordinator.unload()
        self.assertFalse(self.coordinator.blocked)
        self.assertEqual(self.backend.loaded, set())
        with self.coordinator.lease(self.b):
            self.assertEqual(self.backend.loaded, {self.b})


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False
        self.received = []
        parent = self

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                parent.received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n')
                self.wfile.flush()
                parent.started.set()
                if parent.block:
                    parent.release.wait(5)
                self.wfile.write(b"data: [DONE]\n\n")

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.backend = FakeBackend(self.upstream.server_port)
        self.coordinator = Coordinator(self.backend)
        self.gateway = Gateway(("127.0.0.1", 0), self.coordinator)
        self.threads = []
        for server in (self.upstream, self.gateway):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.threads.append(thread)

    def tearDown(self):
        self.release.set()
        for server in (self.gateway, self.upstream):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(2)

    def request(self, method, path, body=None, chunked=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=10)
        encoded = None if body is None else json.dumps(body).encode()
        if chunked:
            encoded = iter((encoded[:5], encoded[5:]))
        connection.request(method, path, body=encoded, encode_chunked=chunked,
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def test_listing_and_health_never_load_model(self):
        last_used = self.coordinator.last_used
        status, body = self.request("GET", "/compact/128/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"][0]["context_length"], 131072)
        self.assertEqual(self.request("GET", "/health")[0], 200)
        status, metrics = self.request("GET", "/compact/128/metrics")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(metrics)["engine"]["loaded"])
        self.assertEqual(self.coordinator.last_used, last_used)
        self.assertEqual(self.backend.events, [])

    def test_stream_is_forwarded_and_chunked_input_works(self):
        status, body = self.request("POST", "/ud-q4/96/v1/chat/completions", {"messages": [], "stream": True}, True)
        self.assertEqual(status, 200)
        self.assertIn(b'"content":"A"', body)
        self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(self.backend.loaded, {Route("ud-q4", 96)})
        self.assertEqual(self.received, [{"messages": [], "stream": True}])

    def test_invalid_route_does_not_load(self):
        self.assertEqual(self.request("POST", "/wrong/128/v1/chat/completions", {})[0], 400)
        self.assertEqual(self.request("POST", "/compact/128/not-supported", {})[0], 404)
        self.assertEqual(self.request("POST", "/compact/128/v1/chat/completions", {"model": "wrong-model"})[0], 400)
        self.assertEqual(self.backend.events, [])

    def test_second_model_waits_until_first_stream_finishes(self):
        self.block = True
        results = []
        first = threading.Thread(target=lambda: results.append(self.request("POST", "/compact/128/v1/chat/completions", {})))
        first.start()
        self.assertTrue(self.started.wait(2))
        second = threading.Thread(target=lambda: results.append(self.request("POST", "/ud-q4/128/v1/chat/completions", {})))
        second.start()
        self.assertFalse(self.release.wait(.1))
        self.assertEqual(self.backend.loaded, {Route("compact", 128)})
        self.assertEqual(self.backend.events, [("start", Route("compact", 128))])
        self.release.set()
        first.join(3)
        second.join(3)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual([result[0] for result in results], [200, 200])
        self.assertEqual(self.backend.events, [("start", Route("compact", 128)),
                          ("stop", Route("compact", 128)), ("start", Route("ud-q4", 128))])


if __name__ == "__main__":
    unittest.main()
