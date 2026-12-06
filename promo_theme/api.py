import urllib.parse
import frappe
from functools import wraps

def rate_limit(limit=8, seconds=60):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            ip = getattr(frappe.local, "request_ip", None) or "cli"
            key = f"psa_rl:{fn.__name__}:{ip}"
            cache = frappe.cache()
            cur = int(cache.get_value(key) or 0)
            if cur >= limit:
                frappe.throw("Too many requests. Please wait a minute and try again.", frappe.TooManyRequestsError)
            cache.set_value(key, cur + 1, expires_in_sec=seconds)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


@frappe.whitelist(allow_guest=True)
def get_bulk_pricing_tiers(route=None):
    if not route:
        return []
    clean_route = route.strip("/")
    web_item = frappe.db.get_value(
        "Website Item",
        {"route": ["in", [clean_route, "/" + clean_route]], "published": 1},
        ["item_code", "item_group", "brand"],
        as_dict=True,
    )
    if not web_item or not web_item.item_code:
        return []

    price_list = frappe.db.get_single_value("Webshop Settings", "price_list") or "Standard Selling"
    base_price = frappe.db.get_value(
        "Item Price",
        {"item_code": web_item.item_code, "price_list": price_list, "selling": 1},
        "price_list_rate",
    ) or 0

    currency = frappe.db.get_value("Price List", price_list, "currency") or "ZAR"

    rules = frappe.db.sql(
        """
        SELECT DISTINCT pr.name, pr.min_qty, pr.max_qty, pr.rate_or_discount,
               pr.rate, pr.discount_percentage, pr.discount_amount
        FROM `tabPricing Rule` pr
        LEFT JOIN `tabPricing Rule Item Code` pric ON pric.parent = pr.name
        LEFT JOIN `tabPricing Rule Item Group` prig ON prig.parent = pr.name
        LEFT JOIN `tabPricing Rule Brand` prb ON prb.parent = pr.name
        WHERE pr.disable = 0
          AND pr.selling = 1
          AND pr.min_qty > 0
          AND (
              (pr.apply_on = 'Item Code' AND pric.item_code = %(item_code)s)
              OR (pr.apply_on = 'Item Group' AND prig.item_group = %(item_group)s)
              OR (pr.apply_on = 'Brand' AND prb.brand = %(brand)s)
          )
        ORDER BY pr.min_qty ASC
        """,
        {
            "item_code": web_item.item_code,
            "item_group": web_item.item_group or "",
            "brand": web_item.brand or "",
        },
        as_dict=True,
    )

    if not rules:
        return []

    tiers = []
    first_min = int(rules.min_qty)
    if first_min > 1 and base_price > 0:
        tiers.append({
            "qty_label": f"1 – {first_min - 1}",
            "min_qty": 1,
            "unit_price": frappe.utils.fmt_money(base_price, currency=currency),
            "discount_label": "Standard",
        })

    for r in rules:
        min_q = int(r.min_qty)
        max_q = int(r.max_qty) if r.max_qty else 0
        qty_label = f"{min_q} – {max_q}" if max_q > 0 else f"{min_q}+"

        unit_rate = float(base_price)
        disc_label = "-"
        if r.rate_or_discount == "Rate" and r.rate:
            unit_rate = float(r.rate)
            if base_price > 0:
                pct = round((1 - (unit_rate / float(base_price))) * 100)
                disc_label = f"Save {pct}%" if pct > 0 else "Bulk Rate"
        elif r.rate_or_discount == "Discount Percentage" and r.discount_percentage:
            unit_rate = float(base_price) * (1 - float(r.discount_percentage) / 100.0)
            disc_label = f"Save {int(r.discount_percentage)}%"
        elif r.rate_or_discount == "Discount Amount" and r.discount_amount:
            unit_rate = max(0.0, float(base_price) - float(r.discount_amount))
            disc_label = f"-{frappe.utils.fmt_money(r.discount_amount, currency=currency)}"

        tiers.append({
            "qty_label": qty_label,
            "min_qty": min_q,
            "unit_price": frappe.utils.fmt_money(unit_rate, currency=currency) if unit_rate > 0 else "Quote",
            "discount_label": disc_label,
        })

    return tiers


@frappe.whitelist(allow_guest=True)
def get_quote_captcha():
    if getattr(frappe.local, "response", None) is not None:
        frappe.local.response.setdefault("headers", {})
        frappe.local.response["headers"]["Access-Control-Allow-Origin"] = "*"

    import random
    import uuid

    a = random.randint(2, 9)
    b = random.randint(1, 9)
    token = uuid.uuid4().hex
    frappe.cache().set_value(f"psa_qtn_cap:{token}", str(a + b), expires_in_sec=600)
    return {"token": token, "question": f"{a} + {b}"}


