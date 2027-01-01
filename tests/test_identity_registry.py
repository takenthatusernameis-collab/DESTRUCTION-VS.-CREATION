import gc
import unittest
import weakref

from paper_factory.identity_registry import IdentityWeakKeyDictionary, IdentityWeakSet


class IdentityWeakRegistryTests(unittest.TestCase):
    def test_mapping_uses_identity_not_hash_or_equality(self):
        class Hostile:
            def __hash__(self):
                return 7

            def __eq__(self, other):
                return True

        first, second = Hostile(), Hostile()
        values = IdentityWeakKeyDictionary()
        values[first] = "first"
        values[second] = "second"
        self.assertEqual(values[first], "first")
        self.assertEqual(values[second], "second")
        self.assertEqual(len(values), 2)
        self.assertEqual(values.pop(first), "first")
        self.assertNotIn(first, values)
        self.assertEqual(values[second], "second")

    def test_mapping_never_calls_hostile_hash_or_equality(self):
        class HashTrap:
            def __hash__(self):
                raise AssertionError("hash must not execute")

            def __eq__(self, other):
                raise AssertionError("equality must not execute")

        first, second = HashTrap(), HashTrap()
        values = IdentityWeakKeyDictionary()
        values[first] = "first"
        values[second] = "second"
        self.assertEqual(values[first], "first")
        self.assertEqual(values[second], "second")

    def test_mapping_accepts_unhashable_keys(self):
        class Unhashable:
            __hash__ = None

        key = Unhashable()
        values = IdentityWeakKeyDictionary()
        values[key] = "value"
        self.assertEqual(values[key], "value")
        self.assertIn(key, values)

    def test_weak_entries_are_removed_without_retaining_keys(self):
        class Key:
            pass

        key = Key()
        reference = weakref.ref(key)
        values = IdentityWeakKeyDictionary()
        values[key] = "value"
        del key
        gc.collect()
        self.assertIsNone(reference())
        self.assertEqual(len(values), 0)

    def test_registry_is_not_retained_by_its_weakref_callbacks(self):
        class Key:
            pass

        key = Key()
        values = IdentityWeakKeyDictionary()
        values[key] = "value"
        registry_reference = weakref.ref(values)
        del values
        gc.collect()
        self.assertIsNone(registry_reference())
        self.assertIsNotNone(key)

    def test_weak_set_uses_identity(self):
        class Hostile:
            def __hash__(self):
                return 1

            def __eq__(self, other):
                return True

        first, second = Hostile(), Hostile()
        values = IdentityWeakSet()
        values.add(first)
        values.add(second)
        self.assertIn(first, values)
        self.assertIn(second, values)
        values.discard(first)
        self.assertNotIn(first, values)
        self.assertIn(second, values)


if __name__ == "__main__":
    unittest.main()
