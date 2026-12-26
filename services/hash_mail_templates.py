"""Built-in default content for every email Hash sends.

These are the fallbacks used when the super admin has not customised a
template (or the database is unreachable). Edit wording in the super admin
console; change this file only to add a new email or a new variable.
Keep this file identical in every backend.

Variables are written {{name}} (or {{name|fallback}}). Lists used by table /
list blocks are passed in the context as Python lists.
"""

V = lambda name, label, sample="": {"name": name, "label": label, "sample": sample}  # noqa: E731


def H(text, level=1):
    return {"type": "heading", "text": text, "level": level}


def T(text, **kw):
    return {"type": "text", "text": text, **kw}


def BTN(label, url, **kw):
    return {"type": "button", "label": label, "url": url, **kw}


def CODE(value, label="Your code"):
    return {"type": "code", "value": value, "label": label}


def DETAILS(rows, title=None, **kw):
    out = {"type": "details", "rows": [
        {"label": r[0], "value": r[1], **({"highlight": True} if len(r) > 2 and r[2] == "hl" else {}),
         **({"show_if": r[2]} if len(r) > 2 and r[2] not in ("hl",) else {})}
        for r in rows
    ], **kw}
    if title:
        out["title"] = title
    return out


def CALLOUT(text, tone="info", title=None, **kw):
    out = {"type": "callout", "tone": tone, "text": text, **kw}
    if title:
        out["title"] = title
    return out


def SIGN():
    return T("The Hash For Gamers team", muted=True)


SECURITY_NOTE = T("Never share this code. Hash staff will never ask for it. If you did not request it, you can ignore this email.", muted=True, small=True)