@frappe.whitelist(allow_guest=True)
def submit_guest_quote(full_name, email, phone="", company="", notes="", website_url="", challenge_token="", challenge_answer=""):
    if frappe.session.user == "Guest" and not bool(frappe.db.get_single_value("Webshop Settings", "enable_guest_checkout")):
        frappe.throw("Guest checkout is currently disabled. Please log in or create an account to continue.")

    if (website_url or "").strip():
        frappe.throw("Spam submission detected.")

    tok = (challenge_token or "").strip()
    ans = (challenge_answer or "").strip()
    expected = frappe.cache().get_value(f"psa_qtn_cap:{tok}") if tok else None
    if not expected or str(expected) != ans:
        frappe.throw("Verification failed. Please solve the security number check before submitting your quote.")
    frappe.cache().delete_value(f"psa_qtn_cap:{tok}")

    if not full_name or not email:
        frappe.throw("Please enter your full name and email address.")

    ip = getattr(frappe.local, "request_ip", None) or "unknown"
    rl_key = f"psa_qtn_rl:{ip}:{(email or "").strip().lower()}"
    hits = int(frappe.cache().get_value(rl_key) or 0)
    if hits >= 3:
        frappe.throw("Too many quote requests submitted. Please wait a few minutes and try again.")
    frappe.cache().set_value(rl_key, hits + 1, expires_in_sec=600)

    from webshop.webshop.shopping_cart.cart import _get_cart_quotation

    party_name = frappe.request.cookies.get("party_name") if getattr(frappe, "request", None) else None
    orig_user = frappe.session.user

    # Fetch the guest cart quotation BEFORE switching user to Administrator
    quote_obj = _get_cart_quotation(party_name=party_name) if party_name else _get_cart_quotation()
    guest_doc = quote_obj.get("doc") if isinstance(quote_obj, dict) else quote_obj
    cart_items = []
    if guest_doc and getattr(guest_doc, "items", None):
        for i in guest_doc.items:
            if i.item_code != "COD-DELIVERY":
                cart_items.append({
                    "item_code": i.item_code,
                    "qty": i.qty,
                    "rate": i.rate,
                })

    try:
        frappe.set_user("Administrator")

        # 1. Reuse & update existing ERPNext Lead or create a new one
        f_name, _, l_name = full_name.strip().partition(" ")
        lead_name = frappe.db.get_value("Lead", {"email_id": email}, "name")
        if not lead_name:
            lead = frappe.get_doc({
                "doctype": "Lead",
                "first_name": f_name or full_name,
                "last_name": l_name,
                "lead_name": full_name,
                "email_id": email,
                "mobile_no": phone,
                "company_name": company,
            })
            lead.flags.ignore_permissions = True
            lead.insert()
            lead_name = lead.name
        else:
            updates = {
                "first_name": f_name or full_name,
                "last_name": l_name,
                "lead_name": full_name,
            }
            if phone:
                updates["mobile_no"] = phone
            if company:
                updates["company_name"] = company
            frappe.db.set_value("Lead", lead_name, updates)

        # 2. Ensure matching CRM Lead exists and stays updated in Frappe CRM (/crm)
        crm_lead_name = None
        if frappe.db.exists("DocType", "CRM Lead"):
            crm_lead_name = frappe.db.get_value("CRM Lead", {"email": email}, "name")
            if not crm_lead_name:
                sync_erpnext_lead_to_frappe_crm(lead_name)
                crm_lead_name = frappe.db.get_value("CRM Lead", {"email": email}, "name")
            elif crm_lead_name:
                crm_meta = frappe.get_meta("CRM Lead")
                crm_fields = {df.fieldname for df in crm_meta.fields}
                crm_updates = {}
                for k, v in {
                    "first_name": f_name or full_name,
                    "last_name": l_name,
                    "lead_name": full_name,
                    "mobile_no": phone,
                    "phone": phone,
                    "organization": company,
                    "company_name": company,
                }.items():
                    if k in crm_fields and v:
                        crm_updates[k] = v
                if crm_updates:
                    frappe.db.set_value("CRM Lead", crm_lead_name, crm_updates)

        # 3. If no items in cart, log inquiry comment on Lead & CRM Lead and return
        if not cart_items:
            if notes:
                frappe.get_doc({
                    "doctype": "Comment",
                    "comment_type": "Comment",
                    "reference_doctype": "Lead",
                    "reference_name": lead_name,
                    "content": f"<b>Custom Quote & Mockup Inquiry:</b><br>{frappe.utils.escape_html(notes)}",
                }).insert(ignore_permissions=True)
                if crm_lead_name:
                    frappe.get_doc({
                        "doctype": "Comment",
                        "comment_type": "Comment",
                        "reference_doctype": "CRM Lead",
                        "reference_name": crm_lead_name,
                        "content": f"<b>Custom Quote & Mockup Inquiry:</b><br>{frappe.utils.escape_html(notes)}",
                    }).insert(ignore_permissions=True)
            frappe.db.commit()
            return {
                "status": "success",
                "ok": True,
                "lead": crm_lead_name or lead_name,
                "quotation_id": None,
            }

        # 4. Create and submit a fresh ERPNext Quotation linked to the Lead
        price_list = (
            (guest_doc.get("selling_price_list") if guest_doc else None)
            or frappe.db.get_single_value("Webshop Settings", "price_list")
            or frappe.db.get_single_value("Selling Settings", "selling_price_list")
            or "Standard Selling"
        )
        pl_currency = (
            (guest_doc.get("price_list_currency") if guest_doc else None)
            or frappe.db.get_value("Price List", price_list, "currency")
            or "ZAR"
        )
        default_company = (
            (guest_doc.get("company") if guest_doc else None)
            or frappe.db.get_single_value("Webshop Settings", "company")
            or frappe.defaults.get_global_default("company")
        )

        qtn = frappe.get_doc({
            "doctype": "Quotation",
            "company": default_company,
            "quotation_to": "Lead",
            "party_name": lead_name,
            "customer_name": company or full_name,
            "contact_display": full_name,
            "contact_email": email,
            "contact_mobile": phone,
            "currency": pl_currency,
            "selling_price_list": price_list,
            "price_list_currency": pl_currency,
            "plc_conversion_rate": 1.0,
            "conversion_rate": 1.0,
            "terms": notes or "",
            "items": cart_items,
        })
        qtn.flags.ignore_permissions = True
        qtn.insert()
        qtn.submit()

        # Clean up the temporary guest draft quotation if it exists
        if guest_doc and guest_doc.docstatus == 0 and guest_doc.name != qtn.name:
            try:
                frappe.delete_doc("Quotation", guest_doc.name, ignore_permissions=True, force=True)
            except Exception:
                pass

        rows_html = "".join(
            f"<tr>"
            f"<td style='padding:6px 8px;border:1px solid #e2e8f0;'>{frappe.utils.escape_html(i.item_code)}</td>"
            f"<td style='padding:6px 8px;border:1px solid #e2e8f0;'>{frappe.utils.escape_html(i.item_name)}</td>"
            f"<td style='padding:6px 8px;border:1px solid #e2e8f0;text-align:center;'>{int(i.qty)}</td>"
            f"<td style='padding:6px 8px;border:1px solid #e2e8f0;text-align:right;'>{frappe.utils.fmt_money(i.amount, currency=qtn.currency)}</td>"
            f"</tr>"
            for i in qtn.items
        )

        items_table = f"""
        <table style="width:100%;border-collapse:collapse;font-size:13px;margin:12px 0;">
          <thead>
            <tr style="background:#f8fafc;">
              <th style="padding:6px 8px;border:1px solid #e2e8f0;text-align:left;">SKU</th>
              <th style="padding:6px 8px;border:1px solid #e2e8f0;text-align:left;">Product</th>
              <th style="padding:6px 8px;border:1px solid #e2e8f0;text-align:center;">Qty</th>
              <th style="padding:6px 8px;border:1px solid #e2e8f0;text-align:right;">Est. Total (ex VAT)</th>
            </tr>
          </thead>
          <tbody>{rows_html}</tbody>
        </table>
        """

        notes_block = (
            f"<p><strong>Branding &amp; Deadline Notes:</strong><br>{frappe.utils.escape_html(notes)}</p>"
            if notes
            else ""
        )

        try:
            frappe.sendmail(
                recipients=[email],
                delayed=True,
                subject=f"PrintStoreAmaze Quote Request Received – Reference {qtn.name}",
                message=f"""
                <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
                  <h2 style="color:#0f766e;margin-bottom:8px;">Thank You for Your Quote Request</h2>
                  <p>Hi {frappe.utils.escape_html(full_name)},</p>
                  <p>We have received your quote request (<strong>{qtn.name}</strong>). One of our account managers will review your items, apply any applicable bulk discounts, and send your formal quote with a <strong>free digital artwork mockup</strong> shortly.</p>
                  {items_table}
                  {notes_block}
                  <p style="font-size:12px;color:#64748b;">Need urgent assistance? Call us on <strong>084 027 7327</strong> or reply directly to this email.</p>
                </div>
                """,
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Guest Quote Customer Email Failed")

        sales_email = (
            frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "email_id")
            or "sales@a1its.net"
        )
        desk_url = frappe.utils.get_url_to_form("Quotation", qtn.name)

        try:
            frappe.sendmail(
                recipients=[sales_email],
                delayed=True,
                subject=f"New Website Quote Request: {qtn.name} ({company or full_name})",
                message=f"""
                <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
                  <h2 style="color:#0f766e;margin-bottom:8px;">New Website Quote Request</h2>
                  <p><strong>Quotation:</strong> <a href="{desk_url}">{qtn.name}</a><br>
                  <strong>Name:</strong> {frappe.utils.escape_html(full_name)}<br>
                  <strong>Company:</strong> {frappe.utils.escape_html(company or '-')}<br>
                  <strong>Email:</strong> {frappe.utils.escape_html(email)}<br>
                  <strong>Phone:</strong> {frappe.utils.escape_html(phone or '-')}</p>
                  {items_table}
                  {notes_block}
                  <p><a href="{desk_url}" style="display:inline-block;padding:8px 14px;background:#0f766e;color:#fff;text-decoration:none;border-radius:6px;font-weight:bold;">Open Quotation in ERPNext</a></p>
                </div>
                """,
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Guest Quote Sales Alert Email Failed")

        frappe.db.commit()
        return {
            "status": "success",
            "ok": True,
            "lead": crm_lead_name or lead_name,
            "quotation_id": qtn.name,
        }
    finally:
        frappe.set_user(orig_user)
        if hasattr(frappe.local, "cookie_manager") and party_name:
            frappe.local.cookie_manager.delete_cookie("party_name")

@frappe.whitelist(allow_guest=True)
def save_quote_branding_notes(notes=""):
    from webshop.webshop.shopping_cart.cart import _get_cart_quotation

    quote_obj = _get_cart_quotation()
    if quote_obj and quote_obj.get("doc"):
        doc = quote_obj["doc"]
        doc.terms = notes
        doc.flags.ignore_permissions = True
        doc.save()
        return {"status": "saved"}
    return {"status": "no_cart"}


@frappe.whitelist(allow_guest=True)
def get_promo_card_meta(routes=None):
    if not routes:
        return {}
    if isinstance(routes, str):
        routes = frappe.parse_json(routes)

    clean_routes = set()
    for r in routes:
        if not r:
            continue
        decoded = urllib.parse.unquote(r).strip("/")
        clean_routes.add(decoded)
        clean_routes.add("/" + decoded)

    if not clean_routes:
        return {}

    wi_fields = ["name", "route", "item_code", "has_variants"]
    has_wi_brandable = frappe.db.has_column("Website Item", "custom_is_brandable")
    has_wi_new = frappe.db.has_column("Website Item", "custom_new_arrival")

    if has_wi_brandable:
        wi_fields.append("custom_is_brandable")
    if has_wi_new:
        wi_fields.append("custom_new_arrival")

    items = frappe.get_all(
        "Website Item",
        filters={"route": ["in", list(clean_routes)], "published": 1},
        fields=wi_fields,
    )

    item_codes = [d.item_code for d in items if d.item_code]
    template_codes = [d.item_code for d in items if d.item_code and d.has_variants]

    variant_to_template = {}
    all_codes_to_check = set(item_codes)
    if template_codes:
        variants = frappe.get_all(
            "Item",
            filters={"variant_of": ["in", template_codes], "disabled": 0},
            fields=["name", "variant_of"],
        )
        for v in variants:
            variant_to_template[v.name] = v.variant_of
            all_codes_to_check.add(v.name)

    in_stock_codes = set()
    if all_codes_to_check:
        bins = frappe.get_all(
            "Bin",
            filters={"item_code": ["in", list(all_codes_to_check)], "actual_qty": [">", 0]},
            fields=["item_code"],
        )
        for b in bins:
            in_stock_codes.add(b.item_code)
            if b.item_code in variant_to_template:
                in_stock_codes.add(variant_to_template[b.item_code])

    item_flags = {}
    if item_codes and (not has_wi_brandable or not has_wi_new):
        item_fields = ["name"]
        if frappe.db.has_column("Item", "custom_is_brandable"):
            item_fields.append("custom_is_brandable")
        if frappe.db.has_column("Item", "custom_new_arrival"):
            item_fields.append("custom_new_arrival")
        if len(item_fields) > 1:
            for row in frappe.get_all("Item", filters={"name": ["in", item_codes]}, fields=item_fields):
                item_flags[row.name] = row

    result = {}
    for item in items:
        variant_count = 0
        if item.has_variants:
            variant_count = frappe.db.count(
                "Item", {"variant_of": item.item_code, "disabled": 0}
            )

        fallback = item_flags.get(item.item_code, {})
        is_brandable = item.get("custom_is_brandable") if has_wi_brandable else fallback.get("custom_is_brandable", 0)
        new_arrival = item.get("custom_new_arrival") if has_wi_new else fallback.get("custom_new_arrival", 0)

        norm_key = "/" + item.route.strip("/")
        result[norm_key] = {
            "item_code": item.item_code,
            "in_stock": 1 if item.item_code in in_stock_codes else 0,
            "has_variants": item.has_variants,
            "variant_count": variant_count,
            "is_brandable": int(bool(is_brandable)),
            "new_arrival": int(bool(new_arrival)),
        }
    return result

@frappe.whitelist(allow_guest=True)
def get_nav_categories():
    groups = frappe.get_all(
        "Item Group",
        filters={"show_in_website": 1, "name": ["!=", "All Item Groups"]},
        fields=["name", "parent_item_group", "route", "weightage", "is_group"],
        order_by="weightage desc, name asc",
    )

    by_parent = {}
    top_level = []
    group_names = {g.name for g in groups}

    for g in groups:
        if not g.route:
            continue
        item = {
            "label": g.name,
            "route": "/" + g.route.strip("/"),
            "children": [],
        }
        if g.parent_item_group in group_names:
            by_parent.setdefault(g.parent_item_group, []).append(item)
        else:
            top_level.append(item)

    for cat in top_level:
        cat["children"] = by_parent.get(cat["label"], [])

    return top_level


@frappe.whitelist(allow_guest=True)
def get_product_variants(route=None, item_code=None):
    web_item = None
    if item_code:
        web_item = frappe.db.get_value(
            "Website Item",
            {"item_code": item_code, "published": 1},
            ["item_code", "has_variants"],
            as_dict=True,
        )
    if not web_item and route:
        clean_route = route.strip("/")
        web_item = frappe.db.get_value(
            "Website Item",
            {"route": ["in", [clean_route, "/" + clean_route]], "published": 1},
            ["item_code", "has_variants"],
            as_dict=True,
        )
    if not web_item or not web_item.item_code:
        return []

    template_code = web_item.item_code if web_item.has_variants else frappe.db.get_value(
        "Item", web_item.item_code, "variant_of"
    )
    if not template_code:
        return []

    variants = frappe.get_all(
        "Item",
        filters={"variant_of": template_code, "disabled": 0},
        fields=["name", "item_name", "image"],
    )
    if not variants:
        return []

    variant_names = [v.name for v in variants]
    attrs = frappe.get_all(
        "Item Variant Attribute",
        filters={"parent": ["in", variant_names]},
        fields=["parent", "attribute", "attribute_value"],
    )
    attr_map = {}
    for a in attrs:
        attr_map.setdefault(a.parent, {})[a.attribute] = a.attribute_value

    pub_routes = dict(
        frappe.get_all(
            "Website Item",
            filters={"item_code": ["in", variant_names], "published": 1},
            fields=["item_code", "route"],
            as_list=True,
        )
    )

    result = []
    for v in variants:
        result.append({
            "item_code": v.name,
            "item_name": v.item_name,
            "image": v.image,
            "route": "/" + pub_routes[v.name].strip("/") if v.name in pub_routes else "",
            "attributes": attr_map.get(v.name, {}),
        })
    return result


@frappe.whitelist(allow_guest=True)
def search_promo_products(query=""):
    q = (query or "").strip()
    if len(q) < 2:
        return []

    like_q = f"%{q}%"
    items = frappe.get_all(
        "Website Item",
        filters={"published": 1},
        or_filters=[
            ["web_item_name", "like", like_q],
            ["item_code", "like", like_q],
            ["item_group", "like", like_q],
        ],
        fields=["web_item_name", "item_code", "route", "website_image", "has_variants"],
        order_by="modified desc",
        limit_page_length=8,
    )

    if not items:
        return []

    price_list = frappe.db.get_single_value("Webshop Settings", "price_list") or "Standard Selling"
    currency = frappe.db.get_value("Price List", price_list, "currency") or "ZAR"
    codes = [d.item_code for d in items if d.item_code]

    prices = {}
    in_stock = set()
    if codes:
        for ip in frappe.get_all(
            "Item Price",
            filters={"item_code": ["in", codes], "price_list": price_list, "selling": 1},
            fields=["item_code", "price_list_rate"],
        ):
            prices[ip.item_code] = ip.price_list_rate

        for b in frappe.get_all(
            "Bin",
            filters={"item_code": ["in", codes], "actual_qty": [">", 0]},
            fields=["item_code"],
        ):
            in_stock.add(b.item_code)

    results = []
    for item in items:
        rate = prices.get(item.item_code, 0)
        results.append({
            "title": item.web_item_name or item.item_code,
            "item_code": item.item_code,
            "route": "/" + item.route.strip("/") if item.route else "/all-products",
            "image": item.website_image or "",
            "price": frappe.utils.fmt_money(rate, currency=currency) if rate else "",
            "has_variants": item.has_variants,
            "in_stock": 1 if item.item_code in in_stock else 0,
        })
    return results


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=8, seconds=60)
def submit_live_chat_inquiry(name, email, phone="", message="", page_url=""):
    if not name or not email or not message:
        frappe.throw("Please enter your name, email address, and message.")

    orig_user = frappe.session.user
    frappe.set_user("Administrator")
    try:
        lead_name = frappe.db.get_value("CRM Lead", {"email": email}, "name")
        if not lead_name:
            parts = name.strip().split(" ", 1)
            lead_data = {
                "doctype": "CRM Lead",
                "first_name": parts[0],
                "last_name": parts[1] if len(parts) > 1 else "",
                "email": email,
                "mobile_no": phone,
            }
            if frappe.db.exists("CRM Lead Source", "Website"):
                lead_data["source"] = "Website"
            lead = frappe.get_doc(lead_data)
            lead.flags.ignore_permissions = True
            lead.insert()
            lead_name = lead.name

        lead_doc = frappe.get_doc("CRM Lead", lead_name)
        lead_doc.add_comment(
            "Comment",
            f"<strong>Website Live Chat Inquiry</strong><br>"
            f"<strong>Page:</strong> {frappe.utils.escape_html(page_url or '-')}<br>"
            f"<strong>Phone:</strong> {frappe.utils.escape_html(phone or '-')}<br>"
            f"<strong>Message:</strong> {frappe.utils.escape_html(message)}",
        )

        sales_email = (
            frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "email_id")
            or "sales@a1its.net"
        )
        lead_url = frappe.utils.get_url(f"/crm/leads/{lead_name}")

        try:
            frappe.sendmail(
                recipients=[sales_email],
                sender=sales_email,
                subject=f"New Website Live Chat Message from {name}",
                message=f"""
                <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
                  <h2 style="color:#0f766e;margin-bottom:8px;">New Website Live Chat Inquiry</h2>
                  <p><strong>Name:</strong> {frappe.utils.escape_html(name)}<br>
                  <strong>Email:</strong> {frappe.utils.escape_html(email)}<br>
                  <strong>Phone:</strong> {frappe.utils.escape_html(phone or '-')}<br>
                  <strong>Page:</strong> {frappe.utils.escape_html(page_url or '-')}</p>
                  <div style="background:#f8fafc;border-left:3px solid #0f766e;padding:10px 12px;margin:12px 0;">
                    {frappe.utils.escape_html(message)}
                  </div>
                  <p><a href="{lead_url}" style="display:inline-block;padding:8px 14px;background:#0f766e;color:#fff;text-decoration:none;border-radius:6px;font-weight:bold;">Open Lead in Frappe CRM</a></p>
                </div>
                """,
                delayed=False,
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Live Chat Email Failed")

        frappe.db.commit()
        return {"status": "success", "lead": lead_name}
    finally:
        frappe.set_user(orig_user)

@frappe.whitelist(allow_guest=True)
def get_store_contact():
    phone = (frappe.db.get_single_value("Contact Us Settings", "phone") or "084 027 7327").strip()
    email = (frappe.db.get_single_value("Contact Us Settings", "email_id") or "sales@a1its.net").strip()
    raw_banner = (frappe.db.get_single_value("Website Settings", "banner_html") or "").strip()
    banner_html = "" if frappe.utils.strip_html(raw_banner).strip() == "" else raw_banner
    enable_checkout = int(bool(frappe.db.get_single_value("Webshop Settings", "enable_checkout")))
    enable_guest_checkout = int(bool(frappe.db.get_single_value("Webshop Settings", "enable_guest_checkout")))
    enable_cod = int(bool(frappe.db.get_single_value("Webshop Settings", "enable_cod")))
    default_company = (
        frappe.db.get_single_value("Webshop Settings", "company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
        or ""
    )
    logo_url = (
        frappe.db.get_single_value("Website Settings", "app_logo")
        or frappe.db.get_single_value("Website Settings", "banner_image")
        or (frappe.db.get_value("Company", default_company, "company_logo") if default_company else "")
        or ""
    ).strip()
    brand_name = (
        frappe.db.get_single_value("Website Settings", "app_name")
        or default_company
        or "PrintStoreAmaze"
    ).strip()

    digits = "".join(ch for ch in phone if ch.isdigit())
    wa_number = "27" + digits[1:] if digits.startswith("0") and len(digits) == 10 else digits

    return {
        "phone": phone,
        "tel_href": "tel:" + digits,
        "wa_number": wa_number,
        "email": email,
        "enable_checkout": enable_checkout,
        "enable_guest_checkout": enable_guest_checkout,
        "enable_cod": enable_cod,
        "cod_delivery_charge": float(frappe.db.get_single_value("Webshop Settings", "cod_delivery_charge") or 150),
        "cod_free_delivery_over": float(frappe.db.get_single_value("Webshop Settings", "cod_free_delivery_over") or 1500),
        "cod_delivery_charge": float(frappe.db.get_single_value("Webshop Settings", "cod_delivery_charge") or 150),
        "cod_free_delivery_over": float(frappe.db.get_single_value("Webshop Settings", "cod_free_delivery_over") or 1500),
        "logo_url": logo_url,
        "brand_name": brand_name,
        "announcement_html": banner_html
        or "<strong>FREE delivery</strong> on orders over R1,500 ex VAT &nbsp;|&nbsp; Fast turnaround &amp; free digital artwork",
    }




@frappe.whitelist(allow_guest=True)
def submit_artwork_inquiry():
    form = frappe.form_dict
    full_name = (form.get("full_name") or "").strip()
    email = (form.get("email") or "").strip()
    phone = (form.get("phone") or "").strip()
    company = (form.get("company") or "").strip()
    product_interest = (form.get("product_interest") or "").strip()
    quantity = (form.get("quantity") or "").strip()
    branding_method = (form.get("branding_method") or "").strip()
    deadline = (form.get("deadline") or "").strip()
    notes = (form.get("notes") or "").strip()

    if not full_name or not email:
        frappe.throw("Please provide your full name and work email address.")

    lead_name = frappe.db.get_value("Lead", {"email_id": email}, "name")
    if not lead_name:
        lead = frappe.get_doc({
            "doctype": "Lead",
            "lead_name": full_name,
            "email_id": email,
            "mobile_no": phone,
            "company_name": company,
            "source": "Website",
        })
        lead.flags.ignore_permissions = True
        lead.insert()
        lead_name = lead.name

    lead_doc = frappe.get_doc("Lead", lead_name)

    # Save uploaded artwork file (if provided) and attach it to the Lead
    uploaded_file_url = ""
    uploaded_file_name = ""
    if frappe.request and frappe.request.files and "artwork_file" in frappe.request.files:
        file_storage = frappe.request.files["artwork_file"]
        if file_storage and file_storage.filename:
            content = file_storage.stream.read()
            if content:
                from frappe.utils.file_manager import save_file
                saved_file = save_file(
                    file_storage.filename,
                    content,
                    "Lead",
                    lead_name,
                    is_private=1,
                )
                uploaded_file_url = saved_file.file_url
                uploaded_file_name = file_storage.filename

    summary_html = (
        f"<strong>PrintStoreAmaze Artwork &amp; Quote Inquiry</strong><br>"
        f"<strong>Company:</strong> {frappe.utils.escape_html(company or '-')}<br>"
        f"<strong>Phone:</strong> {frappe.utils.escape_html(phone or '-')}<br>"
        f"<strong>Products / SKUs:</strong> {frappe.utils.escape_html(product_interest or '-')}<br>"
        f"<strong>Estimated Qty:</strong> {frappe.utils.escape_html(quantity or '-')}<br>"
        f"<strong>Branding Technique:</strong> {frappe.utils.escape_html(branding_method or '-')}<br>"
        f"<strong>Required By:</strong> {frappe.utils.escape_html(deadline or '-')}<br>"
        f"<strong>Artwork File:</strong> {frappe.utils.escape_html(uploaded_file_name or 'None uploaded')}<br>"
        f"<strong>Notes:</strong> {frappe.utils.escape_html(notes or '-')}"
    )
    lead_doc.add_comment("Comment", summary_html)

    sales_email = (
        frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "email_id")
        or "sales@a1its.net"
    )
    lead_url = frappe.utils.get_url(f"/crm/leads/{lead_name}")
    full_file_link = frappe.utils.get_url(uploaded_file_url) if uploaded_file_url else ""

    try:
        frappe.sendmail(
            recipients=[sales_email],
            sender=sales_email,
            subject=f"PrintStoreAmaze Artwork & Quote Request: {company or full_name}",
            message=f"""
            <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
              <h2 style="color:#0f766e;margin-bottom:8px;">New Artwork &amp; Quote Submission</h2>
              <p>{summary_html}</p>
              {f'<p><strong>Download Artwork:</strong> <a href="{full_file_link}">{frappe.utils.escape_html(uploaded_file_name)}</a></p>' if full_file_link else ''}
              <p><a href="{lead_url}" style="display:inline-block;padding:8px 14px;background:#0f766e;color:#fff;text-decoration:none;border-radius:6px;font-weight:bold;">Open Lead in ERPNext</a></p>
            </div>
            """,
            delayed=False,
        )
        frappe.sendmail(
            recipients=[email],
            sender=sales_email,
            subject="PrintStoreAmaze – We Received Your Artwork & Quote Request",
            message=f"""
            <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
              <h2 style="color:#0f766e;margin-bottom:8px;">Artwork &amp; Quote Request Received</h2>
              <p>Hi {frappe.utils.escape_html(full_name)},</p>
              <p>Thank you for reaching out to <strong>PrintStoreAmaze</strong>. Our branding specialists have received your details{f' and artwork file (<strong>{frappe.utils.escape_html(uploaded_file_name)}</strong>)' if uploaded_file_name else ''}, and will prepare your quote and <strong>free digital mockup</strong> shortly.</p>
              <p style="font-size:12px;color:#64748b;">Need immediate assistance? Call or WhatsApp us on <strong>084 027 7327</strong>.</p>
            </div>
            """,
            delayed=False,
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Artwork Inquiry Email Failed")

    return {"status": "success", "lead": lead_name}


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=6, seconds=60)
def submit_guest_checkout(
    full_name,
    email,
    phone="",
    company="",
    address_line1="",
    city="",
    state="",
    pincode="",
    notes="",
    payment_method="payfast",
    shipping_rate=None,
    shipping_service="",
    challenge_token="",
    challenge_answer="",
    website_url="",
):
    if not full_name or not email:
        frappe.throw("Please enter your full name and email address.")

    from webshop.webshop.shopping_cart.cart import _get_cart_quotation

    doc = None
    try:
        quote_obj = _get_cart_quotation()
        doc = quote_obj.get("doc") if isinstance(quote_obj, dict) else quote_obj
    except Exception:
        doc = None

    if not doc or not getattr(doc, "items", None):
        party_cookie = frappe.request.cookies.get("party_name") if frappe.request else None
        filters = {"order_type": "Shopping Cart", "docstatus": 0}
        if party_cookie:
            filters["party_name"] = party_cookie
        else:
            filters["contact_email"] = "Guest"

        q_name = frappe.db.get_value("Quotation", filters, "name", order_by="modified desc")
        if q_name:
            doc = frappe.get_doc("Quotation", q_name)

    if not doc or not getattr(doc, "items", None):
        frappe.throw("Your cart is currently empty.")

    orig_user = frappe.session.user
    frappe.set_user("Administrator")
    try:
        return _process_guest_checkout_as_admin(
            doc, full_name, email, phone, company, address_line1, city, state, pincode, notes, payment_method, shipping_rate, shipping_service
        )
    finally:
        frappe.set_user(orig_user)


def _process_guest_checkout_as_admin(
    doc, full_name, email, phone, company, address_line1, city, state, pincode, notes, payment_method="payfast", shipping_rate=None, shipping_service=""
):
    enable_checkout = bool(frappe.db.get_single_value("Webshop Settings", "enable_checkout"))

    # Mode A: Direct Online Checkout (Sales Order + Payment Gateway Redirect)
    if enable_checkout:
        if not address_line1 or not city:
            frappe.throw("Please enter your delivery street address and city.")

        customer_label = company.strip() or full_name.strip()
        customer_name = frappe.db.get_value("Customer", {"customer_name": customer_label}, "name")

        if not customer_name:
            # Check if a Contact with this email is already linked to a Customer
            contact_name = frappe.db.get_value("Contact", {"email_id": email}, "name")
            if contact_name:
                customer_name = frappe.db.get_value(
                    "Dynamic Link",
                    {"parent": contact_name, "parenttype": "Contact", "link_doctype": "Customer"},
                    "link_name",
                )

        if not customer_name:
            customer_group = (
                frappe.db.get_single_value("Webshop Settings", "default_customer_group")
                or frappe.db.get_single_value("Selling Settings", "customer_group")
                or "All Customer Groups"
            )
            territory = (
                frappe.db.get_single_value("Selling Settings", "territory")
                or frappe.db.get_single_value("Selling Settings", "territory")
                or "South Africa"
            )
            cust = frappe.get_doc({
                "doctype": "Customer",
                "customer_name": customer_label,
                "customer_type": "Company" if company.strip() else "Individual",
                "customer_group": customer_group,
                "territory": territory,
            })
            cust.flags.ignore_permissions = True
            cust.insert()
            customer_name = cust.name

        # Create or reuse Contact linked to Customer
        contact_name = frappe.db.get_value("Contact", {"email_id": email}, "name")
        if not contact_name:
            parts = full_name.strip().split(" ", 1)
            contact = frappe.get_doc({
                "doctype": "Contact",
                "first_name": parts[0],
                "last_name": parts[1] if len(parts) > 1 else "",
                "email_ids": [{"email_id": email, "is_primary": 1}],
                "phone_nos": [{"phone": phone, "is_primary_mobile_no": 1}] if phone else [],
                "links": [{"link_doctype": "Customer", "link_name": customer_name}],
            })
            contact.flags.ignore_permissions = True
            contact.insert()
            contact_name = contact.name

        # Create Shipping Address linked to Customer
        addr = frappe.get_doc({
            "doctype": "Address",
            "address_title": customer_label,
            "address_type": "Shipping",
            "address_line1": address_line1.strip(),
            "city": city.strip(),
            "state": state.strip(),
            "pincode": pincode.strip(),
            "country": frappe.db.get_default("country") or "South Africa",
            "email_id": email,
            "phone": phone,
            "links": [{"link_doctype": "Customer", "link_name": customer_name}],
        })
        addr.flags.ignore_permissions = True
        addr.insert()

        if contact_name and customer_name:
            if not frappe.db.exists(
                "Dynamic Link",
                {
                    "parenttype": "Contact",
                    "parent": contact_name,
                    "link_doctype": "Customer",
                    "link_name": customer_name,
                },
            ):
                c_doc = frappe.get_doc("Contact", contact_name)
                c_doc.append("links", {"link_doctype": "Customer", "link_name": customer_name})
                c_doc.flags.ignore_permissions = True
                c_doc.save()

        doc.quotation_to = "Customer"
        doc.party_name = customer_name
        doc.customer_name = customer_label
        doc.contact_person = contact_name
        doc.contact_display = full_name
        doc.contact_email = email
        doc.contact_mobile = phone
        doc.shipping_address_name = addr.name
        doc.customer_address = addr.name
        if notes:
            doc.terms = notes

        is_cod = (payment_method or "").strip().lower() == "cod"
        if is_cod and not bool(frappe.db.get_single_value("Webshop Settings", "enable_cod")):
            frappe.throw("Cash on Delivery is currently disabled.")

        default_fee = float(frappe.db.get_single_value("Webshop Settings", "cod_delivery_charge") or 0)
        free_over = float(frappe.db.get_single_value("Webshop Settings", "cod_free_delivery_over") or 0)
        cart_net = float(doc.net_total or doc.total or sum((i.amount or 0) for i in doc.items))
        if free_over > 0 and cart_net >= free_over:
            chosen_fee = 0.0
        else:
            server_rates_res = get_webshop_shipping_rates(
                address_line1=address_line1,
                city=city,
                state=state,
                pincode=pincode,
                cart_total=cart_net,
            ) or {}
            valid_rates = server_rates_res.get("rates") or []
            matched_fee = None
            req_service = (shipping_service or "").strip()
            req_rate = float(shipping_rate) if (shipping_rate is not None and str(shipping_rate).strip() != "") else None
            norm = lambda s: " ".join((s or "").replace("—", "-").replace("–", "-").split()).lower()
            req_norm = norm(req_service)
            for rt in valid_rates:
                rt_val = float(rt.get("rate_ex_vat") or 0)
                label = f"{rt.get('carrier', '')} - {rt.get('service_name', '')}".strip()
                if req_norm and req_norm == norm(label):
                    matched_fee = rt_val
                    break
            if matched_fee is None and req_rate is not None:
                for rt in valid_rates:
                    rt_val = float(rt.get("rate_ex_vat") or 0)
                    if abs(rt_val - req_rate) < 0.05:
                        matched_fee = rt_val
                        break
            if matched_fee is not None:
                chosen_fee = matched_fee
            elif valid_rates:
                chosen_fee = float(valid_rates[0].get("rate_ex_vat") or default_fee)
            else:
                chosen_fee = default_fee
        if chosen_fee > 0:
            cod_item_code = "COD-DELIVERY"
            delivery_label = (shipping_service or "").strip() or "Courier Delivery Fee"
            if not frappe.db.exists("Item", cod_item_code):
                item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups"
                cod_item = frappe.get_doc({
                    "doctype": "Item",
                    "item_code": cod_item_code,
                    "item_name": delivery_label,
                    "item_group": item_group,
                    "stock_uom": "Nos",
                    "is_stock_item": 0,
                    "is_sales_item": 1,
                    "description": "Nationwide courier delivery fee (orders under free delivery threshold)",
                })
                cod_item.flags.ignore_permissions = True
                cod_item.insert()
            if not frappe.db.exists("Website Item", {"item_code": cod_item_code}):
                wi = frappe.get_doc({
                    "doctype": "Website Item",
                    "item_code": cod_item_code,
                    "web_item_name": delivery_label,
                    "published": 0,
                })
                wi.flags.ignore_permissions = True
                wi.insert()
            if not any(i.item_code == cod_item_code for i in doc.items):
                doc.append("items", {
                    "item_code": cod_item_code,
                    "item_name": delivery_label,
                    "qty": 1,
                    "rate": chosen_fee,
                })
            doc.calculate_taxes_and_totals()

        if not doc.taxes:
            tax_template = (
                frappe.db.get_value("Sales Taxes and Charges Template", {"is_default": 1, "company": doc.company}, "name")
                or frappe.db.get_value("Sales Taxes and Charges Template", {"company": doc.company}, "name")
            )
            if tax_template:
                doc.taxes_and_charges = tax_template
                doc.set_taxes()
                doc.calculate_taxes_and_totals()

        doc.flags.ignore_permissions = True
        doc.save()
        doc.submit()

        from erpnext.selling.doctype.quotation.quotation import make_sales_order

        so = make_sales_order(doc.name)
        so.delivery_date = frappe.utils.add_days(frappe.utils.nowdate(), 7)
        if is_cod:
            so.terms = ((so.terms + "\n") if so.terms else "") + "Payment Method: Cash on Delivery (COD) — Collect payment upon delivery."
        total_order_kg = 0.0
        for row in so.items:
            if row.item_code == "COD-DELIVERY":
                continue
            info = frappe.db.get_value(
                "Item",
                row.item_code,
                ["weight_per_unit", "weight_uom", "length_cm", "width_cm", "height_cm"],
                as_dict=True,
            ) or {}
            w = float(info.get("weight_per_unit") or 0)
            if (info.get("weight_uom") or "Kg").strip().lower() in ("g", "gram", "grams"):
                w = w / 1000.0
            row_kg = round(w * float(row.qty or 1), 3)
            total_order_kg += row_kg
            l, wd, h = int(info.get("length_cm") or 25), int(info.get("width_cm") or 20), int(info.get("height_cm") or 15)
            dim_str = f"{l}×{wd}×{h} cm"
            row.psa_dimensions = dim_str
            row.psa_total_weight = row_kg
            spec_line = f"Size: {dim_str} | Weight: {row_kg:.2f} kg"
            if spec_line not in (row.description or ""):
                row.description = ((row.description + "<br>") if row.description else "") + spec_line

        if total_order_kg > 0:
            so.terms = ((so.terms + "\n") if so.terms else "") + f"Shipment Total Weight: {total_order_kg:.2f} kg"

        so.flags.ignore_permissions = True
        so.insert()
        so.submit()

        if hasattr(frappe.local, "cookie_manager"):
            frappe.local.cookie_manager.delete_cookie("party_name")

        # Redirect to Payment Request if payment gateway is configured on Webshop Settings
        redirect_url = f"/orders/{so.name}"
        payment_gateway_account = (
            frappe.db.get_single_value("Webshop Settings", "payment_gateway_account")
            or frappe.db.get_value("Payment Gateway Account", {"is_default": 1}, "name")
            or "Payfast - ZAR - AD"
        )
        if is_cod:
            frappe.db.commit()
            return {
                "status": "success",
                "mode": "cod_order",
                "order_id": so.name,
                "grand_total": float(so.grand_total or 0),
                "redirect_url": f"/orders/{so.name}",
            }

        if payment_gateway_account and so.grand_total > 0:
            from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

            pr = make_payment_request(
                dt="Sales Order",
                dn=so.name,
                recipient_id=email,
                payment_gateway_account=payment_gateway_account,
                mute_email=1,
                submit_doc=1,
                return_doc=1,
            )
            pr_name = pr.get("name") if isinstance(pr, dict) else pr.name
            pr_doc = frappe.get_doc("Payment Request", pr_name)
            if pr_doc.payment_url:
                redirect_url = pr_doc.payment_url
            elif hasattr(pr_doc, "get_payment_url"):
                redirect_url = pr_doc.get_payment_url()

        frappe.db.commit()
        return {
            "status": "success",
            "mode": "order",
            "order_id": so.name,
            "redirect_url": redirect_url,
        }

    # Mode B: Quote Request Mode (when Enable Checkout is unchecked)
    lead_name = frappe.db.get_value("Lead", {"email_id": email}, "name")
    if not lead_name:
        lead = frappe.get_doc({
            "doctype": "Lead",
            "lead_name": full_name,
            "email_id": email,
            "mobile_no": phone,
            "company_name": company,
            "source": "Website",
        })
        lead.flags.ignore_permissions = True
        lead.insert()
        lead_name = lead.name

    doc.quotation_to = "Lead"
    doc.party_name = lead_name
    doc.customer_name = company or full_name
    doc.contact_display = full_name
    doc.contact_email = email
    doc.contact_mobile = phone
    if notes:
        doc.terms = notes

    doc.flags.ignore_permissions = True
    doc.save()
    doc.submit()
    frappe.db.commit()

    if hasattr(frappe.local, "cookie_manager"):
        frappe.local.cookie_manager.delete_cookie("party_name")

    return {
        "status": "success",
        "mode": "quote",
        "quotation_id": doc.name,
    }


@frappe.whitelist(allow_guest=True)
def guest_safe_update_cart(item_code, qty, additional_notes=None, with_items=False, increment=0):
    from webshop.webshop.shopping_cart import cart as webshop_cart

    def _run_update():
        target_qty = float(qty or 0)
        if int(frappe.utils.cint(increment)) == 1 and target_qty > 0:
            try:
                q_doc = webshop_cart._get_cart_quotation()
                if q_doc:
                    existing_qty = sum(float(i.qty or 0) for i in (q_doc.items or []) if i.item_code == item_code)
                    if existing_qty > 0:
                        target_qty = existing_qty + target_qty
            except Exception:
                pass

        res = webshop_cart.update_cart(
            item_code=item_code,
            qty=target_qty,
            additional_notes=additional_notes,
            with_items=with_items,
        )
        try:
            updated_q = webshop_cart._get_cart_quotation()
            if updated_q and isinstance(res, dict):
                res["total_qty"] = int(sum(float(i.qty or 0) for i in (updated_q.items or [])))
        except Exception:
            pass
        return res

    if frappe.session.user == "Guest":
        frappe.flags.ignore_permissions = True
        orig_get_settings = webshop_cart.get_shopping_cart_settings

        def _guest_cart_settings():
            settings = orig_get_settings()
            settings.enable_checkout = 0
            return settings

        webshop_cart.get_shopping_cart_settings = _guest_cart_settings
        try:
            return _run_update()
        finally:
            webshop_cart.get_shopping_cart_settings = orig_get_settings

    return _run_update()


@frappe.whitelist(allow_guest=True)
def guest_redirect_on_action():
    if frappe.db.get_single_value("Webshop Settings", "enable_guest_checkout"):
        return "/cart"
    return frappe.db.get_single_value("Webshop Settings", "redirect_on_action") or "/login"
@frappe.whitelist(allow_guest=True)
def create_chat_lead(full_name="", email="", phone="", message=""):
    full_name = (full_name or "").strip() or "Website Chat Visitor"
    email = (email or "").strip()
    phone = (phone or "").strip()
    message = (message or "").strip()

    if not email and not phone:
        frappe.throw("Please provide an email address or phone number so our team can reply.")

    lead_name = None
    if email:
        lead_name = frappe.db.get_value("CRM Lead", {"email": email}, "name")
    if not lead_name and phone:
        lead_name = frappe.db.get_value("CRM Lead", {"mobile_no": phone}, "name")

    if not lead_name:
        parts = full_name.split(" ", 1)
        lead_doc = frappe.get_doc({
            "doctype": "CRM Lead",
            "first_name": parts[0],
            "last_name": parts[1] if len(parts) > 1 else "",
            "email": email,
            "mobile_no": phone,
            "source": "Website" if frappe.db.exists("CRM Lead Source", "Website") else None,
        })
        lead_doc.flags.ignore_permissions = True
        lead_doc.insert()
        lead_name = lead_doc.name
    else:
        lead_doc = frappe.get_doc("CRM Lead", lead_name)

    if message:
        comment_html = (
            f"<strong>PrintStoreAmaze Live Chat Enquiry</strong><br>"
            f"<strong>Name:</strong> {frappe.utils.escape_html(full_name)}<br>"
            f"<strong>Email:</strong> {frappe.utils.escape_html(email or '-')}<br>"
            f"<strong>Phone / WhatsApp:</strong> {frappe.utils.escape_html(phone or '-')}<br>"
            f"<strong>Message:</strong> {frappe.utils.escape_html(message)}"
        )
        lead_doc.add_comment("Comment", comment_html)

    sales_email = (
        frappe.db.get_value("Contact Us Settings", None, "email_id")
        or frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "email_id")
        or "sales@a1its.net"
    )
    crm_url = frappe.utils.get_url(f"/crm/leads/{lead_name}")

    try:
        frappe.sendmail(
            recipients=[sales_email],
            sender=sales_email,
            subject=f"New CRM Lead (Live Chat): {full_name}",
            message=f"""
            <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:560px;">
              <h3 style="color:#0f766e;margin-bottom:8px;">New Website Live Chat Enquiry</h3>
              <p><strong>Name:</strong> {frappe.utils.escape_html(full_name)}<br>
              <strong>Email:</strong> {frappe.utils.escape_html(email or '-')}<br>
              <strong>Phone:</strong> {frappe.utils.escape_html(phone or '-')}</p>
              <p><strong>Message:</strong><br>{frappe.utils.escape_html(message or '-')}</p>
              <p><a href="{crm_url}" style="display:inline-block;padding:8px 14px;background:#0f766e;color:#fff;text-decoration:none;border-radius:6px;font-weight:bold;">Open Lead in Frappe CRM</a></p>
            </div>
            """,
            delayed=False,
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Live Chat CRM Lead Email Failed")

    frappe.db.commit()
    return {"status": "success", "lead": lead_name}


def _build_cart_parcels(party_name=None, cart_id=None, qname_override=None):
    import math
    parcels = []
    qname = qname_override

    if not qname and cart_id and frappe.db.exists("Quotation", {"name": cart_id, "docstatus": 0}):
        qname = cart_id

    if not qname and party_name:
        qname = frappe.db.get_value(
            "Quotation",
            {"party_name": party_name, "order_type": "Shopping Cart", "docstatus": 0},
            "name",
            order_by="modified desc",
        )

    if not qname:
        try:
            from webshop.webshop.shopping_cart.cart import _get_cart_quotation
            quote_obj = _get_cart_quotation()
            doc = quote_obj.get("doc") if isinstance(quote_obj, dict) else quote_obj
            qname = doc.name if doc else None
        except Exception:
            qname = None

    items = (
        frappe.db.get_all(
            "Quotation Item",
            filters={"parent": qname},
            fields=["item_code", "qty"],
        )
        if qname
        else []
    )

    for row in items:
        if row.item_code == "COD-DELIVERY":
            continue
        qty = max(1, int(round(float(row.qty or 1))))
        item_info = frappe.db.get_value(
            "Item",
            row.item_code,
            ["weight_per_unit", "weight_uom", "length_cm", "width_cm", "height_cm"],
            as_dict=True,
        ) or {}
        w = float(item_info.get("weight_per_unit") or 0.5)
        uom = (item_info.get("weight_uom") or "Kg").strip().lower()
        if uom in ("g", "gram", "grams"):
            w = w / 1000.0
        w = max(0.1, round(w, 3))
        l = max(1.0, float(item_info.get("length_cm") or 25))
        wd = max(1.0, float(item_info.get("width_cm") or 20))
        h = max(1.0, float(item_info.get("height_cm") or 15))
        boxes_per_unit = 1
        box_weight = round(w / boxes_per_unit, 3)
        parcels.append({
            "length": l,
            "width": wd,
            "height": h,
            "weight": box_weight,
            "count": qty * boxes_per_unit,
        })

    return parcels or [{"length": 35, "width": 25, "height": 20, "weight": 2.0, "count": 1}]


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=25, seconds=60)
def get_webshop_shipping_rates(address_line1="", city="", state="Gauteng", pincode="", cart_total=0):
    active_qname = None
    server_cart_total = 0.0
    try:
        from webshop.webshop.shopping_cart.cart import _get_cart_quotation
        cookies = getattr(frappe, "request", None) and frappe.request.cookies or {}
        p_name = cookies.get("party_name")
        _qo = _get_cart_quotation(party_name=p_name) if p_name else _get_cart_quotation()
        _qdoc = _qo.get("doc") if isinstance(_qo, dict) else _qo
        if _qdoc and getattr(_qdoc, "name", None):
            active_qname = _qdoc.name
            server_cart_total = sum(
                float(i.amount or 0)
                for i in (getattr(_qdoc, "items", None) or [])
                if i.item_code != "COD-DELIVERY"
            )
    except Exception:
        active_qname = None
    cart_total = max(float(cart_total or 0), server_cart_total)
    flat_fee = float(frappe.db.get_single_value("Webshop Settings", "cod_delivery_charge") or 150)
    free_over = float(frappe.db.get_single_value("Webshop Settings", "cod_free_delivery_over") or 1500)

    init_cookies = getattr(frappe, "request", None) and frappe.request.cookies or {}
    init_parcels = _build_cart_parcels(party_name=init_cookies.get("party_name"), cart_id=init_cookies.get("cart_id"), qname_override=active_qname)
    init_boxes = sum(int(x.get("count") or 1) for x in init_parcels)
    init_kg = round(sum(float(x.get("weight") or 0) * int(x.get("count") or 1) for x in init_parcels), 2)
    init_dims = ", ".join(f"{int(x['length'])}×{int(x['width'])}×{int(x['height'])}cm" for x in init_parcels[:2])
    init_summary = f"{init_boxes} parcel(s) • {init_kg} kg ({init_dims} each)"

    if free_over > 0 and cart_total >= free_over:
        return {
            "source": "free_threshold",
            "parcel_summary": init_summary,
            "rates": [
                {
                    "carrier": "PrintStoreAmaze Courier",
                    "service_name": "FREE Nationwide Delivery (Order over threshold)",
                    "rate_ex_vat": 0.0,
                }
            ],
        }

    bobgo_enabled = bool(frappe.db.exists("DocType", "BobGo") and frappe.db.get_single_value("BobGo", "enabled"))
    if bobgo_enabled and (city or pincode):
        cookies = getattr(frappe, "request", None) and frappe.request.cookies or {}
        guest_party = cookies.get("party_name")
        guest_cart_id = cookies.get("cart_id")
        orig_user = frappe.session.user
        frappe.set_user("Administrator")
        cart_parcels = _build_cart_parcels(party_name=guest_party, cart_id=guest_cart_id, qname_override=active_qname)
        try:
            from bobgoshipping.bobgoshipping.doctype.bobgo.bobgo import get_bobgo_utils
            from bobgoshipping.bobgoshipping.utils import get_address

            default_company = (
                frappe.db.get_single_value("Webshop Settings", "company")
                or frappe.db.get_single_value("Global Defaults", "default_company")
            )
            pickup_addr_name = frappe.db.get_value(
                "Dynamic Link",
                {"link_doctype": "Company", "link_name": default_company, "parenttype": "Address"},
                "parent",
            )
            if pickup_addr_name:
                pickup_address = get_address(pickup_addr_name)
            else:
                pickup_address = frappe._dict({
                    "address_line1": "Witpoortjie",
                    "city": "Roodepoort",
                    "state": "Gauteng",
                    "pincode": "1724",
                    "country": "South Africa",
                })

            delivery_address = frappe._dict({
                "address_line1": address_line1 or city or "Delivery Address",
                "city": city or "Johannesburg",
                "state": state or "Gauteng",
                "pincode": pincode or "2000",
                "country": "South Africa",
            })

            contact_stub = frappe._dict({
                "first_name": "Store",
                "last_name": "Customer",
                "email_id": frappe.db.get_single_value("Contact Us Settings", "email_id") or "sales@a1its.net",
                "phone": "0840277327",
                "mobile_no": "0840277327",
            })

            parcels = cart_parcels
            def _to_bobgo_api_parcels(parcels):
                import math
                out = []
                for x in parcels:
                    w = float(x.get("weight") or 0.5)
                    cnt = int(x.get("count") or 1)
                    boxes = 1 if w <= 30.0 else max(1, math.ceil(w / 25.0))
                    out.append({
                        "length": x.get("length", 25),
                        "width": x.get("width", 20),
                        "height": x.get("height", 15),
                        "weight": round(w / boxes, 3),
                        "count": cnt * boxes,
                    })
                return out

            bobgo = get_bobgo_utils()
            raw_rates = (
                bobgo.get_available_services(
                    pickup_address=pickup_address,
                    delivery_address=delivery_address,
                    parcels=cart_parcels,
                    pickup_contact=contact_stub,
                    delivery_contact=contact_stub,
                    value_of_goods=cart_total or 500,
                )
                or []
            )

            live_rates = []
            for item in raw_rates:
                if "total_price" not in item:
                    continue
                price_val = float(item.get("total_price") or 0)
                # Convert to ex-VAT if Bob Go returns VAT-inclusive rate
                rate_ex_vat = round(price_val / 1.15, 2)
                live_rates.append({
                    "carrier": item.get("carrier") or "Courier",
                    "service_name": item.get("service_name") or item.get("service_level_name") or "Standard Courier",
                    "rate_ex_vat": rate_ex_vat,
                })

            live_rates.sort(key=lambda x: x["rate_ex_vat"])
            if live_rates:
                tot_boxes = sum(int(x.get("count") or 1) for x in cart_parcels)
                tot_kg = round(sum(float(x.get("weight") or 0) * int(x.get("count") or 1) for x in cart_parcels), 2)
                dims_txt = ", ".join(f"{int(x['length'])}×{int(x['width'])}×{int(x['height'])}cm" for x in cart_parcels[:2])
                summary = f"{tot_boxes} parcel(s) • {tot_kg} kg ({dims_txt} each)"
                return {"source": "bobgo", "rates": live_rates, "parcel_summary": summary}
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Webshop BobGo Rate Lookup Failed")
        finally:
            frappe.set_user(orig_user)

    flat_cookies = getattr(frappe, "request", None) and frappe.request.cookies or {}
    p_list = _build_cart_parcels(party_name=flat_cookies.get("party_name"), cart_id=flat_cookies.get("cart_id"), qname_override=active_qname)
    tot_boxes = sum(int(x.get("count") or 1) for x in p_list)
    tot_kg = round(sum(float(x.get("weight") or 0) * int(x.get("count") or 1) for x in p_list), 2)
    dims_txt = ", ".join(f"{int(x['length'])}×{int(x['width'])}×{int(x['height'])}cm" for x in p_list[:2])
    divisor = float(frappe.db.get_single_value("Webshop Settings", "volumetric_weight_divisor") or 4000) or 4000.0
    per_kg_rate = float(frappe.db.get_single_value("Webshop Settings", "road_freight_rate_per_kg") or 4.5)
    vol_kg = round(sum((float(x.get("length") or 0) * float(x.get("width") or 0) * float(x.get("height") or 0) / divisor) * int(x.get("count") or 1) for x in p_list), 2)
    chargeable_kg = max(tot_kg, vol_kg)
    if chargeable_kg > 50:
        freight_fee = round(flat_fee + (chargeable_kg * per_kg_rate), 2)
        return {
            "source": "heavy_freight",
            "parcel_summary": f"{tot_boxes} parcel(s) • {tot_kg} kg ({dims_txt}) each",
            "rates": [
                {
                    "carrier": "Road Freight Courier",
                    "service_name": f"Heavy / Pallet Freight ({chargeable_kg} kg chargeable)",
                    "rate_ex_vat": freight_fee,
                }
            ],
        }

    return {
        "source": "flat_rate",
        "parcel_summary": f"{tot_boxes} parcel(s) • {tot_kg} kg ({dims_txt}) each",
        "rates": [
            {
                "carrier": "Standard Courier",
                "service_name": "Nationwide Door-to-Door Courier",
                "rate_ex_vat": flat_fee,
            }
        ],
    }


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=20, seconds=60)
def get_cod_challenge():
    import random
    import uuid

    a = random.randint(2, 12)
    b = random.randint(1, 9)
    token = uuid.uuid4().hex
    frappe.cache().set_value(f"psa_cod_cap:{token}", str(a + b), expires_in_sec=300)
    return {
        "token": token,
        "question": f"What is {a} + {b}?",
    }


