import json
import tempfile
import unittest
from pathlib import Path
import sys
import io
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from core import Store, classify_label, evaluate_observation, normalize_sku, so_candidate_review
from ocr_engine import extract_label_candidates
from master_data import extract_skus_from_xlsx
from netsuite_readonly import photo_exempt


SKUS = {"XXX341518", "XXX331694R", "XXX355016", "1333701L", "1332369L", "E89081R", "1331008L"}


class RulesTests(unittest.TestCase):
    def test_exact_sku(self):
        self.assertEqual(normalize_sku("XXX 341518", SKUS), ("XXX341518", "master_exact"))

    def test_unique_ocr_correction(self):
        self.assertEqual(normalize_sku("XXX 3415I8", SKUS), ("XXX341518", "master_unique_correction"))

    def test_s_only_corrected_in_numeric_body(self):
        self.assertEqual(normalize_sku("XXX 341S18", SKUS), ("XXX341518", "master_unique_correction"))

    def test_strips_xxx_brand_prefix_for_bare_master_item(self):
        self.assertEqual(normalize_sku("XXX1332369L", SKUS), ("1332369L", "master_exact"))

    def test_strips_all_bartender_display_brands(self):
        self.assertEqual(normalize_sku("PICC E89081R", SKUS), ("E89081R", "master_exact"))
        self.assertEqual(normalize_sku("OPT E89081R", SKUS), ("E89081R", "master_exact"))
        self.assertEqual(normalize_sku("MP1331008L", SKUS), ("1331008L", "master_exact"))

    def test_missing_digit_has_unique_master_suggestion(self):
        self.assertEqual(normalize_sku("XXX133701L", SKUS), ("1333701L", "master_unique_fuzzy_review"))

    def test_iatf_is_not_a_product_label(self):
        result = evaluate_observation("LATF 16949", 0.99, SKUS)
        self.assertEqual(result.label_type, "non_sku_packaging_mark")
        self.assertEqual(result.status, "excluded")

    def test_nearby_iatf_does_not_exclude_product_anchor(self):
        result = evaluate_observation(
            "XXX2333461R", 0.99, {"2333461R"},
            "XXX2333461R IATF 16949",
        )
        self.assertEqual(result.label_type, "product_label")
        self.assertEqual(result.status, "auto_confirmed")

    def test_outer_carton_template(self):
        kind, reason = classify_label("XXX 342541 Part No. Location G-AK04 Date 260620 Qty 8")
        self.assertEqual(kind, "outer_carton_label")
        self.assertIn("QTY", reason)

    def test_extracts_sku_from_full_label_text(self):
        self.assertEqual(
            normalize_sku("XXX 342541 Part No. Location G-AK04 Date 260620 Qty 8", {"XXX342541"}),
            ("XXX342541", "master_exact"),
        )

    def test_low_confidence_requires_review(self):
        result = evaluate_observation("XXX 341518", 0.70, SKUS)
        self.assertEqual(result.status, "needs_review")

    def test_outer_is_excluded_even_if_sku_is_valid(self):
        result = evaluate_observation("XXX 341518 Part No. Location A1 Qty 8", 0.99, SKUS)
        self.assertEqual(result.status, "excluded")

    def test_outer_fields_from_same_label_context_exclude_sku_anchor(self):
        result = evaluate_observation(
            "XXX 342541", 0.99, {"342541"},
            "XXX 342541 Part No. Location G-AK04 Date 260620 Qty 8",
        )
        self.assertEqual(result.normalized_sku, "342541")
        self.assertEqual(result.label_type, "outer_carton_label")
        self.assertEqual(result.status, "excluded")

    def test_spatial_template_context_and_background_size_filter(self):
        def poly(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

        lines = [
            {"text": "XXX 342541", "confidence": .99, "polygon": poly(500, 500, 760, 550)},
            {"text": "Part No.", "confidence": .99, "polygon": poly(500, 555, 610, 580)},
            {"text": "Location G-AK04", "confidence": .99, "polygon": poly(500, 590, 750, 620)},
            {"text": "Date 260620 Qty 8", "confidence": .99, "polygon": poly(500, 625, 760, 655)},
            # A tiny but otherwise valid-looking shelf label in the background.
            {"text": "XXX 999999R", "confidence": .99, "polygon": poly(50, 50, 85, 58)},
        ]
        candidates = extract_label_candidates(lines, 2000, 3000)
        self.assertEqual(len(candidates), 1)
        self.assertIn("Location G-AK04", candidates[0]["context"])
        result = evaluate_observation(candidates[0]["text"], .99, {"342541"}, candidates[0]["context"])
        self.assertEqual(result.status, "excluded")

    def test_bare_item_number_without_brand_is_a_candidate(self):
        """The bare label templates print the item number with no brand beside it."""
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        lines = [
            {"text": "1333927R", "confidence": .99, "polygon": polygon(500, 500, 700, 550)},
            {"text": "3345799", "confidence": .99, "polygon": polygon(500, 600, 700, 650)},
        ]
        # Without the master these carry no brand prefix and are invisible.
        self.assertEqual(extract_label_candidates(lines, 2000, 3000, valid_skus=set()), [])
        candidates = extract_label_candidates(lines, 2000, 3000, valid_skus={"1333927R", "3345799"})
        self.assertEqual(sorted(item["text"] for item in candidates), ["1333927R", "3345799"])

    def test_overlapping_misread_of_same_label_is_dropped(self):
        """A misread at the same coordinates must not survive alongside the real reading.

        Real example: 'XXX1336302' (conf .999) and 'XXX 61336302' (conf .935,
        a misread of the same physical label) landed at virtually identical
        polygons. Keeping both let auto_deduplicate_side desync its cross-photo
        pairing and double-count one real box.
        """
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        lines = [
            {"text": "XXX1336302", "confidence": .999, "polygon": polygon(1288, 2483, 1454, 2534)},
            {"text": "XXX 61336302", "confidence": .935, "polygon": polygon(1288, 2482, 1455, 2535)},
        ]
        candidates = extract_label_candidates(lines, 4000, 3000, valid_skus={"1336302"})
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["text"], "XXX1336302")

    def test_overlap_merge_prefers_master_hit_over_higher_confidence(self):
        """A master-matching reading must win even against a higher-confidence misread.

        Real example: 'XXX233467L' (conf .984) is a misread missing a digit and
        is not a real item; 'XXX2333467L' (conf .927) is the true master item at
        virtually the same coordinates. Picking by confidence alone kept the
        wrong one and silently dropped a real box.

        '1233467L' is added to the master purely so '233467L' has two equally
        plausible fuzzy targets (edit-distance 1 from each) and is correctly
        rejected as ambiguous ("not_in_master") -- exactly what happens against
        the real 5336-entry master, where a single-candidate master would let
        '233467L' fuzzy-match by coincidence and defeat this test.
        """
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        lines = [
            {"text": "XXX233467L", "confidence": .984, "polygon": polygon(2505, 2124, 2636, 2189)},
            {"text": "XXX2333467L", "confidence": .927, "polygon": polygon(2503, 2122, 2635, 2191)},
        ]
        candidates = extract_label_candidates(lines, 4000, 3000, valid_skus={"2333467L", "1233467L"})
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["text"], "XXX2333467L")

    def test_overlap_merge_uses_fuzzy_correction_not_plain_membership(self):
        """The master check must run real fuzzy correction, not text membership.

        Real example (SO9000003): 'XXX S1333319R' has a stray character that
        only fuzzy correction resolves to the true master item '1333319R'. A
        plain membership test missed this, so the tiebreak fell through to
        confidence and kept an unrelated, higher-confidence master item
        ('133319R') that is not the item on this label at all -- and that SKU
        had no second photo to recover it from, silently losing a real box.

        Uses the real, committed item master: reproducing the fuzzy-uniqueness
        behaviour that caused this (both texts being plausible fuzzy targets in
        a small hand-built set, defeating the test) requires the actual
        5336-entry catalogue, not a synthetic stand-in.
        """
        master_path = Path(__file__).resolve().parents[1] / "data" / "skus.txt"
        real_master = {
            line.strip().upper().replace(" ", "")
            for line in master_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }
        self.assertIn("1333319R", real_master, "fixture assumption: real master must carry this SKU")
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        lines = [
            {"text": "XXX133319R", "confidence": .986, "polygon": polygon(1275, 2955, 1458, 3031)},
            {"text": "XXX S1333319R", "confidence": .963, "polygon": polygon(1274, 2879, 1462, 3029)},
        ]
        candidates = extract_label_candidates(lines, 4000, 3000, valid_skus=real_master)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["text"], "XXX S1333319R")

    def test_distinct_nearby_labels_are_not_merged(self):
        """Two real, separate labels must survive even when close together."""
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        lines = [
            {"text": "XXX1336302", "confidence": .99, "polygon": polygon(500, 500, 700, 550)},
            {"text": "XXX1336303", "confidence": .99, "polygon": polygon(900, 500, 1100, 550)},
        ]
        candidates = extract_label_candidates(lines, 4000, 3000, valid_skus=set())
        self.assertEqual(sorted(item["text"] for item in candidates), ["XXX1336302", "XXX1336303"])

    def test_bare_item_number_still_obeys_the_background_size_filter(self):
        """A valid item number on a distant shelf label must still be ignored."""
        tiny = [{"text": "1333927R", "confidence": .99,
                 "polygon": [[50, 50], [85, 50], [85, 58], [50, 58]]}]
        self.assertEqual(extract_label_candidates(tiny, 2000, 3000, valid_skus={"1333927R"}), [])

    def test_aodtech_brand_line_merges_with_its_number(self):
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        candidates = extract_label_candidates([
            {"text": "AODTECH", "confidence": .98, "polygon": polygon(500, 500, 640, 530)},
            {"text": "1334125L", "confidence": .96, "polygon": polygon(490, 535, 630, 575)},
        ], 2000, 3000, valid_skus=set())
        self.assertEqual([item["text"] for item in candidates], ["AOD 1334125L"])

    def test_certification_candidate_is_dropped_at_ocr_boundary(self):
        polygon = [[100, 100], [400, 100], [400, 150], [100, 150]]
        candidates = extract_label_candidates([
            {"text": "IATF16949", "confidence": .99, "polygon": polygon},
        ], 1000, 1000)
        self.assertEqual(candidates, [])

    def test_warehouse_address_is_dropped_at_ocr_boundary(self):
        polygon = [[100, 100], [600, 100], [600, 150], [100, 150]]
        candidates = extract_label_candidates([
            {"text": "100 SAMPLE AVE BOHEMIA NY 11716", "confidence": .99, "polygon": polygon},
        ], 1000, 1000)
        self.assertEqual(candidates, [])

    def test_certification_mark_ocr_variants_are_dropped(self):
        """Real misreads of IATF 16949 seen in production photos."""
        polygon = [[100, 100], [400, 100], [400, 150], [100, 150]]
        for text in ("ATF 16949", "JATF 16949", "1ATF16949", "LATF16549 260110 048"):
            candidates = extract_label_candidates([
                {"text": text, "confidence": .99, "polygon": polygon},
            ], 1000, 1000, valid_skus=set())
            self.assertEqual(candidates, [], text)
        result = evaluate_observation("JATF 16949", .99, SKUS)
        self.assertEqual(result.label_type, "non_sku_packaging_mark")
        self.assertEqual(result.status, "excluded")

    def test_outer_carton_with_cert_mark_is_still_excluded_as_carton(self):
        """A carton bearing an IATF stamp must stay a carton, not become a box.

        The cert match is a substring match, so a context carrying both the
        mark and PART NO/QTY must not be reclassified as a packaging mark and
        then slip through evaluate_observation as a counted product_label.
        """
        with_cert = evaluate_observation(
            "341518", .99, {"341518"}, label_context="PART NO 341518 QTY 24 IATF 16949")
        self.assertEqual(with_cert.label_type, "outer_carton_label")
        self.assertEqual(with_cert.status, "excluded")
        # and the same carton without the mark classifies identically
        without = evaluate_observation(
            "341518", .99, {"341518"}, label_context="PART NO 341518 QTY 24")
        self.assertEqual(without.label_type, "outer_carton_label")

    def test_state_zip_address_tail_is_dropped_structurally(self):
        """Addresses survive keyword lists when OCR mangles the street name."""
        polygon = [[100, 100], [700, 100], [700, 150], [100, 150]]
        for text in ("4SO0 ST BARNABAS RD TEMPLE HILLS MD 20748", "MAVE HYATTSVILLE MD20781"):
            candidates = extract_label_candidates([
                {"text": text, "confidence": .99, "polygon": polygon},
            ], 1000, 1000, valid_skus=set())
            self.assertEqual(candidates, [], text)

    def test_master_item_shaped_like_state_zip_survives(self):
        """'MP 95010' is a real brand + 5-digit item, not a state + ZIP."""
        polygon = [[500, 500], [700, 500], [700, 560], [500, 560]]
        candidates = extract_label_candidates([
            {"text": "MP 95010", "confidence": .99, "polygon": polygon},
        ], 2000, 3000, valid_skus={"95010"})
        self.assertEqual(len(candidates), 1)

    def test_small_two_line_xxx_label_is_merged(self):
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        candidates = extract_label_candidates([
            {"text": "XXX", "confidence": .98, "polygon": polygon(500, 500, 590, 530)},
            {"text": "341512", "confidence": .96, "polygon": polygon(490, 535, 610, 575)},
            {"text": "barcode", "confidence": .90, "polygon": polygon(480, 580, 620, 600)},
        ], 2000, 3000)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["text"], "XXX 341512")

    def test_small_two_line_picc_and_mp_templates_are_merged(self):
        def polygon(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        for brand, item in (("PICC", "E89081R"), ("MP", "1331008L"), ("OPT", "E89081R")):
            candidates = extract_label_candidates([
                {"text": brand, "confidence": .98, "polygon": polygon(500, 500, 600, 530)},
                {"text": item, "confidence": .96, "polygon": polygon(490, 535, 630, 575)},
            ], 2000, 3000)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["text"], f"{brand} {item}")