DEFAULT_TEMPLATES = {
    # ------------------------------------------------------------------ cafe owners
    "vendor.welcome": {
        "name": "Cafe welcome and dashboard access",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Sent when a cafe is onboarded, with login email, password and cafe PIN.",
        "subject": "Welcome to Hash For Gamers, {{cafe_name}}",
        "preheader": "Your dashboard login and cafe PIN are inside.",
        "variables": [
            V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
            V("vendor_id", "Cafe ID", "142"), V("login_email", "Login email", "owner@levelup.in"),
            V("password", "Password (blank for existing accounts)", "Xp7Lm2Qa"), V("pin_code", "Cafe PIN", "4821"),
            V("parent_email", "Parent account email", ""), V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com"),
            V("activated", "Cafe is active (true/false)", "true"), V("status_label", "Status", "Active"),
        ],
        "blocks": [
            {**H("Your cafe is ready"), "show_if": "activated"},
            {**H("Welcome to Hash"), "show_if": "!activated"},
            T("Hello {{owner_name}},\n\n**{{cafe_name}}** is now on Hash For Gamers. Here is everything you need to sign in."),
            DETAILS([("Login email", "{{login_email}}"), ("Password", "{{password|Use your existing password}}"),
                     ("Cafe PIN", "{{pin_code}}"), ("Parent account email", "{{parent_email}}"),
                     ("Cafe ID", "#{{vendor_id}}"), ("Status", "{{status_label}}")], title="Your dashboard access"),
            {**T("Sign in, choose your cafe and enter your cafe PIN. Then open **Subscription** to pick a plan."), "show_if": "activated"},
            {**T("We are verifying your details and will email you as soon as your cafe is live."), "show_if": "!activated"},
            BTN("Sign in to dashboard", "{{dashboard_url}}"),
            T("Keep your password and cafe PIN private. If you did not sign up, reply to this email right away.", muted=True, small=True),
            SIGN(),
        ],
    },
    "vendor.email_verification": {
        "name": "Cafe signup email verification",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "One-time code to verify the email during cafe self-onboarding.",
        "subject": "{{otp}} is your Hash verification code",
        "preheader": "Enter this code to keep setting up {{cafe_name}}.",
        "variables": [V("otp", "Code", "482913"), V("cafe_name", "Cafe name", "Level Up Lounge"), V("expiry_minutes", "Valid for (minutes)", "10")],
        "blocks": [
            H("Verify your email"),
            T("Enter this code to continue setting up **{{cafe_name}}** on Hash For Gamers."),
            CODE("{{otp}}", "Verification code"),
            T("The code expires in {{expiry_minutes}} minutes."),
            SECURITY_NOTE,
        ],
    },
    "vendor.page_access_otp": {
        "name": "Dashboard secure page code",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Code required before opening Bank Transfer or Payout History in the dashboard.",
        "subject": "{{otp}} is your code to open {{page_name}}",
        "preheader": "Confirm it is you. The code is valid for {{expiry_minutes}} minutes.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("page_name", "Page", "Payout History"), V("otp", "Code", "730154"), V("expiry_minutes", "Valid for (minutes)", "5")],
        "blocks": [
            H("Confirm it's you"),
            T("Hello {{owner_name}},\n\nSomeone is opening **{{page_name}}** for **{{cafe_name}}**. Enter this code to continue."),
            CODE("{{otp}}", "Verification code"),
            T("The code expires in {{expiry_minutes}} minutes."),
            SECURITY_NOTE,
        ],
    },
    "vendor.password_reset_code": {
        "name": "Dashboard password reset code",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-login",
        "description": "Code sent from 'Forgot password' on the cafe dashboard.",
        "subject": "{{code}} is your Hash password reset code",
        "preheader": "Use this code to reset your password. It expires in {{expiry_minutes}} minutes.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("code", "Code", "559201"), V("expiry_minutes", "Valid for (minutes)", "10")],
        "blocks": [
            H("Reset your password"),
            T("Hello {{owner_name}},\n\nWe received a request to reset your Hash dashboard password. Enter this code to choose a new one."),
            CODE("{{code}}", "Reset code"),
            T("The code expires in {{expiry_minutes}} minutes. If you did not ask for this, ignore this email and your password stays the same.", muted=True, small=True),
        ],
    },
    "vendor.password_reset_by_admin": {
        "name": "Password reset by Hash team",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Temporary password sent when a super admin resets a cafe's password.",
        "subject": "Your Hash dashboard password was reset",
        "preheader": "Sign in with your temporary password and set a new one.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("login_email", "Login email", "owner@levelup.in"), V("temporary_password", "Temporary password", "Tm9!rQ2x"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "blocks": [
            H("Your password was reset"),
            T("Hello {{owner_name}},\n\nThe Hash team reset the dashboard password for **{{cafe_name}}**."),
            DETAILS([("Login email", "{{login_email}}"), ("Temporary password", "{{temporary_password}}")]),
            T("Sign in with the temporary password. You will be asked to set a new one straight away."),
            BTN("Sign in to dashboard", "{{dashboard_url}}"),
            CALLOUT("If you did not expect this change, reply to this email and we will secure your account.", "warning"),
        ],
    },
    "vendor.document_review": {
        "name": "Document review result",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Sent when the Hash team verifies or rejects uploaded documents.",
        "subject": "Your documents were {{review_status_lower}}",
        "preheader": "Document review update for {{cafe_name}}.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("review_status", "Result", "Verified"), V("review_status_lower", "Result (lowercase)", "verified"),
                      V("is_rejected", "Rejected (true/false)", ""), V("account_status", "Cafe account status", "Pending verification"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "sample_lists": {"documents": ["GST certificate", "PAN card"]},
        "blocks": [
            H("Document review: {{review_status}}"),
            T("Hello {{owner_name}},\n\nWe reviewed the documents for **{{cafe_name}}**."),
            DETAILS([("Result", "{{review_status}}", "hl"), ("Cafe account status", "{{account_status}}")]),
            {"type": "list", "source": "documents", "style": "bullet"},
            {**CALLOUT("Please upload a corrected copy from **Dashboard > Settings > Documents**.", "warning", "Action needed"), "show_if": "is_rejected"},
            {**T("No further action is needed from you."), "show_if": "!is_rejected"},
            {**BTN("Open dashboard", "{{dashboard_url}}"), "show_if": "is_rejected"},
            SIGN(),
        ],
    },
    "vendor.info_request": {
        "name": "More information needed for registration",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Sent from super admin when a cafe's registration needs clarification.",
        "subject": "Action needed to finish registering {{cafe_name}}",
        "preheader": "We need a little more information to complete your registration.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("request_message", "What we need", "Please upload a clearer copy of your GST certificate."),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "blocks": [
            H("We need a few more details"),
            T("Hello {{owner_name}},\n\nTo finish registering **{{cafe_name}}**, we need the following:"),
            CALLOUT("{{request_message}}", "info"),
            T("Update your documents from the dashboard, or simply reply to this email."),
            BTN("Open dashboard", "{{dashboard_url}}"),
            SIGN(),
        ],
    },
    "vendor.deactivation_notice": {
        "name": "Cafe inactive notice",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Sent from super admin when a cafe is about to go, or has gone, inactive.",
        "subject": "Action needed: {{cafe_name}} is inactive on Hash",
        "preheader": "Gamers can't find or book your cafe until it's active again.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("reason", "Reason", "Your subscription has expired."),
                      V("subscription_url", "Subscription link", "https://dashboard.hashforgamers.com/subscription")],
        "sample_lists": {"losses": [
            "Your cafe is hidden from the Hash app.", "New app bookings are paused.",
            "Subscription benefits and campaign traffic are paused.", "Wallet users cannot find your cafe.",
        ]},
        "blocks": [
            H("Your cafe is inactive"),
            T("Hello {{owner_name}},\n\n**{{cafe_name}}** is currently inactive on Hash For Gamers."),
            {**CALLOUT("{{reason}}", "warning", "Reason"), "show_if": "reason"},
            {"type": "heading", "text": "While inactive", "level": 3},
            {"type": "list", "source": "losses", "style": "cross"},
            T("Renew or choose a plan to bring your cafe back right away."),
            BTN("Reactivate my cafe", "{{subscription_url}}"),
            T("Questions? Just reply to this email.", muted=True),
            SIGN(),
        ],
    },
    "vendor.removal_notice": {
        "name": "Cafe removal notice",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Warning sent before a cafe account and its data are removed from Hash.",
        "subject": "Important: {{cafe_name}} is scheduled for removal",
        "preheader": "Your cafe account and data are scheduled to be removed from Hash.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"), V("vendor_id", "Cafe ID", "142")],
        "sample_lists": {"deletion_items": [
            "All bookings, transactions and payment records", "Session schedules, games and console assignments",
            "Cafe passes and user passes", "Amenities, opening days and timings",
            "Uploaded documents and business registration", "Cafe settings and account data",
        ]},
        "blocks": [
            H("Your cafe is scheduled for removal"),
            T("Hello {{owner_name}},\n\nWe are writing about **{{cafe_name}}** (cafe #{{vendor_id}})."),
            CALLOUT("Your cafe account is flagged for removal from Hash For Gamers. Once removed, the data below is permanently deleted.", "danger", "Account notice"),
            {"type": "heading", "text": "What will be removed", "level": 3},
            {"type": "list", "source": "deletion_items", "style": "cross"},
            T("If you think this is a mistake or want to keep your cafe, reply to this email as soon as possible."),
            SIGN(),
        ],
    },
    "vendor.promotion_offer": {
        "name": "Plan promotion offer",
        "category": "marketing", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Offer (for example Early Onboard) sent from super admin with a one-time claim link.",
        "subject": "{{offer_name}} offer for {{cafe_name}}",
        "preheader": "Claim your {{offer_name}} plan with one tap before {{expires_at}}.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("offer_name", "Offer", "Early Onboard"), V("claim_url", "Claim link", "https://hashforgamers.com/claim"),
                      V("expires_at", "Offer expires", "11 Dec 2026, 18:30 UTC"), V("login_email", "Login email", "owner@levelup.in"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com"), V("custom_message", "Personal note", "")],
        "blocks": [
            H("An offer for {{cafe_name}}"),
            T("Hello {{owner_name}},\n\nYour cafe qualifies for the **{{offer_name}}** plan. Claim it with the button below, or reply with AVAIL and we will set it up for you."),
            {**CALLOUT("{{custom_message}}", "info"), "show_if": "custom_message"},
            BTN("Claim the offer", "{{claim_url}}", style="success"),
            T("This link works once and expires on {{expires_at}}. It does not change your password or cafe PIN.", muted=True, small=True),
            DETAILS([("Dashboard login", "{{login_email}}"), ("Dashboard", "{{dashboard_url}}")]),
            SIGN(),
        ],
    },
    "vendor.newsletter": {
        "name": "Cafe partner update (newsletter)",
        "category": "announcement", "audience": "Cafe owners", "service": "hfg-onboard",
        "description": "Broadcast written in super admin > Newsletters. The topic becomes the subject.",
        "subject": "{{topic}}",
        "preheader": "An update from Hash For Gamers for {{cafe_name}}.",
        "variables": [V("owner_name", "Owner name", "Rohit"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("topic", "Topic", "New: walk-in bookings at any time"),
                      V("content", "Message", "You can now start walk-in sessions at any minute, not just on the hour."),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "blocks": [
            H("{{topic}}"),
            T("Hello {{owner_name}},"),
            T("{{content}}"),
            BTN("Open dashboard", "{{dashboard_url}}"),
            SIGN(),
        ],
    },
    # ------------------------------------------------------------------ marketplace sellers
    "marketplace.order_received": {
        "name": "New marketplace order (seller)",
        "category": "transactional", "audience": "Marketplace sellers", "service": "hfg-onboard",
        "description": "Sent to a collaborator/seller when a cafe places an order.",
        "subject": "New order #{{order_id}} from {{cafe_name}}",
        "preheader": "{{cafe_name}} ordered {{item_count}} item(s). Please confirm within 24 hours.",
        "variables": [V("collaborator_name", "Seller name", "PixelGear"), V("order_id", "Order ID", "ORD-2291"),
                      V("order_date", "Order date", "04 Dec 2026, 15:40"), V("order_status", "Status", "Pending"),
                      V("cafe_name", "Cafe name", "Level Up Lounge"), V("cafe_owner", "Cafe contact", "Rohit"),
                      V("cafe_email", "Cafe email", "owner@levelup.in"), V("cafe_phone", "Cafe phone", "+91 98200 00000"),
                      V("total_amount", "Order total", "₹12,400.00"), V("commission_amount", "Hash commission", "₹620.00"),
                      V("net_payable", "Net payable", "₹11,780.00"), V("min_order_quantity", "Minimum order quantity", "5"),
                      V("item_count", "Item count", "2")],
        "sample_lists": {"items": [
            {"name": "DualSense controller", "quantity": "4", "unit_price": "₹2,600.00", "subtotal": "₹10,400.00"},
            {"name": "Charging dock", "quantity": "2", "unit_price": "₹1,000.00", "subtotal": "₹2,000.00"},
        ]},
        "blocks": [
            H("New order #{{order_id}}"),
            T("Hello {{collaborator_name}},\n\n**{{cafe_name}}** placed an order on {{order_date}}."),
            {"type": "table", "source": "items", "title": "Products", "columns": [
                {"key": "name", "label": "Product"}, {"key": "quantity", "label": "Qty", "align": "center"},
                {"key": "unit_price", "label": "Unit price", "align": "right"}, {"key": "subtotal", "label": "Subtotal", "align": "right"}]},
            DETAILS([("Order total", "{{total_amount}}"), ("Hash commission", "{{commission_amount}}"),
                     ("Net payable to you", "{{net_payable}}", "hl")], title="Summary"),
            DETAILS([("Cafe", "{{cafe_name}}"), ("Contact", "{{cafe_owner}}"), ("Email", "{{cafe_email}}"), ("Phone", "{{cafe_phone}}")], title="Deliver to"),
            CALLOUT("Please review and confirm this order within 24 hours. Minimum order quantity is {{min_order_quantity}} units.", "info"),
            SIGN(),
        ],
    },
    "marketplace.commission_invoice": {
        "name": "Monthly commission invoice (seller)",
        "category": "transactional", "audience": "Marketplace sellers", "service": "hfg-onboard",
        "description": "Monthly commission invoice notice for marketplace sellers.",
        "subject": "Your Hash commission invoice {{invoice_id}}",
        "preheader": "Commission of {{total_commission}} is due on {{due_date}}.",
        "variables": [V("collaborator_name", "Seller name", "PixelGear"), V("invoice_id", "Invoice ID", "INV-2026-11-014"),
                      V("total_commission", "Commission", "₹4,820.00"), V("due_date", "Due date", "15 Dec 2026"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "blocks": [
            H("Your monthly invoice is ready"),
            T("Hello {{collaborator_name}},\n\nHere is your commission invoice for last month."),
            DETAILS([("Invoice", "{{invoice_id}}"), ("Commission", "{{total_commission}}", "hl"), ("Due date", "{{due_date}}")]),
            T("Sign in to download the invoice and pay by the due date."),
            BTN("View invoice", "{{dashboard_url}}"),
            SIGN(),
        ],
    },
    # ------------------------------------------------------------------ gamers
    "gamer.cafe_signin_code": {
        "name": "Gamer sign-in code at a cafe",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Code a gamer enters to sign in at a cafe checkout / kiosk.",
        "subject": "{{code}} is your Hash sign-in code",
        "preheader": "Enter this code at the cafe. It expires in {{expiry_minutes}} minutes.",
        "variables": [V("code", "Code", "318406"), V("expiry_minutes", "Valid for (minutes)", "10")],
        "blocks": [
            H("Your sign-in code"),
            T("Enter this code at the cafe to sign in to your Hash account."),
            CODE("{{code}}", "Sign-in code"),
            T("The code expires in {{expiry_minutes}} minutes."),
            SECURITY_NOTE,
        ],
    },
    "gamer.pass_redeem_otp": {
        "name": "Pass redemption code",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Code to confirm a pass redemption at a cafe.",
        "subject": "{{otp}} is your code to use your pass at {{cafe_name}}",
        "preheader": "Share this code with the cafe only if you are there now.",
        "variables": [V("gamer_name", "Gamer name", "Asha"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("otp", "Code", "640217"), V("pass_uid", "Pass ID", "HP-88X21"), V("expiry_minutes", "Valid for (minutes)", "5")],
        "blocks": [
            H("Confirm your pass"),
            T("Hello {{gamer_name}},\n\n**{{cafe_name}}** is redeeming your pass **{{pass_uid}}**. Give them this code to confirm."),
            CODE("{{otp}}", "Pass code"),
            T("The code expires in {{expiry_minutes}} minutes."),
            SECURITY_NOTE,
        ],
    },
    "gamer.membership_card": {
        "name": "Membership card",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Sent when a cafe sells a membership: Member ID, plan, validity and benefits.",
        "subject": "Your {{plan_name}} membership at {{cafe_name}}",
        "preheader": "Member ID {{member_code}}. Valid until {{ends_on}}.",
        "variables": [V("gamer_name", "Gamer name", "Asha"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("plan_name", "Plan", "Pro"), V("member_code", "Member ID", "HM-3F9A2C"),
                      V("starts_on", "Valid from", "22 Dec 2026"), V("ends_on", "Valid until", "20 Jan 2027"),
                      V("amount_paid", "Amount paid", "₹499"), V("payment_mode", "Paid by", "UPI"),
                      V("benefits", "Benefits (list)", ["10% off gaming", "10% off food and drinks"])],
        "blocks": [
            H("You're a {{plan_name}} member"),
            T("Hello {{gamer_name}},\n\nYour **{{plan_name}}** membership at **{{cafe_name}}** is ready."),
            CODE("{{member_code}}", "Your Member ID"),
            T("Tell the front desk this ID or your phone number each time you visit. Your discount comes off the bill and you pay the rest."),
            DETAILS([("Plan", "{{plan_name}}"), ("Valid from", "{{starts_on}}"), ("Valid until", "{{ends_on}}"),
                     ("Paid", "{{amount_paid}} by {{payment_mode}}")], title="Your membership"),
            {"type": "list", "source": "benefits", "style": "check"},
            SIGN(),
        ],
    },
    "gamer.booking_confirmed": {
        "name": "Booking confirmed (gamer)",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Booking confirmation and receipt sent to the gamer.",
        "subject": "Booking confirmed at {{cafe_name}} for {{booked_for_date}}",
        "preheader": "Your session is booked. Show this email at the cafe if asked.",
        "variables": [V("gamer_name", "Gamer name", "Asha"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("booked_for_date", "Play date", "06 Dec 2026"), V("booking_date", "Booked on", "04 Dec 2026"),
                      V("gamer_phone", "Phone", "+91 98100 00000"), V("total_paid", "Total paid", "₹480.00"),
                      V("extra_controller_fare", "Extra controller charge", ""), V("discount", "Discount", ""),
                      V("meals_total", "Food and extras total", "₹180.00")],
        "sample_lists": {
            "sessions": [{"booking_id": "#90412", "slot_time": "6:00 PM to 7:00 PM"}],
            "meals": [{"name": "Cold coffee", "quantity": "2", "unit_price": "₹90.00", "total_price": "₹180.00"}],
        },
        "blocks": [
            H("You're booked, {{gamer_name}}"),
            T("Your session at **{{cafe_name}}** on **{{booked_for_date}}** is confirmed."),
            {"type": "table", "source": "sessions", "title": "Sessions", "columns": [
                {"key": "booking_id", "label": "Booking"}, {"key": "slot_time", "label": "Time"}]},
            {"type": "table", "source": "meals", "title": "Food and extras", "footer_label": "Total", "footer_value": "{{meals_total}}", "columns": [
                {"key": "name", "label": "Item"}, {"key": "quantity", "label": "Qty", "align": "center"},
                {"key": "unit_price", "label": "Price", "align": "right"}, {"key": "total_price", "label": "Total", "align": "right"}]},
            DETAILS([("Booked on", "{{booking_date}}"), ("Extra controller", "{{extra_controller_fare}}"),
                     ("Discount", "{{discount}}"), ("Total paid", "{{total_paid}}", "hl")], title="Payment"),
            T("Please arrive a few minutes early. See you at the cafe."),
            SIGN(),
        ],
    },
    "gamer.booking_items_added": {
        "name": "Food and extras added to booking (gamer)",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Sent when meals or extras are added to an existing booking.",
        "subject": "Items added to your booking #{{booking_id}}",
        "preheader": "{{items_total}} added at {{cafe_name}}. Settle it with your final bill.",
        "variables": [V("gamer_name", "Gamer name", "Asha"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("booking_id", "Booking ID", "90412"), V("slot_time", "Session time", "6:00 PM to 7:00 PM"),
                      V("booking_date", "Date", "06 Dec 2026"), V("items_total", "Items total", "₹240.00"),
                      V("booking_total", "New booking total", "₹720.00")],
        "sample_lists": {"items": [{"name": "Veg burger", "quantity": "2", "unit_price": "₹120.00", "total_price": "₹240.00"}]},
        "blocks": [
            H("Items added to your booking"),
            T("Hello {{gamer_name}},\n\n**{{cafe_name}}** added these items to booking **#{{booking_id}}** ({{slot_time}}, {{booking_date}})."),
            {"type": "table", "source": "items", "footer_label": "Items total", "footer_value": "{{items_total}}", "columns": [
                {"key": "name", "label": "Item"}, {"key": "quantity", "label": "Qty", "align": "center"},
                {"key": "unit_price", "label": "Price", "align": "right"}, {"key": "total_price", "label": "Total", "align": "right"}]},
            DETAILS([("New booking total", "{{booking_total}}", "hl")]),
            T("These items are added to your final bill and paid at the cafe.", muted=True),
            SIGN(),
        ],
    },
    "gamer.booking_not_confirmed": {
        "name": "Booking not confirmed (gamer)",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Sent when a cafe declines or cannot confirm a booking.",
        "subject": "Your booking at {{cafe_name}} was not confirmed",
        "preheader": "Pick another slot in the Hash app.",
        "variables": [V("gamer_name", "Gamer name", "Asha"), V("cafe_name", "Cafe name", "Level Up Lounge"),
                      V("reason", "Reason", "All consoles are taken for that slot."), V("app_url", "App link", "https://hashforgamers.com")],
        "blocks": [
            H("Booking not confirmed"),
            T("Hello {{gamer_name}},\n\nSorry, **{{cafe_name}}** could not confirm your booking."),
            {**CALLOUT("{{reason}}", "warning", "Reason"), "show_if": "reason"},
            T("If you paid online, any amount charged is refunded to your original payment method."),
            BTN("Book another slot", "{{app_url}}"),
            SIGN(),
        ],
    },
    "gamer.extra_time_receipt": {
        "name": "Extra playtime receipt (gamer)",
        "category": "transactional", "audience": "Gamers", "service": "hfg-booking",
        "description": "Receipt for extra playtime added to a session.",
        "subject": "Receipt: extra playtime on {{booked_date}}",
        "preheader": "{{amount}} paid by {{payment_method}}.",
        "variables": [V("gamer_name", "Gamer name", "Asha"), V("booked_date", "Date", "06 Dec 2026"),
                      V("slot_time", "Slot", "7:00 PM to 7:30 PM"), V("console", "Console", "PS5 #3"),
                      V("amount", "Amount", "₹120.00"), V("payment_method", "Payment method", "UPI")],
        "blocks": [
            H("Extra playtime receipt"),
            T("Hello {{gamer_name}},\n\nThanks for playing longer. Here is your receipt."),
            DETAILS([("Date", "{{booked_date}}"), ("Slot", "{{slot_time}}"), ("Console", "{{console}}"),
                     ("Payment method", "{{payment_method}}"), ("Amount paid", "{{amount}}", "hl")]),
            SIGN(),
        ],
    },
    # ------------------------------------------------------------------ cafe operations
    "cafe.new_booking": {
        "name": "New confirmed booking (cafe)",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-booking",
        "description": "Sent to the cafe when a booking is confirmed through the Hash app.",
        "subject": "New booking for {{booked_for_date}}: {{gamer_name|Hash gamer}}",
        "preheader": "{{total_amount}} via {{payment_type}}. Have the console ready on time.",
        "variables": [V("cafe_name", "Cafe name", "Level Up Lounge"), V("gamer_name", "Gamer name", "Asha"),
                      V("booking_date", "Booked on", "04 Dec 2026"), V("booked_for_date", "Play date", "06 Dec 2026"),
                      V("payment_type", "Payment method", "Paid online"), V("total_amount", "Total paid", "₹480.00"),
                      V("platform_fee", "Hash platform fee", "₹24.00"), V("cafe_earnings", "Your earnings", "₹456.00"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "sample_lists": {"sessions": [{"booking_id": "#90412", "gamer_name": "Asha", "slot_time": "6:00 PM to 7:00 PM", "amount": "₹480.00"}]},
        "blocks": [
            H("New booking"),
            T("Hello {{cafe_name}},\n\nA booking was confirmed through the Hash app."),
            {"type": "table", "source": "sessions", "columns": [
                {"key": "booking_id", "label": "Booking"}, {"key": "gamer_name", "label": "Gamer"},
                {"key": "slot_time", "label": "Time"}, {"key": "amount", "label": "Amount", "align": "right"}]},
            DETAILS([("Play date", "{{booked_for_date}}"), ("Booked on", "{{booking_date}}"), ("Payment", "{{payment_type}}"),
                     ("Total paid", "{{total_amount}}"), ("Hash platform fee", "{{platform_fee}}"), ("Your earnings", "{{cafe_earnings}}", "hl")]),
            T("Please have the console ready at the booked time."),
            BTN("Open dashboard", "{{dashboard_url}}"),
        ],
    },
    "cafe.booking_request": {
        "name": "Pay-at-cafe booking request (cafe)",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-booking",
        "description": "Pay-at-cafe request the cafe must accept or reject, with one-tap buttons.",
        "subject": "Booking request for {{booked_for_date}}: please accept or reject",
        "preheader": "{{gamer_name|A gamer}} wants to play at {{cafe_name}}. Reply with one tap.",
        "variables": [V("cafe_name", "Cafe name", "Level Up Lounge"), V("gamer_name", "Gamer name", "Asha"),
                      V("booking_date", "Requested on", "04 Dec 2026"), V("booked_for_date", "Play date", "06 Dec 2026"),
                      V("payment_type", "Payment method", "Pay at cafe"), V("total_amount", "Estimated amount", "₹480.00"),
                      V("platform_fee", "Hash platform fee", ""), V("cafe_earnings", "Your earnings", ""),
                      V("accept_url", "Accept link", "https://hashforgamers.com/accept"), V("reject_url", "Reject link", "https://hashforgamers.com/reject"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "sample_lists": {"sessions": [{"booking_id": "#90413", "gamer_name": "Asha", "slot_time": "6:00 PM to 7:00 PM", "amount": "₹480.00"}]},
        "blocks": [
            H("New booking request"),
            T("Hello {{cafe_name}},\n\n**{{gamer_name|A gamer}}** wants to book a session and pay at the cafe. Please accept or reject it."),
            {"type": "table", "source": "sessions", "columns": [
                {"key": "booking_id", "label": "Booking"}, {"key": "gamer_name", "label": "Gamer"},
                {"key": "slot_time", "label": "Time"}, {"key": "amount", "label": "Amount", "align": "right"}]},
            DETAILS([("Play date", "{{booked_for_date}}"), ("Requested on", "{{booking_date}}"), ("Payment", "{{payment_type}}"),
                     ("Estimated amount", "{{total_amount}}", "hl"), ("Hash platform fee", "{{platform_fee}}"), ("Your earnings", "{{cafe_earnings}}")]),
            {"type": "columns", "columns": [
                {"blocks": [{**BTN("Accept", "{{accept_url}}", style="success")}]},
                {"blocks": [{**BTN("Reject", "{{reject_url}}", style="danger")}]},
            ]},
            T("You can also handle it in **Pay at Cafe** on your [dashboard]({{dashboard_url}}).", muted=True),
        ],
    },
    "cafe.continuation_approval": {
        "name": "Extra time approval needed (cafe)",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-dashboard",
        "description": "A gamer asked for more time on a PC; play stays stopped until the cafe approves.",
        "subject": "Approve extra time on PC {{console_id}}?",
        "preheader": "A gamer wants {{minutes}} more minutes. Play is paused until you decide.",
        "variables": [V("console_id", "PC", "08"), V("gamer_id", "Gamer ID", "5531"), V("minutes", "Extra minutes", "30"),
                      V("amount", "Amount payable", "₹60.00"), V("expires_at", "Request expires", "04 Dec 2026, 18:45 UTC"),
                      V("dashboard_url", "Dashboard link", "https://dashboard.hashforgamers.com")],
        "blocks": [
            H("Extra time request"),
            T("A gamer on **PC {{console_id}}** asked for more time. Play stays paused until you accept or reject."),
            DETAILS([("Gamer", "#{{gamer_id}}"), ("Extra time", "{{minutes}} minutes"), ("Payable after play", "{{amount}}", "hl"),
                     ("Request expires", "{{expires_at}}")]),
            BTN("Open Live Sessions", "{{dashboard_url}}"),
        ],
    },
    "cafe.whatsapp_low": {
        "name": "WhatsApp messages running low (cafe)",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-booking",
        "description": "Sent once when a cafe is about to run out of prepaid WhatsApp messages.",
        "subject": "Only {{messages_left}} WhatsApp messages left at {{cafe_name}}",
        "preheader": "Top up now so your gamers keep getting booking confirmations and reminders.",
        "variables": [V("messages_left", "Messages left", "12"), V("days_left", "Time left", "about 2 days"),
                      V("cafe_name", "Cafe name", "Level Up Lounge"), V("pack", "Pack on sale", "300 messages for ₹499"),
                      V("top_up_url", "Top up link", "https://dashboard.hashforgamers.com/account?section=notification-preferences&topup=1")],
        "blocks": [
            H("Your WhatsApp messages are running low"),
            T("Hello {{cafe_name}},\n\nYou have **{{messages_left}} messages** left. When they run out, your gamers stop getting booking confirmations and reminders on WhatsApp."),
            DETAILS([("Messages left", "{{messages_left}}"), ("At your usual pace", "{{days_left}}"),
                     ("Top up", "{{pack}}", "hl")]),
            BTN("Add messages now", "{{top_up_url}}", style="success"),
            T("The button opens the payment in your dashboard. Messages are added as soon as you pay.", muted=True, small=True),
        ],
    },
    "cafe.whatsapp_out": {
        "name": "WhatsApp messages run out (cafe)",
        "category": "transactional", "audience": "Cafe owners", "service": "hfg-booking",
        "description": "Sent once when a cafe has no prepaid WhatsApp messages left.",
        "subject": "WhatsApp messages have stopped at {{cafe_name}}",
        "preheader": "Your gamers are not getting booking confirmations or reminders. Top up to restart them.",
        "variables": [V("cafe_name", "Cafe name", "Level Up Lounge"), V("pack", "Pack on sale", "300 messages for ₹499"),
                      V("top_up_url", "Top up link", "https://dashboard.hashforgamers.com/account?section=notification-preferences&topup=1")],
        "blocks": [
            H("Your WhatsApp messages have run out"),
            T("Hello {{cafe_name}},\n\nYour gamers are **not getting booking confirmations or reminders** on WhatsApp right now. Messages start again by themselves as soon as you top up."),
            DETAILS([("Top up", "{{pack}}", "hl")]),
            BTN("Add messages now", "{{top_up_url}}", style="success"),
            T("The button opens the payment in your dashboard. Messages are added as soon as you pay.", muted=True, small=True),
        ],
    },
}
