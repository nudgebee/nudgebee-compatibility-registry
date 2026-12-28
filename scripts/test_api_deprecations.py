"""Run with: python3 -m unittest discover scripts"""
import unittest

from api_deprecations import OLDEST, build_entries, stability, update

GROUP = "example.k8s.io"


def api(version, kind="Widget"):
    return (GROUP, version, kind)


def build(served, markers=None):
    """served: {api: minors that serve it}. markers: {api: marker, or {minor: marker}}."""
    minors = range(OLDEST, max(m for ms in served.values() for m in ms) + 1)
    by_minor = {m: {} for m in minors}
    for key, marker in (markers or {}).items():
        for m in minors:
            found = marker.get(m) if all(isinstance(k, int) for k in marker) else marker
            if found:
                by_minor[m][key] = found
    return build_entries({m: {a for a, ms in served.items() if m in ms} for m in minors}, by_minor)


class BuildEntries(unittest.TestCase):
    def test_removed_api_is_listed_under_both_versions(self):
        entries = build(
            {api("v1beta1"): [32, 33, 34], api("v1"): [33, 34, 35]},
            {api("v1beta1"): {"deprecated": 33, "removed": 35}},
        )
        self.assertEqual(set(entries), {("deleted", 35, api("v1beta1")), ("deprecated", 33, api("v1beta1"))})
        deleted, deprecated = entries["deleted", 35, api("v1beta1")], entries["deprecated", 33, api("v1beta1")]
        self.assertEqual((deleted["deleted_version"], deleted["deprecated_version"]), ("1.35", "1.33"))
        self.assertNotIn("deleted_version", deprecated)
        self.assertEqual(
            deprecated["description"],
            "example.k8s.io/v1beta1 Widget deprecated. Migrate to v1 (available since v1.33). Removed in v1.35.",
        )

    def test_api_deprecated_before_1_22_is_listed_only_as_removed(self):
        entries = build({api("v1beta1"): [32], api("v1"): [32, 33]}, {api("v1beta1"): {"deprecated": 21}})
        self.assertEqual(set(entries), {("deleted", 33, api("v1beta1"))})

    def test_planned_removal_is_only_in_the_description(self):
        [entry] = build({api("v1beta1"): [32, 33]}, {api("v1beta1"): {"deprecated": 33, "removed": 36}}).values()
        self.assertNotIn("deleted_version", entry)
        self.assertNotIn("replacement_version", entry)
        self.assertTrue(entry["description"].endswith("No newer version is available yet. Removal planned for v1.36."))

    def test_planned_deprecation_is_not_listed(self):
        self.assertEqual(build({api("v1beta1"): [32, 33]}, {api("v1beta1"): {"deprecated": 34, "removed": 37}}), {})

    def test_api_dropped_before_its_marker_says(self):
        [entry] = build({api("v1alpha1"): [32, 33], api("v1beta1"): [34]},
                        {api("v1alpha1"): {"deprecated": 35, "removed": 38}}).values()
        self.assertEqual(entry["deleted_version"], "1.34")
        self.assertNotIn("deprecated_version", entry)

    def test_marker_comes_from_the_newest_release_that_has_it(self):
        entries = build({api("v1beta1"): [32, 33, 34]},
                        {api("v1beta1"): {32: {"deprecated": 33}, 33: {"deprecated": 34}}})
        self.assertEqual(set(entries), {("deprecated", 34, api("v1beta1"))})

    def test_replacement_must_exist_at_removal_unless_the_marker_names_it(self):
        served = {api("v1alpha1"): [32, 33], api("v1beta1"): [34, 35], api("v1"): [35]}
        [entry] = build(served).values()
        self.assertEqual(entry["replacement_version"], "v1beta1")
        [entry] = build(served, {api("v1alpha1"): {"replacement": api("v1")}}).values()
        self.assertEqual(entry["replacement_version"], "v1")

    def test_replacement_that_arrives_after_the_deprecation(self):
        [entry] = build({api("v1beta1"): [32, 33, 34], api("v1"): [34]}, {api("v1beta1"): {"deprecated": 33}}).values()
        self.assertEqual(entry["replacement_version"], "v1")

    def test_replacement_with_another_kind(self):
        served = {api("v1beta1"): [32], api("v1", "Gadget"): [32, 33]}
        [entry] = build(served, {api("v1beta1"): {"replacement": api("v1", "Gadget")}}).values()
        self.assertEqual((entry["replacement_version"], entry["replacement_kind"]), ("v1", "Gadget"))
        [entry] = build(served, {api("v1beta1"): {"replacement": api("v1", "GadgetList")}}).values()
        self.assertNotIn("replacement_version", entry)

    def test_stops_when_the_sources_disagree(self):
        with self.assertRaises(SystemExit):
            build({api("v1beta1"): [32, 33, 34]}, {api("v1beta1"): {"deprecated": 32, "removed": 33}})

    def test_version_order(self):
        versions = ["v1alpha1", "v2alpha1", "v1beta1", "v1beta2", "v1", "v2"]
        self.assertEqual(sorted(reversed(versions), key=stability), versions)


class Update(unittest.TestCase):
    def setUp(self):
        self.served = {api("v1beta1"): [32, 33], api("v1"): [32, 33]}
        self.markers = {api("v1beta1"): {"deprecated": 33, "removed": 34}}
        self.registry = {}
        update(self.registry, build(self.served, self.markers), 33)
        self.entry = self.registry["1.33"]["deprecated"][0]

    def test_no_differences_the_second_time(self):
        self.assertEqual(update(self.registry, build(self.served, self.markers), 33), [])

    def test_hand_written_text_is_kept_and_its_removal_note_corrected(self):
        self.entry["description"] = "Back up your widgets first. Removal planned for v1.34."
        self.assertEqual(update(self.registry, build(self.served, self.markers), 33), [])
        update(self.registry, build({**self.served, api("v1"): [32, 33, 34]}, self.markers), 34)
        self.assertEqual(self.registry["1.33"]["deprecated"][0]["description"],
                         "Back up your widgets first. Removed in v1.34.")
        removed = self.registry["1.34"]["deleted"][0]
        removed["description"] = "Widgets are gone. Removed in v1.34. Clean up."
        self.assertEqual(update(self.registry, build({**self.served, api("v1"): [32, 33, 34]}, self.markers), 34), [])

    def test_new_replacement_gets_new_text(self):
        self.entry["description"] = "Use v1."
        [change, _] = update(self.registry, build({**self.served, api("v2"): [33]}, self.markers), 33)
        self.assertIn("replacement_version 'v1' -> 'v2'", change)
        self.assertIn("Migrate to v2", self.registry["1.33"]["deprecated"][0]["description"])

    def test_wrong_entries_are_removed_and_old_ones_are_left_alone(self):
        old = {"kind": "Relic", "group": GROUP, "version": "v1beta1", "deleted_version": "1.25"}
        self.registry["1.25"] = {"deleted": [old], "deprecated": []}
        self.registry["1.33"]["deprecated"].append({"kind": "Typo", "group": GROUP, "version": "v1", "description": "Oops."})
        changes = update(self.registry, build(self.served, self.markers), 33)
        self.assertEqual(changes, ["remove 1.33 deprecated example.k8s.io/v1/Typo: Oops."])
        self.assertEqual(self.registry["1.25"]["deleted"], [old])


if __name__ == "__main__":
    unittest.main()