class SoCandidateReviewTests(unittest.TestCase):
    """Regression cases taken from a real SO whose photo count matched the
    warehouse scan in total (88 boxes both sides) while two readings were
    wrong and cancelled each other out."""

    ORDER = {"3335576", "2345967", "1355071", "1355016L", "1355016R", "342539", "355131"}

    def test_reading_on_the_order_is_left_alone(self):
        self.assertIsNone(so_candidate_review("3335576", self.ORDER))

    def test_dropped_leading_digit_is_corrected_to_the_ordered_item(self):
        # '335576' is itself a valid master item, so every master and
        # confidence check passed it; only the SO line list catches it.
        self.assertEqual(
            so_candidate_review("335576", self.ORDER), ("3335576", "netsuite_unique_fuzzy_review")
        )

    def test_valid_item_from_another_pallet_is_flagged_not_corrected(self):
        # Nearest ordered item is 3 edits away: this is a label from a
        # neighbouring pallet in frame, not a misread of anything on this SO.
        self.assertEqual(
            so_candidate_review("1355105", self.ORDER), ("1355105", "not_in_netsuite_so")
        )

    def test_ambiguous_correction_stays_uncorrected(self):
        self.assertEqual(
            so_candidate_review("1355016", {"1355016L", "1355016R"}),
            ("1355016", "not_in_netsuite_so"),
        )

    def test_no_candidates_means_no_guard(self):
        self.assertIsNone(so_candidate_review("335576", set()))


