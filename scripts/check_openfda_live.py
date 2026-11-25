"""Manual live smoke check against the real openFDA API (not part of the pytest suite).

Usage: python scripts/check_openfda_live.py
"""
import os
import sys
import asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mcp_server.openfda_client import OpenFDAClient

async def main():
    client = OpenFDAClient()
    print("Testing FAERS reactions for 'paracetamol'...")
    res1 = await client.search_faers_reactions("paracetamol")
    print("paracetamol reactions:", res1.get("status"), res1.get("count_reactions"))

    print("Testing FAERS reactions for 'acetaminophen'...")
    res2 = await client.search_faers_reactions("acetaminophen")
    print("acetaminophen reactions:", res2.get("status"), res2.get("count_reactions"))

    print("Testing label for 'paracetamol'...")
    res3 = await client.get_label_sections("paracetamol")
    print("paracetamol label:", res3.get("status"), res3.get("has_label"))

    print("Testing label for 'acetaminophen'...")
    res4 = await client.get_label_sections("acetaminophen")
    print("acetaminophen label:", res4.get("status"), res4.get("has_label"))

if __name__ == "__main__":
    asyncio.run(main())

