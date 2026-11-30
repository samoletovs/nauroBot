"""/evaluate parsing, contact refusal and kiosk issue format (pure functions, no network)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

from kiosk_evaluate import (  # noqa: E402
    USAGE,
    Request,
    command_text,
    contact_findings,
    issue_body,
    issue_labels,
    issue_title,
    parse,
    refusal_reply,
)

SS_AD = "https://www.ss.lv/msg/lv/business/ready-business/other/abcde.html"


class CommandTextTests(unittest.TestCase):
    def test_returns_the_text_after_the_command(self):
        self.assertEqual(command_text("/evaluate coffee van"), " coffee van")
        self.assertEqual(command_text("/evaluate"), "")
        self.assertEqual(command_text("/evaluate\nline two"), "\nline two")

    def test_accepts_the_bot_suffix_telegram_adds_in_groups(self):
        self.assertEqual(command_text("/evaluate@nauroLabs_bot coffee van"), " coffee van")

    def test_other_text_is_not_the_command(self):
        for text in ("/evaluated x", "/evaluation", "evaluate x", "hi /evaluate x", "", None):
            with self.subTest(text=text):
                self.assertIsNone(command_text(text))


class ParseTests(unittest.TestCase):
    def test_link_is_the_first_https_url_and_the_idea_is_the_rest(self):
        request = parse(" Coffee van near the station https://example.com/a?b=1 more text")
        self.assertEqual(request.link, "https://example.com/a?b=1")
        self.assertEqual(request.idea, "Coffee van near the station more text")

    def test_only_the_first_url_is_the_link(self):
        request = parse(" https://example.com/one see also https://example.com/two")
        self.assertEqual(request.link, "https://example.com/one")
        self.assertEqual(request.idea, "see also https://example.com/two")

    def test_punctuation_around_a_link_is_not_part_of_it(self):
        request = parse(" Ad (https://example.com/a_(b)), seen today.")
        self.assertEqual(request.link, "https://example.com/a_(b)")
        self.assertEqual(request.idea, "Ad seen today.")

    def test_plain_http_is_not_taken_as_the_link(self):
        request = parse(" http://example.com/a")
        self.assertEqual(request.link, "")
        self.assertEqual(request.idea, "http://example.com/a")

    def test_depth_defaults_to_screen(self):
        self.assertEqual(parse(" Coffee van").depth, "screen")

    def test_depth_keyword_anywhere_is_used_and_removed(self):
        for text, depth in (
            (" deep Coffee van", "deep"),
            (" Coffee van, plan", "plan"),
            (" Coffee DEEP van", "deep"),
            (" Coffee van (screen)", "screen"),
        ):
            with self.subTest(text=text):
                request = parse(text)
                self.assertEqual(request.depth, depth)
                self.assertEqual(request.idea, "Coffee van")

    def test_first_keyword_wins_and_every_keyword_is_removed(self):
        request = parse(" deep plan Coffee van acquire build")
        self.assertEqual((request.depth, request.kind), ("deep", "acquire"))
        self.assertEqual(request.idea, "Coffee van")

    def test_a_keyword_inside_a_word_is_text(self):
        request = parse(" deep-cleaning rebuild service")
        self.assertEqual((request.depth, request.kind), ("screen", "build"))
        self.assertEqual(request.idea, "deep-cleaning rebuild service")

    def test_kind_defaults_to_build(self):
        self.assertEqual(parse(" Self-service sauna by the lake").kind, "build")

    def test_ss_business_link_means_acquire(self):
        for link in (
            SS_AD,
            "https://ss.com/msg/ru/business/ready-business/x.html",
            "https://www.ss.com/en/business/",
        ):
            with self.subTest(link=link):
                self.assertEqual(parse(f" {link}").kind, "acquire")

    def test_other_links_do_not_make_it_acquire(self):
        for link in (
            "https://www.ss.lv/msg/lv/real-estate/flats/riga/x.html",
            "https://example.com/business/cafe",
            "https://notss.lv/msg/lv/business/x.html",
        ):
            with self.subTest(link=link):
                self.assertEqual(parse(f" {link}").kind, "build")

    def test_sale_words_mean_acquire(self):
        for text in (
            "Pārdod kafejnīcu Mārupē",
            "Pārdodu frizētavu",
            "Uzņēmuma pārdošana",
            "pardod autoservisu",
            "Продам кафе",
            "Продаётся пекарня",
            "Продается автомойка",
            "Bakery for sale",
            "Selling my car wash",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse(f" {text}").kind, "acquire")

    def test_sale_words_must_be_whole_english_words(self):
        self.assertEqual(parse(" CRM for sales teams").kind, "build")

    def test_explicit_kind_beats_the_inference(self):
        self.assertEqual(parse(f" build {SS_AD}").kind, "build")
        self.assertEqual(parse(" build Selling coffee from a van").kind, "build")
        self.assertEqual(parse(" acquire Bakery in Mārupe").kind, "acquire")

    def test_lines_are_kept_and_a_line_with_only_a_link_or_keywords_goes(self):
        request = parse(f" Line one\n{SS_AD}\nLine two\n\n\n\nLine three\ndeep")
        self.assertEqual(request.idea, "Line one\nLine two\n\nLine three")
        self.assertEqual(request.link, SS_AD)

    def test_nothing_but_keywords_leaves_link_and_idea_empty(self):
        for text in ("", "   ", " deep acquire"):
            with self.subTest(text=text):
                request = parse(text)
                self.assertEqual((request.link, request.idea), ("", ""))


class ContactFindingsTests(unittest.TestCase):
    def test_contacts_and_id_codes_are_found(self):
        for text, found in (
            ("write to seller@example.com", "an e-mail address"),
            ("call +371 29 123 456", "a phone number"),
            ("call +37129123456", "a phone number"),
            ("call 00371 2912 3456", "a phone number"),
            ("call (+371) 6712-3456", "a phone number"),
            ("call 29123456", "a phone number"),
            ("call 29 123 456", "a phone number"),
            ("call 29-123-456", "a phone number"),
            ("call 2912 3456", "a phone number"),
            ("call 29\u00a0123\u00a0456", "a phone number"),
            ("call 2912\u202f3456", "a phone number"),
            ("call 29  123  456", "a phone number"),
            ("call 2912\n3456", "a phone number"),
            ("call 2012 3456", "a phone number"),
            ("call 29123456-67123456", "a phone number"),
            ("office 67123456", "a phone number"),
            ("https://wa.me/37129123456", "a phone number"),
            ("Lithuanian owner +370 612 34567", "a phone number"),
            ("Estonian owner +372 5123 4567", "a phone number"),
            ("Russian owner +7 (912) 345-67-89", "a phone number"),
            ("SIA, reg. 40000000000", "a registration code"),
            ("VAT LV50000000000", "a registration code"),
            ("owner 010101-00000", "a personal code"),
            ("owner 32000000000", "a personal code"),
        ):
            with self.subTest(text=text):
                self.assertEqual(contact_findings(text), [found])

    def test_dates_year_ranges_and_comma_amounts_are_not_contacts(self):
        for text in (
            "Seen on 2026-11-30, open since 2019",
            "Lease runs 2025-2026",
            "Turnover 2025-2026: EUR 1,250,000",
            "Asking EUR 29,123,456 for everything",
            "Rent 1,200 a month, 12 staff",
            "Margin +12% on 2025, +1,250,000 turnover",
            "Seasons:\n2023-2024\n2024-2025",
            "Lease 2024-2029\n2025 revenue 120,000 EUR",
            "Christmas stall 2025–2026\n2026-11-30 opening day",
            "Founded 2012\n2025 revenue 90,000",
            SS_AD,
        ):
            with self.subTest(text=text):
                self.assertEqual(contact_findings(text), [])

    def test_every_kind_found_is_named_once_in_a_fixed_order(self):
        text = "29 123 456 or 2912 3456, seller@example.com, 40000000000"
        self.assertEqual(
            contact_findings(text),
            ["an e-mail address", "a phone number", "a registration code"],
        )

    def test_refusal_names_the_kinds_and_never_the_values(self):
        reply = refusal_reply(contact_findings("seller@example.com, 29 123 456"))
        self.assertIn("an e-mail address and a phone number", reply)
        self.assertIn("private vault", reply)
        self.assertNotIn("example.com", reply)
        self.assertNotIn("29 123 456", reply)


class IssueFormatTests(unittest.TestCase):
    def test_body_is_the_issue_form_markdown_byte_for_byte(self):
        request = Request(SS_AD, "Café in Mārupe\n\nOwner retires", "acquire", "deep")
        expected = (
            "### Link\n\n"
            f"{SS_AD}\n\n"
            "### The idea\n\n"
            "Café in Mārupe\n\nOwner retires\n\n"
            "### Kind\n\n"
            "acquire\n\n"
            "### How deep\n\n"
            "deep\n\n"
            "### Notes\n\n"
            "Sent from Telegram via nauroBot."
        )
        self.assertEqual(issue_body(request).encode("utf-8"), expected.encode("utf-8"))

    def test_empty_fields_read_no_response_as_on_github(self):
        self.assertEqual(
            issue_body(Request("", "Coffee van", "build", "screen")),
            "### Link\n\n_No response_\n\n"
            "### The idea\n\nCoffee van\n\n"
            "### Kind\n\nbuild\n\n"
            "### How deep\n\nscreen\n\n"
            "### Notes\n\nSent from Telegram via nauroBot.",
        )
        self.assertIn(
            "### The idea\n\n_No response_\n\n", issue_body(Request(SS_AD, "", "acquire", "screen"))
        )

    def test_labels_are_the_queue_label_and_the_depth(self):
        for depth in ("screen", "deep", "plan"):
            with self.subTest(depth=depth):
                self.assertEqual(
                    issue_labels(Request("", "x", "build", depth)),
                    ["kiosk:evaluate", f"kiosk:{depth}"],
                )

    def test_title_is_the_idea_or_the_link_on_one_line(self):
        self.assertEqual(
            issue_title(Request("", "Coffee van\n near   the station", "build", "screen")),
            "Evaluate: Coffee van near the station",
        )
        self.assertEqual(issue_title(Request(SS_AD, "", "acquire", "screen")), f"Evaluate: {SS_AD}")

    def test_title_is_cut_to_80_characters_after_the_prefix(self):
        title = issue_title(Request("", "word " * 40, "build", "screen"))
        self.assertTrue(title.startswith("Evaluate: word word"))
        self.assertEqual(len(title), len("Evaluate: ") + 80)
        self.assertTrue(title.endswith("…"))
        exact = "x" * 80
        self.assertEqual(issue_title(Request("", exact, "build", "screen")), f"Evaluate: {exact}")

    def test_usage_is_one_line(self):
        self.assertNotIn("\n", USAGE)
        self.assertIn("/evaluate", USAGE)


if __name__ == "__main__":
    unittest.main()
