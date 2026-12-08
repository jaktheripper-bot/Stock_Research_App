"""
Mandatory Legal, Privacy, and Compliance Policies for Razorpay Merchant Verification.

Complies with:
- Information Technology Act, 2000 & IT (Intermediary Guidelines) Rules, 2021
- Consumer Protection (E-Commerce) Rules, 2020
- SEBI (Research Analysts) Regulations, 2014 Safe-Harbor Disclaimers
"""
import re


from core.db.compliance import MANDATORY_SEBI_DISCLAIMER

POLICIES = {
    "terms": {
        "title": "Terms and Conditions",
        "last_updated": "December 2026",
        "description": "Terms governing the use of Moatnomics and computational research synthesis services.",
        "content_html": """
        <h3>1. Acceptance of Terms</h3>
        <p>By accessing, browsing, or using Moatnomics (the "Platform"), whether manually or via automated systems, you agree to be bound by these Terms and Conditions. You acknowledge that you are using this Platform as an independent researcher. If you do not agree with any part of these terms, you must refrain from using the Platform.</p>

        <h3>2. Description of Service</h3>
        <p>Moatnomics is a multi-asset investment research platform. The Platform aggregates publicly available filings from the Bombay Stock Exchange (BSE) and National Stock Exchange (NSE), calculates standard financial metrics, and uses artificial intelligence to format structured, qualitative research reports.</p>

        <h3>3. Non-Advisory Safe Harbor (SEBI Compliance)</h3>
        <p>Moatnomics operates as an independent software utility, not a registered fiduciary. The Platform does not provide investment advice, financial planning, portfolio management services, or prescriptive investment recommendations. Neither the Platform nor its operators are registered as Research Analysts under the SEBI (Research Analysts) Regulations, 2014, nor as Investment Advisers under the SEBI (Investment Advisers) Regulations, 2013.</p>
        <p>All data, risk flags, diagnostic scores, and AI-generated qualitative reports are provided strictly for informational, educational, and auditing purposes only. You are solely responsible for conducting independent due diligence and consulting a SEBI-registered financial advisor before making any capital allocation decisions.</p>

        <h3>4. User Accounts and Research Credits</h3>
<!--purchases-on-->
        <p>Reading existing, pre-generated reports is completely free. Generating a fresh report from the latest filings requires Research Credits or an active subscription. Research Credits are non-transferable and possess no cash surrender value. Because generating a new report consumes real-time server compute and third-party data resources, credits are permanently expended upon execution and are strictly non-refundable. We reserve the right to suspend accounts and revoke credits without refund if we detect abusive behaviour or automated system exploitation.</p>
<!--/purchases-on--><!--purchases-off-->
        <p>Reading existing, pre-generated reports is completely free. Generating a fresh report from the latest filings, or unlocking a report's deep-dive sections, uses Research Credits. Research Credits are a free usage allowance that we assign to your account: new accounts receive a small starting allowance, and you can ask for more through the <a href="/contact?category=credits">contact page</a>. Credits cannot be bought, sold or transferred and have no cash value. We decide how many credits to assign, and we may suspend accounts or remove credits if we detect abusive behaviour or automated system exploitation.</p>
<!--/purchases-off-->

        <h3>5. Intellectual Property</h3>
        <p>All software architecture, proprietary evaluation frameworks, user interfaces, branding, and aggregated data formats remain the exclusive intellectual property of Moatnomics. You may download individual research reports solely for personal, non-commercial use.</p>
        <p>You are strictly prohibited from utilising automated bots, scrapers, or headless browsers to extract bulk data from the Platform. Furthermore, Moatnomics content, matrices, and reports may not be resold, republished, or used to train, fine-tune, or benchmark any external machine learning models or artificial intelligence systems. Downloaded PDFs carry a personal-use notice and cryptographically trace back to the initiating account to prevent unauthorised commercial redistribution.</p>

        <h3>6. Limitation of Liability</h3>
        <p>The Platform extracts data from public exchange endpoints and utilises artificial intelligence to process unstructured text. While we employ strict grounding guardrails, we make no warranties regarding absolute accuracy, completeness, timeliness, or the complete absence of AI-generated anomalies or hallucinations. By using the Platform, you acknowledge that automated synthesis can occasionally misinterpret complex financial footnotes. To the maximum extent permitted by law, Moatnomics and its operators shall not be liable for any direct, indirect, incidental, or consequential financial losses arising from trading decisions, data parsing errors, reliance upon any report, or the inability to access the Platform.</p>

        <h3>7. Governing Law and Jurisdiction</h3>
        <p>These Terms shall be governed by and construed in accordance with the laws of India. Any disputes arising in connection with the Platform shall be subject to the exclusive jurisdiction of the competent courts in Mumbai, India.</p>
        """
    },
    "privacy": {
        "title": "Privacy Policy",
        "last_updated": "November 2026",
        "description": "How the Platform collects, handles, and protects user data and privacy.",
        "content_html": """
        <h3>1. Information We Collect</h3>
        <p>We respect your privacy and enforce strict data minimization:</p>
        <ul>
            <li><strong>Account Information:</strong> When you sign in via Google OAuth or Email Magic Link, we collect your verified email address and basic profile display name.</li>
<!--purchases-on-->            <li><strong>Transactional Data:</strong> For credit purchases, our payment partner (Razorpay) securely processes your payment. We store order IDs, transaction statuses, and invoice records. <em>We never store your credit/debit card numbers, UPI PINs, or banking passwords on our servers.</em></li><!--/purchases-on-->
            <li><strong>Usage Logs:</strong> Anonymized query logs and feature telemetry to monitor API compute costs, server latency, and error diagnostics.</li>
        </ul>

        <h3>2. What We Do Not Collect</h3>
        <p><strong>We never collect or request:</strong></p>
        <ul>
            <li>Personal portfolio holdings or net worth figures.</li>
            <li>Bank account login credentials, Aadhaar numbers, or Demat account numbers.</li>
            <li>Personalized risk profiles or individualized investment targets.</li>
        </ul>

        <h3>3. How We Use Your Information</h3>
        <p>We use your information only to:</p>
        <ul>
            <li>Authenticate your account and maintain your credit balance in our database.</li>
            <li>Deliver requested research syntheses and issue tax invoices.</li>
            <li>Stamp downloaded PDFs with an anonymous account reference to deter redistribution. Your email address is never printed on a PDF.</li>
            <li>Prevent abuse, rate-limit violations and bot scraping.</li>
        </ul>

        <h3>4. Data Security</h3>
        <p>All communication between your browser and our servers is encrypted using industry-standard Transport Layer Security (TLS 1.3 / HTTPS). Database storage is hosted in enterprise PostgreSQL clusters with automated daily backups and encrypted connections.</p>

        <h3>5. Third-Party Service Providers</h3>
        <p>We work with trusted third-party providers:</p>
        <ul>
<!--purchases-on-->            <li><strong>Razorpay:</strong> Payment processing gateway (PCI-DSS Level 1 certified).</li><!--/purchases-on-->
            <li><strong>Supabase:</strong> Encrypted authentication and PostgreSQL database storage.</li>
            <li><strong>Enterprise Cloud AI Infrastructure:</strong> Secure cloud compute and inference clusters for quantitative data summarization under zero data retention policies.</li>
                    <li><strong>Transactional Email Delivery Provider:</strong> Sends our research emails and reports delivery, bounce and open events back to us.</li>
        </ul>

        <h3>6. Research Email Delivery and Open Tracking</h3>
        <p>If you subscribe to our research emails (the evening Market Close Wrap and the morning Fund NAV Update), we record for each email whether it was delivered, bounced, marked as spam, or opened. Opens are detected with a small image in the email, so they are recorded when your email app loads images. Links in the emails carry campaign tags so we can see which sections are useful.</p>
        <p>We use this only to keep delivery working (for example, we stop sending to addresses that bounce or report spam) and to improve the emails. Per-recipient records are deleted after 90 days; after that we keep only total counts per email. You can unsubscribe at any time with the one-click link in every email.</p>

        <h3>7. Contact and Grievance Officer</h3>
        <p>In accordance with the Information Technology Act, 2000, inquiries or data deletion requests may be submitted directly through our <a href="/contact">Feedback & Grievance Form</a>.</p>
        """
    },
    "refund-policy": {
        "title": "Cancellation and Refund Policy",
        "last_updated": "October 2026",
        "description": "Clear rules regarding credit purchases, cancellations, and refunds.",
        "content_html": """
        <h3>1. Nature of the Product (Digital Software Utility)</h3>
        <p>Moatnomics provides on-demand research credits and subscription memberships. Credits power live server processing and AI inference against public exchange filings.</p>

        <h3>2. 7-Day Refund Policy for Unused Credits</h3>
        <p>We want you to be completely satisfied with our platform:</p>
        <ul>
            <li>If you purchased an <strong>On-Demand Credit Pack</strong> (Single Pass, Analyst 3-Pack, Portfolio 10-Pack) and have <strong>not consumed</strong> any of the purchased credits, you may request a <strong>100% full refund within 7 calendar days</strong> of the purchase date.</li>
            <li>Refund requests must be submitted through our <a href="/contact">Feedback & Complaints Form</a> along with your order ID or invoice number.</li>
            <li>Approved refunds are processed through Razorpay back to the original payment source (UPI account or Card) within <strong>5 to 7 business days</strong>.</li>
        </ul>

        <h3>3. Consumed Research Credits</h3>
        <p>Once a research credit has been consumed to execute a fresh live 7-pillar report and the report has been generated, that specific credit is deemed consumed and is non-refundable, as server processing and API compute costs have already been incurred on your behalf.</p>

        <h3>4. Pro Subscriptions & Cancellations</h3>
        <ul>
            <li><strong>Monthly Pro Subscriptions:</strong> You may cancel your subscription renewal at any time from your account settings or through our <a href="/contact">Feedback & Support Form</a>. Cancellation takes effect at the end of the current 30-day billing cycle. No further charges will occur.</li>
            <li><strong>Annual Subscriptions:</strong> If you cancel within the first 14 days and have consumed fewer than 10 syntheses, you are eligible for a prorated refund minus transaction gateway fees.</li>
        </ul>

        <h3>5. Payment Failures or Erroneous Charges</h3>
        <p>In the event of a technical issue where your account was debited by your bank but credits were not allocated, our automated reconciliation engine will credit the units within 15 minutes. If unresolved, please submit a ticket through our <a href="/contact">Feedback & Complaints Form</a> for review from our management console.</p>
        """
    },
    "contact": {
        "title": "Contact Us",
        "last_updated": "October 2026",
        "description": "Official business contact information, support hours, and grievance redressal.",
        "content_html": """
        <h3>Get in Touch</h3>
        <p>We are here to assist with any questions regarding research credits, access, technical support, or billing queries.</p>

        <div style="background: rgba(14, 165, 233, 0.08); border-left: 4px solid #0284c7; padding: 16px; border-radius: 6px; margin: 20px 0;">
            <p style="margin: 0 0 8px 0;"><strong><svg class="glyph" style="width: 14px; height: 14px; vertical-align: -2px;"><use href="#icon-chat"></use></svg> Administration Review:</strong> All user inquiries, suggestions, and feedback are submitted via our online form and reviewed directly from our administration console.</p>
            <p style="margin: 0;"><strong><svg class="glyph" style="width: 14px; height: 14px; vertical-align: -2px;"><use href="#glyph-clock"></use></svg> Review Schedule:</strong> Monday to Friday, 9:30 AM – 6:30 PM IST</p>
        </div>

        <h3>Grievance Officer (IT Rules, 2021)</h3>
        <p>For regulatory compliance, privacy escalations, or legal communications:</p>
        <p><strong>Desk:</strong> Compliance & Operations Desk<br>
        <strong>Channel:</strong> Online <a href="/contact">Feedback & Complaints Form</a> (Select "Statutory Grievance / Compliance")<br>
        <strong>Turnaround Time:</strong> Acknowledgment within 24 hours, resolution within 15 business days.</p>
        """
    },
    "shipping-policy": {
        "title": "Shipping and Delivery Policy",
        "last_updated": "October 2026",
        "description": "Instant digital delivery policy for software research credits and analytical dossiers.",
        "content_html": """
        <h3>1. Digital Software Products & Services</h3>
        <p>All items sold on Moatnomics (Research Credits, Analyst Packs, Pro Memberships, and Stock Reports) are <strong>purely digital software services</strong>.</p>

        <h3>2. Delivery Mechanism and Timelines</h3>
        <ul>
            <li><strong>Instant Digital Delivery:</strong> Upon successful confirmation of payment via UPI or Card through Razorpay, your purchased research credits are credited to your online account ledger <strong>immediately (within 1 to 5 seconds)</strong>.</li>
            <li><strong>Report Generation:</strong> Research syntheses and PDF export dossiers are generated in real-time in your web browser and are immediately downloadable.</li>
            <li><strong>Invoice Receipt:</strong> An official Indian tax invoice receipt is dispatched to your registered email address and is permanently accessible in your account ledger.</li>
            <li><strong>No Physical Shipping:</strong> Because all products are electronic software services, there is <strong>zero physical delivery, zero postal shipping, and zero shipping charges</strong> applicable to any transaction on this platform.</li>
        </ul>

        <h3>3. Delivery Issues</h3>
        <p>If your account balance does not immediately reflect purchased credits following a confirmed bank deduction, please submit your transaction ID or payment reference via our <a href="/contact">Feedback & Complaints Form</a>. Inquiries are audited and reviewed directly from our administration console.</p>
        """
    },
    "disclaimer": {
        "title": "SEBI Regulatory & Safe Harbor Disclaimer",
        "last_updated": "October 2026",
        "description": "Statutory non-advisory disclosures and educational safe-harbor terms.",
        "content_html": """
        <div style="background: rgba(245, 158, 11, 0.1); border-left: 4px solid #f59e0b; padding: 16px; border-radius: 6px; margin: 20px 0;">
            <h4 style="margin: 0 0 10px 0; color: var(--accent-amber);">MANDATORY SEBI NON-ADVISORY SAFE HARBOR NOTICE</h4>
            <p style="margin: 0; font-size: 14px; line-height: 1.6; color: var(--text-primary);">
                <strong>""" + MANDATORY_SEBI_DISCLAIMER + """</strong>
            </p>
        </div>

        <h3>Key Compliance Guardrails</h3>
        <ul>
            <li><strong>No Individual Financial Profiling:</strong> We do not assess your personal risk tolerance, financial goals, or asset allocation.</li>
            <li><strong>No Performance Guarantees:</strong> Past financial metrics or historical valuation multiples do not guarantee future stock performance.</li>
            <li><strong>Algorithmic & AI Ingestion:</strong> Qualitative health matrix assessments are compiled using computational reasoning from public filings. Users must independently verify all filings on <a href="https://www.bseindia.com" target="_blank" rel="noopener">bseindia.com</a>.</li>
            <li><strong>Consult a Professional:</strong> Always consult an independent SEBI-registered investment advisor or licensed financial professional before committing capital to Indian equity markets.</li>
        </ul>
        """
    }
}


_ON_BLOCK = re.compile(r"<!--purchases-on-->.*?<!--/purchases-on-->", re.S)
_OFF_BLOCK = re.compile(r"<!--purchases-off-->.*?<!--/purchases-off-->", re.S)


def get_policy(key: str) -> dict:
    """The policy page as currently in force.

    Text that only applies while credits are sold sits between <!--purchases-on--> markers and the
    free-credits wording between <!--purchases-off--> markers; the purchases switch
    (core/billing/switch.py) decides which one is shown, so restoring purchases restores the text.
    """
    from core.billing.switch import purchases_enabled
    policy = dict(POLICIES[key])
    html = policy.get("content_html", "")
    html = _OFF_BLOCK.sub("", html) if purchases_enabled() else _ON_BLOCK.sub("", html)
    policy["content_html"] = html
    return policy
