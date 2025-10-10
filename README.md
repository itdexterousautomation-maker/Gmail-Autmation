🚀 Project Overview

This project automates Gmail communication for
📩 marketing@dexterousaluminiumprofile.com

It uses OpenAI, Tally Prime Gold integration, and internal catalog/quotation data to automatically reply to customer messages, generate quotations, and manage communications — all through Gmail.

🧠 Core Workflow
📨 1. Customer Message Reading

Reads incoming emails using the Gmail API.

Uses OpenAI to analyze customer intent:

📘 Catalog request

💰 Price inquiry

📄 Quotation request

Automatically drafts a suitable reply message.

📚 2. Catalog Handling

When a customer requests a product catalog:

The system automatically attaches and sends the correct catalog files.

Both catalogs are stored here:

/python_ai/catalogs/


Ensures catalogs are always updated for automation.

💰 3. Price Retrieval (Tally Prime Integration)

For pricing requests:

Integrates with Tally Prime Gold to fetch live prices.

If offline, falls back to static data from:

/python_ai/prices_normalized.json
/python_ai/hsn_mapping.json


Retrieves accurate pricing automatically and includes it in the drafted reply.

🧾 4. Quotation Generation

When a quotation is requested:

Generates a PDF quotation automatically using:

🧩 tammy or

💾 data from prices_normalized.json and hsn_mapping.json

Follows the format in:

/python_ai/sample_quotation.pdf


Saves generated quotations here:

/python_ai/generated_quotes/

✉️ 5. Draft & Approval Workflow

After creating a quotation and draft message:

The email is saved as a draft in Gmail.

The sales team reviews the draft for approval.

Once confirmed, it’s automatically sent to the customer.

✅ Ensures all outgoing emails are verified before sending.

🗂️ 6. Data Logging

The system maintains all key logs for traceability:

/python_ai/customers.json
/python_ai/quotation_counter.txt
/python_ai/quote_counter.json


Tracks customer communications

Records generated quotations

Maintains count of sent/created quotes

🧩 Folder Structure
📁 python_ai/
 ┣ 📂 catalogs/                → Product catalogs
 ┣ 📂 generated_quotes/        → Auto-generated quotation PDFs
 ┣ 📂 out/                     → Temporary output files
 ┣ 📜 app.py                   → Core automation logic
 ┣ 📜 customers.json           → Customer data storage
 ┣ 📜 prices_normalized.json   → Product pricing data
 ┣ 📜 hsn_mapping.json         → HSN and item mapping
 ┣ 📜 quote_counter.json       → Quote count log
 ┣ 📜 quotation_counter.txt    → Quote generation counter
 ┣ 📜 requirements.txt         → Dependencies
 ┗ 📜 ui.html                  → Basic UI interface

⚙️ Tech Stack
Component	Technology
💻 Backend	Python
📬 Email API	Gmail API
🧠 AI Engine	OpenAI
📊 Data Source	JSON & Tally Prime Gold
📄 Document Gen	PDF (ReportLab / Tammy)
💾 Storage	Local JSON + Draft Gmail Save
🎯 Project Objective

To create a fully automated Gmail-based response and quotation system for Dexterous Aluminium Profile’s marketing team — enabling fast, intelligent, and accurate customer communication with minimal manual effort.

🧪 Future Enhancements

✅ Add automatic follow-up for unread messages

✅ Sync quotations to Google Sheets

✅ Integrate approval workflow via a web dashboard

✅ Deploy as a background automation service (with Flask or FastAPI)

🪪 License

This project is licensed under the MIT License.
See the LICENSE
 file for details.

👨‍💻 Author

Arun Kumar
Software & Automation Engineer at Dexterous Automation Pvt Ltd
📍 Bangalore, India
🔗 LinkedIn Profile# Gmail-Autmation
Automates Gmail tasks like sending and reading emails using Python and Gmail API.
