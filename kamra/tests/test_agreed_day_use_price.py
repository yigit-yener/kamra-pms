"""Quoting a day-use stay at an agreed price (setting agreed_day_use_price)."""

from __future__ import annotations

from decimal import Decimal

import frappe

from kamra import api, mcp_tools
from kamra.day_use import assert_may_agree_price, parse_agreed_price
from kamra.settings import SETTINGS, clear_cache, get_setting, save_settings
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_room,
	make_room_type,
)
from kamra.tests.test_assign_room_setting import set_setting

KEY = "agreed_day_use_price"


class TestAgreedDayUsePrice(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.pricing")
		self.rt = self.hotel(PROP_A, "UTDA")
		self.rt_b = self.hotel(PROP_B, "UTDB")
		set_setting(PROP_A, KEY, 1)

	def hotel(self, prop: str, code: str) -> str:
		make_property(prop, business_date=TODAY, cleaning_fee=0, pets_allowed=0, pet_charge=0)
		for doctype in ("Property Setting", "Rate Guardrail", "Hurdle Rate", "Season",
		                "Holiday Package", "Booking Window Discount", "Long Stay Discount"):
			frappe.db.delete(doctype, {"property": prop})
		clear_cache(prop)
		rt = make_room_type(prop, code, base_price=100, extra_adult_price=25)
		make_room(prop, rt, f"{code}-1")
		return rt

	def doc(self, doctype: str, **fields):
		return frappe.get_doc({"doctype": doctype, "property": PROP_A, **fields}
		                      ).insert(ignore_permissions=True)

	def plan(self, code: str, **fields) -> str:
		frappe.db.delete("Rate Plan", {"property": PROP_A, "code": code})
		fields.setdefault("modifier_type", "Percent")
		fields.setdefault("modifier_value", 0)
		return self.doc("Rate Plan", rate_plan_name=f"UT {code}", code=code, **fields).name

	def quote(self, prop=PROP_A, **kw):
		return api.get_quote(property=prop, room_type=self.rt if prop == PROP_A else self.rt_b,
		                     check_in_date=TODAY, check_out_date=kw.pop("check_out_date", TODAY), **kw)

	def act(self, role: str) -> str:
		email = ensure_user(f"ut.agreed.{role.split()[0].lower()}@example.com", [role])
		frappe.set_user(email)  # nosemgrep: frappe-setuser -- permission check
		return email

	def test_off_by_default_and_the_quote_without_a_price_is_unchanged(self):
		self.assertEqual(get_setting(PROP_B, KEY), 0)
		self.assertEqual(SETTINGS[KEY][1].default, 0)
		with self.assertRaisesRegex(frappe.ValidationError, "not switched on"):
			self.quote(PROP_B, day_use_price=80)
		off = self.quote(PROP_B)
		set_setting(PROP_B, KEY, 1)
		on = self.quote(PROP_B)
		self.assertEqual(off["amount_after_tax"], on["amount_after_tax"])
		self.assertEqual(off["line_items"], on["line_items"])
		for key in ("day_use_price", "day_use_calculated_price", "voucher_not_applied", "message"):
			self.assertNotIn(key, on)

	def test_each_property_has_its_own_switch(self):
		self.assertEqual(self.quote(day_use_price=80)["room_total"], 80)
		with self.assertRaisesRegex(frappe.ValidationError, "not switched on"):
			self.quote(PROP_B, day_use_price=80)

	def test_refused_where_day_use_is_off(self):
		set_setting(PROP_A, "offer_day_use", 0)
		with self.assertRaisesRegex(frappe.ValidationError, "does not sell day-use"):
			self.quote(day_use_price=80)

	def test_needs_the_right_to_set_room_prices_and_access_to_the_property(self):
		set_setting(PROP_B, KEY, 1)
		self.act("Front Desk")
		self.assertTrue(self.quote()["amount_after_tax"])
		with self.assertRaises(frappe.PermissionError):
			self.quote(day_use_price=80)
		# Revenue Manager has no Rate Plan "quote" by default, so get_quote is
		# Hotel Admin's here; both may set room prices
		user = self.act("Hotel Admin")
		self.assertEqual(self.quote(day_use_price=80)["room_total"], 80)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.limit_to(user, PROP_A)
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- permission check
		with self.assertRaises(frappe.PermissionError):
			self.quote(PROP_B, day_use_price=80)
		with self.assertRaises(frappe.PermissionError):
			assert_may_agree_price(PROP_B)

	def limit_to(self, user: str, prop: str):
		frappe.get_doc({"doctype": "User Permission", "user": user, "allow": "Property",
		                "for_value": prop}).insert(ignore_permissions=True)
		frappe.clear_cache(user=user)
		self.addCleanup(frappe.clear_cache, user=user)

	def test_only_someone_who_manages_settings_can_switch_it_on(self):
		self.act("Front Desk")
		with self.assertRaises(frappe.PermissionError):
			save_settings(PROP_B, SETTINGS[KEY][0].id, {KEY: 1})
		self.assertEqual(get_setting(PROP_B, KEY), 0)

	def test_bad_prices_are_refused(self):
		for bad in (True, False, "", "  ", "eighty", "nan", "inf", float("nan"), float("inf"),
		            0, "0", -1, 0.001, 100000001, "1e400", [80], {"price": 80}):
			with self.subTest(price=bad), self.assertRaises(frappe.ValidationError):
				self.quote(day_use_price=bad)
		with self.assertRaises(frappe.ValidationError):
			parse_agreed_price(None, PROP_A)
		self.assertEqual(parse_agreed_price(" 80.005 ", PROP_A), Decimal("80.01"))

	def test_full_night_guardrails_do_not_apply(self):
		self.doc("Rate Guardrail", floor_price=90, ceiling_price=150)
		for price in (1, 80, 200):
			with self.subTest(price=price):
				q = self.quote(day_use_price=price)
				self.assertEqual(q["room_total"], price)
				self.assertEqual(q["day_use_calculated_price"], 100)

	def test_nightly_hourly_and_block_plans_in_either_tax_basis(self):
		plans = {
			None: 100,
			self.plan("HRLY", billing_basis="Hourly", hourly_rate=30, min_hours=1): 120,
			self.plan("BLK", billing_basis="Block", block_hours=3, block_rate=70, min_hours=3): 140,
		}
		for included in (0, 1):
			frappe.db.set_value("Property", PROP_A, "rates_include_tax", included)
			frappe.clear_document_cache("Property", PROP_A)
			for plan, calculated in plans.items():
				with self.subTest(plan=plan, tax_included=included):
					q = self.quote(rate_plan=plan, check_in_time="10:00", check_out_time="14:00",
					               day_use_price=80)
					self.assertAlmostEqual(q["day_use_calculated_price"], calculated, places=2)
					gst = q["nightly"][0]["gst_rate"]
					shown = q["room_total"] * (1 + gst / 100) if included else q["room_total"]
					self.assertAlmostEqual(shown, 80, places=4)
					self.assertAlmostEqual(q["line_items"][0]["tax_amount"],
					                       q["room_total"] * gst / 100, places=4)
					self.assertNotIn("day_use_billing", q)

	def test_an_agreed_rate_or_package_override_is_refused_with_a_price(self):
		for extra in ({"agreed_rate": 500}, {"override_package": 1}):
			with self.subTest(**extra):
				with self.assertRaisesRegex(frappe.ValidationError, "cannot be combined"):
					self.quote(day_use_price=80, **extra)
				# without an agreed day-use price the override works as before
				self.assertTrue(self.quote(**extra)["amount_after_tax"])

	def test_overnight_dates_are_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "day-use stay only"):
			self.quote(check_out_date=d(1), day_use_price=80)

	def test_no_discount_applies_and_the_extras_are_added(self):
		frappe.db.set_value("Property", PROP_A, {
			"cleaning_fee": 10, "pets_allowed": 1, "pet_charge": 5,
			"room_levy_percent": 10, "room_levy_label": "Service charge"})
		frappe.clear_document_cache("Property", PROP_A)
		meal = frappe.db.get_value("Meal Plan", {"property": PROP_A, "code": "CP"}) or self.doc(
			"Meal Plan", code="CP").name
		frappe.db.set_value("Meal Plan", meal, "price_per_adult", 20)
		kw = {"meal_plan": meal, "pets": 1, "over_capacity_charge": 15, "adults": 3,
		      "day_use_price": 80}
		# the same booking before any discount exists
		plain = self.quote(**kw)

		self.doc("Booking Window Discount", rule="Last minute", days=2,
		         discount_type="Percent", value=25)
		plan = self.plan("CORP", modifier_value=-10)
		frappe.db.delete("Discount Voucher", {"property": PROP_A, "voucher_code": "UTAGREED"})
		for kind, value in (("Percent", 50), ("Amount", 30)):
			with self.subTest(voucher=kind):
				frappe.db.delete("Discount Voucher", {"property": PROP_A, "voucher_code": "UTAGREED"})
				voucher = self.doc("Discount Voucher", voucher_code="UTAGREED",
				                   discount_type=kind, value=value).name
				q = self.quote(rate_plan=plan, voucher_code="UTAGREED", **kw)
				self.assertEqual(q["room_total"], 80)
				self.assertEqual(q["discount"], 0)
				self.assertIsNone(q["booking_window"])
				self.assertEqual(q["voucher"], voucher)
				self.assertTrue(q["voucher_not_applied"])
				self.assertIn("voucher gives no discount", q["message"])
				self.assertEqual(q["amount_after_tax"], plain["amount_after_tax"])
				for key in ("meal_total", "cleaning_fee", "pet_charge", "over_capacity_total",
				            "room_levy", "tax_amount"):
					self.assertGreater(q[key], 0, key)
					self.assertEqual(q[key], plain[key], key)
		# the calculated price did carry the discounts
		# three adults: (100 + 25) less 25% last minute, less 10% rate plan
		self.assertEqual(q["day_use_calculated_price"], 84.38)

	def test_no_package_or_extra_guest_share(self):
		self.doc("Holiday Package", package_name="UT Day", start_date=TODAY, end_date=d(3),
		         package_nights=1, minimum_nights=1, price_2_pax=500)
		q = self.quote(adults=3, day_use_price=80)
		self.assertEqual(q["room_total"], 80)
		self.assertIsNone(q["package"])
		self.assertNotIn("package", q["nightly"][0])
		self.assertNotIn("extra_guest_rate", q["nightly"][0])
		self.assertFalse(q["voucher_not_applied"])
		self.assertNotIn("message", q)

	def test_the_mcp_quote_tool_passes_the_price_on(self):
		spec = next(t for t in mcp_tools.TOOLS if t.name == "quote")
		kwargs = mcp_tools.prepare_arguments(spec, {"day_use_price": 0}, PROP_A)
		self.assertEqual(kwargs["day_use_price"], 0)