class CountingTests(unittest.TestCase):
    def test_polygon_sort_key_tiebreak_is_content_not_random_id(self):
        """Two rows at the same coordinates must sort by raw_text, not by id.

        auto_deduplicate_side relies on this ordering to pair same-SKU
        instances across repeat photos. Breaking a coordinate tie on a fresh
        random uuid4 made that pairing (and the resulting box count) differ
        between runs of the exact same photos.
        """
        same_polygon = json.dumps([[10, 10], [50, 10], [50, 30], [10, 30]])
        row_a = {"id": "zzzzzzzz", "raw_text": "AAA", "polygon_json": same_polygon}
        row_b = {"id": "aaaaaaaa", "raw_text": "BBB", "polygon_json": same_polygon}
        # id ordering alone would sort row_b (id "aaaaaaaa") first; content
        # ordering must win instead.
        self.assertLess(Store._polygon_sort_key(row_a), Store._polygon_sort_key(row_b))
        self.assertEqual(
            sorted([row_b, row_a], key=Store._polygon_sort_key),
            [row_a, row_b],
        )


    def test_observation_gets_side_photo_row_and_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-LOC")
            image = store.add_image(job["id"], 2, "side2-a.jpg", "uploads/a.jpg")
            def polygon(x, y):
                return [[x, y], [x + 100, y], [x + 100, y + 30], [x, y + 30]]
            store.add_observation(job["id"], image["id"], "XXX341518", .99, SKUS, polygon=polygon(100, 100))
            store.add_observation(job["id"], image["id"], "XXX331694R", .99, SKUS, polygon=polygon(300, 105))
            store.add_observation(job["id"], image["id"], "XXX355016", .99, SKUS, polygon=polygon(100, 300))
            located = store.get_job(job["id"])["observations"]
            locations = [item["source_location"] for item in located]
            self.assertEqual(locations[0], {"side": 2, "photo": 1, "row": 1, "column": 1})
            self.assertEqual(locations[1], {"side": 2, "photo": 1, "row": 1, "column": 2})
            self.assertEqual(locations[2], {"side": 2, "photo": 1, "row": 2, "column": 1})

    def test_image_roi_is_validated_and_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-ROI")
            image = store.add_image(job["id"], 1, "side.jpg", "uploads/side.jpg")
            roi = store.set_image_roi(image["id"], {"x": .1, "y": .2, "width": .8, "height": .7})
            self.assertEqual(store.get_image(image["id"])["roi"], roi)
            with self.assertRaises(ValueError):
                store.set_image_roi(image["id"], {"x": .9, "y": .2, "width": .8, "height": .7})

    def test_package_number_is_automatic_per_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            self.assertEqual(store.create_job("SO1")["package_number"], "Package 1")
            self.assertEqual(store.create_job("SO1")["package_number"], "Package 2")
            self.assertEqual(store.create_job("SO2")["package_number"], "Package 1")

    def test_package_numbering_matches_case_insensitive_so_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            self.assertEqual(store.create_job("so12345")["package_number"], "Package 1")
            self.assertEqual(store.create_job("SO12345")["package_number"], "Package 2")

    def test_so_number_with_separators_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            for bad in ("SO1\r\nX: y", 'SO"1', "SO 1", "", "S" * 33):
                with self.assertRaises(ValueError):
                    store.create_job(bad)

    def test_job_stays_readable_when_a_side_is_out_of_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-SIDE")
            image = store.add_image(job["id"], 7, "odd.jpg", "uploads/odd.jpg")
            store.add_observation(
                job["id"], image["id"], "XXX341518", .99, SKUS,
                polygon=[[10, 10], [50, 10], [50, 30], [10, 30]],
            )
            located = store.get_job(job["id"])["observations"]
            self.assertEqual(located[0]["source_location"], {"side": 7, "photo": 1, "row": 1, "column": 1})

    def test_plain_review_keeps_the_group_but_null_dissolves_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-GROUP")
            a = store.add_observation(job["id"], None, "XXX341518", .99, SKUS)
            b = store.add_observation(job["id"], None, "XXX341518", .99, SKUS)
            store.review(a["id"], "needs_review", duplicate_group="pair-1")
            store.review(b["id"], "needs_review", duplicate_group="pair-1")
            # Omitting duplicate_group must not silently un-pair the group.
            store.review(a["id"], "confirmed")
            self.assertEqual(store.get_observation(a["id"])["duplicate_group"], "pair-1")
            self.assertEqual(store.get_observation(b["id"])["status"], "confirmed")
            # Explicitly passing None splits the members back apart.
            store.review(a["id"], "confirmed", duplicate_group=None)
            self.assertIsNone(store.get_observation(a["id"])["duplicate_group"])
            self.assertIsNone(store.get_observation(b["id"])["duplicate_group"])
            self.assertEqual(store.get_job(job["id"])["summary"]["counts"], {"XXX341518": 2})

    def test_duplicate_so_opens_existing_until_package_is_explicitly_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            first, created = store.create_or_get_so("SO-ONE")
            again, created_again = store.create_or_get_so("so-one")
            self.assertTrue(created)
            self.assertFalse(created_again)
            self.assertEqual(first["id"], again["id"])
            second = store.create_job("SO-ONE")
            self.assertEqual(second["package_number"], "Package 2")
            self.assertEqual(len(store.jobs_for_so("SO-ONE")), 2)

    def test_count_and_duplicate_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO1", "Package 1")
            a = store.add_observation(job["id"], None, "XXX341518", 0.99, SKUS)
            b = store.add_observation(job["id"], None, "XXX341518", 0.99, SKUS)
            store.review(a["id"], "confirmed", duplicate_group="same-box")
            store.review(b["id"], "confirmed", duplicate_group="same-box")
            current = store.get_job(job["id"])
            self.assertEqual(current["summary"]["counts"], {"XXX341518": 1})

    def test_repeat_photos_on_same_side_use_max_instance_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-DEDUPE")
            first = store.add_image(job["id"], 1, "a.jpg", "uploads/a.jpg")
            second = store.add_image(job["id"], 1, "b.jpg", "uploads/b.jpg")
            for image, xs in ((first, (10, 100)), (second, (12, 102, 190))):
                for x in xs:
                    store.add_observation(
                        job["id"], image["id"], "XXX341518", .99, SKUS,
                        polygon=[[x, 10], [x + 40, 10], [x + 40, 30], [x, 30]],
                    )
            result = store.auto_deduplicate_side(job["id"], 1)
            refreshed = store.get_job(job["id"])
            self.assertEqual(result["groups"], 2)
            self.assertEqual(refreshed["summary"]["counts"], {"XXX341518": 3})
            self.assertEqual(refreshed["summary"]["auto_duplicate_observations"], 4)

    def test_same_sku_instances_in_one_photo_are_not_collapsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-ONE-PHOTO")
            image = store.add_image(job["id"], 2, "a.jpg", "uploads/a.jpg")
            for x in (10, 100):
                store.add_observation(
                    job["id"], image["id"], "XXX341518", .99, SKUS,
                    polygon=[[x, 10], [x + 40, 10], [x + 40, 30], [x, 30]],
                )
            store.auto_deduplicate_side(job["id"], 2)
            self.assertEqual(store.get_job(job["id"])["summary"]["counts"], {"XXX341518": 2})

    def test_netsuite_candidates_block_valid_master_sku_from_wrong_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("1389131")
            wrong = store.add_observation(
                job["id"], None, "XXX333393R", .99,
                {"333393R", "3333393R"},
            )
            self.assertEqual(wrong["status"], "auto_confirmed")
            store.set_so_candidates("1389131", {
                "3333393R": {"quantity": 2, "fulfillment_count": 1},
            })
            refreshed = store.get_observation(wrong["id"])
            self.assertEqual(refreshed["normalized_sku"], "3333393R")
            self.assertEqual(refreshed["match_reason"], "netsuite_unique_fuzzy_review")
            self.assertEqual(refreshed["status"], "needs_review")

    def test_clear_job_machine_results_protects_confirmed_work(self):
        """A re-run may replace machine results but never human-confirmed ones."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-CLEAR")
            image = store.add_image(job["id"], 1, "a.jpg", "uploads/a.jpg")
            store.add_observation(job["id"], image["id"], "341518", .99, {"341518"})
            store.add_observation(job["id"], image["id"], "999999", .5, set())
            self.assertEqual(store.clear_job_machine_results(job["id"]), 2)
            self.assertEqual(store.get_job(job["id"])["observations"], [])
            reviewed = store.add_observation(job["id"], image["id"], "341518", .99, {"341518"})
            store.review(reviewed["id"], "confirmed")
            with self.assertRaises(ValueError):
                store.clear_job_machine_results(job["id"])

    def test_set_password_replaces_secret_and_signs_out_sessions(self):
        """A reset must retire the old secret and every cookie minted from it."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            user = store.create_user("xxxops", "original-secret", "admin")
            token = store.create_session(user["id"])
            self.assertIsNotNone(store.session_user(token))

            result = store.set_password("XXXOPS", "replacement-secret")

            self.assertEqual(result["username"], "xxxops")
            self.assertEqual(result["sessions_invalidated"], 1)
            self.assertIsNone(store.session_user(token))
            self.assertIsNone(store.authenticate("xxxops", "original-secret"))
            self.assertEqual(store.authenticate("xxxops", "replacement-secret")["id"], user["id"])

    def test_set_password_rehashes_with_a_fresh_salt(self):
        """Reusing the stored salt would leave the new hash sharing material."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            store.create_user("xxxops", "original-secret", "admin")
            with store.connect() as db:
                before = dict(db.execute("SELECT salt,password_hash FROM users").fetchone())
            store.set_password("xxxops", "original-secret")  # same secret, new salt
            with store.connect() as db:
                after = dict(db.execute("SELECT salt,password_hash FROM users").fetchone())
            self.assertNotEqual(before["salt"], after["salt"])
            self.assertNotEqual(before["password_hash"], after["password_hash"])
            self.assertIsNotNone(store.authenticate("xxxops", "original-secret"))

    def test_set_password_rejects_unknown_user_and_short_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            store.create_user("xxxops", "original-secret", "admin")
            with self.assertRaises(KeyError):
                store.set_password("nobody", "replacement-secret")
            with self.assertRaises(ValueError):
                store.set_password("xxxops", "short")
            self.assertIsNotNone(store.authenticate("xxxops", "original-secret"))

    def test_candidates_store_upc_and_feed_the_global_map(self):
        """A sync carries each item's UPC into job_candidates and item_upc."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-UPC")
            store.set_so_candidates("SO-UPC", {
                "1332367L": {"quantity": 2, "fulfillment_count": 1, "upc": "013964160611"},
                "342779": {"quantity": 1, "fulfillment_count": 1},  # no upc: legacy caller
            })
            candidates = {c["sku"]: c for c in store.get_job(job["id"])["netsuite_candidates"]}
            self.assertEqual(candidates["1332367L"]["upc"], "013964160611")
            self.assertEqual(candidates["342779"]["upc"], "")
            hit = store.resolve_upc("013964160611")
            self.assertEqual(hit["sku"], "1332367L")
            # EAN-13 form (leading zero) resolves to the same item.
            self.assertEqual(store.resolve_upc("0013964160611")["sku"], "1332367L")
            self.assertIsNone(store.resolve_upc("999999999999"))

    def test_upsert_upcs_is_idempotent_and_updatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            store.upsert_upcs({"091037420169": "1331601L"}, source="backfill:a")
            store.upsert_upcs({"091037420169": "1331601L"}, source="so:b")
            hit = store.resolve_upc("091037420169")
            self.assertEqual((hit["sku"], hit["source"]), ("1331601L", "so:b"))

    def test_images_with_results_counts_hidden_packaging_marks(self):
        """A photo read as only a certification mark is processed, not pending.

        get_job hides non_sku_packaging_mark rows from the review queue, so a
        scope='unprocessed' re-run that judged from that list would recognize
        such a photo again and append a duplicate of the hidden row.
        """
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-PENDING")
            read = store.add_image(job["id"], 1, "read.jpg", "uploads/read.jpg")
            cert_only = store.add_image(job["id"], 2, "cert.jpg", "uploads/cert.jpg")
            store.add_image(job["id"], 3, "blank.jpg", "uploads/blank.jpg")
            store.add_observation(job["id"], read["id"], "341518", .99, {"341518"})
            mark = store.add_observation(job["id"], cert_only["id"], "IATF 16949", .95, {"341518"})
            self.assertEqual(mark["label_type"], "non_sku_packaging_mark")
            self.assertNotIn(
                cert_only["id"],
                {item["image_id"] for item in store.get_job(job["id"])["observations"]},
            )
            self.assertEqual(store.images_with_results(job["id"]), {read["id"], cert_only["id"]})

    def test_so_items_extend_vocabulary_for_master_gap_skus(self):
        """A NetSuite SO item missing from the master is still recognized.

        The 86xxx families are absent from skus.txt, so a bare '86020' is
        normally dropped at candidate extraction and cannot auto-confirm. Once
        the SO's own NetSuite items are folded into the recognition vocabulary,
        the SO vouches for the number: it extracts and confirms, while an item
        valid elsewhere but not on this SO is still flagged for review.
        """
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-VOCAB")
            store.set_so_candidates("SO-VOCAB", {
                "86020": {"quantity": 1, "fulfillment_count": 1},
                "341531": {"quantity": 1, "fulfillment_count": 1},
            })
            self.assertEqual(store.job_candidate_skus(job["id"]), {"86020", "341531"})
            master = {"341531"}                      # 86020 deliberately absent
            vocab = master | store.job_candidate_skus(job["id"])
            # bare 86020 is a candidate only because the SO vouches for it
            self.assertEqual(extract_label_candidates(
                [{"text": "86020", "confidence": .99,
                  "polygon": [[500, 500], [700, 500], [700, 560], [500, 560]]}],
                2000, 3000, valid_skus=master), [])
            self.assertEqual(len(extract_label_candidates(
                [{"text": "86020", "confidence": .99,
                  "polygon": [[500, 500], [700, 500], [700, 560], [500, 560]]}],
                2000, 3000, valid_skus=vocab)), 1)
            recovered = store.add_observation(job["id"], None, "86020", .99, vocab)
            self.assertEqual(recovered["status"], "auto_confirmed")
            store.add_observation(job["id"], None, "341531", .99, vocab)
            wrong = store.add_observation(job["id"], None, "999999", .99, {"999999"} | vocab)
            store.apply_job_candidates(job["id"])
            self.assertEqual(store.get_observation(wrong["id"])["status"], "needs_review")
            self.assertEqual(store.get_job(job["id"])["summary"]["counts"], {"341531": 1, "86020": 1})

    def test_netsuite_candidate_keeps_matching_result_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-MATCH")
            observation = store.add_observation(job["id"], None, "XXX341518", .99, SKUS)
            store.set_so_candidates("SO-MATCH", {
                "XXX341518": {"quantity": 2, "fulfillment_count": 1},
            })
            self.assertEqual(store.get_observation(observation["id"])["status"], "auto_confirmed")
            second = store.create_job("SO-MATCH")
            self.assertEqual(second["netsuite_candidates"][0]["sku"], "XXX341518")

    def test_cross_side_quantity_overflow_is_forced_to_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-CROSS")
            side1a = store.add_image(job["id"], 1, "1a.jpg", "uploads/1a.jpg")
            side1b = store.add_image(job["id"], 1, "1b.jpg", "uploads/1b.jpg")
            side2 = store.add_image(job["id"], 2, "2.jpg", "uploads/2.jpg")
            for image, x in ((side1a, 10), (side1b, 12), (side2, 300)):
                store.add_observation(
                    job["id"], image["id"], "XXX341518", .99, SKUS,
                    polygon=[[x, 10], [x + 40, 10], [x + 40, 30], [x, 30]],
                )
            store.auto_deduplicate_job(job["id"])
            store.set_so_candidates("SO-CROSS", {
                "XXX341518": {"quantity": 1, "fulfillment_count": 1},
            })
            result = store.apply_so_quantity_guard("SO-CROSS")
            refreshed = store.get_job(job["id"])
            self.assertEqual(result["overflow_skus"]["XXX341518"], {"observed": 2, "expected": 1})
            self.assertEqual(refreshed["summary"]["box_count"], 0)
            self.assertEqual(refreshed["summary"]["cross_side_review"], 3)
            self.assertTrue(all(item["status"] == "needs_review" for item in refreshed["observations"]))
            store.review(refreshed["observations"][0]["id"], "excluded")
            store.apply_so_quantity_guard("SO-CROSS")
            reviewed_group = refreshed["observations"][0]["duplicate_group"]
            after_review = store.get_job(job["id"])["observations"]
            self.assertEqual(
                [item["status"] for item in after_review if item["duplicate_group"] == reviewed_group],
                ["excluded", "excluded"],
            )

    def test_quantity_at_netsuite_limit_is_not_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-LIMIT")
            for side in (1, 2):
                image = store.add_image(job["id"], side, f"{side}.jpg", f"uploads/{side}.jpg")
                store.add_observation(job["id"], image["id"], "XXX341518", .99, SKUS)
            store.set_so_candidates("SO-LIMIT", {
                "XXX341518": {"quantity": 2, "fulfillment_count": 1},
            })
            result = store.apply_so_quantity_guard("SO-LIMIT")
            self.assertEqual(result["overflow_skus"], {})
            self.assertEqual(store.get_job(job["id"])["summary"]["box_count"], 2)

    def test_real_scan_counts_after_master_match_and_review(self):
        master = {
            "1332369L", "1332369R", "1333701L", "1334075R", "1334433L",
            "1335836R", "1337006R", "1345416L", "2333969L", "2333969R", "3333393R",
        }
        scan = [
            "LATF 16949", "XXX133701L", "XXX1345416L", "XXX1335836R",
            "XXX1332369R", "XXX1332369R", "XXX1332369L", "IATF16949",
            "XXX2333969R", "XXX2333969L", "XXX 2333969R", "XXX2333969L",
            "XXX1334075R", "XXX1334433L", "XXX1337006R", "IATF 16949",
            "XXX1332369L", "XXX3333393R",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            job = store.create_job("SO-REAL")
            observations = [store.add_observation(job["id"], None, text, 0.99, master) for text in scan]
            fuzzy = next(item for item in observations if item["match_reason"] == "master_unique_fuzzy_review")
            store.review(fuzzy["id"], "confirmed")
            summary = store.get_job(job["id"])["summary"]
            self.assertEqual(summary["box_count"], 15)
            # Certification marks remain auditable in storage but are hidden
            # from the operational excluded-label metric.
            self.assertEqual(summary["excluded"], 0)
            self.assertEqual(summary["counts"]["1332369L"], 2)
            self.assertEqual(summary["counts"]["2333969R"], 2)
            self.assertEqual(summary["counts"]["1333701L"], 1)


class ShortfallTests(unittest.TestCase):
    """The order says how many boxes exist; silence about the missing ones was
    indistinguishable from a complete count."""

    def _store(self, tmp):
        store = Store(Path(tmp) / "s.sqlite3")
        job = store.create_job("SO900001")
        store.set_so_candidates("SO900001", {
            "XXX341518": {"quantity": 3, "fulfillment_count": 1},
            "1333701L": {"quantity": 1, "fulfillment_count": 1},
        })
        return store, job

    def test_unread_item_is_reported_as_a_shortfall(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, job = self._store(tmp)
            image = store.add_image(job["id"], 1, "a.jpg", "a.jpg")
            store.add_observation(job["id"], image["id"], "XXX 341518", 0.99, SKUS)
            guard = store.apply_so_quantity_guard("SO900001")
            self.assertEqual(guard["missing_boxes"], 3)
            self.assertEqual(guard["shortfall_skus"]["XXX341518"], {"observed": 1, "expected": 3})
            self.assertEqual(guard["shortfall_skus"]["1333701L"], {"observed": 0, "expected": 1})

    def test_progress_is_visible_on_the_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, job = self._store(tmp)
            image = store.add_image(job["id"], 1, "a.jpg", "a.jpg")
            store.add_observation(job["id"], image["id"], "XXX 341518", 0.99, SKUS)
            refreshed = store.get_job(job["id"])
            self.assertEqual(refreshed["missing_boxes"], 3)
            rows = {row["sku"]: row for row in refreshed["so_progress"]}
            self.assertEqual(rows["XXX341518"]["delta"], -2)
            self.assertEqual(rows["1333701L"]["observed"], 0)

    def test_no_shortfall_once_every_ordered_box_is_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, job = self._store(tmp)
            image = store.add_image(job["id"], 1, "a.jpg", "a.jpg")
            for _ in range(3):
                store.add_observation(job["id"], image["id"], "XXX 341518", 0.99, SKUS)
            store.add_observation(job["id"], image["id"], "1333701L", 0.99, SKUS)
            guard = store.apply_so_quantity_guard("SO900001")
            self.assertEqual(guard["shortfall_skus"], {})
            self.assertEqual(guard["missing_boxes"], 0)


class PhotoExemptTests(unittest.TestCase):
    """Items too small to carry a pallet label stay on the barcode scanner."""

    def test_small_cross_section_is_exempt(self):
        # 86755, an 84xxx/86xxx-family part: 21.34 x 0.71 x 0.71in, 0.62lb.
        self.assertTrue(photo_exempt((21.34, 0.71, 0.71)))

    def test_smallest_item_the_camera_actually_counts_is_not_exempt(self):
        # 342470 and the rest of the 21.65 x 2.56 x 2.56in family are counted
        # reliably; the rule must never exempt something the camera can read.
        self.assertFalse(photo_exempt((21.65, 2.56, 2.56)))

    def test_missing_dimensions_are_never_exempt(self):
        self.assertFalse(photo_exempt(None))

    def test_shortfall_separates_scanner_only_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "s.sqlite3")
            job = store.create_job("SO900002")
            store.set_so_candidates("SO900002", {
                "XXX341518": {"quantity": 2, "fulfillment_count": 1},
                "1333701L": {"quantity": 3, "fulfillment_count": 1, "photo_exempt": True},
            })
            guard = store.apply_so_quantity_guard("SO900002")
            self.assertEqual(guard["missing_boxes"], 2)
            self.assertEqual(guard["scanner_only_boxes"], 3)
            self.assertEqual(list(guard["shortfall_skus"]), ["XXX341518"])
            self.assertEqual(list(guard["scanner_only_skus"]), ["1333701L"])
            refreshed = store.get_job(job["id"])
            self.assertEqual(refreshed["missing_boxes"], 2)
            self.assertEqual(refreshed["scanner_only_boxes"], 3)


class AuthTests(unittest.TestCase):
    def test_users_sessions_roles_and_activity(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            self.assertFalse(store.has_users())
            admin = store.create_user("warehouse.admin", "strong-pass-123", "admin")
            self.assertTrue(store.has_users())
            self.assertIsNone(store.authenticate("warehouse.admin", "wrong-password"))
            authenticated = store.authenticate("warehouse.admin", "strong-pass-123")
            self.assertEqual(authenticated["role"], "admin")
            operator = store.create_user("worker.one", "strong-pass-456", "operator")
            self.assertEqual(operator["role"], "operator")
            with self.assertRaises(ValueError):
                store.create_user("review.only", "strong-pass-789", "reviewer")
            token = store.create_session(admin["id"])
            self.assertEqual(store.session_user(token)["username"], "warehouse.admin")
            store.record_activity(authenticated, "test_action", "job", "job-1")
            self.assertEqual(store.activity(authenticated)[0]["action"], "test_action")
            store.delete_session(token)
            self.assertIsNone(store.session_user(token))


class MasterDataTests(unittest.TestCase):
    def test_extracts_declared_item_column_and_strips_brand(self):
        shared = """<?xml version='1.0' encoding='UTF-8'?>
        <sst xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'>
          <si><t>货号</t></si><si><t>XXX1331625L</t></si><si><t>PICC E89081R</t></si><si><t>not an item</t></si>
        </sst>"""
        sheet = """<?xml version='1.0' encoding='UTF-8'?>
        <worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData>
          <row r='1'><c r='B1' t='s'><v>0</v></c></row>
          <row r='2'><c r='B2' t='s'><v>1</v></c></row>
          <row r='3'><c r='B3' t='s'><v>2</v></c></row>
          <row r='4'><c r='B4' t='s'><v>3</v></c></row>
        </sheetData></worksheet>"""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("xl/sharedStrings.xml", shared)
            archive.writestr("xl/worksheets/sheet1.xml", sheet)
        skus, report = extract_skus_from_xlsx(buffer.getvalue())
        self.assertEqual(skus, {"1331625L", "E89081R"})
        self.assertEqual(report["count"], 2)

    def test_ignores_item_looking_values_outside_column_b(self):
        shared = """<?xml version='1.0' encoding='UTF-8'?>
        <sst xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'>
          <si><t>Internal Code</t></si><si><t>1331625L</t></si>
          <si><t>342481</t></si><si><t>5331821L</t></si>
        </sst>"""
        sheet = """<?xml version='1.0' encoding='UTF-8'?>
        <worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData>
          <row r='1'><c r='C1' t='s'><v>0</v></c></row>
          <row r='2'><c r='C2' t='s'><v>1</v></c></row>
          <row r='3'><c r='C3' t='s'><v>2</v></c></row>
          <row r='4'><c r='C4' t='s'><v>3</v></c></row>
        </sheetData></worksheet>"""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("xl/sharedStrings.xml", shared)
            archive.writestr("xl/worksheets/sheet1.xml", sheet)

        with self.assertRaisesRegex(ValueError, "column_b"):
            extract_skus_from_xlsx(buffer.getvalue())

    def test_imports_only_column_b(self):
        shared = """<?xml version='1.0' encoding='UTF-8'?>
        <sst xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'>
          <si><t>XXX#</t></si><si><t>MP #</t></si>
          <si><t>1331008L</t></si><si><t>226314</t></si>
          <si><t>1331048R</t></si><si><t>F343363</t></si>
        </sst>"""
        sheet = """<?xml version='1.0' encoding='UTF-8'?>
        <worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData>
          <row r='1'><c r='A1' t='s'><v>0</v></c><c r='B1' t='s'><v>1</v></c></row>
          <row r='2'><c r='A2' t='s'><v>2</v></c><c r='B2' t='s'><v>3</v></c></row>
          <row r='3'><c r='A3' t='s'><v>4</v></c><c r='B3' t='s'><v>5</v></c></row>
        </sheetData></worksheet>"""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("xl/sharedStrings.xml", shared)
            archive.writestr("xl/worksheets/sheet1.xml", sheet)
        skus, report = extract_skus_from_xlsx(buffer.getvalue())
        self.assertEqual(skus, {"226314", "F343363"})
        self.assertEqual(report["sources"][0]["column"], "B")


if __name__ == "__main__":
    unittest.main()