def auto_create_material_request_for_so(doc, method=None):
    """Automatically create & submit a linked Material Request based on Webshop Settings."""
    if not doc or doc.doctype != "Sales Order":
        return

    enabled = bool(frappe.db.get_single_value("Webshop Settings", "auto_create_material_request"))
    if not enabled:
        return

    already_exists = frappe.db.exists(
        "Material Request Item",
        {"sales_order": doc.name, "docstatus": ["<", 2]},
    )
    if already_exists:
        return

    mr_type = (frappe.db.get_single_value("Webshop Settings", "auto_mr_type") or "Purchase").strip()
    only_shortage = bool(frappe.db.get_single_value("Webshop Settings", "auto_mr_only_shortage"))

    mr_items = []
    for row in doc.items:
        if row.item_code == "COD-DELIVERY":
            continue
        is_stock = frappe.db.get_value("Item", row.item_code, "is_stock_item")
        if not is_stock:
            continue

        req_qty = float(row.qty or 0)
        if only_shortage and row.warehouse:
            avail_qty = float(
                frappe.db.get_value(
                    "Bin",
                    {"item_code": row.item_code, "warehouse": row.warehouse},
                    "actual_qty",
                )
                or 0
            )
            req_qty = max(0.0, req_qty - max(0.0, avail_qty))

        if req_qty <= 0:
            continue

        mr_items.append({
            "item_code": row.item_code,
            "item_name": row.item_name,
            "description": row.description,
            "qty": req_qty,
            "uom": row.uom,
            "stock_uom": row.stock_uom,
            "conversion_factor": row.conversion_factor or 1,
            "warehouse": row.warehouse,
            "schedule_date": doc.delivery_date or frappe.utils.add_days(frappe.utils.nowdate(), 3),
            "sales_order": doc.name,
            "sales_order_item": row.name,
        })

    if not mr_items:
        return

    mr = frappe.get_doc({
        "doctype": "Material Request",
        "material_request_type": mr_type,
        "company": doc.company,
        "transaction_date": frappe.utils.nowdate(),
        "schedule_date": doc.delivery_date or frappe.utils.add_days(frappe.utils.nowdate(), 3),
        "items": mr_items,
    })
    mr.flags.ignore_permissions = True
    mr.insert()
    mr.submit()
    frappe.msgprint(
        f"Material Request <b>{mr.name}</b> ({mr_type}) automatically generated for Sales Order <b>{doc.name}</b>.",
        alert=True,
    )


