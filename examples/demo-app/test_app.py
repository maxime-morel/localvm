import unittest

from app import route


class RouteTests(unittest.TestCase):
    def test_health(self):
        self.assertEqual(route('/health'), (200, {'status': 'ok'}))

    def test_hello_default_and_named(self):
        self.assertEqual(route('/hello')[1], {'message': 'Hello, world!'})
        self.assertEqual(route('/hello?name=Ada')[1], {'message': 'Hello, Ada!'})

    def test_unknown_path(self):
        self.assertEqual(route('/nope')[0], 404)


if __name__ == '__main__':
    unittest.main()
