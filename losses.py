"""Loss tracker for the crypto late rule: python losses.py
Lists every lost real bet with its details, and shows win rates by look time, coin and price, so a weak spot is easy to see."""
import collections
import crypto as C


def main():
    led = [x for x in C.read_jsonl(C.LEDGER) if x.get("status") == "filled" and x.get("rule") == "late"]
    if not led:
        print("No real late bet yet.")
        return
    outc = C.outcomes([x["slug"] for x in led])
    rows = []
    for x in sorted(led, key=lambda x: x["ts"]):
        res = outc.get(x["slug"])
        if res is None:
            continue
        won = (res == 1) == (x["side"] == "up")
        rows.append((x, won, (x["shares"] - x["cost"]) if won else -x["cost"]))
    print(f"Settled late bets: {len(rows)}, lost {sum(1 for r in rows if not r[1])}, P&L {sum(r[2] for r in rows):+.2f}$")
    print("\nEvery loss:")
    for x, won, pnl in rows:
        if not won:
            print(f"   {x['ts'][5:16].replace('T', ' ')} {x['coin']} {x['side'].upper()} {x.get('left') or 0:.0f}s left  price {x['price']:.3f}  "
                  f"z {x.get('z') or 0:+.1f}  our chance {x.get('pf') or 0:.3f}  edge {x.get('edge') or 0:+.3f}  {pnl:+.2f}$")

    def table(title, key):
        g = collections.defaultdict(lambda: [0, 0, 0.0])
        for x, won, pnl in rows:
            k = key(x)
            g[k][0] += 1
            g[k][1] += won
            g[k][2] += pnl
        print(f"\nBy {title}:")
        for k in sorted(g):
            n, w, p = g[k]
            print(f"   {str(k):12s} bets {n:3d}  won {w:3d}  win {100 * w / n:4.0f}%  P&L {p:+7.2f}$")

    table("seconds left", lambda x: "under 40s" if (x.get("left") or 0) < 40 else "40-55s" if x["left"] < 55 else "55-65s" if x["left"] < 65 else "65s+")
    table("coin", lambda x: x["coin"])
    table("price paid", lambda x: "under 0.85" if x["price"] < 0.85 else "0.85-0.92" if x["price"] < 0.92 else "0.92+")
    table("sigma ahead", lambda x: "under 1.7" if abs(x.get("z") or 0) < 1.7 else "1.7-2.2" if abs(x["z"]) < 2.2 else "2.2+")


if __name__ == "__main__":
    main()
