"""po_engine: turns order emails into verified draft sales orders.

The engine never trusts the LLM: every extracted value is checked against the
email text and resolved against master data before a human reviews it.
"""

SCHEMA_VERSION = "1"
