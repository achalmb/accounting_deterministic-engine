"""LLM fallback: prompt building, clients (mock + Ollama), and the guarded extraction call.

The LLM only READS. It gets no tools, sees no catalogue, prices or stock, and its
output is treated as an untrusted claim that verify.py checks against the email.
"""