@frappe.whitelist(allow_guest=True)
def get_promo_banner():
    enabled = bool(frappe.db.get_single_value("Webshop Settings", "enable_promo_banner"))
    if not enabled:
        return {"enabled": 0}
    return {
        "enabled": 1,
        "text": frappe.db.get_single_value("Webshop Settings", "promo_banner_text")
        or "SPECIAL PROMOTION: Bulk Discounts + FREE Digital Artwork Mockups!",
        "btn_text": frappe.db.get_single_value("Webshop Settings", "promo_banner_btn_text") or "Shop Now →",
        "btn_link": frappe.db.get_single_value("Webshop Settings", "promo_banner_btn_link") or "/all-products",
    }


@frappe.whitelist(allow_guest=True)
def get_google_marketing_config():
    return {
        "gtm_id": (frappe.db.get_single_value("Webshop Settings", "google_gtm_id") or "").strip(),
        "ga4_id": (frappe.db.get_single_value("Webshop Settings", "google_ga4_id") or "").strip(),
        "ads_conversion_id": (frappe.db.get_single_value("Webshop Settings", "google_ads_conversion_id") or "").strip(),
        "meta_pixel_id": (frappe.db.get_single_value("Webshop Settings", "meta_pixel_id") or "").strip(),
    }


@frappe.whitelist(allow_guest=True)
def google_merchant_feed():
    from xml.sax.saxutils import escape

    enabled = bool(frappe.db.get_single_value("Webshop Settings", "enable_google_merchant_feed"))
    if not enabled:
        frappe.throw("Google Merchant Feed is disabled in Webshop Settings.", frappe.PermissionError)

    base_url = frappe.utils.get_url().rstrip("/")
    store_name = frappe.db.get_single_value("Website Settings", "app_name") or "Storefront"
    price_list = frappe.db.get_single_value("Webshop Settings", "price_list") or "Standard Selling"

    web_items = frappe.get_all(
        "Website Item",
        filters={"published": 1},
        fields=["item_code", "web_item_name", "route", "website_image", "short_description", "description", "brand"],
    )

    xml_items = []
    for wi in web_items:
        if wi.item_code == "COD-DELIVERY":
            continue
        price = frappe.db.get_value(
            "Item Price",
            {"item_code": wi.item_code, "price_list": price_list, "selling": 1},
            "price_list_rate",
        )
        if not price or float(price) <= 0:
            continue

        # Google Merchant Center South Africa requires VAT-inclusive ZAR prices
        price_incl_vat = round(float(price) * 1.15, 2)
        link = f"{base_url}/{(wi.route or '').lstrip('/')}"
        img = wi.website_image or ""
        if img and not img.startswith("http"):
            img = f"{base_url}/{img.lstrip('/')}"
        desc = frappe.utils.strip_html_tags(wi.short_description or wi.description or wi.web_item_name or "")[:4900]
        brand = wi.brand or store_name

        avail = "in_stock"
        actual_qty = frappe.db.sql(
            "SELECT COALESCE(SUM(actual_qty), 0) FROM `tabBin` WHERE item_code=%s", wi.item_code
        )[0][0]
        if float(actual_qty or 0) <= 0:
            avail = "preorder"

        xml_items.append(f"""    <item>
      <g:id>{escape(wi.item_code)}</g:id>
      <g:title>{escape((wi.web_item_name or wi.item_code)[:150])}</g:title>
      <g:description>{escape(desc or wi.web_item_name or wi.item_code)}</g:description>
      <g:link>{escape(link)}</g:link>
      {f"<g:image_link>{escape(img)}</g:image_link>" if img else ""}
      <g:condition>new</g:condition>
      <g:availability>{avail}</g:availability>
      <g:price>{price_incl_vat:.2f} ZAR</g:price>
      <g:brand>{escape(brand)}</g:brand>
      <g:mpn>{escape(wi.item_code)}</g:mpn>
    </item>""")

    xml_body = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:g="http://google.com">
  <channel>
    <title>{escape(store_name)} Product Feed</title>
    <link>{escape(base_url)}</link>
    <description>Google Merchant Center Product Feed</description>
{chr(10).join(xml_items)}
  </channel>
