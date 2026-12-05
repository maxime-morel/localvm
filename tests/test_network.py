"""Explicit open profiles never widen global policy or grant unrequested UDP."""
import json
import unittest
from unittest.mock import patch

from localvm import vm
from localvm.snapshot import Refusal


class NetworkTests(unittest.TestCase):
    state = {'name': 'demo-t1', 'agent': 'codex', 'network': {'mode': 'open', 'allow': [], 'udp': False}}

    def rule(self, protocol='tcp', scope='sandbox:demo-t1'):
        return {'decision': 'allow', 'scope': scope, 'resource_type': 'network',
                'resources': ['**'], 'actions': ['net:connect:' + protocol]}

    def test_open_tcp_requires_its_scoped_grant_and_refuses_udp_or_foreign_grants(self):
        vm.check_network_grants(self.state, [self.rule()], set())
        for rules in ([], [self.rule('udp')], [self.rule(scope='global')],
                      [self.rule(scope='sandbox:other')], [self.rule(), self.rule('udp')]):
            with self.subTest(rules=rules), self.assertRaises(Refusal):
                vm.check_network_grants(self.state, rules, set())
        with self.assertRaises(Refusal):
            vm.check_network_grants({**self.state, 'network': {'mode': 'restricted', 'allow': [], 'udp': False}},
                                    [self.rule()], set())

    def test_sync_adds_only_missing_protocols_to_this_instance(self):
        with patch.object(vm, 'sbx', return_value=b'{"rules": []}') as sbx:
            vm.sync_network(self.state)
        self.assertEqual(sbx.call_args.args,
                         ('policy', 'allow', 'network', '--sandbox', 'demo-t1', '--protocol', 'tcp', '**'))
        with patch.object(vm, 'sbx', return_value=json.dumps({'rules': [self.rule()]}).encode()) as sbx:
            vm.sync_network(self.state)
        self.assertEqual(sbx.call_count, 1)

    def test_sync_leaves_kit_deny_rules_to_create(self):
        state = {**self.state, 'agent': 'claude', 'network': {'mode': 'restricted', 'allow': [], 'udp': False}}
        with patch.object(vm, 'sbx', return_value=b'{"rules": []}') as sbx:
            vm.sync_network(state)
        self.assertEqual(sbx.call_args.args, ('policy', 'ls', 'demo-t1', '--json'))

    def test_udp_requires_both_explicit_configuration_and_enabled_sbx_features(self):
        state = {**self.state, 'network': {**self.state['network'], 'udp': True}}
        for actual in (b'false', b'unknown'):
            with patch.object(vm, 'sbx', return_value=actual) as sbx, self.assertRaisesRegex(Refusal, 'enable it explicitly'):
                vm.sync_network(state)
            self.assertFalse(any('set' in c.args or 'allow' in c.args for c in sbx.call_args_list))
        def reply(*args, **kwargs):
            return b'true' if args[0] == 'settings' else json.dumps({'rules': [self.rule()]}).encode()
        with patch.object(vm, 'sbx', side_effect=reply) as sbx:
            vm.sync_network(state)
            vm.check_network_grants(state, [self.rule(), self.rule('udp')], set())
        self.assertIn(('policy', 'allow', 'network', '--sandbox', 'demo-t1', '--protocol', 'udp', '**'),
                      [c.args for c in sbx.call_args_list])
        with patch.object(vm, 'sbx', return_value=b'true'), self.assertRaisesRegex(Refusal, 'grant missing'):
            vm.check_network_grants(state, [self.rule()], set())

    def test_open_still_refuses_global_allow_rules(self):
        overview = {'rules': [{'id': 'default-deny-all', 'decision': 'deny'}, self.rule(scope='global')]}
        with patch.object(vm, 'sbx', return_value=json.dumps(overview).encode()), self.assertRaisesRegex(Refusal, 'global'):
            vm.policy_check(self.state)
