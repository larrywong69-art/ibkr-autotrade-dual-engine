"""Validate the V14 hub equity fix pattern against the live paper Gateway.

Reproduces the hub bug (sync accountSummary() inside a running event loop)
and proves the fix (reqAccountSummary() subscription + accountValues() cache read).
"""
import asyncio
from ib_insync import IB, util

ib = IB()
ib.connect("127.0.0.1", 4004, clientId=141)
print("connected to paper gateway")

# Fix part 1: subscribe once (blocking call, OK before the loop runs).
ib.reqAccountSummary()
print("reqAccountSummary() returned")


async def main():
    await asyncio.sleep(2)  # now we are INSIDE the running loop, like hub callbacks
    try:
        vals = ib.accountValues()
        nl = [v for v in vals if v.tag == "NetLiquidation" and v.currency == "USD"]
        print("accountValues() inside loop OK: NetLiquidation =",
              nl[0].value if nl else None, "| n values:", len(vals))
    except Exception as e:
        print("accountValues() FAILED:", type(e).__name__, e)
    try:
        ib.accountSummary()
        print("accountSummary() inside loop: unexpectedly OK")
    except RuntimeError as e:
        print("accountSummary() inside loop raises RuntimeError (this is the hub bug):", e)
    ib.disconnect()


util.run(main())
print("done")