</rss>"""

    frappe.response["type"] = "page"
    frappe.response["page_name"] = "google-merchant-feed.xml"
    frappe.local.response.http_status_code = 200
    frappe.local.response.headers["Content-Type"] = "application/xml; charset=utf-8"
    frappe.local.response.data = xml_body


@frappe.whitelist()
def bulk_publish_items_to_website(item_codes):
    import json
    from webshop.webshop.doctype.website_item.website_item import make_website_item

    if isinstance(item_codes, str):
        item_codes = json.loads(item_codes)
    if not item_codes:
        return {"created": 0, "published": 0}

    created = 0
    published = 0
    for code in item_codes:
        if not code or code == "COD-DELIVERY":
            continue
        existing_wi = frappe.db.get_value("Website Item", {"item_code": code}, "name")
        if existing_wi:
            frappe.db.set_value("Website Item", existing_wi, "published", 1)
            published += 1
            continue
        if frappe.db.exists("Item", code):
            item_doc = frappe.get_doc("Item", code)
            make_website_item(item_doc.as_dict(), save=True)
            created += 1

    frappe.db.commit()
    return {"created": created, "published": published}


def _publish_single_item_worker(item_code):
    if not item_code or frappe.db.exists("Website Item", {"item_code": item_code}):
        return
    try:
        from webshop.webshop.doctype.website_item.website_item import make_website_item

        item_doc = frappe.get_doc("Item", item_code)
        make_website_item(item_doc.as_dict(), save=True)
        frappe.db.commit()
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"Auto-Publish Website Item Failed: {item_code}")


def auto_publish_item_on_insert(doc, method=None):
    """Queue Website Item creation after commit so webshop on_update never sees doc_before_save=None."""
    if not doc or doc.doctype != "Item":
        return
    if doc.disabled or doc.has_variants or not doc.is_sales_item or doc.item_code == "COD-DELIVERY":
        return

    enabled = bool(frappe.db.get_single_value("Webshop Settings", "auto_publish_new_items"))
    if not enabled:
        return

    frappe.enqueue(
        "promo_theme.api._publish_single_item_worker",
        item_code=doc.item_code,
        enqueue_after_commit=True,
    )


def sync_erpnext_lead_to_frappe_crm(doc, method=None):
    """Mirror new ERPNext Lead records into Frappe CRM (CRM Lead) if the crm app is installed."""
    if isinstance(doc, str):
        doc = frappe.db.get_value(
            "Lead",
            doc,
            ["name", "lead_name", "first_name", "email_id", "mobile_no", "phone", "company_name"],
            as_dict=True,
        )
    if not doc or not frappe.db.exists("DocType", "CRM Lead"):
        return

    email = (doc.get("email_id") or "").strip()
    if email and frappe.db.exists("CRM Lead", {"email": email}):
        return

    meta = frappe.get_meta("CRM Lead")
    valid_fields = {df.fieldname for df in meta.fields}

    full_name = (doc.get("lead_name") or doc.get("first_name") or email or "Website Lead").strip()
    first_name, _, last_name = full_name.partition(" ")

    default_status = None
    if frappe.db.exists("DocType", "CRM Lead Status"):
        default_status = (
            frappe.db.get_value("CRM Lead Status", {"name": "New"}, "name")
            or frappe.db.get_value("CRM Lead Status", {}, "name")
        )

    payload = {"doctype": "CRM Lead"}
    candidate_map = {
        "first_name": first_name or full_name,
        "last_name": last_name,
        "lead_name": full_name,
        "email": email,
        "mobile_no": (doc.get("mobile_no") or doc.get("phone") or "").strip(),
        "phone": (doc.get("phone") or doc.get("mobile_no") or "").strip(),
        "organization": (doc.get("company_name") or "").strip(),
        "company_name": (doc.get("company_name") or "").strip(),
        "status": default_status,
    }

    for k, v in candidate_map.items():
        if k in valid_fields and v:
            payload[k] = v

    try:
        crm_lead = frappe.get_doc(payload)
        crm_lead.flags.ignore_permissions = True
        crm_lead.insert()
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"Sync to Frappe CRM Lead Failed: {doc.get('name')}")


@frappe.whitelist(allow_guest=True)
def get_product_jsonld(route):
    """Return Schema.org Product JSON-LD payload if enabled in Webshop Settings."""
    if not bool(frappe.db.get_single_value("Webshop Settings", "enable_google_jsonld")):
        return None

    clean_route = (route or "").strip().lstrip("/")
    if not clean_route:
        return None

    wi = frappe.db.get_value(
        "Website Item",
        {"route": clean_route, "published": 1},
        ["item_code", "web_item_name", "item_name", "website_image", "short_description", "description", "brand"],
        as_dict=True,
    )
    if not wi:
        return None

    price_list = (
        frappe.db.get_single_value("Webshop Settings", "price_list")
        or frappe.db.get_single_value("Selling Settings", "selling_price_list")
        or "Standard Selling"
    )
    currency = frappe.db.get_value("Price List", price_list, "currency") or "ZAR"
    rate = float(
        frappe.db.get_value(
            "Item Price",
            {"item_code": wi.item_code, "price_list": price_list, "selling": 1},
            "price_list_rate",
        )
        or 0.0
    )

    site_url = frappe.utils.get_url().rstrip("/")
    img = (wi.website_image or "").strip()
    if img and not img.startswith("http"):
        img = f"{site_url}/{img.lstrip('/')}"

    qty = float(
        frappe.db.sql("SELECT COALESCE(SUM(actual_qty), 0) FROM `tabBin` WHERE item_code=%s", (wi.item_code,))[0][0]
        or 0.0
    )

    payload = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": wi.web_item_name or wi.item_name or wi.item_code,
        "sku": wi.item_code,
        "mpn": wi.item_code,
        "description": frappe.utils.strip_html(wi.short_description or wi.description or wi.web_item_name or ""),
        "url": f"{site_url}/{clean_route}",
        "brand": {
            "@type": "Brand",
            "name": wi.brand or frappe.defaults.get_global_default("company") or "PrintStoreAmaze",
        },
        "offers": {
            "@type": "Offer",
            "url": f"{site_url}/{clean_route}",
            "priceCurrency": currency,
            "price": f"{rate:.2f}",
            "availability": "https://schema.orgInStock" if qty > 0 else "https://schema.orgPreOrder",
            "itemCondition": "https://schema.orgNewCondition",
        },
    }
    if img:
        payload["image"] = [img]

    return payload


def _collect_item_images(wi_doc):
    """Return ordered, deduplicated list of image URLs from Website Image, Slideshow, and File attachments."""
    urls = []
    seen = set()

    def _add(url):
        u = (url or "").strip()
        if not u or u in seen:
            return
        lower = u.lower()
        if not (lower.startswith("http") or lower.startswith("/")) and "." not in lower:
            return
        if any(lower.endswith(ext) for ext in (".pdf", ".zip", ".csv", ".xlsx", ".doc", ".docx")):
            return
        seen.add(u)
        urls.append(u)

    _add(wi_doc.get("website_image"))

    if wi_doc.get("slideshow") and frappe.db.exists("Website Slideshow", wi_doc.get("slideshow")):
        slides = frappe.get_all(
            "Website Slideshow Item",
            filters={"parent": wi_doc.get("slideshow")},
            fields=["image"],
            order_by="idx asc",
        )
        for s in slides:
            _add(s.image)

    item_img = frappe.db.get_value("Item", wi_doc.get("item_code"), "image")
    _add(item_img)

    for dt, dn in (("Website Item", wi_doc.get("name")), ("Item", wi_doc.get("item_code"))):
        if not dn:
            continue
        files = frappe.get_all(
            "File",
            filters={"attached_to_doctype": dt, "attached_to_name": dn, "is_private": 0},
            fields=["file_url"],
            order_by="creation asc",
        )
        for f in files:
            _add(f.file_url)

    return urls


@frappe.whitelist(allow_guest=True)
def get_product_gallery(route):
    """Return all gallery images for a Website Item route."""
    clean_route = (route or "").strip().lstrip("/")
    if not clean_route:
        return []

    wi = frappe.db.get_value(
        "Website Item",
        {"route": clean_route, "published": 1},
        ["name", "item_code", "website_image", "slideshow"],
        as_dict=True,
    )
    if not wi:
        return []

    return _collect_item_images(wi)


@frappe.whitelist(allow_guest=True)
def get_listing_secondary_images(item_codes=None):
    """Return {item_code: second_image_url} for hover-swap on product cards."""
    if isinstance(item_codes, str):
        import json

        try:
            item_codes = json.loads(item_codes)
        except Exception:
            item_codes = [c.strip() for c in item_codes.split(",") if c.strip()]

    if not item_codes:
        return {}

    wis = frappe.get_all(
        "Website Item",
        filters={"item_code": ["in", list(set(item_codes))], "published": 1},
        fields=["name", "item_code", "website_image", "slideshow"],
    )

    out = {}
    for wi in wis:
        imgs = _collect_item_images(wi)
        if len(imgs) >= 2:
            out[wi.item_code] = imgs[1][1][1]
    return out


def extend_bootinfo(bootinfo):
    """Override Frappe v16 Desk left-strip app logo using Website Settings -> App Logo."""
    custom_logo = (
        frappe.db.get_single_value("Website Settings", "app_logo")
        or frappe.db.get_single_value("Navbar Settings", "app_logo")
        or "/files/a1its_logo1.png"
    )
    if not custom_logo or "erpnext-logo" in custom_logo or "frappe-framework-logo" in custom_logo:
        custom_logo = "/files/a1its_logo1.png"

    bootinfo.app_logo_url = custom_logo
    for app in bootinfo.get("app_data") or []:
        if app.get("app_name") in ("erpnext", "frappe", "promo_theme"):
            app["app_logo_url"] = custom_logo


@frappe.whitelist(allow_guest=True)
def register_a1its_merchant(
    full_name,
    email,
    phone="",
    business_name="",
    store_type="B2B & B2C Storefront",
    website_url="",
    challenge_token="",
    challenge_answer="",
):
    """Capture merchant onboarding registrations from a1its.net into ERPNext Lead & Frappe CRM."""
    if getattr(frappe.local, "response", None) is not None:
        frappe.local.response.setdefault("headers", {})
        frappe.local.response["headers"]["Access-Control-Allow-Origin"] = "*"

    if (website_url or "").strip():
        frappe.throw("Spam submission detected.")

    tok = (challenge_token or "").strip()
    ans = (challenge_answer or "").strip()
    expected = frappe.cache().get_value(f"psa_qtn_cap:{tok}") if tok else None
    if not expected or str(expected) != ans:
        frappe.throw("Verification failed. Please solve the security number check.")
    frappe.cache().delete_value(f"psa_qtn_cap:{tok}")

    full_name = (full_name or "").strip()
    email = (email or "").strip()
    phone = (phone or "").strip()
    business_name = (business_name or "").strip()
    store_type = (store_type or "B2B & B2C Storefront").strip()

    if not full_name or not email:
        frappe.throw("Please enter your full name and work email address.")

    ip = getattr(frappe.local, "request_ip", None) or "unknown"
    rl_key = f"a1its_reg_rl:{ip}:{email.lower()}"
    hits = int(frappe.cache().get_value(rl_key) or 0)
    if hits >= 4:
        frappe.throw("Too many registration attempts. Please try again in a few minutes.")
    frappe.cache().set_value(rl_key, hits + 1, expires_in_sec=600)

    orig_user = frappe.session.user
    try:
        frappe.set_user("Administrator")
        f_name, _, l_name = full_name.partition(" ")

        lead_name = frappe.db.get_value("Lead", {"email_id": email}, "name")
        if not lead_name:
            lead = frappe.get_doc({
                "doctype": "Lead",
                "first_name": f_name or full_name,
                "last_name": l_name,
                "lead_name": full_name,
                "email_id": email,
                "mobile_no": phone,
                "company_name": business_name,
            })
            lead.flags.ignore_permissions = True
            lead.insert()
            lead_name = lead.name
        else:
            frappe.db.set_value("Lead", lead_name, {
                "first_name": f_name or full_name,
                "last_name": l_name,
                "lead_name": full_name,
                "mobile_no": phone,
                "company_name": business_name,
            })

        crm_lead_name = None
        if frappe.db.exists("DocType", "CRM Lead"):
            crm_lead_name = frappe.db.get_value("CRM Lead", {"email": email}, "name")
            if not crm_lead_name:
                sync_erpnext_lead_to_frappe_crm(lead_name)
                crm_lead_name = frappe.db.get_value("CRM Lead", {"email": email}, "name")

        note_html = (
            f"<b>A1ITS Merchant Onboarding Registration:</b><br>"
            f"Business: {frappe.utils.escape_html(business_name or '-')}<br>"
            f"Store Model: {frappe.utils.escape_html(store_type)}<br>"
            f"Phone / WhatsApp: {frappe.utils.escape_html(phone or '-')}"
        )
        frappe.get_doc({
            "doctype": "Comment",
            "comment_type": "Comment",
            "reference_doctype": "Lead",
            "reference_name": lead_name,
            "content": note_html,
        }).insert(ignore_permissions=True)

        if crm_lead_name:
            frappe.get_doc({
                "doctype": "Comment",
                "comment_type": "Comment",
                "reference_doctype": "CRM Lead",
                "reference_name": crm_lead_name,
                "content": note_html,
            }).insert(ignore_permissions=True)

        sales_email = (
            frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "email_id")
            or "sales@a1its.net"
        )
        try:
            frappe.sendmail(
                recipients=[sales_email],
                delayed=True,
                subject=f"New A1ITS Store Registration: {business_name or full_name}",
                message=f"""
                <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
                  <h2 style="color:#0f766e;">New A1ITS e-Commerce Merchant Registration</h2>
                  <p><strong>Name:</strong> {frappe.utils.escape_html(full_name)}<br>
                  <strong>Business:</strong> {frappe.utils.escape_html(business_name or '-')}<br>
                  <strong>Email:</strong> {frappe.utils.escape_html(email)}<br>
                  <strong>Phone / WhatsApp:</strong> {frappe.utils.escape_html(phone or '-')}<br>
                  <strong>Store Type:</strong> {frappe.utils.escape_html(store_type)}</p>
                </div>
                """,
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "A1ITS Merchant Registration Email Failed")

        frappe.db.commit()
        return {
            "status": "success",
            "reference": crm_lead_name or lead_name,
        }
    finally:
        frappe.set_user(orig_user)


@frappe.whitelist(allow_guest=True)
def get_related_products(route, limit=4):
    """Return related published Website Items in the same Item Group (with fallback to other published items)."""
    clean_route = (route or "").strip().lstrip("/")
    limit = min(int(limit or 4), 8)

    current = frappe.db.get_value(
        "Website Item",
        {"route": clean_route, "published": 1},
        ["name", "item_code", "item_group"],
        as_dict=True,
    ) if clean_route else None

    exclude_codes = ["COD-DELIVERY"]
    if current and current.item_code:
        exclude_codes.append(current.item_code)

    items = []
    if current and current.item_group:
        items = frappe.get_all(
            "Website Item",
            filters={
                "published": 1,
                "item_group": current.item_group,
                "item_code": ["not in", exclude_codes],
            },
            fields=["name", "item_code", "web_item_name", "item_name", "route", "website_image", "slideshow"],
            order_by="modified desc",
            limit_page_length=limit,
        )

    if len(items) < limit:
        seen_codes = set(exclude_codes) | {i.item_code for i in items}
        more = frappe.get_all(
            "Website Item",
            filters={
                "published": 1,
                "item_code": ["not in", list(seen_codes)],
            },
            fields=["name", "item_code", "web_item_name", "item_name", "route", "website_image", "slideshow"],
            order_by="modified desc",
            limit_page_length=limit - len(items),
        )
        items.extend(more)

    price_list = (
        frappe.db.get_single_value("Webshop Settings", "price_list")
        or frappe.db.get_single_value("Selling Settings", "selling_price_list")
        or "Standard Selling"
    )
    prices = dict(
        frappe.get_all(
            "Item Price",
            filters={"price_list": price_list, "selling": 1},
            fields=["item_code", "price_list_rate"],
            as_list=True,
        )
    )

    out = []
    for wi in items:
        imgs = _collect_item_images(wi)
        rate = float(prices.get(wi.item_code) or 0.0)
        out.append({
            "item_code": wi.item_code,
            "title": wi.web_item_name or wi.item_name or wi.item_code,
            "route": "/" + (wi.route or "").lstrip("/"),
            "image": imgs[0] if imgs else "",
            "hover_image": imgs[1] if len(imgs) >= 2 else "",
            "price": rate,
            "formatted_price": frappe.utils.fmt_money(rate, currency="ZAR") if rate > 0 else "",
        })

    return out


def _create_or_get_crm_deal_for_so(doc, default_owner=None):
    """Create a CRM Deal in Frappe CRM (/crm) with Email, Phone/Mobile, Contacts, and CRM Products."""
    if not frappe.db.exists("DocType", "CRM Deal"):
        return None

    org_label = (doc.customer_name or doc.customer or "Online Customer").strip()
    org_name = None
    if frappe.db.exists("DocType", "CRM Organization"):
        org_name = frappe.db.get_value("CRM Organization", {"organization_name": org_label}, "name")
        if not org_name:
            org_doc = frappe.get_doc({
                "doctype": "CRM Organization",
                "organization_name": org_label,
                "currency": doc.currency or "ZAR",
            })
            org_doc.flags.ignore_permissions = True
            org_doc.insert()
            org_name = org_doc.name

    # Resolve best available contact name, email, and phone/mobile from SO -> Contact -> Address -> Customer
    contact_person = getattr(doc, "contact_person", None) or ""
    contact_display = (getattr(doc, "contact_display", None) or "").strip()
    contact_email = (getattr(doc, "contact_email", None) or "").strip()
    contact_phone = (getattr(doc, "contact_mobile", None) or getattr(doc, "contact_phone", None) or "").strip()

    if contact_person and frappe.db.exists("Contact", contact_person):
        c_info = frappe.db.get_value(
            "Contact",
            contact_person,
            ["first_name", "last_name", "email_id", "mobile_no", "phone"],
            as_dict=True,
        ) or {}
        if not contact_display:
            contact_display = f"{c_info.get('first_name') or ''} {c_info.get('last_name') or ''}".strip()
        if not contact_email:
            contact_email = (c_info.get("email_id") or "").strip()
        if not contact_phone:
            contact_phone = (c_info.get("mobile_no") or c_info.get("phone") or "").strip()

    for addr_field in ("shipping_address_name", "customer_address"):
        addr_name = getattr(doc, addr_field, None)
        if addr_name and frappe.db.exists("Address", addr_name) and (not contact_email or not contact_phone):
            a_info = frappe.db.get_value("Address", addr_name, ["email_id", "phone"], as_dict=True) or {}
            if not contact_email:
                contact_email = (a_info.get("email_id") or "").strip()
            if not contact_phone:
                contact_phone = (a_info.get("phone") or "").strip()

    if getattr(doc, "customer", None) and frappe.db.exists("Customer", doc.customer) and (not contact_email or not contact_phone):
        cust_info = frappe.db.get_value("Customer", doc.customer, ["email_id", "mobile_no"], as_dict=True) or {}
        if not contact_email:
            contact_email = (cust_info.get("email_id") or "").strip()
        if not contact_phone:
            contact_phone = (cust_info.get("mobile_no") or "").strip()

    person_full = contact_display or org_label
    name_parts = person_full.split()
    first_name = name_parts[0] if name_parts else person_full
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

    lead_name = None
    if contact_email and frappe.db.exists("DocType", "CRM Lead"):
        lead_name = frappe.db.get_value("CRM Lead", {"email": contact_email}, "name")

    deal_status = "Won" if frappe.db.exists("CRM Deal Status", "Won") else (
        frappe.db.get_value("CRM Deal Status", {}, "name") or "Qualification"
    )

    deal_data = {
        "doctype": "CRM Deal",
        "organization": org_name,
        "organization_name": org_label,
        "erpnext_customer": getattr(doc, "customer", None) or "",
        "status": deal_status,
        "deal_value": float(doc.grand_total or 0),
        "expected_deal_value": float(doc.grand_total or 0),
        "total": float(doc.grand_total or 0),
        "net_total": float(doc.net_total or doc.total or 0),
        "currency": doc.currency or "ZAR",
        "first_name": first_name,
        "last_name": last_name,
        "lead_name": person_full,
        "email": contact_email,
        "mobile_no": contact_phone,
        "phone": contact_phone,
        "contact": contact_person if (contact_person and frappe.db.exists("Contact", contact_person)) else None,
        "lead": lead_name,
    }

    deal = frappe.get_doc(deal_data)

    # Populate CRM Contacts child table so Contact tab shows email & phone
    if contact_person or contact_email or contact_phone:
        deal.append("contacts", {
            "contact": contact_person if (contact_person and frappe.db.exists("Contact", contact_person)) else None,
            "full_name": person_full,
            "email": contact_email,
            "mobile_no": contact_phone,
            "phone": contact_phone,
            "is_primary": 1,
        })

    # Populate CRM Products child table so Data / Products section & list view show ordered items
    has_crm_product_dt = frappe.db.exists("DocType", "CRM Product")
    crm_prod_meta = frappe.get_meta("CRM Product") if has_crm_product_dt else None
    for item in (doc.items or []):
        prod_code = None
        if has_crm_product_dt:
            if frappe.db.exists("CRM Product", item.item_code):
                prod_code = item.item_code
            else:
                prod_code = frappe.db.get_value("CRM Product", {"product_code": item.item_code}, "name")
            if not prod_code:
                p_doc_data = {"doctype": "CRM Product"}
                if crm_prod_meta.has_field("product_code"):
                    p_doc_data["product_code"] = item.item_code
                if crm_prod_meta.has_field("product_name"):
                    p_doc_data["product_name"] = item.item_name or item.item_code
                if crm_prod_meta.has_field("rate"):
                    p_doc_data["rate"] = float(item.rate or 0)
                if crm_prod_meta.has_field("currency"):
                    p_doc_data["currency"] = doc.currency or "ZAR"
                try:
                    p_doc = frappe.get_doc(p_doc_data)
                    p_doc.flags.ignore_permissions = True
                    p_doc.insert()
                    prod_code = p_doc.name
                except Exception:
                    prod_code = None

        qty_val = float(item.qty or 1)
        rate_val = float(item.rate or 0)
        amt_val = float(item.amount or (qty_val * rate_val))
        deal.append("products", {
            "product_code": prod_code,
            "product_name": item.item_name or item.item_code,
            "qty": qty_val,
            "rate": rate_val,
            "discount_percentage": float(getattr(item, "discount_percentage", 0) or 0),
            "discount_amount": float(getattr(item, "discount_amount", 0) or 0),
            "amount": amt_val,
            "net_amount": float(getattr(item, "net_amount", amt_val) or amt_val),
        })

    deal.flags.ignore_permissions = True
    deal.insert()

    # Attach order summary comment inside the CRM Deal timeline
    items_summary = "<br>".join(
        f"&bull; {frappe.utils.escape_html(i.item_name or i.item_code)} &times; {int(i.qty or 1)} "
        f"({frappe.utils.fmt_money(i.amount or 0, currency=doc.currency or 'ZAR')})"
        for i in (doc.items or [])
    )
    total_fmt = frappe.utils.fmt_money(doc.grand_total or 0, currency=doc.currency or "ZAR")
    frappe.get_doc({
        "doctype": "Comment",
        "comment_type": "Comment",
        "reference_doctype": "CRM Deal",
        "reference_name": deal.name,
        "content": (
            f"<b>Sales Order:</b> <a href='{frappe.utils.get_url_to_form('Sales Order', doc.name)}'>{frappe.utils.escape_html(doc.name)}</a><br>"
            f"<b>Customer:</b> {frappe.utils.escape_html(person_full)} ({frappe.utils.escape_html(contact_email)} | {frappe.utils.escape_html(contact_phone)})<br>"
            f"<b>Total (incl. VAT):</b> {total_fmt}<br><br>"
            f"<b>Items Ordered:</b><br>{items_summary}"
        ),
    }).insert(ignore_permissions=True)

    return deal.name


def notify_sales_users_on_web_order(doc, method=None):
    """Create a CRM Deal in Frappe CRM and send Desk + /crm notifications + email to all Sales/CRM Users."""
    try:
        sales_roles = ["Sales User", "Sales Manager", "CRM User"]
        user_emails = frappe.get_all(
            "Has Role",
            filters={"role": ["in", sales_roles], "parenttype": "User"},
            pluck="parent",
        )
        enabled_users = frappe.get_all(
            "User",
            filters={
                "name": ["in", list(set(user_emails))],
                "enabled": 1,
                "user_type": "System User",
            },
            fields=["name", "email"],
        )

        first_rep = next((u.name for u in enabled_users if u.name != "Administrator"), None)
        deal_name = _create_or_get_crm_deal_for_so(doc, default_owner=first_rep)

        if not enabled_users:
            return

        total_fmt = frappe.utils.fmt_money(doc.grand_total or 0, currency=doc.currency or "ZAR")
        subject = f"New Order {doc.name}: {doc.customer_name} ({total_fmt})"
        item_lines = "".join(
            f"<li>{frappe.utils.escape_html(i.item_name or i.item_code)} &times; {int(i.qty or 1)}</li>"
            for i in (doc.items or [])
        )
        body_html = f"""
        <div style="font-family:Arial,sans-serif;color:#1e293b;max-width:600px;">
          <h3 style="color:#0f766e;margin-bottom:8px;">New Sales Order Received</h3>
          <p><strong>Order:</strong> {frappe.utils.escape_html(doc.name)}<br>
          <strong>Customer:</strong> {frappe.utils.escape_html(doc.customer_name or '')}<br>
          <strong>Total (incl. VAT):</strong> {total_fmt}</p>
          <ul style="padding-left:18px;">{item_lines}</ul>
          <p><a href="{frappe.utils.get_url_to_form('Sales Order', doc.name)}" style="background:#0f766e;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none;display:inline-block;">Open Sales Order</a></p>
        </div>
        """

        crm_ref_dt = "CRM Deal" if deal_name else "Sales Order"
        crm_ref_dn = deal_name or doc.name

        recipients = []
        for u in enabled_users:
            # 1. ERPNext Desk (/app) Bell Notification
            if not frappe.db.exists("Notification Log", {"document_type": "Sales Order", "document_name": doc.name, "for_user": u.name}):
                frappe.get_doc({
                    "doctype": "Notification Log",
                    "subject": subject,
                    "email_content": body_html,
                    "for_user": u.name,
                    "type": "Alert",
                    "document_type": "Sales Order",
                    "document_name": doc.name,
                }).insert(ignore_permissions=True)
                frappe.publish_realtime("notification", {"type": "alert"}, user=u.name)

            # 2. Frappe CRM (/crm) Bell Notification linked to the CRM Deal
            if frappe.db.exists("DocType", "CRM Notification"):
                if not frappe.db.exists(
                    "CRM Notification",
                    {"to_user": u.name, "notification_text": subject},
                ):
                    crm_notif = frappe.get_doc({
                        "doctype": "CRM Notification",
                        "notification_text": subject,
                        "from_user": "Administrator",
                        "to_user": u.name,
                        "type": "Mention",
                        "read": 0,
                        "reference_doctype": crm_ref_dt,
                        "reference_name": crm_ref_dn,
                        "message": body_html,
                    })
                    crm_notif.insert(ignore_permissions=True)
                    frappe.db.commit()
                    frappe.publish_realtime("crm_notification", {"to_user": u.name}, user=u.name, after_commit=False)

            if u.email and "@" in u.email and not u.email.endswith("@example.com"):
                recipients.append(u.email)

        if recipients:
            frappe.sendmail(
                recipients=list(set(recipients)),
                delayed=True,
                subject=subject,
                message=body_html,
                reference_doctype="Sales Order",
                reference_name=doc.name,
            )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Storefront Sales Order Notification Failed")


def inject_crm_live_script(response=None):
    """Append crm_live_notify.js to /crm HTML responses without modifying apps/crm."""
    try:
        req = getattr(frappe.local, "request", None)
        if not req or not response:
            return
        if not (req.path or "").startswith("/crm"):
            return
        ct = response.headers.get("Content-Type", "")
        if "text/html" not in ct:
            return
        html = response.get_data(as_text=True)
        tag = '<script src="/assets/promo_theme/js/crm_live_notify.js?v=2"></script>'
        if "</body>" in html and "crm_live_notify.js" not in html:
            html = html.replace("</body>", f"{tag}\n</body>", 1)
            response.set_data(html)
    except Exception:
        pass
